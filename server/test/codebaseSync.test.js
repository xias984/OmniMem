import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { syncCodebase } from '../src/codebaseSync.js';

const clone = value => structuredClone(value);
const gitBlob = text => createHash('sha1').update(`blob ${Buffer.byteLength(text)}\0`).update(text).digest('hex');
const oid = value => createHash('sha1').update(value).digest('hex');
const binding = (project_id = 'p', source_id = 's') => ({ project_id, source_id, namespace: 'ns', policy_version: '1', chunk_version: '1', embedding_version: '1' });
function manifest(b, commit, files) {
  return { project_id: b.project_id, source_id: b.source_id, namespace: b.namespace, commit: oid(commit), tree: oid(`tree:${commit}`), files: Object.entries(files).sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0).map(([path, text]) => ({ path, blob_sha: gitBlob(text), size: Buffer.byteLength(text) })) };
}
function store() {
  const active = new Map(), generations = new Map(), stages = new Map(), blobs = new Map();
  const calls = { embeds: [], writes: 0, discarded: 0 };
  let serial = 0;
  const key = b => `${b.project_id}/${b.source_id}/${b.namespace}`;
  const ports = {
    async readActive(b) { return clone(active.get(key(b)) ?? null); },
    async beginStage(b, input) { const stage_id = String(++serial); stages.set(stage_id, { key: key(b), input: clone(input), rows: [] }); return { stage_id }; },
    async readBlob(b, { path, blob_sha }) { const value = blobs.get(`${key(b)}/${path}/${blob_sha}`); if (value === undefined) throw Error('missing blob'); return Buffer.from(value); },
    async embed(b, input) { calls.embeds.push([key(b), input.path, input.index, input.text]); return [input.text.length, input.index + 1]; },
    async readUnchanged(b, { generation, path, blob_sha }) { const rows = generations.get(`${key(b)}/${generation}`); if (!rows) throw Error('missing generation'); return clone(rows.filter(row => row.metadata.path === path && row.metadata.blob_sha === blob_sha)); },
    async upsert(b, { stage_id, rows }) { const stage = stages.get(stage_id); assert.equal(stage.key, key(b)); stage.rows = clone(rows); calls.writes++; },
    async inspectStage(b, { stage_id }) { const stage = stages.get(stage_id); assert.equal(stage.key, key(b)); return { rows: clone(stage.rows), manifest_digest: stage.input.manifest_digest }; },
    async compareAndSwap(b, { stage_id, expected_generation, expected_manifest_digest, next }) {
      const current = active.get(key(b));
      if ((current?.generation ?? null) !== expected_generation || (current?.manifest_digest ?? null) !== expected_manifest_digest) return false;
      const stage = stages.get(stage_id); assert.equal(stage.key, key(b));
      generations.set(`${key(b)}/${next.generation}`, clone(stage.rows)); active.set(key(b), clone(next)); stage.promoted = true; return true;
    },
    async stageStatus(b, { stage_id }) { const stage = stages.get(stage_id); return stage?.key === key(b) ? (stage.promoted ? 'active' : 'owned_inactive') : 'unknown'; },
    async discardStage(b, { stage_id }) { assert.equal(await ports.stageStatus(b, { stage_id }), 'owned_inactive'); stages.delete(stage_id); calls.discarded++; }
  };
  return { ports, calls, active, generations, stages, put(b, files) { for (const [path, text] of Object.entries(files)) blobs.set(`${key(b)}/${path}/${gitBlob(text)}`, Buffer.from(text)); }, rows(b) { const a = active.get(key(b)); return clone(generations.get(`${key(b)}/${a.generation}`)); } };
}
const delta = (added = [], changed = [], deleted = []) => ({ added, changed, deleted });

