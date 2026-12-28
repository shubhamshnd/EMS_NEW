// Live refresh: re-fetch this page and swap only the [data-live] parts, so forms being filled in are untouched.
const live = root => new Map([...root.querySelectorAll('[data-live]')].map(e => [e.dataset.live, e]));
const current = live(document);

async function refresh() {
  if (!document.hidden) {
    let ok = false;
    try {
      const res = await fetch(location.pathname + location.search, { cache: 'no-store', signal: AbortSignal.timeout(10000) });
      if (res.ok) {
        const fresh = live(new DOMParser().parseFromString(await res.text(), 'text/html'));
        for (const [key, el] of current) {
          const next = fresh.get(key);
          if (next && next.innerHTML !== el.innerHTML) el.innerHTML = next.innerHTML;
        }
        ok = true;
      }
    } catch { /* shown in the status bar */ }
    document.getElementById('stale').hidden = ok;
  }
  setTimeout(refresh, 2000);
}
setTimeout(refresh, 2000);

// Grids keep their scroll position when a row is opened, and the whole row is clickable.
const plcParam = new URLSearchParams(location.search).get('plc');
for (const grid of document.querySelectorAll('.grid')) {
  const key = `scroll:${grid.id}:${grid.id === 'tags' ? plcParam : ''}`;
  grid.scrollTop = sessionStorage.getItem(key) || 0;
  addEventListener('pagehide', () => sessionStorage.setItem(key, grid.scrollTop));
  grid.addEventListener('click', e => {
    if (!e.target.closest('a') && !String(getSelection())) e.target.closest('tr')?.querySelector('a.row')?.click();
  });
}

const dialog = document.getElementById('confirm');
document.addEventListener('submit', e => {
  const question = e.target.dataset.confirm;
  if (!question) return;
  e.preventDefault();
  document.getElementById('question').textContent = question;
  dialog.returnValue = '';
  dialog.onclose = () => dialog.returnValue === 'yes' && e.target.submit();
  dialog.showModal();
});

const login = document.getElementById('login');
document.getElementById('edit')?.addEventListener('click', () => login.showModal());
document.getElementById('login-cancel')?.addEventListener('click', () => login.close());

const type = document.getElementById('data-type');
if (type) {
  const show = () => document.querySelectorAll('[data-for]').forEach(el => {
    el.hidden = (el.dataset.for === 'bool') !== (type.value === 'bool');
    if (el.matches('input')) el.required = !el.hidden;
  });
  type.addEventListener('change', show);
  show();
}

const filter = document.getElementById('filter');
filter?.addEventListener('input', () => {
  const rows = [...document.querySelectorAll('#tags tbody tr')].filter(r => r.querySelector('a.row'));
  const text = filter.value.trim().toLowerCase();
  rows.forEach(r => { r.hidden = !r.querySelector('a.row').textContent.toLowerCase().includes(text); });
  document.getElementById('count').textContent = `${rows.filter(r => !r.hidden).length} of ${rows.length} tags`;
});

// Tag history: a fragment from the server with a table and the chart's data.
const history_ = document.getElementById('history');
if (history_) {
  const body = document.getElementById('history-body');
  const buttons = [...history_.querySelectorAll('[data-range]')];
  let range = localStorage.getItem('history-range');
  if (!buttons.some(b => b.dataset.range === range)) range = '24h';
  let request = 0;

  const load = async () => {
    const mine = ++request;
    buttons.forEach(b => b.setAttribute('aria-pressed', b.dataset.range === range));
    let html = '<p class="empty">The server did not answer.</p>';
    try {
      const res = await fetch(`${history_.dataset.url}&range=${range}`, { cache: 'no-store' });
      if (res.ok) html = await res.text();
    } catch { /* message above */ }
    if (mine !== request) return;  // another range was chosen meanwhile
    const scroll = document.getElementById('readings')?.scrollTop || 0;
    body.innerHTML = html;
    const table = document.getElementById('readings');
    if (table) table.scrollTop = scroll;
    draw();
  };
  buttons.forEach(b => b.addEventListener('click', () => {
    range = b.dataset.range;
    localStorage.setItem('history-range', range);
    body.innerHTML = '<p class="empty">Loading…</p>';
    load();
  }));
  load();
  setInterval(() => { if (!document.hidden && !body.querySelector('.chart:hover')) load(); }, 60000);
  new ResizeObserver(() => draw()).observe(body);
  document.querySelector('#tags tr.selected')?.scrollIntoView({ block: 'nearest' });
}

