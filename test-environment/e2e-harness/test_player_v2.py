"""Browser checks for player v2 (spec 2026-09-24-music-player-v2-design.md):
layout, per-user persistence, loop, auto-continue, close/clear, enqueue, and
the queue panel's rows.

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
import json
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


def layout(pw) -> None:
    print("\nlayout  a centred bar narrower than the content, a mini card, "
          "real icons")
    b = browser(pw)
    ctx, page = fresh(b, viewport={"width": 1920, "height": 1000})
    check("album 1 plays", play_album(page, DUMMY) == "ok")
    page.wait_for_timeout(600)

    size = page.evaluate(
        "getComputedStyle(document.getElementById('player-art')).backgroundSize")
    check("cover art is scaled, not cropped", size == "cover",
          f"background-size={size}")
    bg = page.evaluate(
        "getComputedStyle(document.getElementById('player-toggle')).backgroundImage")
    check("transport buttons are not gold slabs", bg == "none",
          f"background-image={bg}")
    svgs = page.locator("#player-toggle svg").count()
    text = page.evaluate(
        "document.getElementById('player-toggle').textContent.trim()")
    check("transport uses SVG icons, not text glyphs",
          svgs == 2 and text == "", f"svgs={svgs} text={text!r}")
    check("playing shows the pause icon only", page.evaluate("""() =>
      !!document.getElementById('player-icon-pause') &&
      !document.getElementById('player-icon-pause').hasAttribute('hidden') &&
      document.getElementById('player-icon-play').hasAttribute('hidden')"""))

    box = page.locator("#player").bounding_box()
    # 56rem, not the content column's 1080px: at full width most of the bar
    # was empty space.
    check("the full bar is capped at 56rem",
          box["width"] <= 898, f"width={box['width']}")
    check("...and centred", abs(box["x"] - (1920 - box["width"]) / 2) < 2,
          f"x={box['x']}")

    # Between the phone layout and 56rem the seek column was squeezed until
    # its end time ran under the volume slider.
    page.set_viewport_size({"width": 700, "height": 1000})
    page.wait_for_timeout(300)
    gap = page.evaluate("""() =>
      document.querySelector('.player__right').getBoundingClientRect().left -
      document.getElementById('player-duration').getBoundingClientRect().right""")
    check("at 700px the seek bar's end time clears the controls beside it",
          gap >= 0, f"gap={gap}")
    page.set_viewport_size({"width": 1920, "height": 1000})
    page.wait_for_timeout(300)

    if page.locator("#player-mode").count() == 0:
        check("minimise switches to the card", False, "no #player-mode")
        ctx.close()
        b.close()
        return
    page.click("#player-mode")
    check("minimise switches to the card", page.evaluate(
        "document.getElementById('player').classList.contains('player--mini')"))
    check("the mode button now says Expand",
          page.get_attribute("#player-mode", "aria-label") == "Expand player")
    card = page.locator("#player").bounding_box()
    content_right = page.evaluate(
        "document.getElementById('page').getBoundingClientRect().right")
    check("at 1920px the card sits in the gutter, clear of the content",
          card["x"] >= content_right,
          f"card x={card['x']} content right={content_right}")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(1200)
    check("mini survives a reload", page.evaluate(
        "document.getElementById('player').classList.contains('player--mini')"))
    ctx.close()

    ctx, page = fresh(b, viewport={"width": 1280, "height": 900})
    play_album(page, DUMMY)
    page.click("#player-mode")
    pad = page.evaluate(
        "parseFloat(getComputedStyle(document.body).paddingBottom)")
    check("at 1280px the page gets room to scroll clear of the card",
          pad > 0, f"padding-bottom={pad}")
    ctx.close()
    b.close()


def persist(pw) -> None:
    print("\npersist  the queue is per-user state on the server")
    b = browser(pw)
    ctx, page = fresh(b)
    check("album 1 plays from track 2", play_album(page, DUMMY, 1) == "ok")
    page.evaluate("document.getElementById('player-audio').currentTime = 20")
    # Past the 500 ms save debounce, so the queue save has landed and the
    # pause below has a revision to send its position against.
    page.wait_for_timeout(1000)
    page.evaluate("document.getElementById('player-audio').pause()")
    page.wait_for_timeout(1500)     # the pause-time position save
    st = server_state(page)
    check("the server holds the queue",
          bool(st.get("state")) and len(st["state"]["queue"]) == 3
          and st["state"]["index"] == 1, str(st.get("revision")))
    check("...and the position", abs(st.get("position_s", 0) - 20) < 2,
          f"position_s={st.get('position_s')}")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(1500)
    title = page.inner_text("#player-title")
    t = page.evaluate("document.getElementById('player-audio').currentTime")
    check("a reload restores the track", title == "Sour Times", title)
    check("...at the saved position", abs(t - 20) < 2, f"currentTime={t}")
    ctx2, page2 = signed_in(b)      # a second context: another device
    page2.wait_for_timeout(1000)
    check("a second browser context sees the same queue",
          page2.inner_text("#player-title") == "Sour Times",
          page2.inner_text("#player-title"))
    ctx2.close()
    ctx.close()

    # Review Focus 2: a failed load must not save over the good queue.
    ctx, page = signed_in(b)
    posts: list[str] = []

    def block_get(route):
        if route.request.method == "GET":
            route.abort()
        else:
            posts.append(route.request.url)
            route.continue_()

    page.route("**/ui/player/state", block_get)
    page.route("**/ui/player/position", block_get)
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(2500)
    note = page.evaluate("document.getElementById('player-note').textContent")
    check("a failed load says so", note == "Couldn't load your queue.", note)
    check("...and saves nothing", not posts, str(posts))
    page.unroute("**/ui/player/state")
    page.unroute("**/ui/player/position")
    st = server_state(page)
    check("...so the saved queue is intact",
          bool(st.get("state")) and len(st["state"]["queue"]) == 3)
    ctx.close()

    # One-time upgrade from v1's sessionStorage queue.
    ctx, page = fresh(b)
    page.evaluate("""async () => {
      const d = await (await fetch('/ui/player/queue?seed=album&album_id=1')).json();
      sessionStorage.setItem('seekr.player', JSON.stringify(
        {queue: d.tracks, index: 2, positionS: 5, volume: 1}));
    }""")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(1500)
    st = server_state(page)
    check("a v1 queue is uploaded once",
          bool(st.get("state")) and st["state"]["index"] == 2
          and len(st["state"]["queue"]) == 3, str(st.get("state")))
    check("...and the v1 key is gone",
          page.evaluate("sessionStorage.getItem('seekr.player')") is None)
    ctx.close()
    b.close()


def downloader(pw) -> None:
    print("\ndownloader  every save works for a non-admin role")
    b = browser(pw)
    ctx, page = fresh(b, DOWNLOADER)
    refused: list[str] = []
    page.on("response", lambda r: (
        "/ui/player/" in r.url and r.status in (401, 403)
        and refused.append(f"{r.request.method} {r.url} {r.status}")))
    check("a downloader can play", play_album(page, DUMMY) == "ok")
    page.evaluate("document.getElementById('player-audio').pause()")
    page.wait_for_timeout(1500)
    st = server_state(page)
    check("a downloader's queue is saved",
          bool(st.get("state")) and len(st["state"]["queue"]) == 3)
    check("...with no 401/403 on any player route", not refused, str(refused))
    ctx.close()
    b.close()


def loop(pw) -> None:
    print("\nloop  off -> queue -> track")
    b = browser(pw)
    ctx, page = fresh(b)
    check("Mezzanine plays", play_album(page, MEZZANINE) == "ok")
    labels = []
    for _ in range(3):
        page.click("#player-loop")
        labels.append(page.get_attribute("#player-loop", "aria-label"))
    check("the loop button cycles off -> queue -> track -> off",
          labels == ["Loop: queue", "Loop: track", "Loop: off"], str(labels))

    page.click("#player-loop")                       # queue
    play_album(page, MEZZANINE, 1)
    near_end(page)
    check("loop queue wraps from the last track to the first",
          wait_until(page, "seekrPlayer.index && seekrPlayer.index() === 0",
                     8000))
    check("...and appends nothing",
          page.evaluate("seekrPlayer.queue().length") == 2)

    page.click("#player-loop")                       # track
    check("loop track sets audio.loop",
          page.evaluate("document.getElementById('player-audio').loop"))
    page.wait_for_timeout(800)
    check("the loop mode is saved",
          server_state(page)["state"]["loop"] == "track")
    near_end(page, 0.3)
    page.wait_for_timeout(1500)
    check("loop track replays the same track",
          page.evaluate("seekrPlayer.index ? seekrPlayer.index() : -1") == 0
          and page.evaluate(
              "document.getElementById('player-audio').currentTime") < 2)
    page.click("#player-loop")                       # off again
    ctx.close()
    b.close()


def autocontinue(pw) -> None:
    print("\nautocontinue  the queue runs out, the music does not")
    b = browser(pw)
    ctx, page = fresh(b)
    play_album(page, PORTISHEAD, 1)
    near_end(page)
    check("the end of Portishead's discography moves to a similar artist",
          wait_until(page,
                     "seekrPlayer.index && seekrPlayer.queue()"
                     f"[seekrPlayer.index()].albumId === {MEZZANINE}",
                     10000))
    check("...marked as auto-continued", page.evaluate(
        f"seekrPlayer.queue().filter(t => t.albumId === {MEZZANINE})"
        ".every(t => t.auto)")
          and page.evaluate(
              f"seekrPlayer.queue().some(t => t.albumId === {MEZZANINE})"))

    play_album(page, DUMMY, 2)
    wait_until(page, "document.getElementById('player-audio').readyState >= 1")
    page.evaluate("""() => {
      const a = document.getElementById('player-audio');
      a.currentTime = a.duration * 0.8;
    }""")
    ok = wait_until(page,
                    f"seekrPlayer.queue().some(t => t.albumId === {PORTISHEAD})",
                    5000)
    check("the next album is queued before the last track ends",
          ok and page.evaluate(
              "seekrPlayer.index ? seekrPlayer.index() : -1") == 2)

    page.evaluate("""async () => {
      const all = [];
      for (const id of [1, 2, 3]) {
        const d = await (await fetch('/ui/player/queue?seed=album&album_id=' + id)).json();
        all.push(...d.tracks);
      }
      seekrPlayer.play(all, all.length - 1);
    }""")
    near_end(page)
    check("with every owned album already queued, playback stops with a note",
          wait_until(page,
                     "document.getElementById('player-note').textContent === 'End of queue.'",
                     10000))
    ctx.close()
    b.close()


def _hidden(page) -> bool:
    return page.evaluate("document.getElementById('player').hidden")


def _visible(page, selector: str) -> bool:
    """is_visible, but False (not an exception) when it does not exist."""
    return page.locator(selector).count() > 0 and page.is_visible(selector)


def close(pw) -> None:
    print("\nclose  hides and stops, keeps the queue")
    b = browser(pw)
    ctx, page = fresh(b)
    play_album(page, DUMMY, 1)
    page.wait_for_timeout(600)
    page.click("#player-close")
    page.wait_for_timeout(1200)
    check("close hides the player", _hidden(page))
    check("...drops the stream", not page.evaluate(
        "document.getElementById('player-audio').hasAttribute('src')"))
    check("...clears the OS media controls", page.evaluate(
        "!('mediaSession' in navigator) || navigator.mediaSession.metadata === null"))
    check("...and offers Now playing", _visible(page, "#player-reopen"))
    st = server_state(page)
    check("the queue is kept, marked closed",
          st["state"]["closed"] is True and len(st["state"]["queue"]) == 3)

    page.click("a.brand")                  # a boosted navigation
    page.wait_for_timeout(1200)
    check("closed survives a boosted navigation",
          _hidden(page) and _visible(page, "#player-reopen"))
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(1500)
    check("closed survives a reload",
          _hidden(page) and _visible(page, "#player-reopen"))
    check("...and loads no audio while closed", not page.evaluate(
        "document.getElementById('player-audio').hasAttribute('src')"))

    if _visible(page, "#player-reopen"):
        page.click("#player-reopen")
        page.wait_for_timeout(1000)
    check("Now playing reopens on the saved track, paused",
          not _hidden(page)
          and page.inner_text("#player-title") == "Sour Times"
          and page.evaluate("document.getElementById('player-audio').paused"))
    check("...and hides itself again", not _visible(page, "#player-reopen"))
    ctx.close()
    b.close()


def clear(pw) -> None:
    print("\nclear  asks first, then empties the queue")
    b = browser(pw)
    ctx, page = fresh(b)
    play_album(page, DUMMY)
    page.click("#player-queue-toggle")
    page.click("#player-clear")
    check("Clear asks first",
          _visible(page, "#player-clear-confirm")
          and page.inner_text("#player-clear-count") == "3")
    if _visible(page, "#player-clear-no"):
        page.click("#player-clear-no")
    check("No keeps the queue",
          not _visible(page, "#player-clear-confirm")
          and page.evaluate("seekrPlayer.queue().length") == 3)
    if _visible(page, "#player-clear"):
        page.click("#player-clear")
    if _visible(page, "#player-clear-yes"):
        page.click("#player-clear-yes")
    page.wait_for_timeout(1200)
    st = server_state(page)
    check("Yes empties the queue and hides the player",
          _hidden(page) and st["state"]["queue"] == []
          and st["state"]["index"] == -1)
    check("...and Now playing stays hidden",
          not _visible(page, "#player-reopen"))
    ctx.close()
    b.close()


_ENQUEUE = """async ([id, how]) => {
  const d = await (await fetch('/ui/player/queue?seed=album&album_id=' + id)).json();
  if (how === 'next') {
    if (!seekrPlayer.playNext) return 'no playNext';
    seekrPlayer.playNext(d.tracks);
  } else {
    seekrPlayer.enqueue(d.tracks);
  }
  return 'ok';
}"""


def enqueue(pw) -> None:
    print("\nenqueue  feedback, play next, and hand-queued beats auto")
    b = browser(pw)
    ctx, page = fresh(b)
    play_album(page, DUMMY)
    page.evaluate(_ENQUEUE, [PORTISHEAD, "add"])
    note = page.evaluate("document.getElementById('player-note').textContent")
    check("enqueue confirms", note == "Added Portishead, 2 tracks", note)
    page.wait_for_timeout(4500)
    check("...and the confirmation clears itself",
          page.evaluate("document.getElementById('player-note').hidden"))
    page.evaluate(_ENQUEUE, [MEZZANINE, "next"])
    ids = page.evaluate("seekrPlayer.queue().map(t => t.albumId)")
    check("play next inserts after the current track",
          ids == [1, 3, 3, 1, 1, 2, 2], str(ids))

    # Review Focus 5: auto entries appended early, then a hand-queued album.
    play_album(page, PORTISHEAD, 1)
    wait_until(page, "document.getElementById('player-audio').readyState >= 1")
    page.evaluate("""() => {
      const a = document.getElementById('player-audio');
      a.playbackRate = 0.1;                 // hold the track open
      a.currentTime = a.duration * 0.8;     // past the prefetch threshold
    }""")
    check("auto-continue queued the next album early",
          wait_until(page, "seekrPlayer.queue().some(t => t.auto)", 8000))
    page.evaluate(_ENQUEUE, [DUMMY, "add"])
    q = page.evaluate("seekrPlayer.queue().map(t => [t.albumId, !!t.auto])")
    check("a user enqueue drops unplayed auto entries",
          q == [[2, False], [2, False], [1, False], [1, False], [1, False]],
          str(q))

    page.click("#player-close")
    page.wait_for_timeout(600)
    page.evaluate(_ENQUEUE, [MEZZANINE, "add"])
    page.wait_for_timeout(600)
    check("enqueueing reopens a closed player", not _hidden(page))

    page.goto(f"{BASE}/ui/artists/1", wait_until="domcontentloaded")
    page.wait_for_timeout(1500)
    before = page.evaluate("seekrPlayer.index()")
    sel = f"[data-seed=album][data-next][data-album-id='{PORTISHEAD}']"
    if page.locator(sel).count():
        page.click(sel)
    ok = wait_until(page, f"""(() => {{
      const q = seekrPlayer.queue(), i = seekrPlayer.index();
      return q[i + 1] && q[i + 1].albumId === {PORTISHEAD} && i === {before};
    }})()""", 5000)
    check("the album row's next button plays that album next", ok)
    ctx.close()
    b.close()


def _is_seed_next(url: str) -> bool:
    return "/ui/player/queue" in url and "seed=next" in url


def robust(pw) -> None:
    """The whole-branch review's Important findings, each seen RED first."""
    print("\nrobust  in-flight auto-continue, visible notes, the queue cap")
    b = browser(pw)

    # 1a. Close while a seed=next fetch is in flight: it must not start
    # the music again behind a hidden player.
    ctx, page = fresh(b)
    held: list = []
    page.route(_is_seed_next, lambda route: held.append(route))
    play_album(page, PORTISHEAD, 1)
    page.click("#player-next")
    page.wait_for_timeout(500)          # lets the route callback run
    ok_held = bool(held)
    page.click("#player-close")
    for r in held:
        r.continue_()
    page.unroute(_is_seed_next)
    page.wait_for_timeout(1500)
    check("a pending auto-continue was held for the test", ok_held,
          f"held={len(held)}")
    check("closing during a pending auto-continue keeps it closed",
          _hidden(page) and page.evaluate(
              "document.getElementById('player-audio').paused"))
    ctx.close()

    # 1b. Play something else while it is in flight: the stale answer must
    # not skip the new album's first track (or pause it, on failure).
    ctx, page = fresh(b)
    held = []
    page.route(_is_seed_next, lambda route: held.append(route))
    play_album(page, PORTISHEAD, 1)
    page.click("#player-next")
    page.wait_for_timeout(500)
    play_album(page, DUMMY)
    for r in held:
        r.continue_()
    page.unroute(_is_seed_next)
    page.wait_for_timeout(1500)
    title = page.inner_text("#player-title")
    check("a new album played during a pending auto-continue starts at "
          "its first track", title == "Mysterons", title)
    check("...and keeps playing", not page.evaluate(
        "document.getElementById('player-audio').paused"))
    ctx.close()

    # 2. A failed load's note must be SEEN, not just present in the DOM.
    ctx, page = fresh(b)
    play_album(page, DUMMY)
    page.evaluate("document.getElementById('player-audio').pause()")
    page.wait_for_timeout(1500)
    page.route("**/ui/player/state", lambda route: (
        route.abort() if route.request.method == "GET" else route.continue_()))
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(2000)
    check("a failed load's note is visible",
          _visible(page, "#player-note") and page.inner_text("#player-note")
          == "Couldn't load your queue.")
    page.unroute("**/ui/player/state")
    ctx.close()

    # 3a. The queue never passes the server's 2000-entry limit.
    ctx, page = fresh(b)
    play_album(page, DUMMY)
    page.wait_for_timeout(800)
    page.evaluate("""() => {
      const t = [];
      for (let i = 0; i < 2100; i++)
        t.push({albumId: 1, path: 'synthetic-' + i + '.wav', title: 'S' + i,
                album: 'Synthetic'});
      seekrPlayer.enqueue(t);
    }""")
    n = page.evaluate("seekrPlayer.queue().length")
    note = page.inner_text("#player-note") if _visible(page, "#player-note") else ""
    check("an enqueue past the cap stops at 2000", n == 2000, f"length={n}")
    check("...and says so", note.startswith("Queue is full"), note)
    page.wait_for_timeout(1500)
    st = server_state(page)
    check("...and the capped queue is saved",
          bool(st.get("state")) and len(st["state"]["queue"]) == 2000,
          str(len(st["state"]["queue"]) if st.get("state") else None))
    ctx.close()

    # 3b. A refused save is reported, not swallowed.
    ctx, page = fresh(b)
    play_album(page, DUMMY)
    page.wait_for_timeout(800)
    page.route("**/ui/player/state", lambda route: (
        route.fulfill(status=400, body="")
        if route.request.method == "POST" else route.continue_()))
    page.evaluate(_ENQUEUE, [PORTISHEAD, "add"])
    page.wait_for_timeout(1500)
    note = page.inner_text("#player-note") if _visible(page, "#player-note") else ""
    check("a refused save says so", note == "Couldn't save your queue.", note)
    page.unroute("**/ui/player/state")
    ctx.close()
    b.close()


