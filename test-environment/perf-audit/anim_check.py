"""Does a polled panel replay its entrance animation on every swap?"""
from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8766"
with sync_playwright() as pw:
    b = pw.chromium.launch(channel="msedge", headless=True)
    ctx = b.new_context()
    ctx.request.post(f"{BASE}/login", form={"username": "admin",
                                            "password": "perf-admin-pass"})
    page = ctx.new_page()
    page.goto(f"{BASE}/ui/downloader", wait_until="load")
    page.wait_for_timeout(2000)
    # Count animations started on the status panel (and its children) over
    # 16 s: three 5 s polls.
    n = page.evaluate("""() => new Promise(res => {
      let started = 0;
      document.addEventListener('animationstart', e => {
        if (e.target.closest && e.target.closest('#downloader-status')) started++;
      }, true);
      setTimeout(() => res(started), 16000);
    })""")
    print("entrance animations started on the polled status panel in 16s:", n)
    b.close()
