"""P0.6, second half — near-name rows `duplicate_artist_candidates` cannot see.

(That query was retired by B5; `disamb.groups` keeps a frozen copy of it,
so the population this probe measures against is unchanged.)

That mechanism groups on EXACT `normalized_name`. `matching.normalize_title`
already folds ligatures, accents, case, `&`->`and`, underscores, punctuation and
whitespace runs, so a "different spelling" is one that survives all of it. Two
classes do, and they are NOT the same phenomenon:

  SPACING  the same name, spaced differently. Punctuation is stripped WITHOUT
           leaving a space, so 'Jay-Z' -> 'jayz' while 'Jay Z' -> 'jay z'.
           'ShockOne'/'Shock One', '4hero'/'4 Hero'. Usually one artist.

  PREFIX   a leading article or handle: 'The Prodigy' vs 'Prodigy', 'DJ Rush'
           vs 'Rush'. These are DIFFERENT NAMES, not spellings of one name, and
           are usually different artists -- which is why they are reported
           separately and never merged on the strength of the key alone.

Adjudicated against MusicBrainz, never by name similarity:

  SAME_MBID             both rows resolve to one MB id (via the column, or via
                        their own files' tags). One artist, two rows.
  SAME_ARTIST_BY_ALIAS  one row is identified and the other is not, and MB
                        lists the unidentified row's NAME as an alias of the
                        identified artist. A duplicate the operator is never
                        offered, so the catalogue stays split.
  MB_RELATED            MB records a relationship (is person / member / ...).
  DISTINCT_CONFUSABLE   MB relates them in no way, BUT one row's name is an MB
                        alias of the other. Two artists a name search cannot
                        separate -- the contamination RISK surface.
  DISTINCT              MB knows both and relates them in no way.
  NO_MBID               neither route identifies a row; not adjudicable.

The two alias tests above point in OPPOSITE directions and the difference is
the whole subtlety here. When both rows carry distinct MB ids, MB is asserting
two artists exist and an alias hit only means their names collide. When one row
has no id at all, there is no competing entity and the alias IS the evidence.
Collapsing the two would turn every namesake into a false merge.

Usage:  python probe_p06_namesakes.py
"""
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from probe_p06_handcheck import fold, mb_artist, persons  # noqa: E402

REPO = os.environ.get("SEEKR_REPO", r"C:\Users\you\PycharmProjects\seekr")
SEEKR = os.environ.get(
    "SNAPSHOT",
    os.path.join(REPO, "beets-diagnostics", "seekr.db")).replace("\\", "/")

ARTICLE = re.compile(r"^(the|a|an|dj|mc|dr|st)\s+")
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
                  r"[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
BEETS = os.path.join(REPO, "beets-diagnostics", "beets.db").replace("\\", "/")


def tag_identity():
    """artist_id -> the MB artist its OWN files most often name.

    A row with no mb_id cannot be adjudicated against MB, but its audio still
    can: this is the same proof-grade signal probe_p06_fusion uses, and it is
    what settles '4hero' vs '4 Hero'.
    """
    from collections import Counter as _C
    b = sqlite3.connect(f"file:{BEETS}?mode=ro", uri=True)
    b.row_factory = sqlite3.Row
    album_dir = {}
    for r in b.execute("SELECT album_id, path FROM items"
                       " WHERE album_id IS NOT NULL"):
        if r["album_id"] in album_dir:
            continue
        p = r["path"]
        if isinstance(p, bytes):
            p = p.decode("utf-8", "replace")
        album_dir[r["album_id"]] = os.path.dirname(p).replace("\\", "/")
    tag = {}
    for r in b.execute("SELECT id, mb_albumartistid FROM albums"):
        t = (r["mb_albumartistid"] or "").strip().lower()
        if UUID.match(t):
            tag[r["id"]] = t
    by_tail = {}
    for aid, d in album_dir.items():
        parts = d.rstrip("/").split("/")
        if len(parts) >= 2:
            by_tail.setdefault("/".join(parts[-2:]), []).append(aid)

    s = sqlite3.connect(f"file:{SEEKR}?mode=ro", uri=True)
    s.row_factory = sqlite3.Row
    votes = {}
    for a in s.execute("SELECT artist_id, path FROM albums"
                       " WHERE owned=1 AND path IS NOT NULL AND path != ''"):
        for c in by_tail.get(a["path"].replace("\\", "/").rstrip("/"), []):
            if c in tag:
                votes.setdefault(a["artist_id"], _C())[tag[c]] += 1
    return {k: v.most_common(1)[0][0] for k, v in votes.items() if v}


def keys(norm):
    """(spacing key, prefix key). Kept apart on purpose -- see the docstring."""
    return norm.replace(" ", ""), ARTICLE.sub("", norm)


