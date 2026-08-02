"""Handoff item 5.8: duplicate-artist merge edge cases nobody has driven.

  - a group with 3+ rows
  - choosing a NON-default survivor
  - unticking a row so it is excluded from the merge
  - does the card show MusicBrainz disambiguation BEFORE the merge? Finding F1
    says the "likely" bucket recommends merging on evidence that cannot tell a
    split artist from a polluted one; the card's "Checking MusicBrainz..."
    placeholder suggests it may now be lazy-loaded, which would change F1.

Preview only -- nothing here commits a merge.
"""
import sys
sys.path.insert(0, "/tmp")
from drive import Drive

SEL = "form[hx-post='/ui/duplicate-artists/preview']"


def post(d, path, body):
    return d.page.evaluate(
        """async ([path, body]) => {
            const tok = document.querySelector('input[name=csrf]')?.value || '';
            const p = new URLSearchParams();
            for (const [k, v] of body) p.append(k, v);
            p.set('csrf', tok);
            const r = await fetch(path, {method: 'POST',
                headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                body: p.toString()});
            return {status: r.status, body: await r.text()};
        }""", [path, body])


with Drive("admin") as d:
    d.go("/ui/duplicate-artists")
    cards = d.page.locator(SEL)
    n = cards.count()
    sizes = d.page.eval_on_selector_all(
        SEL, "fs => fs.map(f => f.querySelectorAll('input[name=row_ids]').length)")
    print(f"group cards: {n}")
    print(f"rows-per-group histogram: "
          f"{ {k: sizes.count(k) for k in sorted(set(sizes))} }")
    big = [i for i, s in enumerate(sizes) if s >= 3]
    print(f"groups with 3+ rows: {len(big)} -> indices {big[:8]}")

    # NB "Checking MusicBrainz…" is the submit button's htmx-indicator (opacity
    # 0, so inner_text still returns it) -- NOT a lazy disambiguation lookup.
    print("\n--- F1 re-check: is any disambiguation shown BEFORE the merge? ---")
    card_txt = cards.nth(0).inner_text()
    print("  first card text (600 chars):\n    "
          + card_txt[:600].replace("\n", "\n    "))

    idx = big[0] if big else 0
    f = cards.nth(idx)
    surv = f.locator("input[name=survivor_id]").evaluate_all(
        "e => e.map(x => [x.value, x.checked])")
    rows = f.locator("input[name=row_ids]").evaluate_all(
        "e => e.map(x => [x.value, x.checked])")
    print(f"\n--- driving group[{idx}] ---")
    print(f"  survivor radios: {surv}")
    print(f"  row checkboxes : {rows}")

    if len(surv) >= 2:
        chosen = surv[-1][0]
        allrows = [v for v, _ in rows]
        r = post(d, "/ui/duplicate-artists/preview",
                 [("survivor_id", chosen)] + [("row_ids", v) for v in allrows])
        print(f"\n  [A] non-default survivor={chosen}, all rows -> {r['status']}")
        print(f"      preview mentions chosen survivor: {chosen in r['body']}")
        snippet = " ".join(r["body"].split())
        print(f"      body: {snippet[:400]!r}")

        if len(allrows) >= 3:
            dropped = [v for v in allrows if v != chosen][0]
            keep = [v for v in allrows if v != dropped]
            r2 = post(d, "/ui/duplicate-artists/preview",
                      [("survivor_id", chosen)] + [("row_ids", v) for v in keep])
            print(f"\n  [B] unticked {dropped}; posting {keep} -> {r2['status']}")
            print(f"      dropped id still in preview: {dropped in r2['body']}"
                  f"  {'*** UNTICK IGNORED ***' if dropped in r2['body'] else '(correctly excluded)'}")

        r3 = post(d, "/ui/duplicate-artists/preview",
                  [("survivor_id", chosen), ("row_ids", chosen)])
        print(f"\n  [C] survivor as the ONLY ticked row -> {r3['status']}")
        print(f"      body: {' '.join(r3['body'].split())[:250]!r}")
    rep = d.report("dupes")
    if rep:
        print(rep)
