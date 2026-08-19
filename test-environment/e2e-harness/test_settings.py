"""Verify settings save + users CRUD with the REAL field names."""
import os
import sqlite3
import sys

sys.path.insert(0, "/tmp")
from drive import Drive  # noqa: E402

DB = os.environ["SEEKR_DB_PATH"]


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
        d.go("/ui/settings")
        before = q("SELECT value FROM settings WHERE key='config.MAX_WORKERS'")
        inp = p.locator("input[name='MAX_WORKERS']").first
        inp.fill("28")
        # Submit the form that actually owns the field.
        p.locator("form:has(input[name='MAX_WORKERS']) button[type=submit]").first.click()
        p.wait_for_timeout(4000)
        after = q("SELECT value FROM settings WHERE key='config.MAX_WORKERS'")
        print(f"settings save: {before} -> {after}  "
              f"{'PASS' if after and after[0]['value'] == '28' else 'FAIL'}")
        print(d.shot("settings_saved"))
        banner = p.locator(".notice, .error, .flash")
        if banner.count():
            print("  banner:", banner.first.inner_text()[:200])
        print(d.report("settings"))

        # restore
        p.locator("input[name='MAX_WORKERS']").first.fill("30")
        p.locator("form:has(input[name='MAX_WORKERS']) button[type=submit]").first.click()
        p.wait_for_timeout(3000)
        print("restored ->", q("SELECT value FROM settings WHERE key='config.MAX_WORKERS'"))

        # ---- users create ----
        d.go("/ui/users")
        n0 = len(q("SELECT id FROM users"))
        cf = p.locator("form[action='/ui/users/create']")
        print(f"create form present: {cf.count()}")
        if cf.count():
            cf.first.locator("input[name=username]").fill("e2e_probe")
            pw = cf.first.locator("input[name=password]")
            if pw.count():
                pw.first.fill("e2e-probe-pass-123")
            r = cf.first.locator("select[name=role]")
            if r.count():
                r.first.select_option("user")
            cf.first.locator("button[type=submit]").first.click()
            p.wait_for_timeout(3000)
            rows = q("SELECT id,username,role FROM users WHERE username='e2e_probe'")
            print(f"users create: {rows}  {'PASS' if rows else 'FAIL'}")
            print(d.shot("users_created"))
            if rows:
                uid = rows[0]["id"]
                df = p.locator(f"form[action='/ui/users/{uid}/delete']")
                if df.count():
                    df.first.locator("button[type=submit]").click()
                    p.wait_for_timeout(700)
                    m = p.locator(".modal button.danger, .modal button:has-text('Delete')")
                    if m.count():
                        m.first.click()
                    p.wait_for_timeout(2500)
                print(f"users delete: remaining="
                      f"{q('SELECT id FROM users WHERE id=?', (uid,))}")
        print(f"user count {n0} -> {len(q('SELECT id FROM users'))}")
        print(d.report("users"))


if __name__ == "__main__":
    main()
