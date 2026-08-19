"""Can a non-admin session drive the artist-page mutations?

Most /ui mutation routes call _require_admin. A handful on the artist page --
delete, wanted, unwanted, monitor-mode -- and the two queue routes only check
CSRF. This drives them from a real logged-in `user` and `downloader` session
(the same csrf htmx would send) and reports what the server actually does.

Uses a throwaway EMPTY artist for the delete probe so a success costs nothing:
an empty artist is cleanup work the Empty-artists page already offers.
"""
import sys
sys.path.insert(0, "/tmp")
from drive import Drive

# Empty artist row (0 albums), from /ui/empty-artists "Phantom" bucket.
VICTIM = int(sys.argv[1]) if len(sys.argv) > 1 else 18801
# A real artist with albums, for the non-destructive wanted probes.
SUBJECT = int(sys.argv[2]) if len(sys.argv) > 2 else 6867


def post(d, path, body=None, csrf_header=True):
    """POST from inside the page context, exactly as htmx would."""
    return d.page.evaluate(
        """async ([path, body, useHeader]) => {
            const tok = document.querySelector('meta[name=csrf-token]')?.content
                     || document.querySelector('input[name=csrf]')?.value || '';
            const headers = {'Content-Type': 'application/x-www-form-urlencoded'};
            if (useHeader) headers['X-CSRF-Token'] = tok;
            const form = new URLSearchParams(body || {});
            if (!useHeader) form.set('csrf', tok);
            const r = await fetch(path, {method: 'POST', headers,
                                         body: form.toString(),
                                         redirect: 'manual'});
            return {status: r.status, type: r.type,
                    body: (await r.text()).slice(0, 120)};
        }""",
        [path, body or {}, csrf_header],
    )


def artist_exists(d, artist_id):
    return d.page.evaluate(
        "async id => (await fetch('/ui/artists/' + id)).status",
        artist_id,
    )


def probe(role):
    print(f"\n===== role={role}")
    with Drive(role) as d:
        d.go(f"/ui/artists/{SUBJECT}")
        # Does the UI even offer these controls to this role?
        for sel, what in (("form[action*='/delete']", "delete form"),
                          ("form[hx-post*='/wanted']", "mark-wanted form")):
            print(f"  ui offers {what}: {d.page.locator(sel).count() > 0}")

        r = post(d, f"/ui/artists/{SUBJECT}/wanted",
                 {"sort": "year", "dir": "asc", "owned": "all",
                  "rtype": "all", "tracks": "none"})
        print(f"  POST /ui/artists/{SUBJECT}/wanted        -> {r['status']}")
        r = post(d, f"/ui/artists/{SUBJECT}/unwanted",
                 {"sort": "year", "dir": "asc", "owned": "all",
                  "rtype": "all", "tracks": "none"})
        print(f"  POST /ui/artists/{SUBJECT}/unwanted      -> {r['status']}")
        r = post(d, f"/ui/artists/{SUBJECT}/monitor-mode",
                 {"monitor_mode": "all", "sort": "year", "dir": "asc",
                  "owned": "all", "rtype": "all", "tracks": "none"})
        print(f"  POST /ui/artists/{SUBJECT}/monitor-mode  -> {r['status']}")

        d.go("/ui/queue")
        r = post(d, "/ui/wanted/remove", {})
        print(f"  POST /ui/wanted/remove (empty selection) -> {r['status']}")
        r = post(d, "/ui/wanted/reorder", {})
        print(f"  POST /ui/wanted/reorder (empty)          -> {r['status']}")

        # Destructive probe last, and only on the throwaway empty artist.
        before = artist_exists(d, VICTIM)
        d.go(f"/ui/artists/{VICTIM}")
        r = post(d, f"/ui/artists/{VICTIM}/delete", {}, csrf_header=False)
        after = artist_exists(d, VICTIM)
        print(f"  POST /ui/artists/{VICTIM}/delete       -> {r['status']}"
              f"   artist page before={before} after={after}"
              f"   {'*** DELETED BY ' + role.upper() + ' ***' if before == 200 and after == 404 else ''}")
        rep = d.report(role)
        if rep:
            print(rep)


for role in ("user", "downloader", "admin"):
    try:
        probe(role)
    except Exception as exc:
        print(f"  probe({role}) FAILED {type(exc).__name__}: {exc}")
