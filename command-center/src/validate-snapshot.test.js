import test from 'node:test';
import assert from 'node:assert/strict';
import {exportFreshness, nextFreshnessDelay, validSnapshot} from './validate-snapshot.js';

const unavailable = () => ({status:'unsupported', observed_at:null, data:null, reason:'unsupported'});
const source = data => ({status:'available', observed_at:'2026-01-01T00:00:00Z', data, reason:null});
const snapshot = () => ({schema_version:1, captured_at:'2026-01-01T00:00:00Z', sources:{
  project:source({name:'Project', binding_status:'bound', client:'codex', release:'1', update_available:false}),
  tasks:source([{id:'one', title:'One', work_class:'planned'}]), lifecycle:unavailable(), guards:unavailable(),
  roles:source([{id:'dev', persona:'Developer', purpose:'Build', activation:'always', capabilities:[]}]), health:unavailable(), harness:unavailable(),
}});

test('accepts supported empty data and unsupported sources', () => {
  const s=snapshot();
  assert.equal(validSnapshot(s), true);
  s.sources.lifecycle=source([]);
  assert.equal(validSnapshot(s), true);
});
test('export age uses strict 24 hour boundary and rejects future or invalid clocks', () => {
  const epoch=Date.parse('2026-01-01T00:00:00Z'), value='2026-01-01T00:00:00Z';
  assert.equal(exportFreshness(value, epoch+86400000-1).state, 'fresh');
  assert.equal(exportFreshness(value, epoch+86400000).state, 'stale');
  assert.equal(exportFreshness(value, epoch-1).state, 'unknown');
  assert.equal(exportFreshness('invalid', epoch).state, 'unknown');
  assert.equal(exportFreshness(value, NaN).state, 'unknown');
  assert.equal(nextFreshnessDelay(value, epoch+86400000-500).valueOf(), 500);
  assert.equal(nextFreshnessDelay(value, epoch+86400000), 60000);
  assert.equal(nextFreshnessDelay('invalid', epoch), null);
});
test('rejects malformed entries before replacing prior snapshot', () => {
  for (const mutate of [
    s => {s.sources.tasks.data=[null]},
    s => {s.sources.roles.data=[{}]},
    s => {s.sources.harness=source(null)},
    s => {s.sources.guards=source([{task_id:'one', kind:'invented', status:null, recorded_at:null}])},
    s => {s.sources.extra=null},
  ]) {
    const s=snapshot(); mutate(s); assert.equal(validSnapshot(s), false);
  }
});