def _synthetic(n: int) -> str:
    return ("() => { const t = []; for (let i = 0; i < %d; i++) "
            "t.push({albumId: 1, path: 'synthetic-' + i + '.wav', "
            "title: 'S' + i, album: 'Synthetic'}); seekrPlayer.enqueue(t); }"
            % n)


def minors(pw) -> None:
    """The whole-branch review's deferred minors, each seen RED first."""
    print("\nminors  overlapping saves, pagehide, early enqueue, loop-queue")
    b = browser(pw)

    # A. Two queue saves in flight must not land out of order: the later
    # queue has to be the one the server keeps.
    ctx, page = fresh(b)
    play_album(page, DUMMY)
    page.wait_for_timeout(1200)
    held: list = []

    def hold_first_post(route):
        if route.request.method == "POST" and not held:
            held.append(route)
        else:
            route.continue_()

    page.route("**/ui/player/state", hold_first_post)
    page.evaluate(_ENQUEUE, [PORTISHEAD, "add"])
    page.wait_for_timeout(1000)                 # save #1 sent and held
    page.evaluate(_ENQUEUE, [MEZZANINE, "add"])
    page.wait_for_timeout(1000)                 # save #2 due
    for r in held:
        r.continue_()
    page.unroute("**/ui/player/state")
    page.wait_for_timeout(1500)
    st = server_state(page)
    n = len(st["state"]["queue"]) if st.get("state") else None
    check("overlapping saves leave the NEWEST queue on the server", n == 7,
          f"server queue length={n}")
    ctx.close()

    # B. A track change right before an unload, on a queue too big for a
    # keepalive body: the position route still records the new track.
    ctx, page = fresh(b)
    play_album(page, DUMMY)
    # The case is a track change on a queue the server ALREADY holds: the
    # pagehide sends the position only then (by design). So wait for THIS
    # save's answer -- not a fixed 1.5 s, which a loaded box outran once, and
    # not the server's queue length, which the previous run's case B leaves
    # at 2,000 for this same user.
    def big_save(r):
        if not (r.url.endswith("/ui/player/state")
                and r.request.method == "POST"):
            return False
        try:
            body = json.loads(r.request.post_data or "{}")
            return len(body["state"]["queue"]) >= 2000
        except (ValueError, KeyError, TypeError):
            return False
    try:
        with page.expect_response(big_save, timeout=15000):
            page.evaluate(_synthetic(1997))
    except Exception:                                     # noqa: BLE001
        pass                                  # the check below says what
    page.click("#player-next")                  # index 1; save pending
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(1500)
    title = page.inner_text("#player-title")
    check("a track change just before unload survives on a big queue",
          title == "Sour Times", title)
    ctx.close()

    # C. An enqueue before the saved queue has loaded adds TO it, rather
    # than replacing it.
    ctx, page = fresh(b)
    play_album(page, DUMMY)
    page.evaluate("document.getElementById('player-audio').pause()")
    page.wait_for_timeout(1500)
    held = []
    page.route("**/ui/player/state", lambda route: (
        held.append(route) if route.request.method == "GET"
        else route.continue_()))
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(800)                  # the GET is held
    page.evaluate(_ENQUEUE, [PORTISHEAD, "add"])
    for r in held:
        r.continue_()
    page.unroute("**/ui/player/state")
    page.wait_for_timeout(1500)
    ids = page.evaluate("seekrPlayer.queue().map(t => t.albumId)")
    check("an enqueue before the queue loads adds to the saved queue",
          ids == [1, 1, 1, 2, 2], str(ids))
    ctx.close()

    # C2. The saved-queue load HANGS (never answers). An enqueue waiting on
    # it must say so at once -- and when the load gives up, add NOTHING: the
    # click was made before the user could know the load failed, and running
    # it would save one album over the queue that could not be loaded (spec
    # §4.5; second review, Important 1). The next click is informed, and
    # starts a new queue saying so.
    ctx, page = fresh(b)
    play_album(page, DUMMY)
    page.evaluate("document.getElementById('player-audio').pause()")
    page.wait_for_timeout(1500)
    hung: list = []
    page.route("**/ui/player/state", lambda route: (
        hung.append(route) if route.request.method == "GET"
        else route.continue_()))
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(800)
    page.evaluate(_ENQUEUE, [PORTISHEAD, "add"])
    page.wait_for_timeout(500)
    waiting = (page.inner_text("#player-note")
               if _visible(page, "#player-note") else "")
    check("an enqueue waiting on a slow load says so", waiting ==
          "Loading your queue…", waiting)
    gave_up = wait_until(page, """document.getElementById('player-note')
        .textContent.startsWith("Couldn't load your queue")""", 15000)
    after = page.evaluate(
        "document.getElementById('player-note').textContent")
    check("...and when the load gives up, says nothing was added",
          gave_up and "nothing was added" in after, after)
    check("...and adds nothing",
          page.evaluate("seekrPlayer.queue().length") == 0)
    for r in hung:                  # never answered; release it cleanly
        try:
            r.abort()
        except Exception:                                 # noqa: BLE001
            pass
    page.unroute("**/ui/player/state")
    st = server_state(page)
    check("...so the saved queue survives the timeout",
          bool(st.get("state")) and len(st["state"]["queue"]) == 3,
          str(len(st["state"]["queue"]) if st.get("state") else None))
    page.evaluate(_ENQUEUE, [PORTISHEAD, "add"])       # the informed click
    page.wait_for_timeout(500)
    after = (page.inner_text("#player-note")
             if _visible(page, "#player-note") else "")
    check("the next click starts a new queue, saying so",
          after.startswith("Couldn't load your saved queue")
          and page.evaluate("seekrPlayer.queue().length") == 2, after)
    ctx.close()

    # D. Switching to loop-queue while an early seed=next is in flight: the
    # answer must not be appended (loop-queue never auto-continues).
    ctx, page = fresh(b)
    held = []
    page.route(_is_seed_next, lambda route: held.append(route))
    play_album(page, PORTISHEAD, 1)
    wait_until(page, "document.getElementById('player-audio').readyState >= 1")
    page.evaluate("""() => {
      const a = document.getElementById('player-audio');
      a.playbackRate = 0.1;
      a.currentTime = a.duration * 0.8;
    }""")
    page.wait_for_timeout(1000)                 # early fetch sent and held
    page.click("#player-loop")                  # off -> queue
    for r in held:
        r.continue_()
    page.unroute(_is_seed_next)
    page.wait_for_timeout(1000)
    autos = page.evaluate("seekrPlayer.queue().filter(t => t.auto).length")
    check("the early fetch was held for the test", bool(held), f"held={len(held)}")
    check("loop-queue set during an early fetch appends nothing",
          autos == 0, f"auto entries={autos}")
    ctx.close()
    b.close()


