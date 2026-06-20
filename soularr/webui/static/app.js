let autoScroll = true;
const log = document.getElementById('log');
const scrollBtn = document.getElementById('scroll-btn');
const streamStatus = document.getElementById('stream-status');
const editor = document.getElementById('config-editor');

function showView(name, btn) {
    document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));
    document.querySelectorAll('.nav-btn').forEach(b => b.classList.remove('active'));
    document.getElementById('view-' + name).classList.add('active');
    btn.classList.add('active');
    if (name === 'settings') {
        loadConfig();
    } else if (name === 'stats') {
        loadStats();
    }
    // The daemon status view polls while visible; stop polling when it's hidden.
    if (name === 'status') {
        startStatusPolling();
    } else {
        stopStatusPolling();
    }
}

function loadConfig() {
    fetch('/api/config')
        .then(r => r.json())
        .then(data => {
            document.getElementById('config-path').textContent = data.path;
            editor.value = data.content;
            if (!data.exists) {
                editor.placeholder = 'Config file not found at the path above.';
            }
        });
}

function saveConfig() {
    const btn = document.getElementById('save-btn');
    const content = editor.value;
    btn.disabled = true;
    btn.textContent = 'Saving…';
    btn.classList.add('saving');

    const minDelay = new Promise(resolve => setTimeout(resolve, 600));
    const request = fetch('/api/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ content })
    }).then(r => r.json());

    Promise.all([request, minDelay])
        .then(([data]) => {
            btn.classList.remove('saving');
            btn.textContent = data.ok ? 'Saved' : 'Error';
            btn.classList.toggle('save-ok', data.ok);
            btn.classList.toggle('save-error', !data.ok);
            resetSaveButton(btn);
        })
        .catch(() => {
            btn.classList.remove('saving');
            btn.textContent = 'Error';
            btn.classList.add('save-error');
            resetSaveButton(btn);
        });
}

function resetSaveButton(btn) {
    setTimeout(() => {
        btn.textContent = 'Save';
        btn.disabled = false;
        btn.classList.remove('save-ok', 'save-error');
    }, 1200);
}

function toggleScroll() {
    autoScroll = !autoScroll;
    scrollBtn.classList.toggle('active', autoScroll);
    if (autoScroll) log.scrollTop = log.scrollHeight;
}

function clearLog() {
    log.innerHTML = '';
}

function classify(line) {
    if (line.includes('[ERROR|') || line.includes('[CRITICAL|')) return 'level-error';
    if (line.includes('[WARNING|')) return 'level-warn';
    if (line.includes('[DEBUG|')) return 'level-debug';
    return 'level-info';
}

function appendLine(text) {
    const div = document.createElement('div');
    div.className = 'log-line ' + classify(text);
    div.textContent = text;
    log.appendChild(div);
    if (autoScroll) log.scrollTop = log.scrollHeight;
}

const es = new EventSource('/stream');
es.onopen = () => { streamStatus.textContent = 'live'; streamStatus.className = 'status live'; };
es.onmessage = e => appendLine(e.data);
es.onerror = () => { streamStatus.textContent = 'reconnecting…'; streamStatus.className = 'status err'; };

// ---- Daemon status -------------------------------------------------------

let statusTimer = null;

function startStatusPolling() {
    loadStatus();
    if (statusTimer) clearInterval(statusTimer);
    statusTimer = setInterval(loadStatus, 3000);
}

function stopStatusPolling() {
    if (statusTimer) { clearInterval(statusTimer); statusTimer = null; }
}

function statusCard(label, value) {
    const div = document.createElement('div');
    div.className = 'stat-card';
    const v = document.createElement('div');
    v.className = 'stat-value';
    v.textContent = value;
    const l = document.createElement('div');
    l.className = 'stat-label';
    l.textContent = label;
    div.append(v, l);
    return div;
}

