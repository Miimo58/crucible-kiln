// node --test tools/web_tests/*.test.mjs
// An engine that something else starts (ARCHITECTURE.md, External engines): the page shows it and offers no action.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { canSwitch } from '../../src/kiln/web/static/js/panels/engine.js';
import { gatewayItem } from '../../src/kiln/web/static/js/panels/health.js';
import { stateLine } from '../../src/kiln/web/static/js/panels/hero.js';
import { engineView } from '../../src/kiln/web/static/js/panel/engine_model.js';

test('test_external_switcher_is_hidden', () => {
  assert.equal(canSwitch({ state: 'ready', external: true }), false);
  assert.equal(canSwitch({ state: 'ready', external: false }), true);
  assert.equal(canSwitch({ state: 'ready' }), true); // a server without the field
  assert.equal(canSwitch(null), true);
});

test('test_unused_gateway_is_not_shown_as_down', () => {
  assert.deepEqual(gatewayItem('unused'), { text: 'not used', tone: null });
  assert.deepEqual(gatewayItem('up'), { text: 'up', tone: 'ok' });
  assert.deepEqual(gatewayItem('down'), { text: 'down', tone: 'bad' });
  assert.deepEqual(gatewayItem(null), { text: null, tone: null });
});

test('GPU use without a stream names no gateway that is not there', () => {
  const tick = { hw: { gpu_busy_pct: 97 }, engine: { state: 'stopped' }, health: { gateway: 'unused' } };
  assert.equal(stateLine({ streams: [] }, tick), 'GPU 97% busy, with no request that Kiln can see.');
  assert.match(stateLine({ streams: [] }, { ...tick, health: { gateway: 'up' } }), /outside the gateway/);
});

test('the rack panel says why no external engine runs, not that a start is blocked', () => {
  const engine = { profile: null, state: 'stopped', since: 1790000000, external: true, schedule: null,
    detail: 'no declared engine container runs', blocked: 'this engine is started and stopped outside Kiln' };
  const { mid } = engineView({ engine, hw: {}, profiles: [], fleet: null, now: 1790000100 });
  assert.equal(mid.title, 'No engine runs');
  assert.equal(mid.note, 'no declared engine container runs');
});
