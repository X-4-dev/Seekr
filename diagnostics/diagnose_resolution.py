"""
diagnose_resolution.py — enumerate collection folders the scan resolves to the
WRONG artist (or can't match at all).

Background
----------
`seekr scan` binds a whole artist folder to a *single* monitored artist row by
folder NAME (seekr.py: `monitored_by_name.get(artist_lookup_key(name))`), then
matches each album subfolder against only that row's synced discography. When two
real-world artists share a name (the Discogs "(2)"/"(29)" disambiguation case),
the folder can latch onto the wrong row — so an album that is genuinely owned
under the *correct* row reads back as "not-in-discography", and an artist whose
only monitored row is a same-named impostor never matches at all.

This script reproduces that folder→artist binding offline against the monitored
library + the on-disk collection, lists every album folder the scan would fail
to match, and classifies WHY. It changes nothing.

DB-side data comes through a provider: the DB file directly when present
(server image / host checkout), or the Seekr server's HTTP API (SEEKR_URL /
SEEKR_API_KEY) on the collection agent, where the library is local but the DB
is not. `--via db|api` overrides the auto-selection.

Ground truth comes from beets tags. The collection is beets-managed with a
predictable layout (mirrors `seekr import-collection`):

    <root>/<Artist Name>/<Album Title> (<YYYY>)/<files>.mp3

Folder names carry no Discogs disambiguation, but the files carry the
authoritative `TXXX:MusicBrainz Album Artist Id`. So the *folder name* says which
row the scan binds to, while the *tag* says which row is actually correct — and
disagreement between them is exactly the bug.

Classifications
---------------
  MISROUTED_ARTIST    Folder name binds to row X, but the album's tagged artist
                      is a different monitored row Y (duplicate / ambiguous
                      artist rows). The album is reachable — under the wrong row.
                      Fix: merge/rebind the duplicate artist rows.
  MISSING_ARTIST      The album's tagged artist isn't monitored at all; the
                      same-named row the folder binds to is a *different* real
                      artist. Fix: monitor the correct (disambiguated) artist.
  BOUND_OK_NO_MATCH   The folder binds to the correct artist (name == tag
                      identity), but the release still isn't in that artist's
                      synced discography. Not a resolution bug — a discography
                      gap (Discogs/MB sync didn't include it, or a matcher miss).
  UNMONITORED         Folder isn't monitored by name and its tags map to no DB
                      row. The scan would try to ADD it via Discogs name search
                      (which can't reach a disambiguated artist) — Mode-A risk.
  AMBIGUOUS_BINDING   The folder name matches more than one DB artist row; the
                      scan keeps only one (load-order dependent).
  NEEDS_TAGS          No-match and no usable tag identity (e.g. non-MP3 files or
                      mutagen unavailable) — can't classify automatically.

Usage
-----
    python -m diagnostics.diagnose_resolution /music
    python -m diagnostics.diagnose_resolution /music --no-tags   # skip tag reads
    python -m diagnostics.diagnose_resolution /music --only MISSING_ARTIST
    python -m diagnostics.diagnose_resolution            # uses $SEEKR_MUSIC_ROOT

DB path resolves like the other diagnostics: $SEEKR_DB_PATH, else ./seekr.db (in
Docker that's /data/seekr.db inside the container). The library root is the
positional arg, falling back to $SEEKR_MUSIC_ROOT.

Caveat: the matcher is imported from matching.py (the server's shared copy). The
`seekr` host CLI hand-copies it, so in the rare event the two have drifted, a
borderline fuzzy match could differ — exact/substring tiers (which cover every
case here) are unaffected.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path
from typing import Optional

# This script lives in diagnostics/ but imports seekr's top-level modules.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from matching import find_matching_album, normalize_title, YEAR_DIR_RE

# --- constants mirrored from the `seekr` CLI (kept verbatim) ----------------
MUSIC_EXTENSIONS = {
    ".mp3", ".flac", ".m4a", ".ogg", ".opus",
    ".wav", ".aiff", ".wv", ".ape",
}
_ALBUM_ARTIST_ID_DESC = "musicbrainz album artist id"
_TRACK_ARTIST_ID_DESC = "musicbrainz artist id"
_ALBUM_RELEASE_GROUP_ID_DESC = "musicbrainz release group id"
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def artist_lookup_key(name: str) -> str:
    """Normalize an artist name for dict-key use — identical to the `seekr`
    CLI's helper (NFC + casefold + strip), so the binding we compute matches
    what the scan computes."""
    import unicodedata
    return unicodedata.normalize("NFC", name).casefold().strip()


# Bucket folders the scan skips outright — compilations / various-artists /
# beets' Non-Album. Not a single artist, so the diagnostic excludes them rather
# than reporting every track as a no-match.
#
# A STATIC COPY of the names the server's artist_blocks table (m032) ships
# with. The live list is operator-editable and the scan fetches it over the
# API; this diagnostic deliberately does not, so its output stays comparable
# between runs. A folder blocked only by a name the operator ADDED will
# therefore show up here as a no-match — check /ui/artist-blocks before
# treating one as a finding.
_SKIP_FOLDER_KEYS = frozenset(
    artist_lookup_key(n) for n in (
        "Various Artists", "Various", "VA", "#Compilations",
        "Compilations", "Compilation", "Non-Album", "Verschillende artiesten",
    )
)

# Separators that join multiple artists in a collaboration folder name — mirror
# of seekr's _COLLAB_SEP_RE.
# "&" is absent here on purpose: it is inside an artist's name ("Chase &
# Status") more often than between two credits. Tightest pass of the three.
_CREDIT_LIST_SEP_RE = re.compile(r"\s*[,;]\s*")
_CREDIT_PUNCT_SEP_RE = re.compile(r"\s*[,;&×•]\s*")
_COLLAB_SEP_RE = re.compile(
    r"\s*[,;&×•]\s*"
    r"|\s+w?[+/_]\s+"
    r"|\s+(?:feat|ft|featuring|vs|versus|v|and|with|meets?|presents?|pres|x)"
    r"\b\.{0,3}'?s?\s+",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Matcher mirror. This block hand-copies `seekr`'s folder<->artist-name
# matcher so the diagnostic reproduces the scan's binding offline (the CLI is
# a standalone script on the collection host and cannot be imported here).
#
# A mirror that LAGS is worse than no mirror: it reports a mismatch on every
# folder the real scan now binds, i.e. false positives in the one tool used
# to find real mis-bindings. tests/test_diagnose_resolution.py asserts the
# two agree case-for-case -- extend it whenever either side moves.
# ---------------------------------------------------------------------------

# beets' default `replace` map — mirror of seekr's _BEETS_PATH_REPLACE. The
# folder on disk is the SANITISED name (`R.E.M.` is written `R.E.M_`), so the
# API name has to be put through the same map before an equality can hold.
# The ORDER is beets' own and is load-bearing: `^-` runs LAST, after the
# whitespace strips, so " -Foo" reaches the filesystem as "_Foo", not "-Foo".
_BEETS_PATH_REPLACE = (
    (re.compile(r"[\\/]"), "_"),
    (re.compile(r"^\."), "_"),
    (re.compile(r"[\x00-\x1f]"), "_"),
    (re.compile(r"[<>:\"\?\*\|]"), "_"),
    (re.compile(r"\.$"), "_"),
    (re.compile(r"\s+$"), ""),
    (re.compile(r"^\s+"), ""),
    (re.compile(r"^-"), "_"),
)


def _beets_pathsafe(name: str) -> str:
    """The directory name beets would write for `name`."""
    out = name or ""
    for pattern, repl in _BEETS_PATH_REPLACE:
        out = pattern.sub(repl, out)
    return out


# Spelling variants that are not different artists — mirror of seekr's
# _PUNCT_VARIANTS. Dashes normalise onto "-"; apostrophes are dropped, since
# the two spellings differ by the character's presence ("Stereo MC's" vs
# "Stereo MCs"). Nothing here can merge names differing by a letter.
_PUNCT_VARIANTS = {
    0x2010: "-", 0x2011: "-", 0x2012: "-", 0x2013: "-", 0x2014: "-",
    0x2015: "-", 0x2212: "-",
    0x0027: None, 0x2018: None, 0x2019: None, 0x02BC: None, 0x00B4: None,
    0x0060: None,
}

# Discogs' numeric disambiguation suffix — mirror of seekr's
# _DISAMBIG_SUFFIX_RE. A collection folder never carries one, so ignoring it
# on both sides is what makes a disambiguated artist matchable at all.
_DISAMBIG_SUFFIX_RE = re.compile(r"\s*\(\d+\)\s*$")

# "Beach Boys, The" — a library-catalogue folder with the article moved to
# the end. Mirror of seekr's _INVERTED_ARTICLE_RE.
_INVERTED_ARTICLE_RE = re.compile(
    r"^(?P<stem>.+?)\s*,\s*(?P<article>the|an|a)\s*$", re.IGNORECASE)

# There is deliberately NO leading-article rung, matching the CLI: dropping
# "The" from both sides collapses `X` onto `The X`, and Prodigy, Verve, Band,
# Who and Doors all exist under both spellings as separate Discogs artists.


def _strip_disambiguation(name: str) -> str:
    """"Dubstar (2)" -> "Dubstar". Mirror of seekr's helper."""
    return _DISAMBIG_SUFFIX_RE.sub("", name) if name else name


