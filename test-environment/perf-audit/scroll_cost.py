"""What scrolling a long page costs, with the topbar's backdrop blur and
without it. Wheel-scrolls the page top to bottom and back, recording every
animation frame's interval and the CDP main-thread totals.

    scroll_cost.py BASE USER PASSWORD PATH [ROUNDS] [CPU_THROTTLE]

VARIANTS (env, comma-separated; default "blur,no blur") picks what to
compare: "blur", "no blur", "no art" (every /ui/art/ request aborted), or
"css:<rule>" (a stylesheet injected after load).

CPU_THROTTLE (default 1) is CDP's CPU slowdown factor: 4 approximates a
low-end laptop. The blur itself is composited, so the frame intervals and
the >20 ms "slow frame" count are the figures that can show it; the CDP
totals mostly show whatever the scroll makes the main thread do.
"""
import os
import statistics
import sys

from playwright.sync_api import sync_playwright

BASE, USER, PW, PATH = sys.argv[1:5]
ROUNDS = int(sys.argv[5]) if len(sys.argv) > 5 else 3
THROTTLE = float(sys.argv[6]) if len(sys.argv) > 6 else 1.0
NO_BLUR = ("*, *::before, *::after "
           "{ backdrop-filter: none !important; "
           "-webkit-backdrop-filter: none !important; }")
KEYS = ("TaskDuration", "LayoutDuration", "RecalcStyleDuration",
        "ScriptDuration")


def metrics(cdp):
    return {m["name"]: m["value"]
            for m in cdp.send("Performance.getMetrics")["metrics"]}


def one_pass(page, cdp):
    page.evaluate("""() => {
      window.__frames = [];
      let last = performance.now();
      window.__stop = false;
      (function tick(t) {
        window.__frames.push(t - last); last = t;
        if (!window.__stop) requestAnimationFrame(tick);
      })(last);
    }""")
    m0 = metrics(cdp)
    height = page.evaluate("document.documentElement.scrollHeight")
    page.mouse.move(700, 450)
    steps = max(20, min(400, height // 120))
    for direction in (1, -1):
        for _ in range(steps):
            page.mouse.wheel(0, 120 * direction)
            page.wait_for_timeout(16)
    page.wait_for_timeout(300)
    m1 = metrics(cdp)
    frames = page.evaluate("window.__stop = true; window.__frames.slice(2)")
    return frames, {k: m1.get(k, 0) - m0.get(k, 0) for k in KEYS}


def run(variant: str):
    with sync_playwright() as pw:
        b = pw.chromium.launch(channel="msedge", headless=False)
        ctx = b.new_context(viewport={"width": 1440, "height": 900})
        ctx.request.post(f"{BASE}/login",
                         form={"username": USER, "password": PW})
        page = ctx.new_page()
        if variant == "no art":
            page.route("**/ui/art/**", lambda r: r.abort())
        cdp = ctx.new_cdp_session(page)
        cdp.send("Performance.enable")
        if THROTTLE != 1:
            cdp.send("Emulation.setCPUThrottlingRate", {"rate": THROTTLE})
        page.goto(BASE + PATH, wait_until="load", timeout=120000)
        if variant == "no blur":
            page.add_style_tag(content=NO_BLUR)
        elif variant.startswith("css:"):
            page.add_style_tag(content=variant[4:])
        page.wait_for_timeout(1500)
        frames, totals = [], {k: 0.0 for k in KEYS}
        for _ in range(ROUNDS):
            f, t = one_pass(page, cdp)
            frames += f
            for k in KEYS:
                totals[k] += t[k]
        b.close()
    return frames, totals


VARIANTS = os.environ.get("VARIANTS", "blur,no blur").split(",")
for label in VARIANTS * 2:
    frames, totals = run(label)
    frames.sort()
    p95 = frames[int(len(frames) * 0.95)]
    slow = sum(1 for f in frames if f > 20)
    print(f"{label[:28]:28s} frames={len(frames):5d} "
          f"mean={statistics.mean(frames):5.1f}ms p95={p95:5.1f}ms "
          f"slow(>20ms)={slow:4d}  "
          + " ".join(f"{k[:-8]}={v:.3f}s" for k, v in totals.items()))
