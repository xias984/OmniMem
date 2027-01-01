import { syncCodebase } from './codebaseSync.js';
import { createCodebaseStorage } from './codebaseStorage.js';

const identity = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const scopeKeys = ['project_id', 'source_id'];
const bindingKeys = [...scopeKeys, 'namespace', 'policy_version', 'chunk_version', 'embedding_version'];
const syncOps = new Set(['readActive', 'beginStage', 'readBlob', 'embed', 'readUnchanged', 'upsert', 'inspectStage', 'compareAndSwap', 'stageStatus', 'discardStage']);
const readOps = new Set(['readActive', 'queryActive']);

function error(code) {
  const e = new Error(code === 'INVALID' ? 'Invalid request' : code === 'DENIED' ? 'Access denied' : 'Service unavailable');
  e.code = code;
  return e;
}
function exact(value, keys) {
  return value !== null && typeof value === 'object' && !Array.isArray(value) &&
    Object.getPrototypeOf(value) === Object.prototype &&
    Object.keys(value).sort().join('\0') === [...keys].sort().join('\0');
}
function validScope(scope) {
  return exact(scope, scopeKeys) && scopeKeys.every(k => typeof scope[k] === 'string' && identity.test(scope[k]));
}
function validBinding(binding, scope) {
  return exact(binding, bindingKeys) && bindingKeys.every(k => typeof binding[k] === 'string' && identity.test(binding[k])) &&
    scopeKeys.every(k => binding[k] === scope[k]);
}
function sameBinding(a, b) {
  return exact(a, bindingKeys) && exact(b, bindingKeys) && bindingKeys.every(k => a[k] === b[k]);
}
function validText(text) {
  return typeof text === 'string' && Array.from(text).length >= 1 && Array.from(text).length <= 4096 &&
    !/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f\ud800-\udfff]/u.test(text);
}
function validateCaller(principal, scope) {
  if (typeof principal !== 'string' || principal.length === 0 || !validScope(scope)) throw error('INVALID');
}

export function createCodebaseService({ pool, chroma, resolveGrant, gitBridge, embedChunk, embedQuery }) {
  const locks = new Set();
  async function boundary(fn) {
    try { return await fn(); }
    catch (e) {
      if (e?.code === 'INVALID' || e?.code === 'DENIED' || e?.code === 'HOLD') throw error(e.code);
      throw error('HOLD');
    }
  }
  async function requestContext(principal, inputScope, operation) {
    const scope = structuredClone(inputScope);
    async function grant() {
      const value = await resolveGrant(principal, structuredClone(scope), operation);
      if (!validBinding(value, scope)) throw error('DENIED');
      return structuredClone(value);
    }
    const binding = await grant();
    async function recheck() {
      if (!sameBinding(binding, await grant())) throw error('DENIED');
    }
    let pinned = null;
    const storage = createCodebaseStorage({
      pool, chroma,
      authorize: async (candidate, op) => {
        if (!(operation === 'sync' ? syncOps : readOps).has(op) || !sameBinding(candidate, binding)) throw error('DENIED');
        await recheck();
        return true;
      },
      readBlob: async (candidate, request) => {
        if (!sameBinding(candidate, binding) || !pinned || !exact(request, ['path', 'blob_sha']) ||
            !Array.isArray(pinned.files) || !pinned.files.some(f => f.path === request.path && f.blob_sha === request.blob_sha)) throw error('HOLD');
        const bytes = await gitBridge.readBlob(principal, structuredClone(scope), structuredClone(pinned), request.path, request.blob_sha);
        if (!(bytes instanceof Uint8Array)) throw error('HOLD');
        return bytes;
      },
      embed: async (candidate, request) => {
        if (!sameBinding(candidate, binding)) throw error('DENIED');
        return embedChunk(request.text, structuredClone(binding));
      }
    });
    return { scope, binding, storage, ports: storage.createPorts(), recheck, pin: value => { pinned = structuredClone(value); } };
  }
  async function syncInternal(principal, scope, expected=null) {
      return boundary(async () => {
        validateCaller(principal, scope);
        const ctx = await requestContext(principal, scope, 'sync');
        const key = JSON.stringify([ctx.scope.project_id, ctx.scope.source_id]);
        if (locks.has(key)) throw error('HOLD');
        locks.add(key);
        try {
          const prior = await ctx.ports.readActive(ctx.binding);
          const prepared = await gitBridge.prepare(principal, structuredClone(ctx.scope), structuredClone(prior?.manifest ?? null));
          if (!exact(prepared, ['binding', 'manifest', 'delta']) || !sameBinding(prepared.binding, ctx.binding) ||
              !prepared.manifest || !scopeKeys.every(k => prepared.manifest[k] === ctx.scope[k])) throw error('HOLD');
          const request = structuredClone(prepared);
          if(expected!==null){
            if(!sameBinding(expected.binding,ctx.binding))throw error('DENIED');
            if(typeof expected.commit!=='string'||!(/^[a-f0-9]{40}$/).test(expected.commit))throw error('INVALID');
            if(request.manifest.commit!==expected.commit){await ctx.recheck();return {status:'superseded',commit:request.manifest.commit}}
          }
          ctx.pin(request.manifest);
          const result = await syncCodebase(request, ctx.ports);
          await ctx.recheck();
          return { status: result.status, commit: request.manifest.commit, generation: result.generation, receipt: result.receipt };
        } finally { locks.delete(key); }
      });
    }
  return {
    sync: (principal,scope)=>syncInternal(principal,scope),
    // Private persisted-job path; not exposed via public HTTP.
    syncExpected: (principal,scope,job)=>syncInternal(principal,scope,job),
    async status(principal, scope) {
      return boundary(async () => {
        validateCaller(principal, scope);
        const ctx = await requestContext(principal, scope, 'read');
        const active = await ctx.ports.readActive(ctx.binding);
        await ctx.recheck();
        return { status: active ? 'indexed' : 'not_indexed', commit: active?.manifest.commit ?? null, generation: active?.generation ?? null, freshness: 'unknown' };
      });
    },
    async query(principal, scope, request) {
      return boundary(async () => {
        validateCaller(principal, scope);
        if (!exact(request, ['query_text', 'limit']) || !validText(request.query_text) || !Number.isInteger(request.limit) || request.limit < 1 || request.limit > 50) throw error('INVALID');
        const queryText = request.query_text, limit = request.limit;
        const ctx = await requestContext(principal, scope, 'read');
        const active = await ctx.ports.readActive(ctx.binding);
        if (!active) {
          await ctx.recheck();
          return { status: 'not_indexed', commit: null, generation: null, rows: [], freshness: 'unknown' };
        }
        const vector = await embedQuery(queryText, structuredClone(ctx.binding));
        await ctx.recheck();
        const result = await ctx.storage.queryActive(ctx.binding, { vector, limit });
        if (!result || result.generation !== active.generation || result.commit !== active.manifest.commit) throw error('HOLD');
        await ctx.recheck();
        return { status: 'ok', commit: result.commit, generation: result.generation, rows: result.rows, freshness: 'unknown' };
      });
    }
  };
}
