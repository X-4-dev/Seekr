"""Exercise the admin surfaces: settings, users, download log, CSRF."""
import os
import sqlite3
import sys

sys.path.insert(0, "/tmp")
from drive import Drive  # noqa: E402

DB = os.environ["SEEKR_DB_PATH"]
R = []


def check(name, ok, detail=""):
    R.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")


def q(sql, args=()):
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    r = [dict(x) for x in c.execute(sql, args)]
    c.close()
    return r


def main():
    os.makedirs("/tmp/shots", exist_ok=True)
    with Drive("admin") as d:
        p = d.page

        # ---------- Settings ----------
        d.go("/ui/settings")
        before = q("SELECT value FROM settings WHERE key='config.MAX_WORKERS'")
        inp = p.locator("input[name='config.MAX_WORKERS']")
        check("settings: MAX_WORKERS field present", inp.count() > 0,
              f"db value now {before}")
        if inp.count():
            inp.first.fill("28")
            save = p.locator("form:has(input[name='config.MAX_WORKERS']) button[type=submit]").first
            save.click()
            p.wait_for_timeout(3000)
            after = q("SELECT value FROM settings WHERE key='config.MAX_WORKERS'")
            check("settings: save persists to DB", after and after[0]["value"] == "28",
                  f"{before} -> {after}")
            print(d.shot("settings_saved"))
        print(d.report("settings"))

        # ---------- Users ----------
        d.go("/ui/users")
        n0 = len(q("SELECT id FROM users"))
        form = p.locator("form[action='/ui/users/create'], form:has(input[name=username])").first
        if form.count():
            form.locator("input[name=username]").fill("e2e_probe")
            pw = form.locator("input[name=password]")
            if pw.count():
                pw.first.fill("e2e-probe-pass-123")
            role = form.locator("select[name=role]")
            if role.count():
                role.first.select_option("user")
            form.locator("button[type=submit]").first.click()
            p.wait_for_timeout(2500)
            rows = q("SELECT id, username, role FROM users WHERE username='e2e_probe'")
            check("users: create works", len(rows) == 1, str(rows))
            print(d.shot("users"))

            if rows:
                uid = rows[0]["id"]
                # Role change
                rf = p.locator(f"form[action='/ui/users/{uid}/role']")
                if rf.count():
                    rf.first.locator("select[name=role]").select_option("downloader")
                    rf.first.locator("button[type=submit]").click()
                    p.wait_for_timeout(2000)
                    now = q("SELECT role FROM users WHERE id=?", (uid,))
                    check("users: role change persists",
                          now and now[0]["role"] == "downloader", str(now))
                # Delete
                df = p.locator(f"form[action='/ui/users/{uid}/delete']")
                if df.count():
                    df.first.locator("button[type=submit]").click()
                    p.wait_for_timeout(700)
                    m = p.locator(".modal button.danger, .modal button:has-text('Delete')")
                    if m.count():
                        m.first.click()
                    p.wait_for_timeout(2000)
                    gone = q("SELECT id FROM users WHERE id=?", (uid,))
                    check("users: delete works", not gone, f"remaining={gone}")
        n1 = len(q("SELECT id FROM users"))
        check("users: count restored", n0 == n1, f"{n0} -> {n1}")
        print(d.report("users"))

        # ---------- Download log ----------
        d.go("/ui/download-log")
        nlog = q("SELECT count(*) c FROM download_log")[0]["c"]
        check("download-log renders", "Download log" in p.inner_text("body"),
              f"{nlog} rows in DB")
        print(d.shot("download_log"))
        print(d.report("download-log"))

        # ---------- CSRF enforcement ----------
        bad = p.request.post("http://127.0.0.1:8000/ui/settings/save",
                             form={"csrf": "wrong-token",
                                   "config.MAX_WORKERS": "99"})
        check("CSRF: bad token rejected on settings/save", bad.status == 403,
              f"HTTP {bad.status}")
        still = q("SELECT value FROM settings WHERE key='config.MAX_WORKERS'")
        check("CSRF: rejected write did not persist",
              not still or still[0]["value"] != "99", str(still))

    print("\n===== ADMIN SUMMARY =====")
    for n, ok, dt in R:
        print(f"{'PASS' if ok else 'FAIL'}  {n}  {dt}")
    print(f"{sum(1 for _, ok, _ in R if ok)}/{len(R)} passed")


if __name__ == "__main__":
    main()