def _uninvert_article(name: str) -> Optional[str]:
    """"Beach Boys, The" -> "The Beach Boys". None when not inverted.

    A stem is REQUIRED, so ", The" is not an inversion, and the tail must be
    an article, so "Sunchase, X.S.I." and "Earth, Wind & Fire" are left to
    the credit splitter. Mirror of seekr's helper.
    """
    match = _INVERTED_ARTICLE_RE.match(name or "")
    if not match:
        return None
    return f"{match.group('article')} {match.group('stem')}"


def _name_matches(api_name: str, dir_name: str) -> bool:
    """Exact compare, then the same compare on a spelling-normalised form.
    Mirror of seekr's _name_matches."""
    if not api_name or not dir_name:
        return False
    api_key, dir_key = artist_lookup_key(api_name), artist_lookup_key(dir_name)
    if api_key == dir_key:
        return True
    folded_api = api_key.translate(_PUNCT_VARIANTS)
    folded_dir = dir_key.translate(_PUNCT_VARIANTS)
    # A name made only of folded punctuation folds to nothing, and two
    # nothings must not compare equal.
    return bool(folded_api) and folded_api == folded_dir


def _name_matches_bare(api_name: str, dir_name: str) -> bool:
    """`_name_matches`, also trying the API name in the form beets would have
    WRITTEN it and ignoring Discogs' `(N)` disambiguation suffix on both
    sides. Mirror of seekr's _name_matches_bare.

    Sanitising runs API -> folder ONLY. Treating "_" as a wildcard on the
    folder side would let "AC" satisfy "AC_DC" — a string beets could not
    have produced.
    """
    if _name_matches(api_name, dir_name):
        return True
    if _name_matches(_beets_pathsafe(api_name), dir_name):
        return True
    bare_api = _strip_disambiguation(api_name or "")
    bare_dir = _strip_disambiguation(dir_name or "")
    if bare_api == (api_name or "") and bare_dir == (dir_name or ""):
        return False          # nothing to strip; the compares above said no
    return (_name_matches(bare_api, bare_dir)
            or _name_matches(_beets_pathsafe(bare_api), bare_dir))


