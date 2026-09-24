/* Pure queue logic for the global player: no DOM, no network, no storage.
 *
 * Split out of player.js so it can be exercised in a bare page by
 * test-environment/e2e-harness/test_player_queue_logic.py -- the route
 * suite cannot execute JavaScript, and player.js cannot run without the
 * player's markup. Every function takes plain values, returns new ones,
 * and never mutates its arguments.
 *
 * A queue entry is {albumId, path, title, artist, album, durationS, artUrl,
 * auto}. `auto` marks tracks auto-continue appended (spec 2026-09-24 §5.4):
 * they are speculative, and the first thing a user enqueue does is drop the
 * ones that have not started.
 */
(function (root) {
  "use strict";

  // Spec §4.6: the seed route's `limit` ceiling, and the most the server
  // accepts in one saved state.
  var MAX_QUEUE = 2000;
  // Spec §2.3: a URL-length bound on seed=next's `exclude`, not a musical one.
  var EXCLUDE_MAX = 50;
  var LOOPS = ["off", "queue", "track"];

  // The index that plays after `index`, or null for "nothing queued after
  // this" -- which the player answers with auto-continue or a stop. Only
  // loop-queue wraps. Loop-track repeats through audio.loop and never asks;
  // a manual Next in that mode moves on exactly as with loop off.
  function nextIndex(queue, index, loop) {
    if (!queue.length) return null;
    if (index + 1 < queue.length) return index + 1;
    return loop === "queue" ? 0 : null;
  }

  function nextLoop(loop) {
    return LOOPS[(LOOPS.indexOf(loop) + 1) % LOOPS.length];
  }

  // Remove auto-continue entries that have not started. The playing entry
  // and everything before it stay, whatever their flag.
  function dropUnplayedAuto(queue, index) {
    return queue.filter(function (t, i) { return i <= index || !t.auto; });
  }

  // `tracks` straight after the entry at `index` (-1 = an empty queue).
  function insertAfter(queue, index, tracks) {
    var at = index + 1;
    return queue.slice(0, at).concat(tracks, queue.slice(at));
  }

  // Make room for `n` more entries BEFORE adding them, so the queue can
  // never pass MAX_QUEUE -- the most the server accepts. Trimming after the
  // add could leave it over the limit (only PLAYED entries may go), and an
  // over-limit queue was refused on every save, silently.
  //
  // Drops played entries from the front -- never the playing one, never
  // anything after it; loop-queue drops nothing, because there the history
  // is the loop. Returns {queue, index, fits}: how many of the `n` the
  // caller may add.
  function makeRoom(queue, index, loop, n, max) {
    max = max || MAX_QUEUE;
    var drop = 0;
    if (loop !== "queue") {
      drop = Math.min(Math.max(0, queue.length + n - max), Math.max(0, index));
    }
    var kept = queue.slice(drop);
    return {queue: kept, index: index - drop,
            fits: Math.max(0, Math.min(n, max - kept.length))};
  }

  // Distinct album ids, most recent first -- seed=next's `exclude`.
  function recentAlbumIds(queue, n) {
    n = n || EXCLUDE_MAX;
    var out = [];
    var seen = {};
    for (var i = queue.length - 1; i >= 0 && out.length < n; i--) {
      var id = queue[i].albumId;
      if (!seen[id]) { seen[id] = true; out.push(id); }
    }
    return out;
  }

  // Auto-continue anchors on the queue's LAST album, not the playing one
  // (spec §5.4): after the user queues B behind A, what comes next is a
  // question about B.
  function lastAlbumId(queue) {
    return queue.length ? queue[queue.length - 1].albumId : null;
  }

  function validEntry(t) {
    return !!t && typeof t.albumId === "number" && isFinite(t.albumId) &&
      typeof t.path === "string" && t.path !== "";
  }

  // v1 kept {queue, index, positionS, volume} in sessionStorage. Convert it
  // to a v1 server state, or null when there is nothing worth uploading.
  function fromV1(saved) {
    if (!saved || !Array.isArray(saved.queue)) return null;
    var queue = saved.queue.filter(validEntry).map(function (t) {
      return Object.assign({}, t, {auto: false});
    });
    if (!queue.length) return null;
    var index = Math.max(0, Math.min(Number(saved.index) || 0,
                                     queue.length - 1));
    var pos = Number(saved.positionS);
    return {
      state: {v: 1, queue: queue, index: index, loop: "off", closed: false},
      positionS: isFinite(pos) && pos > 0 ? pos : 0,
    };
  }

  // The confirmation an enqueue shows (spec §5.3). verb: "add" | "next".
  function describe(tracks, verb) {
    var albums = [];
    var seen = {};
    tracks.forEach(function (t) {
      if (!seen[t.albumId]) { seen[t.albumId] = true; albums.push(t.album); }
    });
    var n = tracks.length;
    var count = n + (n === 1 ? " track" : " tracks");
    if (albums.length === 1 && albums[0]) {
      return verb === "next" ? "Playing " + albums[0] + " next"
                             : "Added " + albums[0] + ", " + count;
    }
    return verb === "next" ? "Playing " + count + " next" : "Added " + count;
  }

  root.seekrQueue = {
    MAX_QUEUE: MAX_QUEUE,
    nextIndex: nextIndex,
    nextLoop: nextLoop,
    dropUnplayedAuto: dropUnplayedAuto,
    insertAfter: insertAfter,
    makeRoom: makeRoom,
    recentAlbumIds: recentAlbumIds,
    lastAlbumId: lastAlbumId,
    fromV1: fromV1,
    describe: describe,
  };
})(window);
