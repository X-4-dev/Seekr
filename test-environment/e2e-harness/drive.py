"""Reusable browser-drive harness for the Seekr test environment.

Runs INSIDE the seekr container (the host has no browsers). Logs in as a real
user through the form, then hands the caller a live page. Every console error,
page error and failed request is captured so a silently-broken HTMX swap or a
blank csrf shows up as a finding instead of passing quietly.
"""
import sys

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8000"
CREDS = {
    "admin": ("admin", "seekr-dev-admin"),
    "user": ("pix", "seekr-dev-user"),
    "downloader": ("user", "seekr-dev-dl"),
}


class Drive:
    def __init__(self, role="admin", base=BASE):
        self.role = role
        self.base = base
        self.console = []
        self.errors = []
        self.failed = []

    def __enter__(self):
        self._pw = sync_playwright().start()
        self.browser = self._pw.chromium.launch()
        self.ctx = self.browser.new_context(viewport={"width": 1440, "height": 900})
        self.page = self.ctx.new_page()
        self.page.on("console", self._on_console)
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.on("requestfailed", self._on_failed)
        self.login()
        return self

    def _on_console(self, msg):
        if msg.type in ("error", "warning"):
            self.console.append(f"[{msg.type}] {msg.text}")

    def _on_failed(self, req):
        # favicon noise is not a finding
        if "favicon" in req.url:
            return
        self.failed.append(f"{req.method} {req.url} :: {req.failure}")

    def login(self):
        user, pw = CREDS[self.role]
        self.page.goto(f"{self.base}/login", wait_until="domcontentloaded")
        self.page.fill("input[name=username]", user)
        self.page.fill("input[name=password]", pw)
        self.page.click("button[type=submit], input[type=submit]")
        self.page.wait_for_load_state("domcontentloaded")
        if "/login" in self.page.url:
            raise RuntimeError(f"login failed for {self.role}: still at {self.page.url}")

    def go(self, path, wait="domcontentloaded"):
        self.page.goto(f"{self.base}{path}", wait_until=wait)
        return self.page

    def shot(self, name):
        path = f"/tmp/shots/{name}.png"
        self.page.screenshot(path=path, full_page=False)
        return path

    def report(self, label=""):
        out = []
        if self.errors:
            out.append(f"  PAGE ERRORS ({label}): " + " | ".join(self.errors[:5]))
        if self.failed:
            out.append(f"  FAILED REQS ({label}): " + " | ".join(self.failed[:5]))
        if self.console:
            out.append(f"  CONSOLE ({label}): " + " | ".join(self.console[:5]))
        self.errors, self.failed, self.console = [], [], []
        return "\n".join(out)

    def __exit__(self, *a):
        try:
            self.browser.close()
        finally:
            self._pw.stop()


def main():
    """Smoke test: load every top-level page as admin and report breakage."""
    pages = [
        "/ui", "/ui/genres", "/ui/add", "/ui/lastfm", "/ui/lastfm-similar",
        "/ui/listenbrainz", "/ui/spotify", "/ui/imports", "/ui/queue",
        "/ui/wanted", "/ui/sync", "/ui/downloader", "/ui/recommendations",
        "/ui/empty-artists", "/ui/duplicate-artists", "/ui/mixed-discography",
        "/ui/settings", "/ui/users", "/ui/download-log",
    ]
    import os
    os.makedirs("/tmp/shots", exist_ok=True)
    with Drive("admin") as d:
        for p in pages:
            try:
                resp = d.go(p)
                title = d.page.title()
                # h1 is the page's own heading; blank means a broken render
                h1 = d.page.locator("h1").first
                h1t = h1.inner_text().strip() if h1.count() else "(no h1)"
                print(f"OK   {p:28} title={title!r} h1={h1t!r}")
            except Exception as exc:
                print(f"FAIL {p:28} {type(exc).__name__}: {exc}")
            rep = d.report(p)
            if rep:
                print(rep)


if __name__ == "__main__":
    sys.exit(main())
