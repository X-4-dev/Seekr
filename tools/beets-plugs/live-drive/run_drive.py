"""One live-drive run: a fresh copy of the corpus imported with the music server's
beets config (local paths), as variant A (the plugins deployed before
2026-10-09), B (deployed 2026-10-09: fastsources, discogsfallback, the Discogs
lanes), C (B + fastart) or a variant of those (see main).

    python run_drive.py <drive_dir> <run_name> A|B|Bnoguard|Bdead|C|Cprev|Cdead

drive_dir holds data/master (the corpus). The run gets data/<run_name>/ with its
own import copy, library, BEETSDIR, beettiming file and logs.
"""
import os
import shutil
import subprocess
import sys
import time

import yaml

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")).replace("\\", "/")
SERVER_CONFIG = f"{REPO}/tools/beets-plugs/music-server-beets-config.yml"
PYTHON = f"{REPO}/.venv/Scripts/python.exe"
TEST_UA = "seekr-test/2.0"  # never prod's identity, never an email
NEW_PLUGINS = ("fastsources", "discogsfallback")
# fetchart as deployed before fastart (2026-10-10). store_source is kept on in
# every variant: it only records the source, so runs can be compared.
OLD_FETCHART_SOURCES = ["itunes", "lastfm", "spotify", "coverart"]
PREV_FASTART_SOURCES = [{"coverart": "release"}, "cover_art_url", "itunes", "lastfm",
                        "spotify", {"coverart": "releasegroup"}]


def posix(p):
    return os.path.abspath(p).replace("\\", "/")