test('incremental revisions reuse unchanged vectors and omit removed and obsolete chunks', async () => {
  const s = store(), b = binding();
  const firstFiles = { 'a.txt': 'a'.repeat(1500), 'keep.txt': 'keep', 'remove.txt': 'remove' };
  s.put(b, firstFiles);
  const first = await syncCodebase({ binding: b, manifest: manifest(b, 'one', firstFiles), delta: null }, s.ports);
  assert.equal(first.status, 'committed');
  assert.equal(first.receipt.chunk_count, 4);
  const oldKeep = s.rows(b).find(row => row.metadata.path === 'keep.txt');
  const secondFiles = { 'a.txt': 'short', 'keep.txt': 'keep', 'new.txt': 'new' };
  s.put(b, secondFiles);
  s.calls.embeds.length = 0;
  const m = manifest(b, 'two', secondFiles);
  const second = await syncCodebase({ binding: b, manifest: m, delta: delta(['new.txt'], ['a.txt'], ['remove.txt']) }, s.ports);
  assert.equal(second.receipt.chunk_count, 3);
  assert.deepEqual(s.calls.embeds.map(x => x.slice(1, 3)), [['a.txt', 0], ['new.txt', 0]]);
  const rows = s.rows(b);
  assert.deepEqual(rows.map(row => row.metadata.path), ['a.txt', 'keep.txt', 'new.txt']);
  const keep = rows.find(row => row.metadata.path === 'keep.txt');
  assert.equal(keep.id, oldKeep.id);
  assert.deepEqual(keep.vector, oldKeep.vector);
  assert.equal(keep.metadata.commit, m.commit);
  const writes = s.calls.writes, embeds = s.calls.embeds.length;
  assert.equal((await syncCodebase({ binding: b, manifest: m, delta: null }, s.ports)).status, 'noop');
  assert.equal(s.calls.writes, writes); assert.equal(s.calls.embeds.length, embeds);
});

test('project and source scopes remain independent', async () => {
  const s = store();
  for (const b of [binding('p', 's'), binding('q', 's'), binding('p', 't')]) {
    const files = { 'same': 'content' }; s.put(b, files);
    await syncCodebase({ binding: b, manifest: manifest(b, 'one', files), delta: null }, s.ports);
  }
  assert.equal(s.active.size, 3);
  assert.equal(new Set([...s.generations.values()].map(rows => rows[0].id)).size, 3);
});

test('readback and embedding failures preserve active revision and permit retry', async () => {
  const s = store(), b = binding(), first = { a: 'old' }, next = { a: 'new' };
  s.put(b, first); s.put(b, next);
  await syncCodebase({ binding: b, manifest: manifest(b, 'one', first), delta: null }, s.ports);
  const previous = await s.ports.readActive(b);
  const request = { binding: b, manifest: manifest(b, 'two', next), delta: delta([], ['a']) };
  const embed = s.ports.embed;
  s.ports.embed = async () => { throw Error('embedding failed'); };
  await assert.rejects(syncCodebase(request, s.ports), /embedding failed/);
  assert.deepEqual(await s.ports.readActive(b), previous);
  s.ports.embed = embed;
  const inspect = s.ports.inspectStage;
  s.ports.inspectStage = async (...args) => { const result = await inspect(...args); result.rows[0].text = 'tampered'; return result; };
  await assert.rejects(syncCodebase(request, s.ports), /readback/);
  assert.deepEqual(await s.ports.readActive(b), previous);
  s.ports.inspectStage = inspect;
  assert.equal((await syncCodebase(request, s.ports)).status, 'committed');
  assert.equal((await syncCodebase({ ...request, delta: null }, s.ports)).status, 'noop');
});

test('CAS conflicts and uncertain outcomes do not discard active or unknown stages', async () => {
  const s = store(), b = binding(), files = { a: 'one' }; s.put(b, files);
  const request = { binding: b, manifest: manifest(b, 'one', files), delta: null };
  const cas = s.ports.compareAndSwap;
  s.ports.compareAndSwap = async () => false;
  await assert.rejects(syncCodebase(request, s.ports), /conflict/);
  assert.equal(await s.ports.readActive(b), null);
  s.ports.compareAndSwap = async (...args) => { await cas(...args); throw Error('lost response'); };
  s.ports.stageStatus = async () => 'unknown';
  const discarded = s.calls.discarded;
  await assert.rejects(syncCodebase(request, s.ports), /lost response/);
  assert.equal(s.calls.discarded, discarded);
  assert.equal((await syncCodebase(request, s.ports)).status, 'noop');
});

