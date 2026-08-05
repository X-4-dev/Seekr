"""P0.6 hand-check: adjudicate each candidate against MusicBrainz's own record.

`probe_p06_fusion.py` produces rows holding an album whose file tag names a
different MB artist. That is a CANDIDATE, not a verdict: the two entities may
legitimately be one act. MusicBrainz records exactly that, so the check is
against MB's relationships rather than against our own data or a judgement call.

Verdicts, in precedence order:

  SAME_PERSON   an `is person` link, directly or via a shared person. Aphex Twin
                and Polygon Window are both Richard D. James. NOT contamination.
  MEMBER        `member of band` either way. Two Steps From Hell and Thomas
                Bergersen. NOT contamination.
  COLLABORATION an explicit `collaboration` link. NOT contamination.
  RELATED       any other MB artist-artist relationship. Reported, not counted.
  CONTAMINATION MB knows both artists and records NO relationship between them.
  UNKNOWN       an id MB does not resolve; cannot adjudicate.

One request per artist, cached to mb_rels.json. MB allows ~1/s; a 503 is rate
limiting, not a missing artist (§14), so it retries rather than concluding.

Usage:  python probe_p06_handcheck.py --tsv ../../import-diagnostics/p06-candidates.tsv
"""
import argparse
import csv
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict

def fold(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", s.casefold()).strip()


CACHE = "mb_rels.json"
UA = "seekr-p06-handcheck/1.0 ( you@example.com )"
BASE = "https://musicbrainz.org/ws/2/artist/"

try:
    cache = json.load(open(CACHE, encoding="utf-8"))
except (OSError, ValueError):
    cache = {}


def mb_artist(mbid):
    """Artist + its artist-artist relationships. Cached; retries a 503."""
    if mbid in cache:
        return cache[mbid]
    q = urllib.parse.urlencode({"inc": "artist-rels+aliases", "fmt": "json"})
    url = f"{BASE}{mbid}?{q}"
    out = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                d = json.load(r)
            rels = []
            for rel in d.get("relations") or []:
                other = rel.get("artist") or {}
                if other.get("id"):
                    rels.append({
                        "type": rel.get("type") or "",
                        "direction": rel.get("direction") or "",
                        "id": other["id"],
                        "name": other.get("name") or "",
                    })
            out = {
                "name": d.get("name"),
                "type": d.get("type"),
                "disambiguation": d.get("disambiguation") or "",
                "rels": rels,
                # MB's own alias list carries the real name behind a stage name
                # (GATTUSO -> Reem Taoz) and the other-language form
                # (Hatsune Miku <-> the Japanese spelling). Those are exactly
                # the credits a stage-name participation test misses.
                "aliases": sorted({(al.get("name") or "")
                                   for al in (d.get("aliases") or [])} - {""}),
            }
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                out = {"error": "404"}
                break
            # 503 is MB rate limiting, NOT a missing artist.
            time.sleep(2.5 * (attempt + 1))
        except Exception as exc:  # noqa: BLE001
            time.sleep(2.5 * (attempt + 1))
            out = {"error": f"{type(exc).__name__}: {exc}"}
    if out is None:
        out = {"error": "gave up after retries"}
    cache[mbid] = out
    json.dump(cache, open(CACHE, "w", encoding="utf-8"))
    time.sleep(1.1)
    return out


def persons(rec):
    """Ids this artist 'is', via an `is person` link."""
    return {r["id"] for r in rec.get("rels", [])
            if r["type"].lower() == "is person"}


def adjudicate(a, b, a_id, b_id, credits=()):
    # The classical convention: beets credits "Composer; Performer1, Performer2"
    # with the COMPOSER as album artist. The semicolon is the convention's own
    # marker, and the performer list names the ensemble -- often in English
    # while the row is named in its own language ('Wiltener Sangerknaben' vs
    # "Wilten Boys' Choir"), which is why a name test cannot catch these and a
    # name REGEX catches only the English ones. Checked before MB, because MB
    # records no relationship between a living choir and a dead composer and
    # would call every one of these contamination.
    if any(";" in (c or "") for c in credits):
        return "CLASSICAL_CREDIT", "credit is `Composer; Performers`"
    if "error" in a or "error" in b:
        return "UNKNOWN", (a.get("error") or b.get("error"))

    # Participation, retried with MB's aliases for THIS row's artist. The
    # fusion probe could only test the Seekr name, so a credit naming the
    # artist's real name ('Andy C & Amy Cutler' for the row 'Fiora') or
    # another script looked foreign. MB supplies the alias set, so this is
    # still evidence rather than a guess.
    #
    # The unbounded test is for a beets artifact, not for loose matching:
    # some credits arrive with the list separator eaten --
    # 'YellowmanandFathead', 'Armand van HeldenFeaturingDuane Harden' --
    # so the name is present but not on a token boundary.
    names = {a.get("name") or ""} | set(a.get("aliases") or [])
    for cred in credits:
        cf = fold(cred)
        for nm in names:
            nf = fold(nm)
            if len(nf) < 4:
                continue
            if f" {nf} " in f" {cf} ":
                return "CREDITED_ALIAS", f"credit names this artist as {nm!r}"
            if nf.replace(" ", "") in cf.replace(" ", ""):
                return "CREDITED_ALIAS", (
                    f"credit names this artist as {nm!r} "
                    f"(beets ate the list separator)")
    a_rels = {r["id"]: r["type"].lower() for r in a["rels"]}
    b_rels = {r["id"]: r["type"].lower() for r in b["rels"]}
    direct = a_rels.get(b_id) or b_rels.get(a_id)

    if direct == "is person":
        return "SAME_PERSON", "direct `is person` link"
    shared = persons(a) & persons(b)
    if shared:
        return "SAME_PERSON", f"both are the same person ({len(shared)} shared)"
    if a_id in persons(b) or b_id in persons(a):
        return "SAME_PERSON", "one `is person` the other"
    if direct in ("member of band",):
        return "MEMBER", "`member of band`"
    # Membership held through a performance name, which MB models in two hops
    # and a direct check misses entirely:
    #   Fabio Fusco --is person--> Fabio --member of band--> Fabio & Moon
    # Both hops are already in the two records we fetched, so this costs no
    # extra request -- it just has to be looked for.
    members_a = {r["id"] for r in a["rels"]
                 if r["type"].lower() == "member of band"}
    members_b = {r["id"] for r in b["rels"]
                 if r["type"].lower() == "member of band"}
    if persons(b) & members_a or persons(a) & members_b:
        return "MEMBER", "`member of band` via a performance name (2 hops)"
    # A production-music library releases its own composers' and sub-libraries'
    # catalogues under the library name. Structurally the same as the classical
    # case: the row is the publisher, the tag is the author, and MB records no
    # artist-artist relationship between them. MB labels both sides in its own
    # disambiguation, so this is read, not inferred.
    if ("production music" in (a.get("disambiguation") or "").lower()
            or "production music" in (b.get("disambiguation") or "").lower()):
        return "PRODUCTION_LIBRARY", "MB calls one side a production music library"
    if direct == "collaboration":
        return "COLLABORATION", "`collaboration`"
    if direct:
        return "RELATED", f"`{direct}`"
    return "CONTAMINATION", "MB records no relationship between them"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tsv", required=True)
    ap.add_argument("--include-classical", action="store_true")
    args = ap.parse_args()

    rows = defaultdict(list)
    with open(args.tsv, encoding="utf-8") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            if r["class"] != "candidate" and not args.include_classical:
                continue
            rows[(r["row_id"], r["row_name"], r["row_mb_id"])].append(r)

    print(f"adjudicating {len(rows)} candidate rows "
          f"({sum(len(v) for v in rows.values())} albums) against MusicBrainz\n")

    tally = defaultdict(int)
    album_tally = defaultdict(int)
    confirmed = []
    for (rid, rname, rmb), items in sorted(
            rows.items(), key=lambda kv: -len(kv[1])):
        pairs = defaultdict(list)
        for it in items:
            pairs[it["file_tag_mb_id"]].append(it)
        if not rmb:
            print(f"  {rname[:32]:<32} SKIPPED (row has no mb_id)")
            tally["NO_ROW_MBID"] += 1
            continue
        a = mb_artist(rmb)
        verdicts = []
        for tag, its in pairs.items():
            b = mb_artist(tag)
            v, why = adjudicate(a, b, rmb, tag,
                                credits=[i["file_credit"] for i in its])
            verdicts.append((v, why, tag, b.get("name") or "?", len(its)))

        worst = "CONTAMINATION" if any(
            v == "CONTAMINATION" for v, *_ in verdicts) else verdicts[0][0]
        tally[worst] += 1
        n_bad = sum(n for v, _, _, _, n in verdicts if v == "CONTAMINATION")
        album_tally[worst] += len(items)
        flag = "  <<<" if worst == "CONTAMINATION" else ""
        print(f"  {rname[:32]:<32} {a.get('name','?')[:22]:<22} "
              f"{worst:<14}{flag}")
        for v, why, tag, bname, n in verdicts:
            print(f"        x{n:<3} {bname[:28]:<28} {v:<14} {why}")
        if worst == "CONTAMINATION":
            confirmed.append((rid, rname, n_bad, verdicts))

    print("\n" + "=" * 62)
    print("VERDICT TALLY (rows / albums)")
    for k in sorted(tally, key=lambda k: -tally[k]):
        print(f"  {k:<16} {tally[k]:>3} rows   {album_tally.get(k,0):>3} albums")
    conf_albums = sum(n for _, _, n, _ in confirmed)
    print(f"\nCONFIRMED CONTAMINATION: {len(confirmed)} rows, "
          f"{conf_albums} albums")


if __name__ == "__main__":
    main()
