"""Hand-check the cross-ref disagreements against the SOURCE's own data.

`probe_xref_agreement.py` says "MB links this artist to Discogs 593166, but the
row holds 41362". That is a candidate, not a verdict: Discogs genuinely carries
duplicate artist pages, so the held id could be a second valid page rather than
a different artist. P0.6 is the precedent -- 41 candidates became 8 once each
was checked, because five distinct classes impersonated contamination.

THE DECISIVE TEST is not the name. Both pages usually share it -- that is how a
name search picked the wrong one in the first place. It is the CATALOGUE:

    does the artist behind the id we hold actually have THIS artist's releases?

The releases come from the beets file tags, so they cannot have been produced
by the cross-ref under test. Verdicts:

  DUPLICATE_PAGE  the held id's catalogue contains this artist's own releases.
                  A second page for one artist, or a stale MB link. NOT contamination.
  CONTAMINATION   the held id's catalogue contains none of them AND MB's id
                  does -- so the reference set demonstrably discriminates and
                  the held id is a different artist.
  UNDECIDABLE     NEITHER id overlaps the reference. The titles cannot tell
                  them apart, so the case proves nothing.
  UNRESOLVED      the source would not answer.

That UNDECIDABLE branch is a POSITIVE CONTROL, not a nicety. Without it, an
artist whose file titles simply do not match the source's naming would score as
contamination every time -- manufacturing the very result the probe is testing
for. It fired on 5 of 25.

Runs IN the seekr container: it needs the Discogs token, the proxy and the
per-lane rate limiter. Host-side it would be unauthenticated and unthrottled.

Usage (in container):  python adjudicate_xref.py /tmp/xref-disagreements.json [N]
"""
import json
import os
import re
import sys
import unicodedata
from collections import Counter

sys.path.insert(0, "/app")
from sources.deezer import DeezerClient        # noqa: E402
from sources.discogs import DiscogsClient      # noqa: E402

UA = "seekr-xref-adjudicator/1.0"


def fold(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", s.casefold()).strip()


def clients():
    kw = dict(
        proxy_url=os.environ.get("PROXY_URL") or None,
        rate_limit_profile=os.environ.get("RATE_LIMIT_PROFILE", "default"),
        proxy_ip_count=int(os.environ.get("PROXY_IP_COUNT", "1")),
    )
    return (DiscogsClient(os.environ.get("DISCOGS_TOKEN", ""), UA, **kw),
            DeezerClient(os.environ.get("DEEZER_TOKEN", ""), UA, **kw))


def discogs_artist(c, aid):
    d = c.get(f"/artists/{aid}")
    if not d:
        return None
    names = {d.get("name") or ""}
    names |= set(d.get("namevariations") or [])
    names |= {a.get("name") or "" for a in (d.get("aliases") or [])}
    return {"name": d.get("name"), "names": {fold(n) for n in names if n}}


def discogs_titles(c, aid, cap=150):
    out, page = [], 1
    while len(out) < cap and page <= 2:
        d = c.get(f"/artists/{aid}/releases",
                  {"per_page": 100, "page": page, "sort": "year"})
        if not d:
            break
        items = d.get("releases") or []
        out += [i.get("title") or "" for i in items]
        if len(items) < 100:
            break
        page += 1
    return {fold(t) for t in out if t}


def deezer_artist(c, aid):
    d = c.get(f"/artist/{aid}")
    if not d or d.get("error"):
        return None
    return {"name": d.get("name"), "names": {fold(d.get("name") or "")}}


def deezer_titles(c, aid, cap=150):
    d = c.get(f"/artist/{aid}/albums", {"limit": cap})
    if not d or d.get("error"):
        return set()
    return {fold(a.get("title") or "") for a in (d.get("data") or [])
            if a.get("title")}


def main():
    path = sys.argv[1]
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 25
    items = json.load(open(path, encoding="utf-8"))[:n]
    dg, dz = clients()

    tally = Counter()
    results = []
    for i, it in enumerate(items, 1):
        src, held = it["source"], it["held_id"]
        ref = {fold(t) for t in it["reference_titles"] if t}
        if src == "discogs":
            meta = discogs_artist(dg, held)
            cat = discogs_titles(dg, held) if meta else set()
        else:
            meta = deezer_artist(dz, held)
            cat = deezer_titles(dz, held) if meta else set()

        if meta is None:
            verdict, why = "UNRESOLVED", "source would not answer"
        else:
            overlap = ref & cat
            if overlap:
                verdict = "DUPLICATE_PAGE"
                why = (f"held id's catalogue contains "
                       f"{len(overlap)} of this artist's own releases: "
                       f"{sorted(overlap)[:2]}")
            else:
                # POSITIVE CONTROL. Zero overlap only means "wrong artist" if
                # the reference set can discriminate at all. If MB's id does
                # not overlap either, the titles simply do not match this
                # source's naming and the case proves nothing -- which is
                # exactly the failure that would manufacture contamination.
                alt = it["mb_says"][0]
                alt_cat = (discogs_titles(dg, alt) if src == "discogs"
                           else deezer_titles(dz, alt))
                if ref & alt_cat:
                    verdict = "CONTAMINATION"
                    why = (f"0/{len(ref)} overlap with held; MB's id DOES "
                           f"overlap ({sorted(ref & alt_cat)[:2]})")
                else:
                    verdict = "UNDECIDABLE"
                    why = ("neither the held id nor MB's overlaps the "
                           "reference -- the titles cannot discriminate")
        tally[verdict] += 1
        results.append((it, verdict, why))
        print(f"  [{i:>2}/{len(items)}] {it['name'][:22]:<22} {src:<8} "
              f"held={held:<10} {verdict:<21} {why[:60]}")

    print(f"\n{'=' * 66}\nVERDICTS ({len(items)} checked)")
    contaminated = 0
    for k, v in tally.most_common():
        print(f"  {k:<22} {v:>3}")
        if k == "CONTAMINATION":
            contaminated += v
    decided = sum(v for k, v in tally.items() if k not in ("UNRESOLVED", "UNDECIDABLE"))
    if decided:
        print(f"\nCONFIRMED contamination: {contaminated}/{decided} decided "
              f"= {100.0 * contaminated / decided:.0f}%")
    json.dump([{**it, "verdict": v, "why": w} for it, v, w in results],
              open("/tmp/xref-adjudicated.json", "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