def adjudicate(a_row, b_row, tags=None):
    a_mb = (a_row["mb_id"] or "").strip().lower()
    b_mb = (b_row["mb_id"] or "").strip().lower()
    # Fall back to what each row's own audio says before giving up on it.
    tags = tags or {}
    src = {}
    if not a_mb and tags.get(a_row["id"]):
        a_mb, src["a"] = tags[a_row["id"]], " (from its files' tags)"
    if not b_mb and tags.get(b_row["id"]):
        b_mb, src["b"] = tags[b_row["id"]], " (from its files' tags)"
    if not a_mb or not b_mb:
        # One side is identified and the other is not. Ask MB whether the
        # unidentified row's NAME is an alias of the identified artist.
        #
        # This is the opposite situation from DISTINCT_CONFUSABLE below and
        # must not be confused with it: there, MB holds two separate entities
        # and an alias hit only means a name search cannot tell them apart.
        # Here there is no competing entity at all, so MB listing the name as
        # an alias is the strongest evidence available that the two rows are
        # one artist -- i.e. a duplicate the operator is never offered.
        known, unknown = ((a_mb, b_row) if a_mb else (b_mb, a_row))
        if known:
            rec = mb_artist(known)
            if "error" not in rec:
                names = ({fold(rec.get("name") or "")}
                         | {fold(x) for x in rec.get("aliases") or []})
                if fold(unknown["name"]) in names:
                    return "SAME_ARTIST_BY_ALIAS", (
                        f"{unknown['name']!r} is an MB alias of "
                        f"{rec.get('name')!r}; the other row carries no "
                        f"competing MB id")
        return "NO_MBID", "a row has neither an mb_id nor a taggable owned album"
    if a_mb == b_mb:
        return "SAME_MBID", ("both rows resolve to the same MB artist"
                             + "".join(src.values()))
    a, b = mb_artist(a_mb), mb_artist(b_mb)
    if "error" in a or "error" in b:
        return "NO_MBID", f"MB: {a.get('error') or b.get('error')}"
    a_rels = {r["id"]: r["type"].lower() for r in a["rels"]}
    b_rels = {r["id"]: r["type"].lower() for r in b["rels"]}
    direct = a_rels.get(b_mb) or b_rels.get(a_mb)
    if direct:
        return "MB_RELATED", f"`{direct}`"
    if persons(a) & persons(b):
        return "MB_RELATED", "both are the same person"
    # An alias hit is NOT identity, and treating it as such gets the answer
    # backwards. MB lists 'Prodigy' as an alias of 'The Prodigy' -- and there
    # is also a rapper called Prodigy. Two separate MB entities with no
    # relationship ARE two artists; the shared name just means a name-based
    # resolver cannot tell them apart. That makes an alias hit the strongest
    # available marker of contamination RISK, so it is reported as its own
    # class rather than folded into either verdict.
    a_names = {fold(a.get("name") or "")} | {fold(x) for x in a.get("aliases") or []}
    b_names = {fold(b.get("name") or "")} | {fold(x) for x in b.get("aliases") or []}
    if (fold(b_row["name"]) in a_names) or (fold(a_row["name"]) in b_names):
        return "DISTINCT_CONFUSABLE", (
            "MB relates them in no way, but one row's name is an MB alias of "
            "the other -- a name search cannot separate them")
    return "DISTINCT", "MB relates them in no way"


def main():
    s = sqlite3.connect(f"file:{SEEKR}?mode=ro", uri=True)
    s.row_factory = sqlite3.Row
    rows = [dict(r) for r in s.execute(
        "SELECT id, name, normalized_name, mb_id FROM artists"
        " WHERE normalized_name != ''")]
    owned = dict(s.execute("SELECT artist_id, COUNT(*) FROM albums"
                           " WHERE owned=1 GROUP BY artist_id"))
    total = dict(s.execute("SELECT artist_id, COUNT(*) FROM albums"
                           " GROUP BY artist_id"))
    tags = tag_identity()
    print(f"artists with a normalized_name: {len(rows)}  "
          f"(tag identity for {len(tags)} rows)")

    found = {}          # frozenset(ids) -> (kind, members)
    for idx, kind in ((0, "SPACING"), (1, "PREFIX")):
        buckets = defaultdict(list)
        for r in rows:
            buckets[keys(r["normalized_name"])[idx]].append(r)
        for k, members in buckets.items():
            if not k or len(members) < 2:
                continue
            # Same exact normalized_name => duplicate_artist_candidates
            # already surfaces it. Only the rest is P0.6's question.
            if len({m["normalized_name"] for m in members}) < 2:
                continue
            sig = frozenset(m["id"] for m in members)
            found.setdefault(sig, (kind, members))

    print(f"near-name groups INVISIBLE to duplicate_artist_candidates: "
          f"{len(found)} ({sum(len(v[1]) for v in found.values())} rows)\n")

    tally = Counter()
    by_kind = Counter()
    out = defaultdict(list)
    for sig, (kind, members) in found.items():
        v, why = "NO_MBID", ""
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                v, why = adjudicate(members[i], members[j], tags)
                if v != "NO_MBID":
                    break
        tally[v] += 1
        by_kind[(kind, v)] += 1
        out[v].append((kind, members, why))

    print("=== verdicts ===")
    for v, n in tally.most_common():
        print(f"  {n:>4}  {v}")
    print("\n=== by class ===")
    for (kind, v), n in sorted(by_kind.items()):
        print(f"  {kind:<8} {v:<12} {n}")

    for v in ("SAME_MBID", "SAME_ARTIST_BY_ALIAS", "MB_RELATED", "DISTINCT_CONFUSABLE",
              "DISTINCT", "NO_MBID"):
        if v not in out:
            continue
        print(f"\n--- {v} ({len(out[v])}) ---")
        for kind, members, why in sorted(
                out[v], key=lambda t: -sum(total.get(m["id"], 0)
                                           for m in t[1])):
            names = " | ".join(
                f"{m['name']} (own {owned.get(m['id'],0)}/{total.get(m['id'],0)})"
                for m in members)
            print(f"  [{kind}] {names[:104]}")


if __name__ == "__main__":
    main()
