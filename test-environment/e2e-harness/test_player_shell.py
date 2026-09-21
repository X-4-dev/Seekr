"""The three player / boost-shell defects the route tests structurally cannot
reach, because route tests do not execute JavaScript.

  F1  `login.html` must not be hx-boosted.
      htmx only swaps 2xx/3xx, so a boosted sign-in form swallows a wrong
      password (401) and a throttle (429) entirely -- nothing swaps, and the
      form sits there with no error. And a SUCCESSFUL sign-in (303 -> /ui)
      has its #page swapped into the signed-OUT shell, so the user lands on
      the Library with no nav and no player.

  F2  `base.html`'s beforeSwap must follow where the request LANDED.
      login.html extends base.html and so HAS a #page, so a mid-session
      expiry swapped a sign-in form into the still-signed-in shell, nav and
      player included.

  F3  `player.js` must clear `seeking` however the gesture ends.
      A range input fires `change` only when the value actually moved, so a
      click landing on the thumb without a drag left `seeking` true forever
      and `timeupdate` stopped writing the bar for the rest of the session.

Runs on the HOST, not in the container, against the scratch instance
seed_player_scratch.py builds -- see that file's header for the two commands.
Playwright's browsers are not installed on this host and cannot be (broken
IPv6 route to the CDN), so this drives system Edge via `channel="msedge"`.

    ./.venv/Scripts/python.exe test-environment/e2e-harness/test_player_shell.py [label]

**A green run proves nothing on its own.** Every check here passes against a
tree where the defect is absent for the wrong reason, so confirm the drive
still detects the defects before trusting it:

    git checkout <pre-fix-rev> -- templates/login.html templates/base.html \\
        static/player.js
    # restart uvicorn: templates are cached, static is not
    ./.venv/Scripts/python.exe .../test_player_shell.py "PRE-FIX"
    git checkout HEAD -- templates/login.html templates/base.html static/player.js

Measured against 0d07baa (the commit before the fixes), the control run shows
F1 with 0 error nodes and no #player, F2 with 18 nav links still on screen
behind the sign-in form, and F3's bar frozen at 2 while audio ran 2.13->5.66.
"""
import sys

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8765"
USER, PW = "admin", "test-password"

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


def form_sign_in(page) -> None:
    """Drive the real form. This is the thing F1 is about, so F1 uses it."""
    page.goto(f"{BASE}/login", wait_until="domcontentloaded")
    page.fill("input[name=username]", USER)
    page.fill("input[name=password]", PW)
    page.click("button[type=submit], input[type=submit]")
    page.wait_for_timeout(1500)


def api_sign_in(ctx, page) -> None:
    """Establish the session WITHOUT the form, so F2 and F3 stay independent
    of whether F1's defect is present. The APIRequestContext shares the
    browser context's cookie jar.

    This is not a convenience. On the first control run the boosted form left
    the drive stranded on /login, and F3 then died with
    `SyntaxError: Unexpected token '<'` -- /ui/player/queue had returned the
    sign-in page. One defect must not be able to hide the other two.
    """
    ctx.request.post(f"{BASE}/login", form={"username": USER, "password": PW})
    page.goto(f"{BASE}/ui", wait_until="domcontentloaded")
    page.wait_for_timeout(800)


def f1(pw) -> None:
    print("\nF1  the sign-in form must not be boosted")
    b = pw.chromium.launch(channel="msedge", headless=True)
    ctx = b.new_context()

    page = ctx.new_page()
    page.goto(f"{BASE}/login", wait_until="domcontentloaded")
    page.fill("input[name=username]", USER)
    page.fill("input[name=password]", "wrong-password")
    page.click("button[type=submit], input[type=submit]")
    page.wait_for_timeout(1500)
    err = page.locator("p.error")
    txt = err.first.inner_text() if err.count() else ""
    check("a wrong password shows the error",
          err.count() > 0 and "Incorrect" in txt,
          f"error nodes={err.count()} text={txt!r}")

    page_t = ctx.new_page()
    for _ in range(8):
        page_t.goto(f"{BASE}/login", wait_until="domcontentloaded")
        page_t.fill("input[name=username]", "throttleme")
        page_t.fill("input[name=password]", "nope")
        page_t.click("button[type=submit], input[type=submit]")
        page_t.wait_for_timeout(350)
    err_t = page_t.locator("p.error")
    txt_t = err_t.first.inner_text() if err_t.count() else ""
    check("a throttled attempt shows its error",
          err_t.count() > 0 and "Too many" in txt_t, f"text={txt_t!r}")

    page2 = ctx.new_page()
    form_sign_in(page2)
    nav = page2.locator("nav a").count()
    player = page2.locator("#player").count()
    # The url check is the WEAK one: htmx pushes it even while swapping the
    # wrong shell, so it passes pre-fix too. The nav and player counts are
    # what actually separate the signed-in shell from the signed-out one.
    check("a successful sign-in lands on /ui",
          page2.url.rstrip("/").endswith("/ui"), f"url={page2.url}")
    check("...with the nav rendered", nav > 0, f"nav links={nav}")
    check("...with the player rendered", player > 0, f"#player nodes={player}")

    ctx.close()
    b.close()


