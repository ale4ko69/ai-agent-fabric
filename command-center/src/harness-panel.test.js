import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import React from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {transformSync} from 'esbuild';

// Use the existing Vite dependency to load the actual JSX, without a browser or generated files.
const code = transformSync(readFileSync(new URL('./harness-panel.jsx', import.meta.url), 'utf8'), {loader:'jsx', format:'cjs'}).code;
const module = {exports:{}};
new Function('require', 'module', 'exports', code)(createRequire(import.meta.url), module, module.exports);
const {HarnessPanel} = module.exports;
const data = {snapshot_start:0, snapshot_end:10, snapshot_sha256:'a'.repeat(64), generated_at:'2026-01-01T00:00:00Z', signals:[], signal_count:0};
const render = (source, lang='en') => renderToStaticMarkup(React.createElement(HarnessPanel, {source, lang, state:s=>s.status, time:s=>s}));

test('empty and unavailable signals have different messages', () => {
  assert.match(render({status:'available', observed_at:'now', data}), /No signals in this window/);
  const unavailable = render({status:'unavailable', data:null});
  assert.match(unavailable, /unavailable/);
  assert.doesNotMatch(unavailable, /No signals in this window/);
  assert.match(render({status:'available', observed_at:'now', data}, 'ru'), /В этом окне нет сигналов/);
});

test('renders bounded records safely and describes real actions', () => {
  const signal={at:'now', category:'<unsafe>', task_id:'task', artifact:'evidence/file'};
  const html=render({status:'available', observed_at:'now', data:{...data, signals:Array(100).fill(signal), signal_count:101}});
  assert.match(html, /100 \/ 101 shown/);
  assert.match(html, /&lt;unsafe&gt;/);
  assert.doesNotMatch(html, /<unsafe>/);
  assert.match(html, /does not run an agent or save a report/);
  assert.match(html, /updates the cursor after prerequisites are met/);
  assert.doesNotMatch(html, /<button/i);
});