def review2(pw) -> None:
    """The second review's client findings, and the Back button."""
    print("\nreview2  hung saves, dismissable notes, the Back button")
    b = browser(pw)

    # A hung queue save must give up, so later changes are saved again.
    ctx, page = fresh(b)
    play_album(page, DUMMY)
    page.wait_for_timeout(1200)
    posts: list = []
    held: list = []

    def hold_first(route):
        if route.request.method == "POST":
            posts.append(route.request.url)
            if not held:
                held.append(route)
                return
        route.continue_()

    page.route("**/ui/player/state", hold_first)
    page.evaluate(_ENQUEUE, [PORTISHEAD, "add"])
    page.wait_for_timeout(1000)                 # save #1 sent, never answered
    page.evaluate(_ENQUEUE, [MEZZANINE, "add"])
    for _ in range(40):                         # up to 20 s
        if len(posts) >= 2:
            break
        page.wait_for_timeout(500)
    check("a hung save gives up, and the next change is saved",
          len(posts) >= 2, f"POSTs seen={len(posts)}")
    for r in held:
        try:
            r.abort()
        except Exception:                                 # noqa: BLE001
            pass
    page.unroute("**/ui/player/state")
    ctx.close()

    # "Nothing playable there." with no queue must not leave a bar behind.
    ctx, page = fresh(b)
    page.evaluate("seekrPlayer.play([])")
    page.wait_for_timeout(300)
    shown = _visible(page, "#player-note")
    page.wait_for_timeout(4500)
    check("'Nothing playable there.' shows, then clears itself",
          shown and _hidden(page), f"shown={shown} hidden={_hidden(page)}")
    ctx.close()

    # A lasting note on an empty player can be dismissed by clicking it; and
    # a failed load is reported once, not on every later empty queue.
    ctx, page = fresh(b)
    play_album(page, DUMMY)
    page.evaluate("document.getElementById('player-audio').pause()")
    page.wait_for_timeout(1500)
    page.route("**/ui/player/state", lambda route: (
        route.abort() if route.request.method == "GET" else route.continue_()))
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(1500)
    if _visible(page, "#player-note"):
        page.click("#player-note")
    page.wait_for_timeout(300)
    check("a lasting note on an empty player dismisses on click",
          _hidden(page))
    page.unroute("**/ui/player/state")
    page.evaluate(_ENQUEUE, [PORTISHEAD, "add"])      # starts a new queue
    page.wait_for_timeout(600)
    page.evaluate("seekrPlayer.clear()")
    page.wait_for_timeout(300)
    page.evaluate(_ENQUEUE, [MEZZANINE, "add"])
    page.wait_for_timeout(600)
    note = (page.inner_text("#player-note")
            if _visible(page, "#player-note") else "")
    check("the failed load is not blamed for a queue built later",
          note == "Added Mezzanine, 2 tracks", note)
    ctx.close()

    # Back after a boosted navigation must not replace the player: htmx
    # restores history by swapping its history element, which defaults to
    # <body> -- the player included.
    ctx, page = fresh(b)
    play_album(page, DUMMY)
    page.wait_for_timeout(1000)
    page.evaluate("document.getElementById('player-audio').__mark = 1")
    page.click("nav a[href='/ui/queue']")
    page.wait_for_timeout(1500)
    page.go_back()
    page.wait_for_timeout(2000)
    same = page.evaluate(
        "document.getElementById('player-audio').__mark === 1")
    playing = page.evaluate(
        "!document.getElementById('player-audio').paused")
    check("Back keeps the same player element", same)
    check("...and the music keeps playing", playing)
    check("...and the controls still answer", page.evaluate("""() => {
      const before = document.getElementById('player-audio').paused;
      document.getElementById('player-toggle').click();
      return document.getElementById('player-audio').paused !== before;
    }"""))
    # A browser that still holds pre-fix WHOLE-BODY snapshots must drop
    # them, or Back would restore a topbar and a player inside #page.
    page.evaluate("""() => {
      localStorage.removeItem('seekr.history-elt');
      localStorage.setItem('htmx-history-cache',
        JSON.stringify([{url: '/ui', content: '<header>old body</header>'}]));
    }""")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(500)
    check("old whole-body Back snapshots are dropped once", page.evaluate(
        "localStorage.getItem('htmx-history-cache') === null "
        "&& localStorage.getItem('seekr.history-elt') === 'page'"))

    # An expired session on an htmx PARTIAL (the topbar search) must be a
    # real navigation to /login, not a sign-in form pasted into the panel.
    ctx.clear_cookies()
    page.fill("#topsearch-input", "portis")
    page.wait_for_timeout(2000)
    check("an expired session on a partial navigates to sign-in",
          "/login" in page.url
          and page.locator("#topsearch-results form[action='/login']").count() == 0,
          page.url)
    ctx.close()
    b.close()


