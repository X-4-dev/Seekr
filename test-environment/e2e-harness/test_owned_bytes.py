"""Handoff item 5.3: the owned-album byte paths, now testable.

They were blocked while the seekr service had no view of media/completed, so no
imported album could ever become owned. With SEEKR_MUSIC_ROOT=/music wired up
and a scan run, these are live:

  GET /ui/albums/{id}/tracks            track listing partial
  GET /ui/albums/{id}/stream            audition audio, incl. HTTP Range -> 206
  GET /ui/albums/{id}/download/preview  size modal
  GET /ui/albums/{id}/download          per-album ZIP
  GET /ui/artists/{id}/download         discography ZIP

plus download_log accounting for the byte-serving ones.
"""
import sys
sys.path.insert(0, "/tmp")
from drive import Drive

ALBUM = int(sys.argv[1]) if len(sys.argv) > 1 else 978301   # Radiohead OK Computer
ARTIST = int(sys.argv[2]) if len(sys.argv) > 2 else 0


def fetch(d, path, headers=None, cap=0):
    """GET `path` and count the bytes. `cap` (>0) stops reading after that many
    bytes and reports `capped` -- a discography ZIP is hundreds of MB and
    buffering it into the page is what makes fetch() fail outright."""
    return d.page.evaluate(
        """async ([p, h, cap]) => {
            const r = await fetch(p, {headers: h || {}});
            const meta = {status: r.status,
                          ctype: r.headers.get('content-type'),
                          crange: r.headers.get('content-range'),
                          cdisp: r.headers.get('content-disposition'),
                          accept: r.headers.get('accept-ranges'),
                          capped: false};
            if (!r.body) { meta.len = 0; return meta; }
            const reader = r.body.getReader();
            let n = 0;
            while (true) {
                const {done, value} = await reader.read();
                if (done) break;
                n += value.byteLength;
                if (cap && n >= cap) { meta.capped = true; await reader.cancel(); break; }
            }
            meta.len = n;
            return meta;
        }""", [path, headers, cap])


def log_count(d):
    return d.page.evaluate(
        """async () => {
            const r = await fetch('/ui/download-log');
            const t = await r.text();
            return (t.match(/<tr/g) || []).length;
        }""")


def probe(role):
    print(f"\n===== role={role}")
    with Drive(role) as d:
        d.go(f"/ui/artists/{ARTIST}" if ARTIST else "/ui")
        before = log_count(d) if role == "admin" else None

        r = fetch(d, f"/ui/albums/{ALBUM}/tracks")
        print(f"  tracks partial          -> {r['status']} {r['len']}B")

        r = fetch(d, f"/ui/albums/{ALBUM}/download/preview")
        print(f"  download size modal     -> {r['status']} {r['len']}B")

        # Full stream, then the same with a Range header. `index`, not `track`.
        full = fetch(d, f"/ui/albums/{ALBUM}/stream?index=0")
        print(f"  stream (full)           -> {full['status']} {full['len']}B "
              f"ctype={full['ctype']} accept-ranges={full['accept']}")
        part = fetch(d, f"/ui/albums/{ALBUM}/stream?index=0",
                     {"Range": "bytes=100000-200000"})
        ok = part["status"] == 206 and part["len"] == 100001
        print(f"  stream (Range 100k-200k)-> {part['status']} {part['len']}B "
              f"content-range={part['crange']}  "
              f"{'OK' if ok else '*** expected 206 / 100001 bytes ***'}")

        r = fetch(d, f"/ui/albums/{ALBUM}/download", cap=64 * 1024 * 1024)
        zip_ok = r["status"] == 200 and r["len"] > 1_000_000
        print(f"  album ZIP               -> {r['status']} {r['len']}B"
              f"{' (capped)' if r['capped'] else ''} ctype={r['ctype']}  "
              f"{'OK' if zip_ok else '*** suspect ***'}")
        print(f"      content-disposition: {r['cdisp']}")

        r = fetch(d, f"/ui/albums/{ALBUM}/download/track/preview?index=0")
        print(f"  track download preview  -> {r['status']} {r['len']}B")

        if ARTIST:
            r = fetch(d, f"/ui/artists/{ARTIST}/download", cap=64 * 1024 * 1024)
            print(f"  discography ZIP         -> {r['status']} {r['len']}B"
                  f"{' (capped)' if r['capped'] else ''}")

        if role == "admin":
            after = log_count(d)
            print(f"  download-log rows: {before} -> {after}  "
                  f"{'(recorded)' if after > before else '*** NOTHING RECORDED ***'}")
        rep = d.report(role)
        if rep:
            print(rep)


for role in ("admin", "downloader"):
    try:
        probe(role)
    except Exception as exc:
        print(f"  role={role} FAILED {type(exc).__name__}: {exc}")
