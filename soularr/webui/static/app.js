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
