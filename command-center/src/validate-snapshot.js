const states = new Set(['available', 'unavailable', 'unsupported', 'error', 'unknown']);
const names = ['project', 'tasks', 'lifecycle', 'guards', 'roles', 'health', 'harness'];
const object = x => x !== null && typeof x === 'object' && !Array.isArray(x);
const string = x => typeof x === 'string';
const optional = x => x === null || string(x);
const array = (x, test) => Array.isArray(x) && x.every(test);
const adapterNames = new Map([['codex', 'Codex'], ['copilot', 'GitHub Copilot'], ['claude', 'Claude Code']]);

export function taskAdapter(lifecycle, taskId) {
  if (lifecycle?.status !== 'available') return null;
  return adapterNames.get(lifecycle.data.find(record => record.task_id === taskId)?.adapter) ?? null;
}

const validData = {
  project: x => object(x) && string(x.name) && x.binding_status === 'bound' && string(x.client) && string(x.release) && typeof x.update_available === 'boolean',
  tasks: x => array(x, v => object(v) && string(v.id) && string(v.title) && string(v.work_class)),
  lifecycle: x => array(x, v => object(v) && string(v.task_id) && optional(v.status) && optional(v.next_action) && optional(v.recorded_at) && (v.adapter == null || adapterNames.has(v.adapter))),
  guards: x => array(x, v => object(v) && string(v.task_id) && ['failure', 'outcome', 'resolution'].includes(v.kind) && optional(v.status) && optional(v.recorded_at)),
  roles: x => array(x, v => object(v) && string(v.id) && string(v.persona) && string(v.purpose) && string(v.activation) && array(v.capabilities, string)),
  health: x => object(x) && ['current', 'migration-required', 'missing'].includes(x.memory_schema) && typeof x.release_present === 'boolean',
  harness: x => object(x) && Number.isSafeInteger(x.snapshot_start) && x.snapshot_start >= 0 && Number.isSafeInteger(x.snapshot_end) && x.snapshot_end >= x.snapshot_start && string(x.snapshot_sha256) && string(x.generated_at) && ((x.signals === undefined && x.signal_count === undefined) || (Number.isSafeInteger(x.signal_count) && x.signal_count >= 0 && array(x.signals, s => object(s) && string(s.at) && string(s.category) && optional(s.task_id) && optional(s.artifact)) && x.signals.length <= 100 && x.signal_count >= x.signals.length)),
};

export function exportFreshness(timestamp, now = Date.now()) {
  const parsed = typeof timestamp === 'string' ? Date.parse(timestamp) : NaN;
  const age = now - parsed;
  if (!Number.isFinite(now) || !Number.isFinite(age) || age < 0) return {state:'unknown', ageMinutes:null};
  return {state:age < 86400000 ? 'fresh' : 'stale', ageMinutes:Math.floor(age / 60000)};
}

export function nextFreshnessDelay(timestamp, now) {
  const stamp=typeof timestamp==='string'?Date.parse(timestamp):NaN;
  if (!Number.isFinite(stamp) || !Number.isFinite(now)) return null;
  const boundary=stamp+86400000;
  return Math.max(1, Math.min(60000, boundary>now ? boundary-now : 60000));
}

export function validSnapshot(snapshot) {
  if (!object(snapshot) || snapshot.schema_version !== 1 || !string(snapshot.captured_at) || !object(snapshot.sources)) return false;
  if (Object.keys(snapshot.sources).length !== names.length || Object.keys(snapshot.sources).some(name => !names.includes(name))) return false;
  return names.every(name => {
    const source = snapshot.sources[name];
    if (!object(source) || !states.has(source.status) || !optional(source.observed_at) || !optional(source.reason)) return false;
    return source.status === 'available' ? source.reason === null && validData[name](source.data) : source.data === null;
  });
}