_ROW = """(i) => {
  const li = document.querySelectorAll('#player-queue > li')[i];
  if (!li) return null;
  const q = (s) => li.querySelector(s);
  const art = q('.player__queue-art');
  return {
    title: q('.player__queue-title') ? q('.player__queue-title').textContent : null,
    artist: q('.player__queue-artist') ? q('.player__queue-artist').textContent : null,
    album: q('.player__queue-album') ? q('.player__queue-album').textContent : null,
    // All three on one line: one row of text, not a title over a subline.
    oneLine: (() => {
      const tops = ['.player__queue-title', '.player__queue-artist',
                    '.player__queue-album'].map(s => q(s))
        .filter(Boolean).map(n => Math.round(n.getBoundingClientRect().top));
      return tops.length === 3 && Math.max(...tops) - Math.min(...tops) <= 3;
    })(),
    time: q('.player__queue-time') ? q('.player__queue-time').textContent : null,
    art: art ? getComputedStyle(art).backgroundImage : null,
    on: li.classList.contains('on'),
  };
}"""

_LOOK = """() => {
  const s = getComputedStyle(document.getElementById('player-loop'));
  return s.color + ' | ' + s.backgroundColor;
}"""


def queue(pw) -> None:
    print("\nqueue  rows show art, title, artist, album and duration; "
          "loop shows when it is on")
    b = browser(pw)
    ctx, page = fresh(b)
    check("album 1 plays", play_album(page, DUMMY) == "ok")
    page.click("#player-queue-toggle")
    page.wait_for_timeout(300)
    row = page.evaluate(_ROW, 1)
    check("a row shows the track title",
          bool(row) and row["title"] == "Sour Times", str(row))
    check("...the artist and album",
          bool(row) and row["artist"] == "Portishead"
          and row["album"] == "Dummy", str(row))
    check("...all on one line", bool(row) and row["oneLine"], str(row))
    check("...the duration", bool(row) and row["time"] == "0:30", str(row))
    check("...and the album's cover",
          bool(row) and "/ui/art/album/1" in (row["art"] or ""), str(row))
    first = page.evaluate(_ROW, 0)
    check("the playing row is marked",
          bool(first) and first["on"] and not row["on"])

    # An entry the track index has not reached: no duration, no artist. It
    # must not read "0:00", and the artist column is simply empty.
    page.evaluate("""() => seekrPlayer.enqueue([{albumId: 1,
      path: 'synthetic-x.wav', title: 'Untagged', album: 'Synthetic'}])""")
    page.wait_for_timeout(300)
    bare = page.evaluate(_ROW, 3)
    check("an unindexed entry shows no duration",
          bool(bare) and bare["time"] == "", str(bare))
    check("...and just the album",
          bool(bare) and bare["artist"] == "" and bare["album"] == "Synthetic",
          str(bare))
    cols = page.evaluate("""() => [...document.querySelectorAll(
        '#player-queue > li .player__queue-album')].slice(0, 4)
        .map(n => Math.round(n.getBoundingClientRect().left))""")
    check("...and its columns still line up with the other rows",
          len(set(cols)) == 1, str(cols))

    # The cover, not the button's centre: a click on a child span must
    # still reach the row's play button.
    page.click("#player-queue > li:nth-child(3) .player__queue-art")
    page.wait_for_timeout(300)
    check("clicking a row's cover plays it",
          page.evaluate("seekrPlayer.index()") == 2)
    page.click("#player-queue > li:nth-child(4) .player__queue-drop")
    page.wait_for_timeout(300)
    check("the remove button still removes",
          page.evaluate("seekrPlayer.queue().length") == 3)

    # Art for rows scrolled out of view is not fetched: a big queue must
    # not cost a cover request per entry the moment the panel opens.
    arts: list[str] = []
    page.on("request", lambda r: "/ui/art/album/1?n=" in r.url
            and arts.append(r.url))
    page.evaluate("""() => { const t = [];
      for (let i = 0; i < 300; i++) t.push({albumId: 1,
        path: 'synthetic-' + i + '.wav', title: 'S' + i, album: 'Synthetic',
        artUrl: '/ui/art/album/1?n=' + i});
      seekrPlayer.enqueue(t); }""")
    page.wait_for_timeout(1500)
    check("covers are fetched only for rows in view",
          0 < len(arts) < 100, f"cover requests={len(arts)} for 300 rows")

    # Read with the pointer elsewhere: a click leaves the button hovered,
    # and hover has a colour of its own.
    def look_after_click() -> str:
        page.click("#player-loop")
        page.mouse.move(0, 0)
        return page.evaluate(_LOOK)

    page.mouse.move(0, 0)
    off = page.evaluate(_LOOK)
    on_queue = look_after_click()
    on_track = look_after_click()
    back = look_after_click()
    check("loop looks different when it is on", on_queue != off,
          f"off={off} on={on_queue}")
    check("...in both loop modes", on_track == on_queue, on_track)
    check("...and goes back when it is off", back == off, back)
    ctx.close()
    b.close()


