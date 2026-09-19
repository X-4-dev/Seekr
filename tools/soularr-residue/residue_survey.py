"""Read-only survey of a Soularr stack's download residue. Deletes nothing.

Run inside the soularr container:
    sudo docker exec -i soularr python3 - < residue_survey.py
"""
import configparser, json, os, re, time

AUDIO = {"flac", "mp3", "m4a", "aac", "alac", "ogg", "oga", "opus", "wav",
         "wma", "ape", "wv", "aiff", "aif", "mpc", "dsf"}
TICKS = re.compile(r"_\d{17,19}\.[^.]+$")
NOW = time.time()
DAY = 86400

cfg = configparser.ConfigParser(interpolation=None, strict=False)
cfg.read("/data/config.ini")
dl = cfg.get("Slskd", "download_dir", fallback="/downloads")
inc = cfg.get("Slskd", "incomplete_dir", fallback="").strip()
print(f"download_dir={dl!r} incomplete_dir={inc!r}")
for k in ("reap_interval", "reap_min_age"):
    print(f"[Maintenance] {k} = {cfg.get('Maintenance', k, fallback='(default)')}")
print(f"[Import] use_beets = {cfg.get('Import', 'use_beets', fallback='?')}")


def walk(path):
    """(bytes, files, audio_files, top_level_audio, newest_mtime, ticks_files)"""
    b = n = a = top = tk = 0
    newest = 0.0
    try:
        newest = os.lstat(path).st_mtime
    except OSError:
        pass
    for root, dirs, files in os.walk(path):
        for f in files:
            p = os.path.join(root, f)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            b += st.st_size; n += 1
            newest = max(newest, st.st_mtime)
            if f.rsplit(".", 1)[-1].lower() in AUDIO:
                a += 1
                if root == path:
                    top += 1
            if TICKS.search(f):
                tk += 1
    return b, n, a, top, newest, tk


def gb(x): return f"{x / 1e9:6.2f}GB"
def age(t): return f"{(NOW - t) / DAY:5.1f}d" if t else "   ?d"


gl = {}
for cand in ("/data/grab_list.json", "/data/var/grab_list.json"):
    if os.path.exists(cand):
        with open(cand) as fh:
            gl = json.load(fh)
        print(f"grab_list: {cand} ({len(gl)} entries)")
        break
else:
    print("grab_list: NOT FOUND")

claimed_leaf = {}
states = {}
for aid, e in gl.items():
    states[str(aid)] = e.get("import_state") or "downloading"
    for f in e.get("files") or []:
        leaf = (f.get("file_dir") or "").split("\\")[-1]
        if leaf:
            claimed_leaf[leaf] = aid

# ---- download dir top level
print("\n=== download dir (excluding .staging) ===")
buckets = {}
rows = []
for name in sorted(os.listdir(dl)):
    if name == ".staging":
        continue
    p = os.path.join(dl, name)
    b, n, a, top, newest, tk = walk(p) if os.path.isdir(p) else (
        os.path.getsize(p), 1, 0, 0, os.path.getmtime(p), 0)
    old = (NOW - newest) > DAY
    if name in claimed_leaf:
        kind = f"claimed({states.get(str(claimed_leaf[name]))})"
    elif a == 0:
        kind = "no-audio"
    elif top == 0:
        kind = "audio-only-nested"
    else:
        kind = "unclaimed-audio"
    kind += ">24h" if old else "<24h"
    s = buckets.setdefault(kind, [0, 0]); s[0] += 1; s[1] += b
    rows.append((b, kind, name, n, a, tk, newest))
for k, (c, b) in sorted(buckets.items(), key=lambda kv: -kv[1][1]):
    print(f"  {k:40s} {c:5d} entries {gb(b)}")
print("  largest 25:")
for b, kind, name, n, a, tk, newest in sorted(rows, reverse=True)[:25]:
    print(f"   {gb(b)} {age(newest)} {kind:34s} files={n:3d} audio={a:3d} "
          f"ticks={tk:2d} {name[:70]}")

# ---- .staging
print("\n=== .staging ===")
st_root = os.path.join(dl, ".staging")
buckets, rows = {}, []
for name in sorted(os.listdir(st_root)) if os.path.isdir(st_root) else []:
    p = os.path.join(st_root, name)
    b, n, a, top, newest, tk = walk(p)
    kind = (f"journal({states[name]})" if name in states else "UNCLAIMED") + \
           ("+audio" if a else "-noaudio") + (">24h" if NOW - newest > DAY else "<24h")
    s = buckets.setdefault(kind, [0, 0]); s[0] += 1; s[1] += b
    rows.append((b, kind, name, n, a, newest))
for k, (c, b) in sorted(buckets.items(), key=lambda kv: -kv[1][1]):
    print(f"  {k:40s} {c:5d} dirs {gb(b)}")
print("  largest 25:")
for b, kind, name, n, a, newest in sorted(rows, reverse=True)[:25]:
    title = ""
    e = gl.get(name)
    if e:
        title = f"{e.get('artist')} - {e.get('title')}"
    print(f"   {gb(b)} {age(newest)} {kind:34s} files={n:3d} audio={a:3d} {name} {title[:50]}")

# ---- incomplete
print("\n=== incomplete dir ===")
if not inc or not os.path.isdir(inc):
    print(f"  NOT VISIBLE inside the container ({inc!r}) -- the reaper cannot see it.")
else:
    b, n, a, top, newest, tk = walk(inc)
    old_b = old_n = 0
    for root, _, files in os.walk(inc):
        for f in files:
            try:
                st = os.lstat(os.path.join(root, f))
            except OSError:
                continue
            if NOW - st.st_mtime > DAY:
                old_b += st.st_size; old_n += 1
    print(f"  total {gb(b)} in {n} files; untouched >24h: {gb(old_b)} in {old_n} files")