function fmtHeartbeat(epoch) {
    if (!epoch) return '—';
    const age = Math.max(0, Date.now() / 1000 - Number(epoch));
    return age < 60 ? Math.round(age) + 's ago' : fmtDuration(age) + ' ago';
}

function loadStatus() {
    const stateEl = document.getElementById('status-state');
    const empty = document.getElementById('status-empty');
    const cards = document.getElementById('status-cards');
    fetch('/api/status')
        .then(r => r.json())
        .then(data => {
            if (!data.exists) {
                empty.style.display = 'block';
                empty.textContent = 'No daemon status found. This panel is populated '
                    + 'only while Soularr runs in daemon mode.';
                cards.innerHTML = '';
                stateEl.textContent = '';
                return;
            }
            empty.style.display = 'none';
            stateEl.textContent = (data.state || 'unknown')
                + (data.slskd_healthy === false ? ' · slskd down' : '');
            cards.innerHTML = '';
            cards.append(
                statusCard('State', data.state || '—'),
                statusCard('Admitted', fmtNum(data.admitted)),
                statusCard('Transferring', fmtNum(data.transferring)),
                statusCard('Pending', fmtNum(data.pending)),
                statusCard('Cycle', fmtNum(data.cycle)),
                statusCard('Heartbeat', fmtHeartbeat(data.heartbeat)),
            );
        })
        .catch(() => {
            empty.style.display = 'block';
            empty.textContent = 'Could not load daemon status.';
        });
}

// ---- Statistics ----------------------------------------------------------

function fmtBytes(n) {
    n = Number(n) || 0;
    if (n < 0) n = 0;  // byte totals are sums; a negative is bad data, not -X bytes
    if (n < 1024) return n + ' B';
    const units = ['KB', 'MB', 'GB', 'TB', 'PB'];
    let i = -1;
    do { n /= 1024; i++; } while (n >= 1024 && i < units.length - 1);
    return n.toFixed(n >= 100 || i === 0 ? 0 : 1) + ' ' + units[i];
}

function fmtSpeed(bytesPerSec) {
    if (!bytesPerSec) return '—';
    return fmtBytes(bytesPerSec) + '/s';
}

function fmtDuration(seconds) {
    if (seconds === null || seconds === undefined || seconds === '') return '—';
    seconds = Math.round(Number(seconds));
    // Clock skew (NTP step) during a run can make finished-started negative;
    // clamp rather than render a nonsensical "-12s".
    if (seconds < 0) seconds = 0;
    if (seconds < 60) return seconds + 's';
    const m = Math.floor(seconds / 60), s = seconds % 60;
    if (m < 60) return s ? `${m}m ${s}s` : `${m}m`;
    const h = Math.floor(m / 60);
    return `${h}h ${m % 60}m`;
}

function fmtNum(n) {
    return (Number(n) || 0).toLocaleString();
}

function fmtTime(ts) {
    // Stored as "YYYY-MM-DDTHH:MM:SS" (local time, no zone). Show compact.
    if (!ts) return '—';
    return ts.replace('T', ' ');
}

function runFailures(run) {
    return (run.failed_search_count || 0) + (run.no_match_count || 0)
        + (run.failed_download_count || 0);
}

// Build a table from a column spec. Each column: {label, value(row), cls?,
// title?(row)}. Values are set via textContent, so user-derived strings
// (artist/title/username) can never inject markup.
function renderTable(tableId, columns, rows, emptyText) {
    const table = document.getElementById(tableId);
    table.innerHTML = '';
    if (!rows || !rows.length) {
        const tr = table.insertRow();
        const td = tr.insertCell();
        td.colSpan = columns.length;
        td.className = 'table-empty';
        td.textContent = emptyText || 'No data yet.';
        return;
    }
    const thead = table.createTHead().insertRow();
    columns.forEach(col => {
        const th = document.createElement('th');
        th.textContent = col.label;
        if (col.cls) th.className = col.cls;
        thead.appendChild(th);
    });
    const tbody = table.createTBody();
    rows.forEach(row => {
        const tr = tbody.insertRow();
        columns.forEach(col => {
            const td = tr.insertCell();
            td.textContent = col.value(row);
            if (col.cls) td.className = col.cls;
            if (col.title) td.title = col.title(row);
        });
    });
}

