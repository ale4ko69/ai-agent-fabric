import test from 'node:test';
import assert from 'node:assert/strict';
import {exportFreshness, nextFreshnessDelay, taskAdapter, validSnapshot} from './validate-snapshot.js';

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
test('displays each recorded adapter without guessing from the project client', () => {
  const s=snapshot(), legacy={task_id:'legacy', status:'active', next_action:'review', recorded_at:null};
  const lifecycle=s.sources.lifecycle=source([
    {...legacy, task_id:'one', adapter:'copilot'},
    {...legacy, task_id:'two', adapter:'codex'},
    legacy,
  ]);
  assert.equal(validSnapshot(s), true);
  assert.equal(taskAdapter(lifecycle, 'one'), 'GitHub Copilot');
  assert.equal(taskAdapter(lifecycle, 'two'), 'Codex');
  assert.equal(taskAdapter(lifecycle, 'legacy'), null);
  assert.equal(taskAdapter(lifecycle, 'unclaimed'), null);
  lifecycle.data[0].adapter='unrecognized-client';
  assert.equal(validSnapshot(s), false);
});
test('accepts bounded signal data and rejects malformed signal snapshots', () => {
  const s=snapshot(), harness={snapshot_start:0,snapshot_end:10,snapshot_sha256:'a'.repeat(64),generated_at:'2026-01-01T00:00:00Z'};
  s.sources.harness=source(harness);
  assert.equal(validSnapshot(s), true); // Earlier snapshot version lacks signal fields.
  harness.signals=[{at:'2026-01-01T00:00:00Z',category:'correction',task_id:null,artifact:null}];
  harness.signal_count=1;
  assert.equal(validSnapshot(s), true);
  harness.signal_count=0;
  assert.equal(validSnapshot(s), false);
  harness.signal_count=1;
  harness.signals[0].artifact={};
  assert.equal(validSnapshot(s), false);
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
