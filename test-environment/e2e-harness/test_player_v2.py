"""Browser checks for player v2 (spec 2026-09-24-music-player-v2-design.md):
layout, per-user persistence, loop, auto-continue, close/clear, enqueue.

Host-side, against the scratch instance seed_player_scratch.py builds -- the
same setup as test_player_shell.py, whose header has the two commands. System
Edge via channel="msedge"; Playwright's own browsers cannot be installed on
this host. Restart uvicorn after a template change: templates are cached,
static files are not.

    ./.venv/Scripts/python.exe test-environment/e2e-harness/test_player_v2.py [section ...]

With no arguments every section runs. Each section was first run RED,
against the tree before its feature landed, and that run is its control. A
section nobody has seen fail proves nothing.
"""
import sys

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8765"
PW = "test-password"
ADMIN, DOWNLOADER = "admin", "dl"
# Album ids exactly as seed_player_scratch.py creates them, in order.
DUMMY, PORTISHEAD, MEZZANINE = 1, 2, 3

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}"
          + (f"  -- {detail}" if detail else ""))


def browser(pw):
    return pw.chromium.launch(
        channel="msedge", headless=True,
        args=["--autoplay-policy=no-user-gesture-required"])


def signed_in(b, user=ADMIN, viewport=None):
    """A new context signed in through the APIRequestContext, not the form
    (see test_player_shell.api_sign_in for why)."""
    ctx = b.new_context(viewport=viewport or {"width": 1280, "height": 900})
    ctx.request.post(f"{BASE}/login", form={"username": user, "password": PW})
    page = ctx.new_page()
    page.goto(f"{BASE}/ui", wait_until="domcontentloaded")
    page.wait_for_timeout(800)
    return ctx, page


_RESET = """async () => {
  try { localStorage.clear(); sessionStorage.clear(); } catch (e) {}
  const h = JSON.parse(document.body.getAttribute('hx-headers') || '{}');
  const r = await fetch('/ui/player/state', {
    method: 'POST',
    headers: {'Content-Type': 'application/json',
              'X-CSRF-Token': h['X-CSRF-Token'] || ''},
    body: JSON.stringify({state: {v: 1, queue: [], index: -1, loop: 'off',
                                  closed: false}})});
  return r.status;
}"""


def fresh(b, user=ADMIN, viewport=None):
    """signed_in, then an empty server queue and cleared browser storage, so
    one section's leftovers cannot pass or fail the next."""
    ctx, page = signed_in(b, user, viewport)
    status = page.evaluate(_RESET)
    if status != 200:
        check(f"reset the scratch state for {user}", False, f"HTTP {status}")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(800)
    return ctx, page


def play_album(page, album_id: int, start: int = 0) -> str:
    return page.evaluate("""async ([id, start]) => {
      const r = await fetch('/ui/player/queue?seed=album&album_id=' + id);
      const d = await r.json();
      if (!window.seekrPlayer) return 'no window.seekrPlayer';
      if (!d.tracks || !d.tracks.length) return 'empty queue';
      window.seekrPlayer.play(d.tracks, start);
      try { await document.getElementById('player-audio').play(); }
      catch (e) { return 'play() rejected: ' + e.message; }
      return 'ok';
    }""", [album_id, start])


def server_state(page) -> dict:
    return page.evaluate(
        "async () => (await fetch('/ui/player/state')).json()")


def wait_until(page, js: str, timeout_ms: int = 15000) -> bool:
    try:
        page.wait_for_function(js, timeout=timeout_ms)
        return True
    except Exception:                                     # noqa: BLE001
        return False


def near_end(page, left: float = 0.5) -> None:
    """Jump to `left` seconds before the end of the playing track."""
    wait_until(page, "document.getElementById('player-audio').readyState >= 1")
    page.evaluate("""(left) => {
      const a = document.getElementById('player-audio');
      a.currentTime = Math.max(0, a.duration - left);
    }""", left)


def smoke(pw) -> None:
    print("\nsmoke  the scratch instance and the helpers")
    b = browser(pw)
    ctx, page = fresh(b)
    check("signed in on /ui", page.url.rstrip("/").endswith("/ui"), page.url)
    check("album 1 plays", play_album(page, DUMMY) == "ok")
    albums = page.evaluate("""async () => {
      const out = [];
      for (const id of [2, 3]) {
        const d = await (await fetch('/ui/player/queue?seed=album&album_id=' + id)).json();
        out.push(d.tracks.length ? d.tracks[0].album : null);
      }
      return out;
    }""")
    check("albums 2 and 3 are the short ones", albums == ["Portishead", "Mezzanine"],
          str(albums))
    ctx.close()
    ctx, page = signed_in(b, DOWNLOADER)
    check("the downloader can sign in", page.url.rstrip("/").endswith("/ui"),
          page.url)
    ctx.close()
    b.close()


SECTIONS = {
    "smoke": smoke,
}


def main(argv: list[str]) -> int:
    names = argv or list(SECTIONS)
    unknown = [n for n in names if n not in SECTIONS]
    if unknown:
        print("unknown section(s):", ", ".join(unknown),
              "-- known:", ", ".join(SECTIONS))
        return 2
    with sync_playwright() as pw:
        for name in names:
            SECTIONS[name](pw)
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
