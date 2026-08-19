"""Handoff items 5.5-5.9: the UI actions nobody has driven yet.

Each check is deliberately small and reports what the SERVER did, not just
what the page looks like, because an htmx swap that silently no-ops is
indistinguishable from one that worked.

  5.5 queue: reorder (drag) and remove (real selection)
  5.6 empty-artists: sync sweep
  5.7 recommendations: backfill
  5.8 merge-split-artists: the page suggests nothing, and every bad id
      typed into the merge form comes back as a sentence
  5.9 merge-split-artists: the same for the split form
"""
import os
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


def merge_by_id(d):
    print("\n### 5.8 merge-split-artists (merge half)")
    d.go("/ui/merge-split-artists")
    print(f"  title={d.page.title()!r}")
    # The page must offer NOTHING: no candidate list, no ranked group, no id
    # to click. That is the whole of B5 — a page that suggested pairs would be
    # the retired /ui/duplicate-artists back again.
    prefilled = d.page.eval_on_selector_all(
        "input[name=artist_ids], input[name=survivor_id], "
        "input[name=artist_id]",
        "els => els.map(e => [e.name, e.value])")
    print(f"  id inputs (values must all be empty): {prefilled}")
    print(f"  radios/checkboxes on the page (must be 0): "
          f"{d.page.locator('input[type=radio], input[type=checkbox]').count()}")

    # A typo must come back as a sentence in the preview panel — not FastAPI's
    # 422, and not an empty swap from a 404 Response.
    r = post(d, "/ui/merge-split-artists/merge-preview",
             [("artist_ids", "12, tewnty")], header=False)
    print(f"  preview(bad token)  -> {r['status']}: {r['body'][:140]!r}")
    r = post(d, "/ui/merge-split-artists/merge-preview",
             [("artist_ids", "999999999, 999999998")], header=False)
    print(f"  preview(unknown ids)-> {r['status']}: {r['body'][:140]!r}")
    r = post(d, "/ui/merge-split-artists/merge-preview",
             [("artist_ids", "12")], header=False)
    print(f"  preview(one id)     -> {r['status']}: {r['body'][:140]!r}")

    # A real pair, if the caller supplied one. IDS is two same-named row ids
    # this instance actually holds; without it the refusal paths above are
    # still worth running on their own.
    ids = os.environ.get("MERGE_IDS", "")
    if ids:
        r = post(d, "/ui/merge-split-artists/merge-preview",
                 [("artist_ids", ids)], header=False)
        print(f"  preview(ids={ids!r}) -> {r['status']}")
        print(f"    body starts: {r['body'][:200]!r}")


def split_by_id(d):
    print("\n### 5.9 merge-split-artists (split half)")
    d.go("/ui/merge-split-artists")
    forms = d.page.locator(
        "form[hx-post='/ui/merge-split-artists/split-preview']")
    print(f"  split forms: {forms.count()}")
    opts = d.page.locator("select[name=move_source] option")
    print(f"  move_source options: "
          f"{[opts.nth(i).inner_text() for i in range(opts.count())]}")
    r = post(d, "/ui/merge-split-artists/split-preview",
             [("artist_id", "tewnty"), ("move_source", "musicbrainz")],
             header=False)
    print(f"  preview(bad id)     -> {r['status']}: {r['body'][:140]!r}")
    r = post(d, "/ui/merge-split-artists/split-preview",
             [("artist_id", "999999999"), ("move_source", "musicbrainz")],
             header=False)
    print(f"  preview(unknown id) -> {r['status']}: {r['body'][:140]!r}")
    aid = os.environ.get("SPLIT_ID", "")
    if aid:
        r = post(d, "/ui/merge-split-artists/split-preview",
                 [("artist_id", aid), ("move_source", "musicbrainz")],
                 header=False)
        print(f"  preview(artist {aid}) -> {r['status']}")
        print(f"    body starts: {r['body'][:200]!r}")


def main():
    with Drive("admin") as d:
        for fn in (queue_paths, empty_sweep, recommendations_backfill,
                   merge_by_id, split_by_id):
            try:
                fn(d)
            except Exception as exc:
                print(f"  {fn.__name__} FAILED {type(exc).__name__}: {exc}")
            rep = d.report(fn.__name__)
            if rep:
                print(rep)


main()