def f2(pw) -> None:
    print("\nF2  a boosted nav landing on /login must really navigate")
    b = pw.chromium.launch(channel="msedge", headless=True)
    ctx = b.new_context()
    page = ctx.new_page()
    api_sign_in(ctx, page)
    if not page.url.rstrip("/").endswith("/ui"):
        check("signed in before the expiry test", False, f"url={page.url}")
        ctx.close()
        b.close()
        return

    ctx.clear_cookies()          # the session expires mid-visit

    link = page.locator("nav a[href^='/ui']").first
    href = link.get_attribute("href")
    link.click()
    page.wait_for_timeout(2500)

    nav_links = page.locator("nav a").count()
    player_nodes = page.locator("#player").count()
    check("the browser really navigated to /login", "/login" in page.url,
          f"url={page.url}  (clicked {href})")
    check("the sign-in form is showing",
          page.locator("form[action='/login']").count() > 0)
    # The decisive pair: the old code swapped the sign-in form INTO the
    # still-signed-in shell, leaving the nav and the player around it.
    check("the signed-in nav is gone", nav_links == 0, f"nav links={nav_links}")
    check("the player is gone", player_nodes == 0,
          f"#player nodes={player_nodes}")

    ctx.close()
    b.close()


def f3(pw) -> None:
    print("\nF3  a click on the seek thumb must not freeze the progress bar")
    b = pw.chromium.launch(
        channel="msedge", headless=True,
        args=["--autoplay-policy=no-user-gesture-required"])
    ctx = b.new_context()
    page = ctx.new_page()
    api_sign_in(ctx, page)

    started = page.evaluate("""
      (async () => {
        const r = await fetch('/ui/player/queue?seed=album&album_id=1');
        const d = await r.json();
        if (!window.seekrPlayer) return 'no window.seekrPlayer';
        if (!d.tracks || !d.tracks.length) return 'empty queue';
        window.seekrPlayer.play(d.tracks, 0);
        const a = document.getElementById('player-audio');
        if (!a) return 'no #player-audio';
        try { await a.play(); } catch (e) { return 'play() rejected: ' + e.message; }
        return 'ok';
      })()
    """)
    check("playback started", started == "ok", str(started))
    if started != "ok":
        ctx.close()
        b.close()
        return

    page.wait_for_timeout(2500)

    # A pointerdown on the thumb and a pointerup at the same spot: the value
    # never moves, so `change` NEVER fires -- exactly the case the old code
    # could not clear `seeking` for.
    #
    # Dispatched rather than mouse-driven, and that matters. The audio is
    # playing, so a real click at coordinates computed from the thumb's
    # position a frame earlier lands slightly off it, moves the value, fires
    # `change` -- and clears the flag, masking the very bug under test. The
    # assertion below pins that `change` really did not fire.
    fired = page.evaluate("""
      (() => {
        const s = document.getElementById('player-seek');
        let changed = false;
        s.addEventListener('change', () => { changed = true; }, {once: true});
        const before = s.value;
        s.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true}));
        s.dispatchEvent(new PointerEvent('pointerup', {bubbles: true}));
        return {changed, before, after: s.value};
      })()
    """)
    check("the gesture moved nothing, so `change` never fired",
          fired["changed"] is False and fired["before"] == fired["after"],
          str(fired))

    t2 = page.evaluate("document.getElementById('player-audio').currentTime")
    before = page.evaluate("document.getElementById('player-seek').value")
    page.wait_for_timeout(3500)
    t3 = page.evaluate("document.getElementById('player-audio').currentTime")
    after = page.evaluate("document.getElementById('player-seek').value")

    # Both halves are needed: a frozen bar only means something while the
    # audio behind it is actually advancing.
    check("the audio kept playing", t3 > t2 + 1.0,
          f"currentTime {t2:.2f} -> {t3:.2f}")
    check("the progress bar kept following it",
          float(after) > float(before) + 0.5,
          f"range value {before} -> {after}  (audio {t2:.2f} -> {t3:.2f})")

    ctx.close()
    b.close()


def main(label: str) -> int:
    with sync_playwright() as pw:
        print(f"=== drive: {label} ===")
        f1(pw)
        f2(pw)
        f3(pw)

    print(f"\n=== summary ({label}) ===")
    passed = sum(1 for _n, ok, _d in results if ok)
    for n, ok, _d in results:
        print(f"  {'PASS' if ok else 'FAIL'}  {n}")
    print(f"{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "tree"))