def _name_matches_credit(api_name: str, dir_name: str) -> bool:
    """True if api_name equals the folder name, or — for a collaboration
    folder that parses into several credited artists — any one component.
    Mirror of seekr's _name_matches_credit, used to reject numeric tag-id
    collisions (a Discogs/Deezer id that maps to an unrelated artist not in
    the credit).

    Every compare routes through `_name_matches_bare`, so the beets path map,
    the punctuation fold and the disambiguation suffix apply at EVERY rung
    rather than only the first — which is what the CLI does, and what a
    lagging mirror got wrong.
    """
    if not api_name or not dir_name:
        return False
    if _name_matches_bare(api_name, dir_name):
        return True
    # Before any splitting: the comma in "Beach Boys, The" is the same comma
    # the tightest split pass consumes, and once split neither part matches.
    uninverted = _uninvert_article(dir_name)
    if uninverted is not None and _name_matches_bare(api_name, uninverted):
        return True
    for sep in (_CREDIT_LIST_SEP_RE, _CREDIT_PUNCT_SEP_RE, _COLLAB_SEP_RE):
        parts = [p for p in sep.split(dir_name) if p.strip()]
        if len(parts) > 1 and any(_name_matches_bare(api_name, p)
                                  for p in parts):
            return True
    # The SOURCE name may itself be a multi-credit string — Deezer mints a
    # collaboration pseudo-artist routinely — so no single folder component
    # can equal it. Split both sides at the list rung, and require EVERY
    # credit the source names to be present in the folder: an any() over the
    # cross product would let one shared fragment satisfy the compare, so
    # "Earth, Wind & Fire" would match the folder "Earth, Roots & Water".
    api_parts = [p for p in _CREDIT_LIST_SEP_RE.split(api_name) if p.strip()]
    dir_parts = [p for p in _CREDIT_LIST_SEP_RE.split(dir_name) if p.strip()]
    if len(api_parts) > 1 and len(dir_parts) > 1:
        return all(any(_name_matches_bare(a, d) for d in dir_parts)
                   for a in api_parts)
    return False


