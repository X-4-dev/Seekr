"""What does the player widget cost a page? /ui idle, three states."""
from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8765"
KEYS = ("TaskDuration", "ScriptDuration", "LayoutDuration",
        "RecalcStyleDuration", "LayoutCount", "RecalcStyleCount")


def metrics(cdp):
    return {m["name"]: m["value"]
            for m in cdp.send("Performance.getMetrics")["metrics"]}


def measure(page, cdp, seconds=20):
    m0 = metrics(cdp)
    page.wait_for_timeout(seconds * 1000)
    m1 = metrics(cdp)
    return {k: round(m1[k] - m0[k], 3) for k in KEYS}


with sync_playwright() as pw:
    b = pw.chromium.launch(channel="msedge", headless=True,
                           args=["--autoplay-policy=no-user-gesture-required"])
    ctx = b.new_context(viewport={"width": 1440, "height": 900})
    ctx.request.post(f"{BASE}/login", form={"username": "admin",
                                            "password": "test-password"})
    page = ctx.new_page()
    cdp = ctx.new_cdp_session(page)
    cdp.send("Performance.enable")
    page.goto(f"{BASE}/ui", wait_until="load")
    page.evaluate("seekrPlayer.clear && seekrPlayer.clear()")
    page.wait_for_timeout(1500)
    print("hidden        ", measure(page, cdp))
    page.evaluate("""async () => {
      const d = await (await fetch('/ui/player/queue?seed=album&album_id=1')).json();
      seekrPlayer.play(d.tracks, 0);
      await document.getElementById('player-audio').play();
    }""")
    page.wait_for_timeout(1500)
    print("playing       ", measure(page, cdp))
    page.evaluate("""() => {
      const t = [];
      for (let i = 0; i < 1997; i++)
        t.push({albumId: 1, path: 'synthetic-' + i + '.wav', title: 'S' + i, album: 'Synthetic'});
      seekrPlayer.enqueue(t);
      document.getElementById('player-queue-toggle').click();
    }""")
    page.wait_for_timeout(1500)
    print("playing+queue ", measure(page, cdp))
    t = page.evaluate("""() => {
      const s = performance.now();
      document.getElementById('player-next').click();   // a track change
      return performance.now() - s;
    }""")
    print(f"one track change with the 2000-entry panel open: {t:.1f} ms (sync JS)")
    b.close()
