"""The player's pure queue logic (static/player-queue.js), run in system Edge.

No server, no scratch instance, no audio: the file is injected into a blank
page from disk and each case is one JavaScript expression compared against
its expected value. This is the unit-test layer the route suite cannot give
player.js, because pytest does not execute JavaScript.

    ./.venv/Scripts/python.exe test-environment/e2e-harness/test_player_queue_logic.py

Fixtures are spelled as album-id strings: mk('1,1,2a') is two manual
entries from album 1 and one auto-continue entry from album 2 (the `a`
suffix). ids(q) spells a queue back the same way, so an expected value
reads like the input.
"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

SRC = Path(__file__).resolve().parents[2] / "static" / "player-queue.js"

HELPERS = """() => {
  window.Q = window.seekrQueue;
  window.mk = (spec) => spec.split(',').filter(Boolean).map((s, i) => ({
    albumId: parseInt(s, 10), path: 't' + i, album: 'A' + parseInt(s, 10),
    auto: /a$/.test(s)}));
  window.ids = (q) => q.map(t => t.albumId + (t.auto ? 'a' : '')).join(',');
}"""

CASES = [
    # nextIndex
    ("nextIndex: mid-queue steps on", "Q.nextIndex(mk('1,1,1'), 0, 'off')", 1),
    ("nextIndex: last entry, loop off", "Q.nextIndex(mk('1,1,1'), 2, 'off')", None),
    ("nextIndex: last entry, loop track", "Q.nextIndex(mk('1,1,1'), 2, 'track')", None),
    ("nextIndex: last entry, loop queue wraps", "Q.nextIndex(mk('1,1,1'), 2, 'queue')", 0),
    ("nextIndex: empty queue", "Q.nextIndex([], -1, 'queue')", None),
    ("nextIndex: after onError dropped entry 0", "Q.nextIndex(mk('1,1'), -1, 'off')", 0),
    # nextLoop
    ("nextLoop: off -> queue", "Q.nextLoop('off')", "queue"),
    ("nextLoop: queue -> track", "Q.nextLoop('queue')", "track"),
    ("nextLoop: track -> off", "Q.nextLoop('track')", "off"),
    ("nextLoop: garbage -> off", "Q.nextLoop('bogus')", "off"),
    # dropUnplayedAuto
    ("drop: unplayed auto entries go", "ids(Q.dropUnplayedAuto(mk('1,1,2a,2a'), 1))", "1,1"),
    ("drop: the playing auto entry stays", "ids(Q.dropUnplayedAuto(mk('1,2a,2a'), 1))", "1,2a"),
    ("drop: played auto entries stay", "ids(Q.dropUnplayedAuto(mk('2a,2a,1'), 2))", "2a,2a,1"),
    ("drop: manual entries after index stay", "ids(Q.dropUnplayedAuto(mk('1,2a,3'), 0))", "1,3"),
    ("drop: input not mutated",
     "(() => { const q = mk('1,2a'); Q.dropUnplayedAuto(q, 0); return q.length; })()", 2),
    # insertAfter
    ("insertAfter: after the current entry", "ids(Q.insertAfter(mk('1,1,1'), 0, mk('5,5')))", "1,5,5,1,1"),
    ("insertAfter: after the last entry", "ids(Q.insertAfter(mk('1,1,1'), 2, mk('5,5')))", "1,1,1,5,5"),
    ("insertAfter: into an empty queue", "ids(Q.insertAfter([], -1, mk('5,5')))", "5,5"),
    # makeRoom: bound the queue BEFORE adding, so it can never pass the
    # server's 2000-entry limit (a longer queue was refused on every save,
    # silently -- review finding, 2026-09-24).
    ("makeRoom: plenty of room drops nothing, fits everything",
     "(() => { const r = Q.makeRoom(mk('1'), 0, 'off', 2, 4); return ids(r.queue) + '|' + r.index + '|' + r.fits; })()",
     "1|0|2"),
    ("makeRoom: drops played entries from the front to make room",
     "(() => { const r = Q.makeRoom(mk('1,2,3'), 2, 'off', 2, 4); return ids(r.queue) + '|' + r.index + '|' + r.fits; })()",
     "2,3|1|2"),
    ("makeRoom: never drops the playing entry, so fewer fit",
     "(() => { const r = Q.makeRoom(mk('1,2,3'), 0, 'off', 5, 4); return ids(r.queue) + '|' + r.index + '|' + r.fits; })()",
     "1,2,3|0|1"),
    ("makeRoom: loop queue keeps its history, so fewer fit",
     "(() => { const r = Q.makeRoom(mk('1,2,3'), 2, 'queue', 5, 4); return ids(r.queue) + '|' + r.index + '|' + r.fits; })()",
     "1,2,3|2|1"),
    ("makeRoom: a full queue fits nothing",
     "(() => { const r = Q.makeRoom(mk('1,2,3,4'), 0, 'off', 2, 4); return r.queue.length + '|' + r.fits; })()",
     "4|0"),
    ("makeRoom: input not mutated",
     "(() => { const q = mk('1,2,3'); Q.makeRoom(q, 2, 'off', 2, 4); return q.length; })()", 3),
    ("makeRoom: default cap is 2000", "Q.MAX_QUEUE", 2000),
    # recentAlbumIds / lastAlbumId
    ("recentAlbumIds: distinct, most recent first", "Q.recentAlbumIds(mk('1,2,2,3,1'))", [1, 3, 2]),
    ("recentAlbumIds: capped", "Q.recentAlbumIds(mk('1,2,3'), 2)", [3, 2]),
    ("lastAlbumId: the tail's album", "Q.lastAlbumId(mk('1,2'))", 2),
    ("lastAlbumId: empty queue", "Q.lastAlbumId([])", None),
    # fromV1
    ("fromV1: nothing saved", "Q.fromV1(null)", None),
    ("fromV1: empty queue", "Q.fromV1({queue: []})", None),
    ("fromV1: converts and clamps",
     "(() => { const r = Q.fromV1({queue: mk('1,2a'), index: 5, positionS: 12.5});"
     " return [r.state.v, r.state.index, r.state.loop, r.state.closed, ids(r.state.queue), r.positionS]; })()",
     [1, 1, "off", False, "1,2", 12.5]),
    ("fromV1: drops malformed entries",
     "ids(Q.fromV1({queue: [{albumId: 'x', path: 'p'}, {albumId: 3, path: ''},"
     " {albumId: 4, path: 'ok'}]}).state.queue)",
     "4"),
    ("fromV1: a junk position becomes 0",
     "Q.fromV1({queue: mk('1'), positionS: 'soon'}).positionS", 0),
    # describe
    ("describe: one album, several tracks", "Q.describe(mk('1,1'), 'add')", "Added A1, 2 tracks"),
    ("describe: one track is singular", "Q.describe(mk('1'), 'add')", "Added A1, 1 track"),
    ("describe: several albums", "Q.describe(mk('1,2,2'), 'add')", "Added 3 tracks"),
    ("describe: play next, one album", "Q.describe(mk('1,1'), 'next')", "Playing A1 next"),
    ("describe: play next, several albums", "Q.describe(mk('1,2'), 'next')", "Playing 2 tracks next"),
]


def main() -> int:
    failed = 0
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True)
        page = browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.set_content("<!doctype html><title>player-queue</title>")
        try:
            page.add_script_tag(path=str(SRC))
        except Exception as e:                            # noqa: BLE001
            errors.append(str(e))
        if errors or not page.evaluate("() => !!window.seekrQueue"):
            print(f"  [FAIL] {SRC.name} did not load: {errors}")
            browser.close()
            return 1
        page.evaluate(HELPERS)
        for name, expr, want in CASES:
            try:
                got = page.evaluate(f"() => {expr}")
            except Exception as e:                        # noqa: BLE001
                got = f"<threw {e}>"
            ok = got == want
            failed += not ok
            print(f"  [{'PASS' if ok else 'FAIL'}] {name}"
                  + ("" if ok else f"  -- want {want!r}, got {got!r}"))
        browser.close()
    print(f"\n{len(CASES) - failed}/{len(CASES)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
