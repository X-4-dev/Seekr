/* The global player.
 *
 * Lives outside <main>, so neither an htmx swap nor a boosted navigation
 * can reach it. Nothing here is re-parsed when the page content changes,
 * which is why every listener below is registered exactly once.
 *
 * The queue is per-user state on the server (m044 player_state, spec
 * 2026-09-24 §4): loaded once per full page load, saved on every change,
 * with the playing position sent separately on a heartbeat. Pure queue
 * logic lives in player-queue.js (window.seekrQueue), loaded first.
 *
 * Queue entries are {albumId, path, title, artist, album, durationS,
 * artUrl, auto}. Selection is ALWAYS by path, never by an index into a listing:
 * a re-scan renumbers listings, and a queue outlives the page that built
 * it.
 */
(function () {
  "use strict";

  var Q = window.seekrQueue;

  // Per-browser preference, like MODE_KEY below.
  var VOLUME_KEY = "seekr.player.volume";
  // Where v1 kept the whole queue. Read once, uploaded if the server has
  // nothing, then deleted -- see restore().
  var V1_KEY = "seekr.player";

  // Prefetch only once the current track is well under way. Both are
  // placeholders pending one measurement over the tailnet (spec 13 Q1) --
  // tune one, not both.
  var PREFETCH_AFTER_S = 60;
  var PREFETCH_AFTER_FRAC = 0.75;
  // A burst of changes -- an auto-continue append landing with a track
  // change -- is one save, not three.
  var SAVE_DEBOUNCE_MS = 500;
  // How often the playing position reaches the server (spec §9 Q1: start
  // here, measure).
  var POSITION_EVERY_MS = 15000;
  // Browsers cap a keepalive request body at 64 KiB (all in-flight
  // keepalive bodies combined); stay under it.
  var KEEPALIVE_MAX_BYTES = 60000;
  // How long the saved-queue load may take before it counts as failed. An
  // enqueue waits on it (whenLoaded), so a load that never answers would
  // otherwise swallow every "Queue" click with no feedback.
  var LOAD_TIMEOUT_MS = 8000;
  // A queue save that has not answered by now is abandoned, so the
  // single-flight latch cannot wedge and silently stop persistence.
  var SAVE_TIMEOUT_MS = 10000;
  var NOTE_MS = 4000;
  var LOOP_LABEL = {off: "Loop: off", queue: "Loop: queue",
                    track: "Loop: track"};
  // Per-browser preference, deliberately NOT in any per-user state: a
  // window size that suits a desktop is wrong on a phone.
  var MODE_KEY = "seekr.player.mode";

  var el = {
    root: document.getElementById("player"),
    audio: document.getElementById("player-audio"),
    pre: document.getElementById("player-prefetch"),
    art: document.getElementById("player-art"),
    title: document.getElementById("player-title"),
    sub: document.getElementById("player-sub"),
    prev: document.getElementById("player-prev"),
    toggle: document.getElementById("player-toggle"),
    playIcon: document.getElementById("player-icon-play"),
    pauseIcon: document.getElementById("player-icon-pause"),
    next: document.getElementById("player-next"),
    loop: document.getElementById("player-loop"),
    loopIcon: document.getElementById("player-icon-loop"),
    loopOneIcon: document.getElementById("player-icon-loop-one"),
    seek: document.getElementById("player-seek"),
    elapsed: document.getElementById("player-elapsed"),
    duration: document.getElementById("player-duration"),
    volume: document.getElementById("player-volume"),
    queueToggle: document.getElementById("player-queue-toggle"),
    queueCount: document.getElementById("player-queue-count"),
    mode: document.getElementById("player-mode"),
    minimiseIcon: document.getElementById("player-icon-minimise"),
    expandIcon: document.getElementById("player-icon-expand"),
    close: document.getElementById("player-close"),
    queuePanel: document.getElementById("player-queue-panel"),
    clear: document.getElementById("player-clear"),
    clearConfirm: document.getElementById("player-clear-confirm"),
    clearCount: document.getElementById("player-clear-count"),
    clearYes: document.getElementById("player-clear-yes"),
    clearNo: document.getElementById("player-clear-no"),
    queue: document.getElementById("player-queue"),
    note: document.getElementById("player-note"),
    // In the topbar, not in #player: it is what brings a closed player
    // back, so it cannot live inside the thing it reveals. Added in
    // base.html by a later change; absent until then.
    reopen: document.getElementById("player-reopen"),
  };
  if (!el.root || !el.audio || !Q) return;

  var CSRF = readCsrf();

  var state = {queue: [], index: -1, loop: "off", closed: false, volume: 1};
  var prefetched = null;   // the src the hidden element is holding
  var prefetchedEntry = null;  // ...and the queue entry it is for
  var seeking = false;     // true while the user drags the seek bar
  var revision = 0;        // the server revision this tab last saved/loaded
  // False until the server state has loaded, or the user has acted. A
  // failed load must not be followed by a save: that would overwrite a
  // good queue with this tab's empty one.
  var canSave = false;
  var saveTimer = null;
  var saving = false;      // a queue save is in flight
  var saveAgain = false;   // ...and the queue changed while it was
  var savedQueue = null;   // JSON of the queue the server last accepted
  // restore() has settled (loaded or failed). Until then an enqueue or
  // play-next waits in whenLoaded rather than adding to an empty queue.
  var loaded = false;
  var whenLoaded = [];
  var loadFailed = false;  // ...and it failed or timed out
  var lastPositionAt = 0;
  var resumeAt = 0;        // where a closed or restored track picks up
  var pendingNext = null;  // the in-flight seed=next request
  var earlyTried = null;   // the queue tail an early next-album fetch ran for
  var noteTimer = null;
  // Bumped by every track change, close and clear. An async continuation
  // (auto-continue, the error probe) captures it and drops its answer if it
  // moved: whatever the user did in the meantime wins over a stale reply.
  // Without it, closing during a slow seed=next started the music again
  // behind the hidden player, and playing another album skipped its first
  // track.
  var generation = 0;

  function current() {
    return state.index >= 0 ? state.queue[state.index] : null;
  }

  function srcFor(t) {
    return "/ui/albums/" + t.albumId + "/stream?path=" +
      encodeURIComponent(t.path);
  }

  function mmss(seconds) {
    if (!isFinite(seconds) || seconds < 0) return "0:00";
    var s = Math.floor(seconds);
    return Math.floor(s / 60) + ":" + ("0" + (s % 60)).slice(-2);
  }

  // SVGElement has no .hidden property -- assigning one only makes an
  // expando -- so icons are shown and hidden through the attribute, which
  // app.css's `.player .icon[hidden]` rule gives its meaning.
  function showIcon(icon, on) {
    if (icon) icon.toggleAttribute("hidden", !on);
  }

  // --- persistence ---------------------------------------------------------
  // The queue is per-user state on the server (m044, spec 2026-09-24 §4):
  // loaded once per full page load -- a boosted navigation never re-runs
  // this file -- and saved on every change. The position travels separately
  // on a heartbeat.

  function readCsrf() {
    // base.html puts the session token on <body hx-headers> for htmx; the
    // player's own POSTs send the same header.
    try {
      var h = JSON.parse(document.body.getAttribute("hx-headers") || "{}");
      return h["X-CSRF-Token"] || "";
    } catch (e) { return ""; }
  }

  function jsonHeaders() {
    return {"Content-Type": "application/json", "X-CSRF-Token": CSRF};
  }

  function currentPosition() {
    // Before a track's metadata arrives, and while the player is closed,
    // currentTime is 0 -- the position that matters is the one we are
    // about to resume from.
    if (state.closed || el.audio.readyState === 0) return resumeAt;
    return el.audio.currentTime || 0;
  }

  function serverState() {
    return {v: 1, queue: state.queue, index: state.index, loop: state.loop,
            closed: state.closed};
  }

  function save() {
    if (!canSave) return;
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(flushSave, SAVE_DEBOUNCE_MS);
  }

  function saveBody() {
    return JSON.stringify({state: serverState(),
                           position_s: currentPosition()});
  }

  function flushSave(keepalive) {
    if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }
    if (!canSave) return;
    // One save in flight at a time. Two could reach the server out of
    // order -- the OLDER queue last, so it was the one kept -- and their
    // revisions came back out of order too. A change made meanwhile is
    // saved once this one settles. The unload flush cannot wait, and goes
    // regardless.
    var unload = keepalive === true;
    if (saving && !unload) { saveAgain = true; return; }
    // The unload flush carries the latest state, so nothing is left for a
    // follow-up -- and it neither takes nor releases the latch, which the
    // in-flight save it overtook still holds (a bfcache pagehide keeps the
    // page alive).
    if (unload) saveAgain = false;
    else saving = true;
    var queueJson = JSON.stringify(state.queue);
    var ctrl = !unload && typeof AbortController === "function"
      ? new AbortController() : null;
    var timer = ctrl ? setTimeout(function () { ctrl.abort(); },
                                  SAVE_TIMEOUT_MS) : null;
    fetch("/ui/player/state", {
      method: "POST",
      headers: jsonHeaders(),
      keepalive: unload,
      body: saveBody(),
      signal: ctrl ? ctrl.signal : undefined,
    }).then(function (r) {
      // A refused save (a 4xx, or a redirect to the sign-in page) used to
      // be swallowed: the queue stopped persisting and nothing said so.
      if (!r.ok || r.redirected) {
        note("Couldn't save your queue.");
        return null;
      }
      return r.json();
    })
      .then(function (d) {
        if (d && typeof d.revision === "number") {
          revision = d.revision;
          savedQueue = queueJson;
        }
      })
      .catch(function () { /* the next change saves again */ })
      .then(function () {
        if (timer) clearTimeout(timer);
        if (unload) return;
        saving = false;
        if (saveAgain) { saveAgain = false; flushSave(); }
      });
  }

  // The position only, against the revision it belongs to. The server
  // ignores it when another tab has saved a newer queue since, so an old
  // tab cannot write its track index into someone else's queue.
  function savePosition(keepalive) {
    if (!canSave || !revision || state.index < 0) return;
    lastPositionAt = Date.now();
    fetch("/ui/player/position", {
      method: "POST",
      headers: jsonHeaders(),
      keepalive: keepalive === true,
      body: JSON.stringify({revision: revision, index: state.index,
                            position_s: currentPosition()}),
    }).catch(function () { /* the next heartbeat tries again */ });
  }

  function readV1() {
    try { return JSON.parse(sessionStorage.getItem(V1_KEY) || "null"); }
    catch (e) { return null; }
  }

  function dropV1() {
    try { sessionStorage.removeItem(V1_KEY); } catch (e) { /* ignore */ }
  }

  function apply(s, positionS) {
    state.queue = s.queue;
    state.loop = s.loop || "off";
    state.closed = !!s.closed;
    el.audio.loop = state.loop === "track";
    state.index = Math.max(0, Math.min(s.index, state.queue.length - 1));
    resumeAt = positionS || 0;
    // A closed player loads nothing: a hidden element fetching audio on
    // every page load is transfer for nothing. Reopening loads it.
    if (state.closed) { render(); return; }
    // Loaded paused, at the saved offset. Browsers refuse programmatic
    // playback without a gesture anyway.
    load(state.index, {autoplay: false, seekTo: resumeAt, noSave: true});
  }

  function restore() {
    var ctrl = typeof AbortController === "function" ? new AbortController()
                                                      : null;
    var timer = ctrl ? setTimeout(function () { ctrl.abort(); },
                                  LOAD_TIMEOUT_MS) : null;
    fetch("/ui/player/state", {headers: {"Accept": "application/json"},
                               signal: ctrl ? ctrl.signal : undefined})
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (d) {
        canSave = true;
        // The user started something while this was in flight: what they
        // chose wins over what was saved.
        if (state.queue.length) { dropV1(); return; }
        revision = d.revision || 0;
        if (d.state && d.state.queue && d.state.queue.length) {
          dropV1();
          apply(d.state, d.position_s || 0);
          savedQueue = JSON.stringify(state.queue);
          return;
        }
        // One-time upgrade: a v1 queue in sessionStorage and nothing on
        // the server. Without this, every queue vanishes on deploy.
        var up = Q.fromV1(readV1());
        dropV1();
        if (up) {
          apply(up.state, up.positionS);
          flushSave();
        }
      })
      .catch(function () {
        loadFailed = true;
        note("Couldn't load your queue.");
      })
      .then(function () {
        if (timer) clearTimeout(timer);
        loaded = true;
        render();
        var waiting = whenLoaded.splice(0);
        if (loadFailed && waiting.length) {
          // These clicks were made before the user could know the load
          // would fail. Running them would save a new queue over the one
          // that could not be loaded -- spec §4.5's "a transient failure
          // overwrites a good queue", and a timeout is transient by
          // definition. Say so; the next click is an informed one.
          note("Couldn't load your queue — nothing was added. Try again.");
          return;
        }
        waiting.forEach(function (f) { f(); });
      });
  }

  function restoreVolume() {
    var v = 1;
    try {
      var raw = localStorage.getItem(VOLUME_KEY);
      if (raw !== null && isFinite(Number(raw))) v = Number(raw);
    } catch (e) { /* default */ }
    setVolume(v);
  }

  // --- rendering -----------------------------------------------------------

  function render() {
    var t = current();
    syncVisibility();
    if (el.reopen) el.reopen.hidden = !(state.closed && state.queue.length);
    el.queueCount.textContent = String(state.queue.length);
    renderLoop();
    if (!t) {
      el.title.textContent = "";
      el.sub.textContent = "";
      return;
    }
    el.title.textContent = t.title || t.path;
    el.sub.textContent = subline(t);
    // A background rather than an <img src>: see _player.html.
    var art = artCss(t);
    if (el.art.style.backgroundImage !== art) {
      el.art.style.backgroundImage = art;
    }
    var paused = el.audio.paused;
    el.toggle.setAttribute("aria-label", paused ? "Play" : "Pause");
    showIcon(el.playIcon, paused);
    showIcon(el.pauseIcon, !paused);
    markPlayingRow(t);
    renderQueue();
  }

  function renderLoop() {
    el.loop.setAttribute("aria-label", LOOP_LABEL[state.loop]);
    el.loop.setAttribute("aria-pressed", state.loop === "off" ? "false" : "true");
    el.loop.classList.toggle("on", state.loop !== "off");
    showIcon(el.loopIcon, state.loop !== "track");
    showIcon(el.loopOneIcon, state.loop === "track");
  }

  // The tracks panel used to mark its own playing row, because the player
  // lived inside it. It does not any more, so the marking is done from
  // here -- across whatever panels happen to be open.
  function markPlayingRow(t) {
    var rows = document.querySelectorAll(".listen-track");
    Array.prototype.forEach.call(rows, function (row) {
      var on = !!t && row.dataset.path === t.path &&
        String(row.dataset.albumId) === String(t.albumId);
      row.classList.toggle("playing", on);
    });
  }

  // The queue the rendered rows show. Every queue edit either assigns a new
  // array (concat, slice, filter, Q.insertAfter) or splices one out of it,
  // so the same array at the same length means only the playing entry
  // moved -- a track change -- and the rows need not be rebuilt: rebuilding
  // a 2,000-entry queue on every track change was a 70 ms long task. (Not a
  // path signature: an entry's path is only unique within its album.)
  var renderedQueue = null, renderedLength = -1;

  function renderQueue() {
    if (el.queuePanel.hidden) { renderedQueue = null; return; }
    if (state.queue === renderedQueue &&
        state.queue.length === renderedLength) {
      var was = el.queue.querySelector(".player__queue-item.on");
      var now = el.queue.children[state.index];
      if (was !== now) {
        if (was) was.classList.remove("on");
        if (now) now.classList.add("on");
      }
      return;
    }
    renderedQueue = state.queue;
    renderedLength = state.queue.length;
    el.queue.replaceChildren();
    state.queue.forEach(function (t, i) {
      var li = document.createElement("li");
      li.className = "player__queue-item" + (i === state.index ? " on" : "");
      // The whole row is the play button: art, then title, artist and album
      // side by side on one line, and the length. Separate spans, not one
      // "Artist · Album" string, so app.css can line the three up as
      // columns down the list. Spans, because a <button> may only hold
      // phrasing content. The art is a background for the same reason the
      // bar's is (see _player.html); rows out of view are skipped by
      // content-visibility, so their covers are not fetched until scrolled to.
      var play = document.createElement("button");
      play.type = "button";
      play.className = "link player__queue-play";
      play.dataset.index = String(i);
      // One line clips long names; the tooltip has them whole.
      play.title = [t.title || t.path, subline(t)].filter(Boolean).join(" — ");
      var art = span("player__queue-art");
      if (t.artUrl) art.style.backgroundImage = artCss(t);
      var text = span("player__queue-text");
      text.append(span("player__queue-title", t.title || t.path),
                  span("player__queue-artist muted", t.artist),
                  span("player__queue-album muted", t.album));
      var time = span("player__queue-time muted", queueTime(t));
      play.append(art, text, time);
      var drop = document.createElement("button");
      drop.type = "button";
      drop.className = "link player__queue-drop";
      drop.dataset.index = String(i);
      drop.setAttribute("aria-label", "Remove " + (t.title || t.path));
      drop.textContent = "×";
      li.append(play, drop);
      el.queue.appendChild(li);
    });
  }

  // Blank, not "0:00", for a length nobody knows yet.
  function queueTime(t) {
    return t.durationS > 0 ? mmss(t.durationS) : "";
  }

  // An entry's length, from the audio element that has just loaded it.
  // Queue rows take their length from the track index (m041), and an album
  // no --index-tracks scan has reached has none: its rows used to stay
  // blank for good. The browser learns the real length the moment it reads
  // a track's header -- the playing track, and the prefetched next one --
  // so the entry keeps it, the row shows it, and the saved queue carries it
  // from then on. Only a missing length is filled: the index's is not
  // second-guessed.
  function learnDuration(t, media) {
    var dur = media.duration;
    if (!t || t.durationS > 0 || !isFinite(dur) || dur <= 0) return;
    t.durationS = Math.round(dur);
    // The entry is edited in place, so renderQueue's same-array fast path
    // would never redraw its row: write the one cell here.
    var i = state.queue.indexOf(t);
    var row = i >= 0 && !el.queuePanel.hidden ? el.queue.children[i] : null;
    var cell = row && row.querySelector(".player__queue-time");
    if (cell) cell.textContent = queueTime(t);
    save();
  }

  // The bar's second line: artist · album.
  function subline(t) {
    return [t.artist, t.album].filter(Boolean).join(" · ");
  }

  function artCss(t) {
    return t.artUrl ? 'url("' + t.artUrl + '")' : "";
  }

  function span(className, text) {
    var s = document.createElement("span");
    s.className = className;
    if (text) s.textContent = text;
    return s;
  }

  function note(message) {
    el.note.textContent = message || "";
    el.note.hidden = !message;
    syncVisibility();
  }

  // Shown while there is a queue and the player is not closed -- or, with
  // no queue, while there is something to say. #player-note lives inside
  // #player, so "Couldn't load your queue." after a failed load, or
  // "Nothing playable there.", used to sit in a hidden element. With no
  // queue the bar shows the note alone (.player--note-only).
  function syncVisibility() {
    var empty = state.queue.length === 0;
    el.root.hidden = state.closed || (empty && el.note.hidden);
    el.root.classList.toggle("player--note-only", empty);
  }

  // A confirmation that clears itself. Only its own message: an error that
  // replaced it in the meantime stays on screen.
  function flash(message) {
    note(message);
    if (noteTimer) clearTimeout(noteTimer);
    noteTimer = setTimeout(function () {
      noteTimer = null;
      if (el.note.textContent === message) note("");
    }, NOTE_MS);
  }

  // --- window mode ---------------------------------------------------------

  function readMode() {
    try { return localStorage.getItem(MODE_KEY) === "mini" ? "mini" : "full"; }
    catch (e) { return "full"; }
  }

  function setMode(mode, persist) {
    var mini = mode === "mini";
    el.root.classList.toggle("player--mini", mini);
    el.mode.setAttribute("aria-label",
                         mini ? "Expand player" : "Minimise player");
    showIcon(el.minimiseIcon, !mini);
    showIcon(el.expandIcon, mini);
    if (mini) closeQueuePanel();
    if (persist) {
      try { localStorage.setItem(MODE_KEY, mode); } catch (e) { /* ignore */ }
    }
  }

  function closeQueuePanel() {
    el.queuePanel.hidden = true;
    el.queueToggle.setAttribute("aria-expanded", "false");
    showClearConfirm(false);
  }

  function showClearConfirm(on) {
    el.clear.hidden = on;
    el.clearConfirm.hidden = !on;
    if (on) el.clearCount.textContent = String(state.queue.length);
  }

  // --- playback ------------------------------------------------------------

  function load(i, opts) {
    opts = opts || {};
    if (i < 0 || i >= state.queue.length) return;
    generation += 1;
    state.index = i;
    var t = state.queue[i];
    abortPrefetch();
    note("");
    resumeAt = opts.seekTo || 0;
    el.audio.src = srcFor(t);
    if (opts.seekTo) {
      // currentTime only sticks once the browser knows the duration.
      el.audio.addEventListener("loadedmetadata", function once() {
        el.audio.removeEventListener("loadedmetadata", once);
        try { el.audio.currentTime = opts.seekTo; } catch (e) { /* ignore */ }
      });
    }
    if (opts.autoplay !== false) {
      var p = el.audio.play();
      if (p && p.catch) p.catch(function () { /* gesture required */ });
    }
    updateMediaSession(t);
    render();
    if (!opts.noSave) save();
  }

  // Manual Next, Media Session nexttrack, and the natural end of a track
  // (loop-track never gets an `ended`: audio.loop repeats it).
  function next() {
    var i = Q.nextIndex(state.queue, state.index, state.loop);
    if (i !== null) { load(i); return; }
    continueQueue();
  }

  // Frees room for `n` more entries (Q.makeRoom) and returns how many fit.
  // Called BEFORE adding, so the queue never passes the server's limit.
  function makeRoom(n) {
    var r = Q.makeRoom(state.queue, state.index, state.loop, n);
    state.queue = r.queue;
    state.index = r.index;
    return r.fits;
  }

  function fullNote(fits, wanted) {
    if (fits >= wanted) return "";
    return fits
      ? "Queue is full — added " + fits + " of " + wanted + " tracks."
      : "Queue is full (" + Q.MAX_QUEUE + " tracks) — clear it to add more.";
  }

  function setLoop(mode) {
    state.loop = mode;
    el.audio.loop = mode === "track";
    abortPrefetch();   // what plays next may have changed
    render();
    save();
  }

  function prev() {
    // Restart the track first, the way every other player does, and only
    // step back when you are already near its start.
    if (el.audio.currentTime > 3) { el.audio.currentTime = 0; return; }
    if (state.index > 0) load(state.index - 1);
    else el.audio.currentTime = 0;
  }

  function toggle() {
    if (!current()) return;
    if (el.audio.paused) {
      var p = el.audio.play();
      if (p && p.catch) p.catch(function () { /* gesture required */ });
    } else {
      el.audio.pause();
    }
    render();
  }

  function setVolume(v) {
    state.volume = Math.max(0, Math.min(1, v));
    el.audio.volume = state.volume;
    el.volume.value = String(Math.round(state.volume * 100));
  }

  // --- auto-continue -------------------------------------------------------
  // When the queue runs out, ask the server for the next owned album
  // (seed=next, spec §2) and append it marked auto. One request at a time.

  function fetchNextAlbum() {
    if (pendingNext) return pendingNext;
    var anchor = Q.lastAlbumId(state.queue);
    if (anchor === null) return Promise.resolve([]);
    var length = state.queue.length;
    var params = new URLSearchParams({
      seed: "next",
      album_id: String(anchor),
      exclude: Q.recentAlbumIds(state.queue).join(","),
    });
    pendingNext = fetch("/ui/player/queue?" + params.toString(), {
      headers: {"Accept": "application/json"},
    }).then(function (r) {
      // An expired session on a /ui path is a redirect to the sign-in
      // page, which fetch follows to a 200 of HTML.
      if (r.status === 401 || r.status === 403 ||
          (r.redirected && r.url.indexOf("/login") !== -1)) {
        throw new Error("signed-out");
      }
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    }).then(function (body) {
      var tracks = (body.tracks || []).map(function (t) {
        return Object.assign({}, t, {auto: true});
      });
      // Appended only onto the queue we asked about. A user enqueue in
      // the meantime moved the anchor, and this answer is stale.
      // Not in loop-queue either: it never auto-continues, and loop can be
      // switched on while an early fetch is in flight.
      if (tracks.length && state.loop !== "queue" &&
          state.queue.length === length &&
          Q.lastAlbumId(state.queue) === anchor) {
        var fits = makeRoom(tracks.length);
        state.queue = state.queue.concat(tracks.slice(0, fits));
        render();
        save();
      }
      return tracks;
    });
    pendingNext.then(clearPendingNext, clearPendingNext);
    return pendingNext;
  }

  function clearPendingNext() { pendingNext = null; }

  function continueQueue() {
    var gen = generation;
    function stale() { return gen !== generation || state.closed; }
    fetchNextAlbum().then(function () {
      if (stale()) return;
      var i = Q.nextIndex(state.queue, state.index, state.loop);
      if (i !== null) { load(i); return; }
      el.audio.pause();
      note("End of queue.");
      render();
    }, function (err) {
      if (stale()) return;
      el.audio.pause();
      note(err && err.message === "signed-out"
        ? "Signed out — sign in again to keep listening."
        : "Couldn't pick the next album — playback stopped.");
      render();
    });
  }

  // --- prefetch ------------------------------------------------------------
  // The next entry ONLY, and only once the current track is past the
  // threshold. Aborted on skip, on a queue edit and on pause by clearing
  // src and calling load() -- which drops in-flight buffering rather than
  // leaving an open stream. In remote-collection mode every byte crosses
  // the tailnet through the agent, so an uncancelled prefetch is ~30MB of
  // wasted FLAC per skip.

  function abortPrefetch() {
    if (!prefetched) return;
    prefetched = null;
    prefetchedEntry = null;
    el.pre.removeAttribute("src");
    el.pre.load();
  }

  function pastThreshold() {
    var dur = el.audio.duration;
    return el.audio.currentTime >= PREFETCH_AFTER_S ||
      (isFinite(dur) && dur > 0 &&
       el.audio.currentTime / dur >= PREFETCH_AFTER_FRAC);
  }

  function maybePrefetch() {
    if (el.audio.paused || state.loop === "track" || !pastThreshold()) return;
    var i = Q.nextIndex(state.queue, state.index, state.loop);
    if (i === null) {
      // The last entry is well under way: resolve the next album now, so
      // it is queued -- and prefetched on a later tick -- before this track
      // ends. Once per queue tail; a failure is retried by `ended`.
      var tail = Q.lastAlbumId(state.queue) + ":" + state.queue.length;
      if (earlyTried !== tail) {
        earlyTried = tail;
        fetchNextAlbum().catch(function () { /* `ended` retries */ });
      }
      return;
    }
    if (i === state.index) return;   // a one-entry loop-queue
    var src = srcFor(state.queue[i]);
    if (prefetched === src) return;
    prefetched = src;
    prefetchedEntry = state.queue[i];
    el.pre.preload = "auto";
    el.pre.src = src;
  }

  // --- close, reopen, clear ------------------------------------------------

  function stopStream() {
    el.audio.pause();
    abortPrefetch();
    // Clearing src and calling load() closes the connection rather than
    // parking it: in remote mode the agent holds every open stream over
    // the tailnet.
    el.audio.removeAttribute("src");
    el.audio.load();
  }

  function clearMediaSession() {
    if (!("mediaSession" in navigator)) return;
    try {
      navigator.mediaSession.metadata = null;
      ["play", "pause", "previoustrack", "nexttrack"].forEach(function (a) {
        navigator.mediaSession.setActionHandler(a, null);
      });
    } catch (e) { /* older browsers */ }
  }

  // Hide and stop, KEEP the queue (spec §5.1). `closed` is saved, so the
  // player stays hidden across navigation, reloads and devices.
  function closePlayer() {
    if (!state.queue.length || state.closed) return;
    generation += 1;
    resumeAt = currentPosition();
    state.closed = true;
    stopStream();
    clearMediaSession();
    closeQueuePanel();
    render();
    save();
  }

  function reopen() {
    if (!state.closed || !state.queue.length) return;
    state.closed = false;
    load(state.index, {autoplay: false, seekTo: resumeAt});
  }

  function clearQueue() {
    generation += 1;
    stopStream();
    clearMediaSession();
    state.queue = [];
    state.index = -1;
    state.closed = false;
    resumeAt = 0;
    earlyTried = null;
    closeQueuePanel();
    note("");
    render();
    save();
  }

  // --- degradation ---------------------------------------------------------

  function onError() {
    var t = current();
    if (!t || state.closed) return;
    // 404: the file was re-scanned away since the queue was built. Drop it
    // and move on rather than stalling on a dead entry.
    //
    // A media error carries no status code, so this cannot tell 404 from
    // 401 directly -- it asks the server, which happens only when playback
    // has already failed.
    //
    // A one-byte ranged GET, NOT a HEAD: the allowlist in webauth.py is
    // per (method, path) and only lists GET, so a HEAD from a downloader
    // or user session is refused by the middleware with a 403 -- which
    // this function would then report as "signed out". Admins bypass the
    // allowlist, so that bug would have appeared only for other roles.
    var gen = generation;
    function stale() { return gen !== generation || state.closed; }
    fetch(srcFor(t), {headers: {"Range": "bytes=0-0"}}).then(function (r) {
      if (stale()) return;
      if (r.status === 401 || r.status === 403) {
        el.audio.pause();
        note("Signed out — sign in again to keep listening.");
        return;
      }
      note("Skipped a track that is no longer on the collection.");
      state.queue.splice(state.index, 1);
      state.index -= 1;
      save();
      next();
    }).catch(function () {
      if (stale()) return;
      // The collection host is unreachable. Say so and stop, rather than
      // chewing through the whole queue one failure at a time.
      el.audio.pause();
      note("Collection unavailable — playback paused.");
      render();
    });
  }

  // --- Media Session -------------------------------------------------------
  // OS media keys, headset buttons and the lock screen, for a few dozen
  // lines. setPositionState keeps the lock-screen scrubber honest.

  function updateMediaSession(t) {
    if (!("mediaSession" in navigator) || !t) return;
    try {
      navigator.mediaSession.metadata = new window.MediaMetadata({
        title: t.title || t.path,
        artist: t.artist || "",
        album: t.album || "",
        artwork: t.artUrl ? [{src: t.artUrl, sizes: "512x512"}] : [],
      });
      navigator.mediaSession.setActionHandler("play", toggle);
      navigator.mediaSession.setActionHandler("pause", toggle);
      navigator.mediaSession.setActionHandler("previoustrack", prev);
      navigator.mediaSession.setActionHandler("nexttrack", next);
    } catch (e) { /* older browsers: the bar still works */ }
  }

  function updatePositionState() {
    if (!("mediaSession" in navigator)) return;
    if (!navigator.mediaSession.setPositionState) return;
    var dur = el.audio.duration;
    if (!isFinite(dur) || dur <= 0) return;
    try {
      navigator.mediaSession.setPositionState({
        duration: dur,
        position: Math.min(el.audio.currentTime, dur),
        playbackRate: el.audio.playbackRate || 1,
      });
    } catch (e) { /* ignore */ }
  }

  // --- public API ----------------------------------------------------------

  // Entries a user chose are never speculative, whatever they carried.
  function asManual(tracks) {
    return tracks.map(function (t) {
      return Object.assign({}, t, {auto: false});
    });
  }

  window.seekrPlayer = {
    play: function (tracks, startIndex) {
      canSave = true;
      if (!tracks || !tracks.length) {
        flash("Nothing playable there.");
        return;
      }
      var replacedUnloaded = loadFailed;
      state.queue = asManual(tracks.slice(0, Q.MAX_QUEUE));
      state.closed = false;
      earlyTried = null;
      load(Math.max(0, Math.min(startIndex || 0, state.queue.length - 1)));
      if (replacedUnloaded) {
        loadFailed = false;
        note("Couldn't load your saved queue — started a new one.");
      }
    },
    enqueue: function (tracks) {
      // Before the saved queue has loaded, "add to the queue" would add to
      // an empty one and replace what was saved. Wait for it.
      if (!loaded) {
        note("Loading your queue…");
        whenLoaded.push(function () { window.seekrPlayer.enqueue(tracks); });
        return;
      }
      canSave = true;
      if (!tracks || !tracks.length) {
        flash("Nothing playable there.");
        return;
      }
      var wasEmpty = state.queue.length === 0;
      // Hand-queued music always goes ahead of anything auto-continue
      // picked (spec §5.4).
      state.queue = Q.dropUnplayedAuto(state.queue, state.index);
      var added = tracks.slice(0, makeRoom(tracks.length));
      state.queue = state.queue.concat(asManual(added));
      abortPrefetch();   // the "next" entry may have changed
      if (wasEmpty) { state.closed = false; load(0); }
      else if (state.closed) reopen();
      else { render(); save(); }
      var said = fullNote(added.length, tracks.length) ||
                 Q.describe(added, "add");
      if (wasEmpty && loadFailed) {
        loadFailed = false;      // said once; later queues are the user's own
        note("Couldn't load your saved queue — started a new one. " + said);
      } else {
        flash(said);
      }
    },
    playNext: function (tracks) {
      if (!loaded) {
        note("Loading your queue…");
        whenLoaded.push(function () { window.seekrPlayer.playNext(tracks); });
        return;
      }
      canSave = true;
      if (!tracks || !tracks.length) {
        flash("Nothing playable there.");
        return;
      }
      if (!state.queue.length) {
        var saidFailure = loadFailed;
        window.seekrPlayer.play(tracks, 0);
        if (saidFailure) return;   // play() said the saved queue was lost
      } else {
        state.queue = Q.dropUnplayedAuto(state.queue, state.index);
        var added = tracks.slice(0, makeRoom(tracks.length));
        state.queue = Q.insertAfter(state.queue, state.index,
                                    asManual(added));
        abortPrefetch();
        if (state.closed) reopen();
        else { render(); save(); }
        if (added.length < tracks.length) {
          flash(fullNote(added.length, tracks.length));
          return;
        }
      }
      flash(Q.describe(tracks, "next"));
    },
    next: next,
    prev: prev,
    toggle: toggle,
    queue: function () { return state.queue.slice(); },
    index: function () { return state.index; },
    close: closePlayer,
    reopen: reopen,
    clear: clearQueue,
    loop: function () { return state.loop; },
  };

  // --- element events ------------------------------------------------------

  // Any click inside the player is a user action, which is what re-enables
  // saving after a failed load (see canSave).
  el.root.addEventListener("click", function () { canSave = true; }, true);

  // timeupdate fires ~4x a second, but every value it shows moves once a
  // second at most. Writing only on change matters: each write -- even of an
  // identical string -- invalidated layout, and with the queue panel open on
  // a long queue that was 1.1 s of browser work per 20 s of playback.
  function put(node, prop, value) {
    if (node[prop] !== value) node[prop] = value;
  }
  el.audio.addEventListener("timeupdate", function () {
    if (!seeking) {
      var dur = el.audio.duration;
      put(el.seek, "max", String(isFinite(dur) && dur > 0 ? Math.floor(dur) : 0));
      put(el.seek, "value", String(Math.floor(el.audio.currentTime || 0)));
    }
    put(el.elapsed, "textContent", mmss(el.audio.currentTime));
    put(el.duration, "textContent", mmss(el.audio.duration));
    maybePrefetch();
    if (!el.audio.paused && Date.now() - lastPositionAt >= POSITION_EVERY_MS) {
      savePosition();
    }
  });
  el.audio.addEventListener("loadedmetadata", updatePositionState);
  // A new src drops the old one's pending media events, so metadata always
  // belongs to the entry the element was last pointed at.
  el.audio.addEventListener("loadedmetadata", function () {
    learnDuration(current(), el.audio);
  });
  el.pre.addEventListener("loadedmetadata", function () {
    learnDuration(prefetchedEntry, el.pre);
  });
  el.audio.addEventListener("ended", next);
  el.audio.addEventListener("error", onError);
  el.audio.addEventListener("play", render);
  el.audio.addEventListener("pause", function () {
    abortPrefetch();
    render();
    if (!state.closed) savePosition();
  });

  el.prev.addEventListener("click", prev);
  el.next.addEventListener("click", next);
  el.toggle.addEventListener("click", toggle);
  el.loop.addEventListener("click", function () {
    setLoop(Q.nextLoop(state.loop));
  });
  el.close.addEventListener("click", closePlayer);
  // With no queue the bar is the note alone and has no close button of its
  // own, so the note is the thing to click.
  el.note.addEventListener("click", function () {
    if (!state.queue.length) note("");
  });
  if (el.reopen) {
    el.reopen.addEventListener("click", function () {
      canSave = true;
      reopen();
    });
  }
  el.clear.addEventListener("click", function () {
    showClearConfirm(true);
    el.clearNo.focus();
  });
  el.clearNo.addEventListener("click", function () {
    showClearConfirm(false);
    el.clear.focus();
  });
  el.clearYes.addEventListener("click", clearQueue);
  el.volume.addEventListener("input", function () {
    setVolume(Number(el.volume.value) / 100);
    try {
      localStorage.setItem(VOLUME_KEY, String(state.volume));
    } catch (e) { /* ignore */ }
  });
  // `change` alone is NOT enough to clear the flag. A range input only fires
  // it when the value actually moved, so a click that lands on the thumb
  // without dragging leaves `seeking` true forever -- and timeupdate then
  // stops writing the bar for the rest of the session, freezing it at the
  // position of that one click. Every way the gesture can end clears it.
  function endSeek() { seeking = false; }
  el.seek.addEventListener("pointerdown", function () { seeking = true; });
  el.seek.addEventListener("pointerup", endSeek);
  el.seek.addEventListener("pointercancel", endSeek);
  el.seek.addEventListener("blur", endSeek);
  // While dragging, the elapsed label follows the handle rather than the
  // audio, which is still playing from where it was.
  el.seek.addEventListener("input", function () {
    if (seeking) el.elapsed.textContent = mmss(Number(el.seek.value));
  });
  el.seek.addEventListener("change", function () {
    seeking = false;
    try { el.audio.currentTime = Number(el.seek.value); } catch (e) { /**/ }
  });
  el.queueToggle.addEventListener("click", function () {
    if (!el.queuePanel.hidden) { closeQueuePanel(); return; }
    el.queuePanel.hidden = false;
    el.queueToggle.setAttribute("aria-expanded", "true");
    renderQueue();
  });
  el.mode.addEventListener("click", function () {
    setMode(el.root.classList.contains("player--mini") ? "full" : "mini",
            true);
  });
  el.queue.addEventListener("click", function (e) {
    var play = e.target.closest(".player__queue-play");
    if (play) { load(Number(play.dataset.index)); return; }
    var drop = e.target.closest(".player__queue-drop");
    if (!drop) return;
    var i = Number(drop.dataset.index);
    state.queue.splice(i, 1);
    abortPrefetch();
    if (i < state.index) state.index -= 1;
    else if (i === state.index) {
      // Dropping what is playing: stay at this slot, which is now the
      // following track, or stop if the queue ran out.
      if (state.index >= state.queue.length) {
        el.audio.pause();
        state.index = state.queue.length - 1;
      } else {
        load(state.index);
      }
    }
    render();
    save();
  });

  // A full unload (tab close, reload, a real navigation). A pending queue
  // save goes first; keepalive carries it past the unload when it fits in
  // the browser's 64 KB keepalive budget, which is why the position has a
  // route of its own.
  window.addEventListener("pagehide", function () {
    if (saveTimer || saveAgain) {
      if (new Blob([saveBody()]).size <= KEEPALIVE_MAX_BYTES) {
        flushSave(true);
        return;
      }
      // Too big to carry past the unload. If the queue is what the server
      // already holds, the small position route can still carry the track
      // and the position -- but ONLY those: a loop or close change made in
      // the last moment is lost. If the queue itself changed, a new index
      // sent against the old stored queue would point at the wrong track,
      // so nothing is sent.
      if (JSON.stringify(state.queue) === savedQueue) savePosition(true);
      return;
    }
    if (!state.closed && !el.audio.paused) savePosition(true);
  });

  // A tracks panel opened AFTER playback started has no marker yet, and a
  // boosted navigation replaces #page wholesale. Re-mark on every swap;
  // this listener is registered once, because this file is outside the
  // swap target.
  document.body.addEventListener("htmx:afterSwap", function () {
    markPlayingRow(current());
  });

  // --- delegated page events -----------------------------------------------
  // Delegated from document so they keep working across every swap without
  // re-registering. Registered ONCE, here, because this file lives outside
  // the swap target and never re-executes.

  function seedFrom(button) {
    var params = new URLSearchParams({seed: button.dataset.seed});
    ["albumId", "artistId", "genre", "shuffle"].forEach(function (k) {
      if (button.dataset[k]) {
        params.set(k.replace("Id", "_id").toLowerCase(), button.dataset[k]);
      }
    });
    return fetch("/ui/player/queue?" + params.toString(), {
      headers: {"Accept": "application/json"},
    }).then(function (r) { return r.json(); });
  }

  document.addEventListener("click", function (e) {
    var row = e.target.closest(".listen-track");
    if (row) {
      // A track row seeds its whole album and starts at that track, so
      // clicking track 3 gives you the rest of the record after it.
      var albumId = row.dataset.albumId;
      var path = row.dataset.path;
      fetch("/ui/player/queue?seed=album&album_id=" +
            encodeURIComponent(albumId), {
        headers: {"Accept": "application/json"},
      }).then(function (r) { return r.json(); }).then(function (body) {
        var tracks = body.tracks || [];
        var at = 0;
        for (var i = 0; i < tracks.length; i++) {
          if (tracks[i].path === path) { at = i; break; }
        }
        window.seekrPlayer.play(tracks, at);
      });
      return;
    }
    var seed = e.target.closest("[data-seed]");
    if (!seed) return;
    seedFrom(seed).then(function (body) {
      var tracks = body.tracks || [];
      if (seed.dataset.next) window.seekrPlayer.playNext(tracks);
      else if (seed.dataset.enqueue) window.seekrPlayer.enqueue(tracks);
      else window.seekrPlayer.play(tracks, 0);
    });
  });

  restoreVolume();
  setMode(readMode(), false);
  render();
  restore();
})();
