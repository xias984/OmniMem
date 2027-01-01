import { createHash } from 'node:crypto';
import { TextDecoder } from 'node:util';

// All ports are asynchronous and receive the trusted binding first. readActive
// exposes only the active snapshot. beginStage creates an invocation-owned,
// private stage. upsert writes only to that stage; inspectStage reads it back.
// compareAndSwap atomically promotes the inspected receipt only when both
// expected active identifiers match. stageStatus must positively establish
// ownership and inactivity before discardStage may remove a stage. A rejected
// CAS can have an unknown outcome, so recovery belongs to the durable port.
// The Git adapter authenticates ancestry and supplies the verified delta;
// this coordinator checks that delta against both complete manifests.

const LIMIT = 10000;
const MAX_BYTES = 1024 * 1024;
const identity = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const sha1 = /^[0-9a-f]{40}$/;
const sha256 = /^[0-9a-f]{64}$/;
const bindingKeys = ['project_id', 'source_id', 'namespace', 'policy_version', 'chunk_version', 'embedding_version'];
const manifestKeys = ['project_id', 'source_id', 'namespace', 'commit', 'tree', 'files'];
const fileKeys = ['path', 'blob_sha', 'size'];
const rowKeys = ['id', 'text', 'vector', 'metadata'];
const metadataKeys = ['project_id', 'source_id', 'namespace', 'commit', 'path', 'blob_sha', 'index'];