def _classify_id(value: str) -> str:
    v = value.strip()
    if not v:
        return "unknown"
    if _UUID_RE.match(v):
        return "musicbrainz"
    if v.isdigit():
        return "numeric"
    return "unknown"


def _split_multi_value(raw: str) -> list[str]:
    if not raw:
        return []
    if ";" in raw:
        parts = [p.strip() for p in raw.split(";")]
    elif "/" in raw and not _UUID_RE.match(raw.strip()):
        parts = [p.strip() for p in raw.split("/")]
    else:
        parts = [raw.strip()]
    return [p for p in parts if p]


# --- tag reading (optional mutagen) -----------------------------------------
try:
    from mutagen.id3 import ID3
    from mutagen.id3 import ID3NoHeaderError
    _HAVE_MUTAGEN = True
except Exception:  # pragma: no cover - depends on env
    ID3 = None
    ID3NoHeaderError = Exception
    _HAVE_MUTAGEN = False


def _read_artist_ids_from_file(path: Path) -> list[str]:
    """MB Album Artist Id (preferred) or Artist Id from an MP3 — mirrors the
    `seekr` CLI. Non-MP3 / unreadable / no-mutagen all yield []."""
    if not _HAVE_MUTAGEN:
        return []
    try:
        tags = ID3(str(path))
    except Exception:
        return []
    album_artist: list[str] = []
    track_artist: list[str] = []
    for frame in tags.getall("TXXX"):
        desc = (frame.desc or "").strip().lower()
        if desc == _ALBUM_ARTIST_ID_DESC:
            try:
                album_artist = _split_multi_value(";".join(str(t) for t in frame.text))
            except Exception:
                pass
        elif desc == _TRACK_ARTIST_ID_DESC and not track_artist:
            try:
                track_artist = _split_multi_value(";".join(str(t) for t in frame.text))
            except Exception:
                pass
    return album_artist or track_artist


def _read_release_group_ids_from_file(path: Path) -> list[str]:
    """MB Release Group Id tag(s) from an MP3 — the album-level id beets writes
    for MB-sourced imports, which maps 1:1 to seekr's mb_release_group_id. Lets
    the diagnostic match a release stored under a different title than the folder
    (regional/edition/alternate titles), mirroring the scan's id-first match.
    Offline-only: the beets-unified Discogs/Deezer album-id field needs a server
    round-trip to resolve, so it's not used here."""
    if not _HAVE_MUTAGEN:
        return []
    try:
        tags = ID3(str(path))
    except Exception:
        return []
    for frame in tags.getall("TXXX"):
        if (frame.desc or "").strip().lower() == _ALBUM_RELEASE_GROUP_ID_DESC:
            try:
                return _split_multi_value(";".join(str(t) for t in frame.text))
            except Exception:
                return []
    return []


def _read_is_compilation(path: Path) -> bool:
    """True if the file carries the iTunes compilation flag (ID3 TCMP == "1"),
    which beets sets for various-artists releases. Mirrors the scan/importer so
    multi-artist compilation folders (e.g. composer-list folders) aren't
    reported as single-artist gaps."""
    if not _HAVE_MUTAGEN:
        return False
    try:
        tags = ID3(str(path))
    except Exception:
        return False
    for frame in tags.getall("TCMP"):
        try:
            if any(str(t).strip() == "1" for t in frame.text):
                return True
        except Exception:
            continue
    return False


