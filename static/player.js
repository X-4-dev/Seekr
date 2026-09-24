/* The global player.
 *
 * Lives outside <main>, so neither an htmx swap nor a boosted navigation
 * can reach it. Everything it needs is in memory plus sessionStorage;
 * nothing here is re-parsed when the page content changes, which is why
 * every listener below is registered exactly once.
 *
 * Queue entries are {albumId, path, title, artist, album, durationS,
 * artUrl}. Selection is ALWAYS by path, never by an index into a listing:
 * a re-scan renumbers listings, and a queue outlives the page that built
 * it.
 */
(function () {
  "use strict";

  var KEY = "seekr.player";

  // Prefetch only once the current track is well under way. Both are
  // placeholders pending one measurement over the tailnet (spec 13 Q1) --
  // tune one, not both.
  var PREFETCH_AFTER_S = 60;
  var PREFETCH_AFTER_FRAC = 0.75;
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
  if (!el.root || !el.audio) return;

  var state = {queue: [], index: -1, volume: 1};
  var prefetched = null;   // the src the hidden element is holding
  var seeking = false;     // true while the user drags the seek bar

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
  // sessionStorage can throw (private windows, blocked site data) and can
  // come back empty, so every access is guarded and the player renders
  // correctly without it. It is a convenience, never the source of truth.

  function save() {
    try {
      sessionStorage.setItem(KEY, JSON.stringify({
        queue: state.queue,
        index: state.index,
        positionS: el.audio.currentTime || 0,
        volume: state.volume,
      }));
    } catch (e) { /* not worth breaking playback over */ }
  }

  function restore() {
    var raw;
    try { raw = sessionStorage.getItem(KEY); } catch (e) { return; }
    if (!raw) return;
    var saved;
    try { saved = JSON.parse(raw); } catch (e) { return; }
    if (!saved || !saved.queue || !saved.queue.length) return;
    state.queue = saved.queue;
    state.index = Math.min(saved.index || 0, state.queue.length - 1);
    setVolume(typeof saved.volume === "number" ? saved.volume : 1);
    // Loaded paused, at the saved offset. Browsers refuse programmatic
    // playback without a gesture anyway, so pretending otherwise would
    // just produce a console error on every page load.
    load(state.index, {autoplay: false, seekTo: saved.positionS || 0});
  }

  // --- rendering -----------------------------------------------------------

  function render() {
    var t = current();
    el.root.hidden = state.queue.length === 0;
    el.queueCount.textContent = String(state.queue.length);
    if (!t) {
      el.title.textContent = "";
      el.sub.textContent = "";
      return;
    }
    el.title.textContent = t.title || t.path;
    el.sub.textContent = [t.artist, t.album].filter(Boolean).join(" · ");
    // A background rather than an <img src>: see _player.html.
    var art = t.artUrl ? 'url("' + t.artUrl + '")' : "";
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

  function renderQueue() {
    if (el.queuePanel.hidden) return;
    el.queue.replaceChildren();
    state.queue.forEach(function (t, i) {
      var li = document.createElement("li");
      li.className = "player__queue-item" + (i === state.index ? " on" : "");
      var play = document.createElement("button");
      play.type = "button";
      play.className = "link player__queue-play";
      play.dataset.index = String(i);
      play.textContent = t.title || t.path;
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

  function note(message) {
    el.note.textContent = message || "";
    el.note.hidden = !message;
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
    state.index = i;
    var t = state.queue[i];
    abortPrefetch();
    note("");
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
    save();
  }

  function next() {
    if (state.index + 1 < state.queue.length) load(state.index + 1);
    else { el.audio.pause(); render(); }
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
    el.pre.removeAttribute("src");
    el.pre.load();
  }

  function maybePrefetch() {
    var t = state.queue[state.index + 1];
    if (!t || el.audio.paused) return;
    var dur = el.audio.duration;
    var far = el.audio.currentTime >= PREFETCH_AFTER_S ||
      (isFinite(dur) && dur > 0 &&
       el.audio.currentTime / dur >= PREFETCH_AFTER_FRAC);
    if (!far) return;
    var src = srcFor(t);
    if (prefetched === src) return;
    prefetched = src;
    el.pre.preload = "auto";
    el.pre.src = src;
  }

  // --- degradation ---------------------------------------------------------

  function onError() {
    var t = current();
    if (!t) return;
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
    fetch(srcFor(t), {headers: {"Range": "bytes=0-0"}}).then(function (r) {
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

  window.seekrPlayer = {
    play: function (tracks, startIndex) {
      if (!tracks || !tracks.length) {
        note("Nothing playable there.");
        return;
      }
      state.queue = tracks.slice();
      load(Math.max(0, Math.min(startIndex || 0, tracks.length - 1)));
    },
    enqueue: function (tracks) {
      if (!tracks || !tracks.length) return;
      var wasEmpty = state.queue.length === 0;
      state.queue = state.queue.concat(tracks);
      abortPrefetch();   // the "next" entry may have changed
      if (wasEmpty) load(0);
      else { render(); save(); }
    },
    next: next,
    prev: prev,
    toggle: toggle,
    queue: function () { return state.queue.slice(); },
  };

  // --- element events ------------------------------------------------------

  el.audio.addEventListener("timeupdate", function () {
    if (!seeking) {
      var dur = el.audio.duration;
      el.seek.max = String(isFinite(dur) && dur > 0 ? Math.floor(dur) : 0);
      el.seek.value = String(Math.floor(el.audio.currentTime || 0));
    }
    el.elapsed.textContent = mmss(el.audio.currentTime);
    el.duration.textContent = mmss(el.audio.duration);
    maybePrefetch();
  });
  el.audio.addEventListener("loadedmetadata", updatePositionState);
  el.audio.addEventListener("ended", next);
  el.audio.addEventListener("error", onError);
  el.audio.addEventListener("play", render);
  el.audio.addEventListener("pause", function () {
    abortPrefetch();
    render();
  });

  el.prev.addEventListener("click", prev);
  el.next.addEventListener("click", next);
  el.toggle.addEventListener("click", toggle);
  el.volume.addEventListener("input", function () {
    setVolume(Number(el.volume.value) / 100);
    save();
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

  window.addEventListener("pagehide", save);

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
      if (seed.dataset.enqueue) window.seekrPlayer.enqueue(tracks);
      else window.seekrPlayer.play(tracks, 0);
    });
  });

  setMode(readMode(), false);
  restore();
  render();
})();
