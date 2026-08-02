"""Handoff items 5.5-5.9: the UI actions nobody has driven yet.

Each check is deliberately small and reports what the SERVER did, not just
what the page looks like, because an htmx swap that silently no-ops is
indistinguishable from one that worked.

  5.5 queue: reorder (drag) and remove (real selection)
  5.6 empty-artists: sync sweep
  5.7 recommendations: backfill
  5.8 duplicate-artists: non-default survivor, unticking a row, 3+ row groups
  5.9 mixed-discography: dismiss ("these are one artist")
"""
import sys
sys.path.insert(0, "/tmp")
from drive import Drive


def post(d, path, body, header=True):
    return d.page.evaluate(
        """async ([path, body, useHeader]) => {
            const tok = document.querySelector('input[name=csrf]')?.value || '';
            const headers = {'Content-Type': 'application/x-www-form-urlencoded'};
            if (useHeader) headers['X-CSRF-Token'] = tok;
            const p = new URLSearchParams();
            for (const [k, v] of body) p.append(k, v);
            if (!useHeader) p.set('csrf', tok);
            const r = await fetch(path, {method: 'POST', headers,
                                        body: p.toString(), redirect: 'manual'});
            return {status: r.status, body: (await r.text()).slice(0, 200)};
        }""", [path, body, header])


def queue_paths(d):
    print("\n### 5.5 queue")
    d.go("/ui/queue")
    ids = d.page.eval_on_selector_all(
        "input[name=album_ids]", "els => els.map(e => e.value)")
    artist_ids = d.page.eval_on_selector_all(
        "[data-artist-id]", "els => els.map(e => e.dataset.artistId)")
    print(f"  wanted albums on page: {len(ids)}  artist rows: {len(artist_ids)}")
    if len(artist_ids) >= 2:
        flipped = list(reversed(artist_ids))
        r = post(d, "/ui/wanted/reorder", [("artist_ids", a) for a in flipped])
        print(f"  reorder (reversed {len(flipped)}) -> {r['status']} "
              f"{'OK (204)' if r['status'] == 204 else ''}")
        d.go("/ui/queue")
        now = d.page.eval_on_selector_all(
            "[data-artist-id]", "els => els.map(e => e.dataset.artistId)")
        print(f"  order before={artist_ids} after={now}")
        print(f"  order actually changed: {now != artist_ids}")
    else:
        print("  (fewer than 2 artist rows; reorder not exercisable)")
    if ids:
        victim = ids[-1]
        r = post(d, "/ui/wanted/remove", [("album_ids", victim)])
        d.go("/ui/queue")
        still = d.page.eval_on_selector_all(
            "input[name=album_ids]", "els => els.map(e => e.value)")
        print(f"  remove album {victim} -> {r['status']}; "
              f"{'GONE (ok)' if victim not in still else '*** STILL LISTED ***'}")


def empty_sweep(d):
    print("\n### 5.6 empty-artists sync sweep")
    d.go("/ui/empty-artists")
    forms = d.page.locator("form[action='/ui/empty-artists/delete']")
    print(f"  bucket forms: {forms.count()}")
    ids = d.page.eval_on_selector_all(
        "form[action='/ui/empty-artists/delete'] input[name=ids]",
        "els => els.map(e => e.value)")
    print(f"  candidate ids: {ids[:8]}{'...' if len(ids) > 8 else ''}")
    if not ids:
        print("  (no empty artists; nothing to sweep)")
        return
    r = post(d, "/ui/empty-artists/sync-sweep",
             [("ids", ids[0])], header=False)
    print(f"  sync-sweep({ids[0]}) -> {r['status']}")
    d.page.wait_for_timeout(3000)
    d.go("/ui/empty-artists")
    body = d.page.locator("body").inner_text()
    for kw in ("Sweeping", "sweep", "Re-synced", "resync"):
        if kw.lower() in body.lower():
            for line in body.splitlines():
                if kw.lower() in line.lower():
                    print(f"    panel: {line.strip()[:120]}")
                    break
            break


def recommendations_backfill(d):
    print("\n### 5.7 recommendations backfill")
    d.go("/ui/recommendations")
    btn = d.page.locator("[hx-post='/ui/recommendations/backfill']")
    print(f"  backfill control on page: {btn.count()}")
    r = post(d, "/ui/recommendations/backfill", [])
    print(f"  POST /ui/recommendations/backfill -> {r['status']}")
    print(f"    body: {r['body'][:160]!r}")


def duplicate_artists(d):
    print("\n### 5.8 duplicate-artists")
    d.go("/ui/duplicate-artists")
    cards = d.page.locator("form[hx-post='/ui/duplicate-artists/preview']")
    print(f"  group cards: {cards.count()}")
    sizes = d.page.eval_on_selector_all(
        "form[hx-post='/ui/duplicate-artists/preview']",
        "fs => fs.map(f => f.querySelectorAll('input[name=row_ids]').length)")
    print(f"  rows per group (first 15): {sizes[:15]}")
    big = [i for i, n in enumerate(sizes) if n >= 3]
    print(f"  groups with 3+ rows: {len(big)}  (indices {big[:5]})")
    if not cards.count():
        return
    idx = big[0] if big else 0
    f = cards.nth(idx)
    rows = f.locator("input[name=row_ids]")
    survivors = f.locator("input[name=survivor_id]")
    n = rows.count()
    print(f"  driving group[{idx}] with {n} rows, "
          f"{survivors.count()} survivor radios")
    # Non-default survivor: pick the LAST radio, not the pre-selected first.
    surv_vals = f.eval_on_selector_all(
        "input[name=survivor_id]", "els => els.map(e => [e.value, e.checked])")
    print(f"    survivor radios: {surv_vals}")
    row_vals = f.eval_on_selector_all(
        "input[name=row_ids]", "els => els.map(e => [e.value, e.checked])")
    print(f"    row checkboxes:  {row_vals}")
    if len(surv_vals) < 2:
        print("    (single-row group; nothing to vary)")
        return
    chosen = surv_vals[-1][0]
    # Untick one non-survivor row, keeping the rest.
    keep = [v for v, _ in row_vals if v != chosen][:-1] + [chosen]
    body = [("survivor_id", chosen)] + [("row_ids", v) for v in keep]
    r = post(d, "/ui/duplicate-artists/preview", body, header=False)
    print(f"    preview(survivor={chosen}, rows={keep}) -> {r['status']}")
    txt = r["body"]
    print(f"    preview body starts: {txt[:150]!r}")


def mixed_discography(d):
    print("\n### 5.9 mixed-discography")
    d.go("/ui/mixed-discography")
    print(f"  title={d.page.title()!r}")
    findings = d.page.locator("form[action='/ui/mixed-discography/dismiss']")
    previews = d.page.locator("form[action='/ui/mixed-discography/preview']")
    print(f"  dismiss forms: {findings.count()}  preview forms: {previews.count()}")
    if findings.count() == 0:
        print("  (no split findings — detection is forward-only; a polluted "
              "row must be synced first)")
        return
    aid = findings.nth(0).locator("input[name=artist_id]").get_attribute("value")
    r = post(d, "/ui/mixed-discography/dismiss",
             [("artist_id", aid)], header=False)
    print(f"  dismiss(artist_id={aid}) -> {r['status']}")


def main():
    with Drive("admin") as d:
        for fn in (queue_paths, empty_sweep, recommendations_backfill,
                   duplicate_artists, mixed_discography):
            try:
                fn(d)
            except Exception as exc:
                print(f"  {fn.__name__} FAILED {type(exc).__name__}: {exc}")
            rep = d.report(fn.__name__)
            if rep:
                print(rep)


main()
