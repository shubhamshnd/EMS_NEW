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