def main(drive, run, variant):
    root = os.path.join(drive, "data", run)
    if os.path.exists(root):
        raise SystemExit(f"{root} exists; pick a new run name")
    imp = os.path.join(root, "import")
    shutil.copytree(os.path.join(drive, "data", "master"), imp,
                    ignore=shutil.ignore_patterns("manifest.json"))
    beetsdir = os.path.join(root, "beetsdir")
    for d in (beetsdir, os.path.join(root, "music"), os.path.join(root, "discarded")):
        os.makedirs(d)

    with open(SERVER_CONFIG, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    cfg["directory"] = posix(os.path.join(root, "music"))
    cfg["library"] = posix(os.path.join(root, "library.db"))
    cfg["pluginpath"] = [posix(f"{REPO}/tools/beets-plugs")]
    cfg["beettiming"] = {"path": posix(os.path.join(root, "beettiming.jsonl"))}
    cfg["import"]["log"] = posix(os.path.join(root, "import.log"))
    cfg["discard_weak"].update({
        "sources": [posix(imp)],
        "dest": posix(os.path.join(root, "discarded")),
        "log": posix(os.path.join(root, "discarded.log")),
    })
    for key in ("log_file", "error_log", "skip_file"):
        cfg["lyrics"][key] = posix(os.path.join(root, f"lyrics-{key}.txt"))
    cfg["lyrics"]["genius_api_keys_file"] = posix(os.path.join(root, "no-genius-keys.txt"))

    plugins = cfg["plugins"].split()
    cfg["fetchart"]["store_source"] = True
    if not variant.startswith("C"):
        # Before fastart: its plugin, sources order and maxwidth go, and
        # fetchart's checks are as deployed (`midwidth` typo: no minimum; 10px).
        plugins = [p for p in plugins if p != "fastart"]
        cfg["plugins"] = " ".join(plugins)
        cfg["fetchart"]["sources"] = OLD_FETCHART_SOURCES
        cfg["fetchart"].pop("maxwidth", None)
        cfg["fetchart"].pop("minwidth", None)
        cfg["fetchart"]["enforce_ratio"] = "10px"
    if variant == "Cprev":
        # fastart as first built (2026-10-10 morning): its own sources list off,
        # fetchart's six, 10px, no minimum.
        cfg["fetchart"]["sources"] = PREV_FASTART_SOURCES
        cfg["fetchart"].pop("minwidth", None)
        cfg["fetchart"]["enforce_ratio"] = "10px"
        cfg["fastart"].pop("sources", None)
        cfg["fastart"]["itunes_max_storefronts"] = 1
        variant = "C"
    if variant == "A":
        # As deployed today: no new plugins, MusicBrainz at 4/s, Discogs paced
        # from this host's IP only.
        cfg["plugins"] = " ".join(p for p in plugins if p not in NEW_PLUGINS)
        cfg["musicbrainz"]["ratelimit"] = 4
        cfg["discogspacer"] = {"user_agent": TEST_UA}
    elif variant == "B":
        cfg["discogspacer"]["user_agent"] = TEST_UA
    elif variant == "Bnoguard":
        # B without importguard, to show importguard changes no result.
        cfg["discogspacer"]["user_agent"] = TEST_UA
        cfg["plugins"] = " ".join(p for p in plugins if p != "importguard")
    elif variant == "Bdead":
        # The rotator down: nothing listens there.
        cfg["discogspacer"]["user_agent"] = TEST_UA
        cfg["discogspacer"]["proxy"] = "http://127.0.0.1:9"
    elif variant == "C":
        cfg["discogspacer"]["user_agent"] = TEST_UA
    elif variant == "Cdead":
        # The rotator down for Discogs and iTunes alike.
        cfg["discogspacer"]["user_agent"] = TEST_UA
        cfg["discogspacer"]["proxy"] = "http://127.0.0.1:9"
        cfg["fastart"]["itunes_proxy"] = "http://127.0.0.1:9"
    else:
        raise SystemExit("variant is A, B, Bnoguard, Bdead, C, Cprev or Cdead")
    with open(os.path.join(beetsdir, "config.yaml"), "w", encoding="utf-8") as fh:
        yaml.safe_dump(cfg, fh, allow_unicode=True, sort_keys=False)

    env = {**os.environ, "BEETSDIR": beetsdir, "PYTHONUTF8": "1"}
    t0 = time.time()
    with open(os.path.join(root, "beet-stdout.log"), "w", encoding="utf-8") as out, \
            open(os.path.join(root, "beet-stderr.log"), "w", encoding="utf-8") as err:
        cmd = [PYTHON, "-m", "beets", "-v", "import", "-q", imp]
        kill_after = int(os.environ.get("KILL_AFTER_LOOKUPS", "0"))
        timing = os.path.join(root, "beettiming.jsonl")
        if kill_after:
            # Hard-kill mid-run, then run again as autotag.sh would.
            proc = subprocess.Popen(cmd, env=env, stdout=out, stderr=err,
                                    stdin=subprocess.DEVNULL)
            done = 0
            while proc.poll() is None:
                if os.path.exists(timing):
                    with open(timing, encoding="utf-8") as fh:
                        done = sum(os.environ.get('KILL_PATTERN', '"name": "lookup"') in line for line in fh)
                if done >= kill_after:
                    proc.kill()
                    break
                time.sleep(0.2)
            proc.wait()
            print(f"killed after {done} lookups, rc {proc.returncode}")
            if os.environ.get("KILL_REPAIR"):
                # As autotag.sh does before every run (importguard).
                repair = subprocess.run(
                    [PYTHON, "-m", "beets", "importcheck", "--repair", "--inbox", imp],
                    env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
                print(f"importcheck --repair rc {repair.returncode}: "
                      f"{(repair.stdout + repair.stderr).strip()[-400:]}")
                err.write("\n===== IMPORTCHECK --repair =====\n" + repair.stdout + repair.stderr)
            err.write("\n===== RESUMED RUN =====\n")
            err.flush()
        rc = subprocess.run(cmd, env=env, stdout=out, stderr=err, stdin=subprocess.DEVNULL,
                            timeout=3 * 3600).returncode
    secs = time.time() - t0
    with open(os.path.join(root, "run.txt"), "w", encoding="utf-8") as fh:
        fh.write(f"variant={variant} rc={rc} secs={secs:.1f}\n")
    print(f"{run}: variant {variant}, rc {rc}, {secs:.0f}s")


if __name__ == "__main__":
    main(*sys.argv[1:4])
