// Prices in force now (one row per provider entry), and every past card, folded. Request costs are computed
// once with the card in force at the request's start and never rewritten.
import { h, setText, panelHead } from '../dom.js';
import * as f from '../format.js';
import { referenceName, referenceShort } from '../pricing.js';
import { pollWhileSeen } from '../poll.js';

// The reference name comes from the snapshot ([pricing.reference] name in kiln.toml).
function sources(pricing) {
  return {
    reference: { name: `${referenceName(pricing)} API`, short: referenceShort(pricing), tone: 'blue',
      note: 'Reference: what the same tokens would cost on a frontier API' },
    openrouter: { name: 'OpenRouter list price', short: 'OpenRouter', tone: 'yellow',
      note: 'Model-level list price of the matching OpenRouter entry' },
  };
}
const REFRESH_MS = 10 * 60 * 1000;
// A card for model "*" applies to every model (the reference price).
const modelName = (m) => (m === '*' ? 'All models' : m);

export default {
  id: 'prices',
  label: 'Prices',
  mount(el, { store, api }) {
    const current = h('tbody');
    const history = h('tbody');
    const status = h('p', { class: 'panel-status', role: 'status' });
    el.append(
      panelHead('Prices'),
      h('p', { class: 'lock-note' }, h('strong', null, 'Costs are locked. '),
        'Each request is priced once, with the card in force when it started.'),
      h('table', { class: 'tbl price-now' },
        h('thead', null, h('tr', null, ['Model', 'In', 'Cached', 'Out'].map((t, i) =>
          h('th', { scope: 'col', class: i ? 'num' : null }, t)))),
        current),
      h('p', { class: 'price-unit' }, 'USD per million tokens'),
      h('details', { class: 'price-hist' },
        h('summary', null, 'Price history'),
        h('div', { class: 'scroll-x', tabindex: '0', role: 'region', 'aria-label': 'Price history' },
          h('table', { class: 'tbl price-tbl' },
            h('thead', null, h('tr', null, ['From', 'Source', 'Model', 'Input', 'Cached', 'Output'].map((t, i) =>
              h('th', { scope: 'col', class: i >= 3 ? 'num' : null }, t)))),
            history))),
      status);

    let last = null;
    function render() {
      if (!last) return;
      const src = sources(store.get().pricing);
      renderCurrent(current, last.current || [], src);
      renderHistory(history, last.history || [], src);
    }

    async function load() {
      try {
        last = await api.getJSON('prices');
        render();
        setText(status, '');
      } catch (err) {
        setText(status, `Couldn't load prices: ${err.message}`);
      }
    }

    store.on('snapshot', render);
    pollWhileSeen(el, load, { periodMs: REFRESH_MS });
  },
};

// Local names that point at the same provider entry at the same prices share one row.
function groupCards(cards) {
  const groups = new Map();
  for (const c of cards) {
    const key = JSON.stringify([c.provider_model || c.model, c.input_per_m, c.cached_per_m, c.output_per_m]);
    if (!groups.has(key)) groups.set(key, { ...c, names: [] });
    groups.get(key).names.push(modelName(c.model));
  }
  const title = (g) => g.provider_model || modelName(g.model);
  return [...groups.values()].sort((a, b) => title(a).localeCompare(title(b)));
}

function renderCurrent(tbody, current, SOURCE) {
  const ids = [...new Set(current.map((c) => c.source))].sort().reverse();  // the reference first
  const rows = ids.flatMap((id) => {
    const src = SOURCE[id] || { name: id, tone: 'plain', note: null };
    return [
      h('tr', { class: `price-src tone-${src.tone}` }, h('th', { colspan: 4, scope: 'colgroup', title: src.note }, src.name)),
      ...groupCards(current.filter((c) => c.source === id)).map((g) => {
        const names = g.names.filter((n) => n !== g.provider_model).sort((a, b) => a.localeCompare(b));
        return h('tr', null,
          h('td', { class: 'price-model' },
            h('span', { class: 'c-main' }, g.provider_model || names[0]),
            g.provider_model && names.length ? h('span', { class: 'c-sub' }, names.join(', ')) : null),
          ...[g.input_per_m, g.cached_per_m, g.output_per_m].map((v) => h('td', { class: 'num' }, f.usdPerM(v))));
      }),
    ];
  });
  tbody.replaceChildren(...(rows.length ? rows : [h('tr', null, h('td', { colspan: 4, class: 'empty' }, 'No price cards yet.'))]));
}

// Newest first; values that changed from the previous card for the same source and model are marked.
function renderHistory(tbody, history, SOURCE) {
  const asc = [...history].sort((a, b) => a.effective_from - b.effective_from);
  const prev = new Map();
  const rows = asc.map((c) => {
    const key = `${c.source}/${c.model}`;
    const p = prev.get(key);
    prev.set(key, c);
    const cell = (field) => h('td', { class: `num${p && p[field] !== c[field] ? ' changed' : ''}`,
      title: p && p[field] !== c[field] ? `was ${f.usdPerM(p[field])}` : null }, f.usdPerM(c[field]));
    return h('tr', null,
      h('td', null, f.date(c.effective_from)),
      h('td', null, (SOURCE[c.source] || { short: c.source }).short),
      h('td', null, modelName(c.model)),
      cell('input_per_m'), cell('cached_per_m'), cell('output_per_m'));
  });
  tbody.replaceChildren(...(rows.length ? rows.reverse() : [h('tr', null, h('td', { colspan: 6, class: 'empty' }, 'No price cards yet.'))]));
}