function fail(message) { throw new Error(message); }
function object(value, keys, label) {
  if (!value || typeof value !== 'object' || Array.isArray(value) || Object.getPrototypeOf(value) !== Object.prototype ||
      Object.keys(value).sort().join('\0') !== [...keys].sort().join('\0')) fail(`Invalid ${label}`);
}
function canonical(value) {
  if (value === null || typeof value === 'boolean' || typeof value === 'string') return JSON.stringify(value);
  if (typeof value === 'number' && Number.isFinite(value)) return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(canonical).join(',')}]`;
  if (value && typeof value === 'object' && Object.getPrototypeOf(value) === Object.prototype) {
    return `{${Object.keys(value).sort().map(key => `${JSON.stringify(key)}:${canonical(value[key])}`).join(',')}}`;
  }
  return fail('Noncanonical value');
}
function hash(value) { return createHash('sha256').update(value).digest('hex'); }
function digest(value) { return hash(canonical(value)); }
function validateBinding(binding) {
  object(binding, bindingKeys, 'binding');
  for (const key of bindingKeys) {
    if (typeof binding[key] !== 'string' || !identity.test(binding[key])) fail('Invalid binding');
  }
}
function validPath(path) {
  return typeof path === 'string' && path.length > 0 && path.length <= 4096 &&
    !path.startsWith('/') && !path.includes('\\') &&
    !/[\u0000-\u001f\u007f-\u009f\ud800-\udfff]/u.test(path) &&
    path.split('/').every(part => part && part !== '.' && part !== '..');
}
function validateManifest(manifest, binding) {
  object(manifest, manifestKeys, 'manifest');
  for (const key of ['project_id', 'source_id', 'namespace']) {
    if (manifest[key] !== binding[key]) fail('Manifest scope mismatch');
  }
  if (typeof manifest.commit !== 'string' || typeof manifest.tree !== 'string' || !sha1.test(manifest.commit) || !sha1.test(manifest.tree) || !Array.isArray(manifest.files) || manifest.files.length > LIMIT) fail('Invalid manifest');
  let previous = null;
  for (const file of manifest.files) {
    object(file, fileKeys, 'file');
    if (!validPath(file.path) || typeof file.blob_sha !== 'string' || !sha1.test(file.blob_sha) || !Number.isSafeInteger(file.size) || file.size < 0 || file.size > MAX_BYTES ||
        (previous !== null && previous >= file.path)) fail('Invalid manifest file');
    previous = file.path;
  }
}
function chunkId(binding, file, index) {
  return digest({ project_id: binding.project_id, source_id: binding.source_id, namespace: binding.namespace,
    path: file.path, blob_sha: file.blob_sha, index, policy_version: binding.policy_version,
    chunk_version: binding.chunk_version, embedding_version: binding.embedding_version });
}
function metadata(binding, manifest, file, index) {
  return { project_id: binding.project_id, source_id: binding.source_id, namespace: binding.namespace,
    commit: manifest.commit, path: file.path, blob_sha: file.blob_sha, index };
}
function validateVector(vector) {
  if (!Array.isArray(vector) || vector.length === 0 || vector.length > LIMIT || !vector.every(n => typeof n === 'number' && Number.isFinite(n))) fail('Invalid vector');
}
function validateText(text) {
  if (typeof text !== 'string' || /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f\ud800-\udfff]/u.test(text)) fail('Invalid text');
}
function splitText(text) {
  const points = Array.from(text);
  const chunks = [];
  for (let start = 0; start < points.length; start += 720) {
    chunks.push(points.slice(start, start + 800).join(''));
    if (start + 800 >= points.length) break;
  }
  return chunks;
}
function sortedRows(rows) { return [...rows].sort((a, b) => a.id < b.id ? -1 : a.id > b.id ? 1 : 0); }
function receiptFor(generation, manifestDigest, rows) {
  return { generation, manifest_digest: manifestDigest, chunk_count: rows.length, rows_digest: digest(sortedRows(rows)) };
}
function validateReceipt(receipt, generation, manifestDigest) {
  object(receipt, ['generation', 'manifest_digest', 'chunk_count', 'rows_digest'], 'receipt');
  if (receipt.generation !== generation || receipt.manifest_digest !== manifestDigest ||
      !Number.isSafeInteger(receipt.chunk_count) || receipt.chunk_count < 0 || receipt.chunk_count > LIMIT ||
      typeof receipt.rows_digest !== 'string' || !sha256.test(receipt.rows_digest)) fail('Invalid active receipt');
}
function generationFor(binding, manifest, manifestDigest) {
  return digest({ binding, commit: manifest.commit, manifest_digest: manifestDigest });
}
function validateDelta(delta, prior, manifest) {
  object(delta, ['added', 'changed', 'deleted'], 'delta');
  const before = new Map(prior.files.map(file => [file.path, file]));
  const after = new Map(manifest.files.map(file => [file.path, file]));
  const expected = { added: [], changed: [], deleted: [] };
  for (const file of manifest.files) {
    const old = before.get(file.path);
    if (!old) expected.added.push(file.path);
    else if (old.blob_sha !== file.blob_sha || old.size !== file.size) expected.changed.push(file.path);
  }
  for (const file of prior.files) if (!after.has(file.path)) expected.deleted.push(file.path);
  for (const key of Object.keys(expected)) {
    if (!Array.isArray(delta[key]) || canonical(delta[key]) !== canonical(expected[key])) fail('Invalid or unsupported delta');
  }
}
// A durable acknowledgement may be lost after promotion. An exact active
// generation is already committed; the prior manifest is no longer available.
// Check only the retry's bounded shape and consistency with the active manifest.
// Never stage, embed, or reapply an already committed delta.
function validateRetryDelta(delta, manifest) {
  object(delta, ['added', 'changed', 'deleted'], 'delta');
  const current = new Set(manifest.files.map(file => file.path));
  const seen = new Set();
  for (const key of ['added', 'changed', 'deleted']) {
    const paths = delta[key];
    if (!Array.isArray(paths) || paths.length > LIMIT) fail('Invalid retry delta');
    let previous = null;
    for (const path of paths) {
      if (!validPath(path) || seen.has(path) || (previous !== null && previous >= path) ||
          current.has(path) !== (key !== 'deleted')) fail('Invalid retry delta');
      seen.add(path);
      previous = path;
    }
  }
}
function validateUnchanged(rows, binding, oldManifest, file) {
  if (!Array.isArray(rows) || rows.length > LIMIT) fail('Invalid unchanged rows');
  const texts = [];
  for (let index = 0; index < rows.length; index++) {
    const row = rows[index];
    object(row, rowKeys, 'row');
    object(row.metadata, metadataKeys, 'metadata');
    validateText(row.text);
    validateVector(row.vector);
    if (!row.text || row.id !== chunkId(binding, file, index) ||
        canonical(row.metadata) !== canonical(metadata(binding, oldManifest, file, index))) fail('Invalid unchanged provenance');
    texts.push(row.text);
  }
  // Reconstruct the original text from overlapping chunks and verify its blob.
  let text = '';
  for (let i = 0; i < texts.length; i++) {
    const points = Array.from(texts[i]);
    if (i === 0) text = texts[i];
    else {
      const previous = Array.from(texts[i - 1]);
      if (previous.length !== 800 || previous.slice(720).join('') !== points.slice(0, 80).join('')) fail('Invalid chunk overlap');
      text += points.slice(80).join('');
    }
  }
  if (canonical(splitText(text)) !== canonical(texts)) fail('Invalid chunk sequence');
  const bytes = Buffer.from(text, 'utf8');
  verifyBlob(bytes, file);
  return rows;
}
function verifyBlob(bytes, file) {
  if (bytes.length !== file.size) fail('Blob size mismatch');
  const actual = createHash('sha1').update(`blob ${bytes.length}\0`).update(bytes).digest('hex');
  if (actual !== file.blob_sha) fail('Blob hash mismatch');
}
function decodeBlob(value, file) {
  if (!(value instanceof Uint8Array)) fail('Invalid blob');
  const bytes = Buffer.from(value);
  verifyBlob(bytes, file);
  let text;
  try { text = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes); }
  catch { fail('Invalid UTF-8'); }
  validateText(text);
  return text;
}

export async function syncCodebase(request, ports) {
  object(request, ['binding', 'manifest', 'delta'], 'request');
  const { binding, manifest, delta } = request;
  validateBinding(binding);
  validateManifest(manifest, binding);
  const manifestDigest = digest(manifest);
  const generation = generationFor(binding, manifest, manifestDigest);
  const active = await ports.readActive(binding);
  if (active !== null) {
    object(active, ['generation', 'manifest', 'manifest_digest', 'binding', 'receipt'], 'active snapshot');
    validateBinding(active.binding);
    if (canonical(active.binding) !== canonical(binding)) fail('Configuration mismatch; rebuild required');
    validateManifest(active.manifest, binding);
    if (active.manifest_digest !== digest(active.manifest) || active.generation !== generationFor(binding, active.manifest, active.manifest_digest)) fail('Invalid active snapshot');
    validateReceipt(active.receipt, active.generation, active.manifest_digest);
    if (active.generation === generation) {
      if (delta !== null) validateRetryDelta(delta, manifest);
      return { status: 'noop', generation, receipt: active.receipt };
    }
    if (delta === null) fail('Verified delta required; rebuild required');
    validateDelta(delta, active.manifest, manifest);
  } else if (delta !== null) fail('Initial sync requires null delta');

  // Read every prior row, including deleted and changed files, to authenticate
  // the complete active receipt before relying on any part of the snapshot.
  const oldRows = new Map();
  if (active) {
    let all = [];
    for (const file of active.manifest.files) {
      const rows = await ports.readUnchanged(binding, { generation: active.generation, path: file.path, blob_sha: file.blob_sha });
      validateUnchanged(rows, binding, active.manifest, file);
      all.push(...rows);
      if (all.length > LIMIT) fail('Too many chunks');
      oldRows.set(file.path, rows);
    }
    if (canonical(receiptFor(active.generation, active.manifest_digest, all)) !== canonical(active.receipt)) fail('Incomplete active snapshot; rebuild required');
  }

  let stageId;
  let casAttempted = false;
  try {
    const stage = await ports.beginStage(binding, { generation, manifest_digest: manifestDigest, manifest });
    object(stage, ['stage_id'], 'stage');
    if (typeof stage.stage_id !== 'string' || !stage.stage_id) fail('Invalid stage');
    stageId = stage.stage_id;
    const changed = new Set(active ? [...delta.added, ...delta.changed] : manifest.files.map(file => file.path));
    const rows = [];
    for (const file of manifest.files) {
      if (!changed.has(file.path)) {
        for (const old of oldRows.get(file.path)) rows.push({ ...old, vector: [...old.vector], metadata: metadata(binding, manifest, file, old.metadata.index) });
      } else {
        const text = decodeBlob(await ports.readBlob(binding, { path: file.path, blob_sha: file.blob_sha }), file);
        const chunks = splitText(text);
        if (rows.length + chunks.length > LIMIT) fail('Too many chunks');
        for (let index = 0; index < chunks.length; index++) {
          const vector = await ports.embed(binding, { text: chunks[index], path: file.path, blob_sha: file.blob_sha, index });
          validateVector(vector);
          rows.push({ id: chunkId(binding, file, index), text: chunks[index], vector: [...vector], metadata: metadata(binding, manifest, file, index) });
        }
      }
      if (rows.length > LIMIT) fail('Too many chunks');
    }
    if (new Set(rows.map(row => row.id)).size !== rows.length) fail('Duplicate chunk ID');
    await ports.upsert(binding, { stage_id: stageId, rows });
    const inspected = await ports.inspectStage(binding, { stage_id: stageId });
    object(inspected, ['rows', 'manifest_digest'], 'stage inspection');
    if (!Array.isArray(inspected.rows) || inspected.rows.length !== rows.length || inspected.manifest_digest !== manifestDigest ||
        canonical(sortedRows(inspected.rows)) !== canonical(sortedRows(rows))) fail('Stage readback mismatch');
    const receipt = receiptFor(generation, manifestDigest, rows);
    casAttempted = true;
    const committed = await ports.compareAndSwap(binding, { stage_id: stageId,
      expected_generation: active?.generation ?? null, expected_manifest_digest: active?.manifest_digest ?? null,
      next: { generation, manifest, manifest_digest: manifestDigest, binding, receipt } });
    if (committed !== true) fail('CAS conflict');
    return { status: 'committed', generation, receipt };
  } catch (error) {
    if (stageId !== undefined) {
      try {
        // Even after a rejected CAS, status must prove this exact stage inactive.
        if (await ports.stageStatus(binding, { stage_id: stageId }) === 'owned_inactive') {
          await ports.discardStage(binding, { stage_id: stageId });
        }
      } catch { /* Leave uncertain staging for durable recovery. */ }
    }
    throw error;
  }
}