function renderCards(totals) {
    const cards = [
        { label: 'Runs', value: fmtNum(totals.runs) },
        { label: 'Albums imported', value: fmtNum(totals.imported) },
        { label: 'Failures', value: fmtNum(totals.failed) },
        { label: 'Data downloaded', value: fmtBytes(totals.bytes_downloaded) },
    ];
    const container = document.getElementById('stats-cards');
    container.innerHTML = '';
    cards.forEach(c => {
        const div = document.createElement('div');
        div.className = 'stat-card';
        const v = document.createElement('div');
        v.className = 'stat-value';
        v.textContent = c.value;
        const l = document.createElement('div');
        l.className = 'stat-label';
        l.textContent = c.label;
        div.append(v, l);
        container.appendChild(div);
    });
}

function renderStats(data) {
    renderCards(data.totals || {});

    renderTable('runs-table', [
        { label: 'Started', value: r => fmtTime(r.started_at) },
        { label: 'Duration', value: r => fmtDuration(r.duration_seconds), cls: 'num' },
        { label: 'Imported', value: r => fmtNum(r.imported_count), cls: 'num' },
        { label: 'Failed', value: r => fmtNum(runFailures(r)), cls: 'num' },
        { label: 'Deferred', value: r => fmtNum(r.deferred_count), cls: 'num' },
        { label: 'Downloaded', value: r => fmtBytes(r.bytes_downloaded), cls: 'num' },
        { label: 'Status', value: r => r.exit_status || '—' },
    ], data.runs, 'No runs recorded yet.');

    renderTable('quality-table', [
        { label: 'Filetype', value: q => q.filetype || '—' },
        { label: 'Albums', value: q => fmtNum(q.albums), cls: 'num' },
        { label: 'Size', value: q => fmtBytes(q.bytes), cls: 'num' },
    ], data.quality, 'No imports recorded yet.');

    renderTable('peers-table', [
        { label: 'Peer', value: p => p.username || '—', title: p => p.username || '' },
        { label: 'Files', value: p => fmtNum(p.files), cls: 'num' },
        { label: 'Downloaded', value: p => fmtBytes(p.bytes), cls: 'num' },
        { label: 'Avg speed', value: p => fmtSpeed(p.avg_speed), cls: 'num' },
    ], data.peers, 'No transfers recorded yet.');

    renderTable('failures-table', [
        { label: 'When', value: f => fmtTime(f.recorded_at) },
        { label: 'Artist', value: f => f.artist || '—', title: f => f.artist || '' },
        { label: 'Title', value: f => f.title || '—', title: f => f.title || '' },
        { label: 'Reason', value: f => (f.outcome || '').replace(/_/g, ' ') },
    ], data.failures, 'No failures recorded.');
}

function loadStats() {
    const status = document.getElementById('stats-status');
    const empty = document.getElementById('stats-empty');
    const body = document.getElementById('stats-body');
    status.textContent = 'loading…';
    fetch('/api/stats')
        .then(r => r.json())
        .then(data => {
            status.textContent = '';
            if (!data.exists) {
                empty.style.display = 'block';
                empty.textContent = 'No statistics database found. Enable it with '
                    + '"enable_stats = True" under [Statistics] in your config.';
                body.classList.add('stats-no-data');
                return;
            }
            empty.style.display = 'none';
            body.classList.remove('stats-no-data');
            renderStats(data);
        })
        .catch(() => {
            status.textContent = 'failed to load';
            empty.style.display = 'block';
            empty.textContent = 'Could not load statistics.';
        });
}