function draw() {
  const box = document.getElementById('chart');
  if (!box) return;
  const { points, ticks, step } = JSON.parse(document.getElementById('chart-data').textContent);
  const W = box.clientWidth, H = box.clientHeight;
  if (W < 80 || H < 60) return;

  // Vertical scale on round numbers around the data
  let lo = Math.min(...points.map(p => p.low)), hi = Math.max(...points.map(p => p.high));
  if (hi - lo < Math.max(Math.abs(hi) * 1e-6, 1e-6)) { const pad = Math.max(Math.abs(hi) * 0.001, 0.5); lo -= pad; hi += pad; }
  const rough = (hi - lo) / Math.max(2, Math.floor(H / 45)), power = 10 ** Math.floor(Math.log10(rough));
  const unit = [1, 2, 5, 10].map(m => m * power).find(u => u >= rough);
  lo = Math.floor(lo / unit) * unit; hi = Math.ceil(hi / unit) * unit;
  const decimals = Math.max(0, -Math.floor(Math.log10(unit) + 1e-9));
  const levels = Array.from({ length: Math.round((hi - lo) / unit) + 1 }, (_, i) => lo + i * unit);
  const names = levels.map(v => v.toFixed(decimals).replace(/^-(0(\.0*)?)$/, '$1'));

  const L = 14 + Math.max(...names.map(n => n.length)) * 6.3, R = W - 12, T = 10, B = H - 22;
  const x = p => L + p.x * (R - L), y = v => B - (v - lo) / (hi - lo) * (B - T);
  const f = n => n.toFixed(1);

  const runs = [];
  points.forEach(p => { if (!runs.length || p.gap) runs.push([]); runs[runs.length - 1].push(p); });
  const line = run => run.map((p, i) => !i ? `M${f(x(p))},${f(y(p.mean))}` : step ? `H${f(x(p))}V${f(y(p.mean))}` : `L${f(x(p))},${f(y(p.mean))}`).join('');
  const band = run => 'M' + run.map(p => `${f(x(p))},${f(y(p.high))}`).concat([...run].reverse().map(p => `${f(x(p))},${f(y(p.low))}`)).join('L') + 'Z';

  box.innerHTML = `<svg width="${W}" height="${H}" aria-hidden="true">
    ${levels.map((v, i) => `<line class="rule" x1="${f(L)}" x2="${f(R)}" y1="${f(y(v))}" y2="${f(y(v))}"/><text x="${f(L - 6)}" y="${f(y(v) + 4)}" text-anchor="end">${names[i]}</text>`).join('')}
    ${ticks.map(([at, name]) => { const px = L + at * (R - L); return px > R - 14 || px < L + 14 ? '' : `<text x="${f(px)}" y="${H - 6}" text-anchor="middle">${name}</text>`; }).join('')}
    ${runs.map(r => r.length > 1 ? `<path class="band" d="${band(r)}"/><path class="line" d="${line(r)}"/>` : `<circle class="point" r="2.5" cx="${f(x(r[0]))}" cy="${f(y(r[0].mean))}"/>`).join('')}
    <g class="cursor" visibility="hidden"><line y1="${T}" y2="${B}"/><circle class="point" r="4"/></g></svg><div class="tip" hidden></div>`;

  const cursor = box.querySelector('.cursor'), tip = box.querySelector('.tip');
  box.onpointermove = e => {
    const at = e.clientX - box.getBoundingClientRect().left;
    const p = points.reduce((a, b) => Math.abs(x(b) - at) < Math.abs(x(a) - at) ? b : a);
    cursor.setAttribute('visibility', 'visible');
    cursor.firstChild.setAttribute('x1', x(p)); cursor.firstChild.setAttribute('x2', x(p));
    cursor.lastChild.setAttribute('cx', x(p)); cursor.lastChild.setAttribute('cy', y(p.mean));
    tip.innerHTML = `<b>${p.text}</b><br>${p.time}${p.range ? `<br>Average; ${p.range}` : ''}`;
    tip.hidden = false;
    tip.style.left = `${x(p) + 12 + tip.offsetWidth > W ? x(p) - 12 - tip.offsetWidth : x(p) + 12}px`;
    tip.style.top = `${T}px`;
  };
  box.onpointerleave = () => { cursor.setAttribute('visibility', 'hidden'); tip.hidden = true; };
}