_TIMES = """() => [...document.querySelectorAll('#player-queue > li')]
  .map(li => li.querySelector('.player__queue-time').textContent)"""


def lengths(pw) -> None:
    print("\nlengths  a queue entry the track index never reached learns its "
          "length from the audio")
    b = browser(pw)
    ctx, page = fresh(b)
    # Albums 2 and 3 with their indexed lengths stripped, as an album no
    # --index-tracks scan has reached arrives -- except the last, which
    # carries a WRONG one: a known length is never second-guessed.
    status = page.evaluate("""async (ids) => {
      const d = {tracks: []};
      for (const id of ids) d.tracks = d.tracks.concat((await (await fetch(
        '/ui/player/queue?seed=album&album_id=' + id)).json()).tracks || []);
      if (d.tracks.length < 3) return 'need 3 tracks';
      d.tracks.forEach(t => { t.durationS = null; });
      d.tracks[d.tracks.length - 1].durationS = 999;
      seekrPlayer.play(d.tracks, 0);
      try { await document.getElementById('player-audio').play(); }
      catch (e) { return 'play() rejected: ' + e.message; }
      return 'ok';
    }""", [PORTISHEAD, MEZZANINE])
    check("albums 2 and 3 play with their lengths stripped", status == "ok", status)
    page.click("#player-queue-toggle")

    check("the playing row shows its length once the audio has loaded",
          wait_until(page, "document.querySelector('#player-queue > li "
                     ".player__queue-time').textContent === '0:04'", 5000),
          str(page.evaluate(_TIMES)))
    check("...and the queue entry keeps it",
          page.evaluate("seekrPlayer.queue()[0].durationS") == 4)

    # The prefetch of the next entry starts at 75% of a 4s track, so the
    # next row learns its length while the first is still playing.
    try:
        learnt_at = page.wait_for_function("""() => {
          const q = seekrPlayer.queue();
          return q[1].durationS === 4 ? 'index ' + seekrPlayer.index() : false;
        }""", timeout=8000).json_value()
    except Exception as e:  # a FAIL, not a crash that skips what follows
        learnt_at = type(e).__name__
    check("the prefetched next entry learns its length before it plays",
          learnt_at == "index 0", str(learnt_at))

    wait_until(page, "seekrPlayer.index() === seekrPlayer.queue().length - 1",
               20000)
    page.wait_for_timeout(800)
    times = page.evaluate(_TIMES)
    check("a length the index gave is not overwritten",
          times[-1] == "16:39" and
          page.evaluate("seekrPlayer.queue().at(-1).durationS") == 999,
          str(times))

    # Wait on the queue save itself, not a fixed sleep: the saved queue is
    # per user and outlives this context.
    wait_until(page, """(async () => {
      const s = (await (await fetch('/ui/player/state')).json()).state;
      window.__lens = s && s.queue.map(t => t.durationS);
    })() && window.__lens && window.__lens[0] === 4""", 5000)
    lens = page.evaluate("window.__lens")
    check("...and the learnt lengths are saved with the queue",
          bool(lens) and lens[0] == 4 and lens[1] == 4, str(lens))
    ctx.close()
    b.close()


SECTIONS = {
    "smoke": smoke,
    "layout": layout,
    "persist": persist,
    "downloader": downloader,
    "loop": loop,
    "autocontinue": autocontinue,
    "close": close,
    "clear": clear,
    "enqueue": enqueue,
    "robust": robust,
    "minors": minors,
    "review2": review2,
    "queue": queue,
    "lengths": lengths,
}


def main(argv: list[str]) -> int:
    # A Windows console is cp1252, and a failing check's detail can carry
    # the very glyphs (⏸) it is complaining about.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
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
