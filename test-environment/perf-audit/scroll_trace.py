"""Where a scroll's main-thread time goes: trace one wheel scroll down and
back up, and total the renderer main thread's events by name.

    scroll_trace.py BASE USER PASSWORD PATH [TOP_N]

Self time, not inclusive: an event's children are subtracted, so the
totals add up rather than double-count (ParseHTML inside a
FunctionCall is ParseHTML's, not FunctionCall's).
"""
import collections
import json
import sys

from playwright.sync_api import sync_playwright

BASE, USER, PW, PATH = sys.argv[1:5]
TOP = int(sys.argv[5]) if len(sys.argv) > 5 else 18
CATS = ["devtools.timeline", "disabled-by-default-devtools.timeline",
        "blink", "cc", "v8"]

with sync_playwright() as pw:
    b = pw.chromium.launch(channel="msedge", headless=False)
    ctx = b.new_context(viewport={"width": 1440, "height": 900})
    ctx.request.post(f"{BASE}/login", form={"username": USER, "password": PW})
    page = ctx.new_page()
    page.goto(BASE + PATH, wait_until="load", timeout=120000)
    page.wait_for_timeout(1500)
    page.mouse.move(700, 450)
    b.start_tracing(page=page, categories=CATS)
    height = page.evaluate("document.documentElement.scrollHeight")
    steps = max(20, min(400, height // 120))
    for direction in (1, -1):
        for _ in range(steps):
            page.mouse.wheel(0, 120 * direction)
            page.wait_for_timeout(16)
    page.wait_for_timeout(300)
    raw = b.stop_tracing()
    nodes = page.evaluate("document.getElementsByTagName('*').length")
    b.close()

events = json.loads(raw)
events = events["traceEvents"] if isinstance(events, dict) else events
main = {(e["pid"], e["tid"]) for e in events
        if e.get("name") == "thread_name"
        and e.get("args", {}).get("name") == "CrRendererMain"}
spans = sorted(((e["ts"], e["ts"] + e["dur"], e["name"]) for e in events
                if (e.get("pid"), e.get("tid")) in main
                and e.get("ph") == "X" and e.get("dur")),
               key=lambda s: (s[0], -s[1]))
self_time = collections.Counter()
stack = []
for start, end, name in spans:
    while stack and stack[-1][1] <= start:
        stack.pop()
    if stack:
        self_time[stack[-1][2]] -= end - start   # a child: not its parent's
    self_time[name] += end - start
    stack.append((start, end, name))
total = sum(v for v in self_time.values() if v > 0)
print(f"{PATH}: {nodes} nodes after the scroll; main-thread self time "
      f"{total / 1e6:.2f}s")
for name, us in self_time.most_common(TOP):
    print(f"  {us / 1e3:9.1f} ms  {name}")