def _first_audio_file(album_dir: Path) -> Optional[Path]:
    try:
        candidates = sorted(
            p for p in album_dir.iterdir()
            if p.is_file() and p.suffix.lower() in MUSIC_EXTENSIONS
        )
        return candidates[0] if candidates else None
    except (PermissionError, OSError):
        return None


def _contains_audio(album_dir: Path) -> bool:
    return _first_audio_file(album_dir) is not None


def _folder_tag_ids(album_dirs: list[Path]) -> list[str]:
    """Artist-ID tags from the first taggable album dir — mirrors the scan's
    `_read_artist_dir_tag_ids` (folder-level, first hit wins)."""
    for album_dir in album_dirs:
        sample = _first_audio_file(album_dir)
        if sample is None:
            continue
        ids = _read_artist_ids_from_file(sample)
        if ids:
            return ids
    return []


# --- DB access --------------------------------------------------------------
class ResolutionProvider:
    """Read-only views of the monitored library, mirroring the caches the
    scan builds from GET /artists (by_name / by_mb / by_discogs / by_deezer)
    plus lazy per-artist discography lookups.

    Two implementations share this surface so a resolution run classifies
    folders identically on either side of the tailnet: SqliteProvider reads
    the DB file directly (server image / host checkout); ApiProvider fetches
    the same data over the Seekr HTTP API (collection agent). Artist and
    album records are mappings with the same keys in both."""

    def _index_artists(self, rows) -> None:
        self.by_name = defaultdict(list)
        self.by_mb = {}
        self.by_discogs = {}
        self.by_deezer = {}
        self.artist = {}
        self._albums_cache: dict[int, list[dict]] = {}
        for r in rows:
            self.artist[r["id"]] = r
            self.by_name[artist_lookup_key(r["name"])].append(r)
            if r["mb_id"]:
                self.by_mb[r["mb_id"]] = r
            if r["discogs_id"] is not None:
                self.by_discogs[int(r["discogs_id"])] = r
            if r["deezer_id"] is not None:
                self.by_deezer[int(r["deezer_id"])] = r

    def albums(self, artist_id: int) -> list[dict]:
        cached = self._albums_cache.get(artist_id)
        if cached is None:
            cached = [
                {"title": r["title"], "year": r["year"],
                 "owned": int(r["owned"] or 0),
                 "mb_release_group_id": r["mb_release_group_id"]}
                for r in self._fetch_albums(artist_id)
            ]
            self._albums_cache[artist_id] = cached
        return cached

    def _fetch_albums(self, artist_id: int):
        raise NotImplementedError

    def close(self) -> None:
        pass

    def rows_for_tag_ids(self, tag_ids: list[str], credit: str) -> list:
        """Map raw artist-id tags to monitored DB rows, the way the scan's
        tag-resolution does. MB UUIDs are globally unique so a hit is taken as-is;
        numeric (Discogs/Deezer) ids are name-validated against the folder credit
        because the two id spaces overlap and a bare numeric routinely collides
        with an unrelated artist (mirrors the scan's _cache_hit_for_tag_id fix)."""
        out: list = []
        seen: set[int] = set()
        for tid in tag_ids:
            cls = _classify_id(tid)
            rec = None
            if cls == "musicbrainz":
                rec = self.by_mb.get(tid)
            elif cls == "numeric":
                n = int(tid)
                for cand in (self.by_discogs.get(n), self.by_deezer.get(n)):
                    if cand is not None and _name_matches_credit(cand["name"], credit):
                        rec = cand
                        break
            if rec is not None and rec["id"] not in seen:
                seen.add(rec["id"])
                out.append(rec)
        return out


class SqliteProvider(ResolutionProvider):
    """Direct read-only DB access (file: URI, mode=ro)."""

    def __init__(self, path: str):
        self.conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        self.conn.row_factory = sqlite3.Row
        self._index_artists(self.conn.execute(
            "SELECT id, name, mb_id, discogs_id, deezer_id FROM artists"
        ).fetchall())

    def _fetch_albums(self, artist_id: int):
        return self.conn.execute(
            "SELECT title, year, owned, mb_release_group_id "
            "FROM albums WHERE artist_id=?", (artist_id,))

    def close(self) -> None:
        self.conn.close()


