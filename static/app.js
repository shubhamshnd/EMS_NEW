// Live refresh: re-fetch this page and swap only the [data-live] parts, so forms being filled in are untouched.
const live = root => new Map([...root.querySelectorAll('[data-live]')].map(e => [e.dataset.live, e]));
const url = location.pathname;
const current = live(document);

async function refresh() {
  if (!document.hidden) {
    let ok = false;
    try {
      const res = await fetch(url, { cache: 'no-store', signal: AbortSignal.timeout(10000) });
      if (res.ok) {
        const fresh = live(new DOMParser().parseFromString(await res.text(), 'text/html'));
        for (const [key, el] of current) {
          const next = fresh.get(key);
          if (next && next.innerHTML !== el.innerHTML) el.innerHTML = next.innerHTML;
        }
        ok = true;
      }
    } catch { /* shown below */ }
    document.getElementById('stale').hidden = ok;
  }
  setTimeout(refresh, 2000);
}
setTimeout(refresh, 2000);

document.addEventListener('submit', e => {
  const question = e.target.dataset.confirm;
  if (question && !confirm(question)) e.preventDefault();
});

const type = document.getElementById('data-type');
if (type) {
  const show = () => document.querySelectorAll('[data-for]').forEach(label => {
    const on = (label.dataset.for === 'bool') === (type.value === 'bool');
    label.hidden = !on;
    label.querySelector('input').required = on;
  });
  type.addEventListener('change', show);
  show();
}