test('invalid scope, manifests, blobs, configuration and deltas fail closed', async () => {
  const s = store(), b = binding(), files = { a: 'old' }; s.put(b, files);
  const m = manifest(b, 'one', files);
  await syncCodebase({ binding: b, manifest: m, delta: null }, s.ports);
  const previous = await s.ports.readActive(b);
  const changed = manifest(b, 'two', { a: 'new' }); s.put(b, { a: 'new' });
  const requests = [
    { binding: b, manifest: { ...changed, source_id: 'other' }, delta: delta([], ['a']) },
    { binding: b, manifest: { ...changed, namespace: 'other' }, delta: delta([], ['a']) },
    { binding: b, manifest: { ...changed, project_id: 'other' }, delta: delta([], ['a']) },
    { binding: b, manifest: { ...changed, files: [changed.files[0], changed.files[0]] }, delta: delta([], ['a']) },
    { binding: b, manifest: changed, delta: delta() },
    { binding: b, manifest: changed, delta: null },
    { binding: { ...b, chunk_version: '2' }, manifest: changed, delta: delta([], ['a']) }
  ];
  for (const request of requests) await assert.rejects(syncCodebase(request, s.ports));
  const read = s.ports.readBlob;
  s.ports.readBlob = async () => Buffer.from('bad');
  await assert.rejects(syncCodebase({ binding: b, manifest: changed, delta: delta([], ['a']) }, s.ports), /Blob/);
  s.ports.readBlob = read;
  assert.deepEqual(await s.ports.readActive(b), previous);
});

test('strict text and chunk boundaries', async () => {
  const s = store(), b = binding(), files = { a: 'x'.repeat(800), empty: '' }; s.put(b, files);
  const result = await syncCodebase({ binding: b, manifest: manifest(b, 'one', files), delta: null }, s.ports);
  assert.equal(result.receipt.chunk_count, 1);
  const bad = { a: 'bad\u0001text', empty: '' }; s.put(b, bad);
  await assert.rejects(syncCodebase({ binding: b, manifest: manifest(b, 'two', bad), delta: delta([], ['a']) }, s.ports), /text/);
});

test('incremental retry after lost durable acknowledgement is a side-effect-free noop', async () => {
  const s = store(), b = binding(), first = { a: 'old', gone: 'gone' }, next = { a: 'new', added: 'added' };
  s.put(b, first); s.put(b, next);
  await syncCodebase({ binding: b, manifest: manifest(b, 'one', first), delta: null }, s.ports);
  const request = { binding: b, manifest: manifest(b, 'two', next), delta: delta(['added'], ['a'], ['gone']) };
  const cas = s.ports.compareAndSwap;
  s.ports.compareAndSwap = async (...args) => { await cas(...args); throw Error('lost response'); };
  await assert.rejects(syncCodebase(request, s.ports), /lost response/);
  const previous = await s.ports.readActive(b), writes = s.calls.writes, embeds = s.calls.embeds.length;
  assert.deepEqual(await syncCodebase(request, s.ports), { status: 'noop', generation: previous.generation, receipt: previous.receipt });
  assert.equal(s.calls.writes, writes); assert.equal(s.calls.embeds.length, embeds);
  for (const bad of [delta(['../../../x']), delta(['a'], ['a']), delta([], [], ['a']), delta(['absent']), delta(['added','added'])]) {
    await assert.rejects(syncCodebase({ ...request, delta: bad }, s.ports), /delta/);
  }
  assert.deepEqual(await s.ports.readActive(b), previous);
});

test('manifest object IDs must be strings, not coercible values', async () => {
  const s = store(), b = binding(), files = { a: 'old' }; s.put(b, files);
  const m = manifest(b, 'one', files);
  for (const invalid of [{...m,commit:[m.commit]}, {...m,tree:[m.tree]}, {...m,files:[{...m.files[0],blob_sha:[m.files[0].blob_sha]}]}]) {
    await assert.rejects(syncCodebase({ binding:b, manifest:invalid, delta:null },s.ports), /manifest/);
  }
  assert.equal(s.calls.writes, 0); assert.equal(s.active.size, 0);
});