class ApiProvider(ResolutionProvider):
    """The same data over the Seekr HTTP API — how the collection agent
    (library but no DB file) runs this diagnostic. Uses the slim /artists
    shape the scan CLI uses; albums are fetched lazily per artist, which is
    the same N+1 pattern `seekr scan` already tolerates over the tailnet."""

    def __init__(self, base_url: str, api_key: str = ""):
        self._base = base_url.rstrip("/")
        self._headers = {"X-API-Key": api_key} if api_key else {}
        self._index_artists(self._get_json("/artists?slim=true"))

    def _get_json(self, path: str):
        import json
        import urllib.request

        request = urllib.request.Request(self._base + path,
                                         headers=self._headers)
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())

    def _fetch_albums(self, artist_id: int):
        return self._get_json(f"/artists/{artist_id}/albums")


# Legacy alias: older tests/scripts construct the direct-DB flavor as _DB.
_DB = SqliteProvider


class ProviderUnavailable(Exception):
    """Neither a DB file nor a server URL is available (or the forced --via
    choice lacks its prerequisite)."""


def provider_class_for(via: Optional[str], db_path: str,
                       api_url: Optional[str]) -> type:
    """Pick the data layer: explicit --via wins; otherwise a DB file on disk
    means direct sqlite, else a configured SEEKR_URL means the API."""
    if via == "db":
        if not os.path.exists(db_path):
            raise ProviderUnavailable(
                f"--via db but no DB file at {db_path} (set SEEKR_DB_PATH)")
        return SqliteProvider
    if via == "api":
        if not api_url:
            raise ProviderUnavailable("--via api but SEEKR_URL is unset")
        return ApiProvider
    if os.path.exists(db_path):
        return SqliteProvider
    if api_url:
        return ApiProvider
    raise ProviderUnavailable(
        f"no DB file at {db_path} and SEEKR_URL is unset — set SEEKR_DB_PATH "
        f"(direct) or SEEKR_URL/SEEKR_API_KEY (via the server API)")


def select_provider(via: Optional[str], db_path: str,
                    api_url: Optional[str],
                    api_key: str) -> ResolutionProvider:
    cls = provider_class_for(via, db_path, api_url)
    if cls is SqliteProvider:
        return SqliteProvider(db_path)
    return ApiProvider(api_url or "", api_key)


def _resolve_root(arg: Optional[str]) -> Path:
    root = arg or os.environ.get("SEEKR_MUSIC_ROOT")
    if not root:
        print("error: no library root given (pass a path or set "
              "$SEEKR_MUSIC_ROOT)", file=sys.stderr)
        sys.exit(2)
    p = Path(root)
    if not p.is_dir():
        print(f"error: library root is not a directory: {p}", file=sys.stderr)
        sys.exit(2)
    return p


# --- per-folder analysis ----------------------------------------------------
class Finding:
    __slots__ = ("artist_folder", "album", "kind", "detail")

    def __init__(self, artist_folder: str, album: str, kind: str, detail: str):
        self.artist_folder = artist_folder
        self.album = album
        self.kind = kind
        self.detail = detail


def _matches_any(db: _DB, title: str, year: Optional[int],
                 artist_ids: list[int], rg_ids: Optional[list[str]] = None) -> bool:
    """True if the album matches any of the artists' discographies. Mirrors the
    scan: an MB release-group-id match (title-independent) is tried first, then
    title/year matching — so a release stored under a different title than the
    folder still matches."""
    rg_set = set(rg_ids) if rg_ids else None
    for aid in artist_ids:
        cands = db.albums(aid)
        if rg_set and any((a.get("mb_release_group_id") in rg_set)
                          for a in cands):
            return True
        if find_matching_album(title, year, cands):
            return True
    return False


