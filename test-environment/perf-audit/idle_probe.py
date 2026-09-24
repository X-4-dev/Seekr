"""What changes on an idle page? DOM mutations, running animations, requests."""
import sys
from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8766"
path = sys.argv[1]
with sync_playwright() as pw:
    b = pw.chromium.launch(channel="msedge", headless=True)
    ctx = b.new_context(viewport={"width": 1440, "height": 900})
    ctx.request.post(f"{BASE}/login", form={"username": "admin",
                                            "password": "perf-admin-pass"})
    page = ctx.new_page()
    reqs = []
    page.on("requestfinished", lambda r: reqs.append(
        (r.url.replace(BASE, ""), r.timing.get("responseEnd"))))
    page.goto(BASE + path, wait_until="load")
    page.wait_for_timeout(2000)
    n0 = len(reqs)
    out = page.evaluate("""() => new Promise(res => {
      const muts = {};
      new MutationObserver(list => list.forEach(m => {
        const t = m.target.nodeType === 1 ? m.target : m.target.parentElement;
        const k = m.type + ' ' + (t ? (t.id ? '#' + t.id : t.className || t.tagName) : '?');
        muts[k] = (muts[k] || 0) + 1;
      })).observe(document.documentElement,
                  {subtree: true, childList: true, attributes: true, characterData: true});
      setTimeout(() => res({
        muts,
        anims: document.getAnimations().map(a =>
          (a.animationName || a.constructor.name) + ' on ' +
          (a.effect && a.effect.target ? (a.effect.target.className || a.effect.target.tagName) : '?')
          + (a.playState === 'running' ? ' (running)' : ' (' + a.playState + ')'))
      }), 10000);
    })""")
    print("mutations in 10s:", out["muts"])
    print("animations:", sorted(set(out["anims"]))[:20])
    print("requests after load:", [u for u, _ in reqs[:n0]][-8:], "during idle:", [u for u, _ in reqs[n0:]])
    b.close()