def _classify(db: _DB, artist_folder: str, title: str, year: Optional[int],
              bound_ids: list[int], tag_rows: list[sqlite3.Row],
              read_tags: bool, bound_via: Optional[str]) -> tuple[str, str]:
    """Return (kind, detail) for an album that did NOT match under bound_ids.

    bound_via is how the folder→artist binding was derived: "name" (folder name
    matched a monitored row — unambiguous), "tag" (no name hit, resolved via the
    album-artist id tag — name-validated, but report it as tag-bound), or None."""
    bound_set = set(bound_ids)
    via = {"name": " (bound by name)", "tag": " (resolved via tag)"}.get(
        bound_via, "")
    bound_desc = (", ".join(
        f"[{aid}] {db.artist[aid]['name']!r}" for aid in bound_ids
    ) + via) if bound_ids else "(none)"

    if not bound_ids:
        # No name binding and no (name-validated) tag-mapped row.
        if read_tags:
            return ("UNMONITORED",
                    "folder name not monitored and its artist tags map to no "
                    "DB row (numeric id collisions are rejected) — scan would "
                    "add via Discogs name search")
        return ("UNMONITORED",
                "folder name not monitored (run with tags to confirm)")

    if read_tags and tag_rows:
        # The tags name the authoritative artist. Is the bound row that artist?
        tag_ids = [r["id"] for r in tag_rows]
        if not bound_set.intersection(tag_ids):
            # Folder bound to the wrong row; the real artist is a different row.
            # Does the album actually live under the tagged artist?
            reachable = _matches_any(db, title, year, tag_ids)
            tag_desc = ", ".join(
                f"[{r['id']}] {r['name']!r}" for r in tag_rows
            )
            where = "(present)" if reachable else "(also absent there)"
            return ("MISROUTED_ARTIST",
                    f"bound to {bound_desc} but tagged artist is {tag_desc} "
                    f"{where}")
        # Bound row IS the tagged artist — resolution is correct.
        if bound_via == "name":
            return ("BOUND_OK_NO_MATCH",
                    f"bound to correct artist {bound_desc} but the release is "
                    f"not in its synced discography (sync gap / matcher miss)")
        return ("BOUND_OK_NO_MATCH",
                f"resolved by tag to {bound_desc}; release not in its synced "
                f"discography (sync gap, or a numeric-id collision the "
                f"name-check happened to pass)")

    if read_tags and not tag_rows:
        # Tags exist on disk but none map to a monitored row → the correct
        # artist simply isn't in Seekr.
        return ("MISSING_ARTIST",
                f"tagged artist is not monitored; folder binds to a same-named "
                f"row {bound_desc} that is a different artist")

    # --no-tags fallback: classify with no tag identity available.
    return ("NEEDS_TAGS",
            f"no match under bound {bound_desc}; re-run with tags to "
            f"distinguish missing vs misrouted")


def analyze(db: _DB, root: Path, read_tags: bool,
            progress: bool) -> list[Finding]:
    findings: list[Finding] = []
    artist_dirs = sorted(
        d for d in root.iterdir()
        if d.is_dir() and not d.name.startswith(".")
    )
    total = len(artist_dirs)
    for i, artist_dir in enumerate(artist_dirs, 1):
        if progress and i % 200 == 0:
            print(f"... {i}/{total} artist folders", file=sys.stderr)

        artist_folder = artist_dir.name.strip()
        # The scan skips compilation/various-artists/non-album buckets outright;
        # mirror that so they don't flood the report as no-matches.
        if artist_lookup_key(artist_folder) in _SKIP_FOLDER_KEYS:
            continue
        try:
            album_dirs = sorted(
                d for d in artist_dir.iterdir()
                if d.is_dir() and not d.name.startswith(".") and _contains_audio(d)
            )
        except (PermissionError, OSError):
            continue
        if not album_dirs:
            continue

        # Reproduce the scan's folder→artist binding (seekr.py:_scan_one_artist_dir).
        key = artist_lookup_key(artist_folder)
        name_rows = db.by_name.get(key, [])
        ambiguous = len(name_rows) > 1
        tag_ids = _folder_tag_ids(album_dirs) if read_tags else []
        tag_rows = (db.rows_for_tag_ids(tag_ids, artist_folder)
                    if tag_ids else [])

        if name_rows:
            bound_ids = [r["id"] for r in name_rows]
            bound_via: Optional[str] = "name"
        elif tag_rows:
            # No name hit: scan falls back to tag resolution (and would add).
            bound_ids = [r["id"] for r in tag_rows]
            bound_via = "tag"
        else:
            bound_ids = []
            bound_via = None

        for album_dir in album_dirs:
            raw = album_dir.name.strip()
            m = YEAR_DIR_RE.match(raw)
            if m:
                title, year = m.group(1).strip(), int(m.group(2))
            else:
                title, year = raw, None

            # Album-level MB release-group-id tag (id-first match, like the scan).
            rg_ids = []
            if read_tags:
                sample = _first_audio_file(album_dir)
                if sample is not None:
                    if _read_is_compilation(sample):
                        continue  # VA/compilation album — scan skips it too
                    rg_ids = _read_release_group_ids_from_file(sample)

            if bound_ids and _matches_any(db, title, year, bound_ids, rg_ids):
                continue  # scan would match this — not affected

            kind, detail = _classify(
                db, artist_folder, title, year, bound_ids, tag_rows, read_tags,
                bound_via,
            )
            if ambiguous and kind != "UNMONITORED":
                detail = (f"AMBIGUOUS name binding ({len(name_rows)} rows share "
                          f"this name); " + detail)
            findings.append(Finding(artist_folder, raw, kind, detail))

    return findings


# --- reporting --------------------------------------------------------------
_ORDER = [
    "MISROUTED_ARTIST", "MISSING_ARTIST", "BOUND_OK_NO_MATCH",
    "UNMONITORED", "NEEDS_TAGS",
]


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Enumerate collection folders the scan resolves to the "
                    "wrong artist (or can't match). Read-only.",
    )
    ap.add_argument("root", nargs="?", default=None,
                    help="library root (default: $SEEKR_MUSIC_ROOT)")
    ap.add_argument("--no-tags", action="store_true",
                    help="skip reading MB artist-id tags (faster, less precise)")
    ap.add_argument("--only", action="append", default=None, metavar="KIND",
                    help=f"show only these classifications "
                         f"(repeatable): {', '.join(_ORDER)}")
    ap.add_argument("--quiet", action="store_true",
                    help="print only the summary counts, not each folder")
    ap.add_argument("--via", choices=("db", "api"), default=None,
                    help="data source: 'db' reads SEEKR_DB_PATH directly, "
                         "'api' fetches from a Seekr server (SEEKR_URL / "
                         "SEEKR_API_KEY). Default: db file if present, "
                         "else the API — the agent container lands on api.")
    args = ap.parse_args(argv)

    root = _resolve_root(args.root)
    try:
        db = select_provider(
            via=args.via,
            db_path=os.environ.get("SEEKR_DB_PATH", "seekr.db"),
            api_url=os.environ.get("SEEKR_URL") or None,
            api_key=os.environ.get("SEEKR_API_KEY", ""),
        )
    except ProviderUnavailable as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    read_tags = not args.no_tags
    if read_tags and not _HAVE_MUTAGEN:
        print("warning: mutagen not installed — running in --no-tags mode "
              "(install mutagen for precise misrouted-vs-missing classification)",
              file=sys.stderr)
        read_tags = False

    findings = analyze(db, root, read_tags, progress=not args.quiet)

    only = set(args.only) if args.only else None
    by_kind: dict[str, list[Finding]] = defaultdict(list)
    for f in findings:
        by_kind[f.kind].append(f)

    if not args.quiet:
        for kind in _ORDER + sorted(k for k in by_kind if k not in _ORDER):
            if only and kind not in only:
                continue
            group = by_kind.get(kind, [])
            if not group:
                continue
            print(f"\n=== {kind} ({len(group)}) ===")
            for f in sorted(group, key=lambda x: (x.artist_folder, x.album)):
                print(f"  {f.artist_folder} / {f.album}")
                print(f"      {f.detail}")

    print("\n--- summary ---")
    total = 0
    for kind in _ORDER + sorted(k for k in by_kind if k not in _ORDER):
        n = len(by_kind.get(kind, []))
        if n:
            print(f"  {kind:<18} {n}")
            total += n
    print(f"  {'TOTAL':<18} {total}")
    if not read_tags:
        print("\n(ran without tag identity; NEEDS_TAGS entries can be split into "
              "MISROUTED_ARTIST vs MISSING_ARTIST by installing mutagen and "
              "re-running without --no-tags)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
