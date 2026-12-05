#!/usr/bin/env node
/**
 * Zero-dependency Node regression tests for Browser/wwwroot-debug/automation-adapter.js.
 *
 * Covers PR #107 round-3 review findings:
 *   1. Immediate expiry of a second sim.wait while a first sim.wait is already pending:
 *      the receiver must be registered BEFORE flushDeferred() drains the completion queue,
 *      delivering the timeout response to the second caller exactly once while keeping
 *      the first caller pending until its own tick arrives.
 *   2. Non-string id validation (number, object, array, boolean) on sim.wait:
 *      rejected with INVALID_ARGS (stage: protocol) before internal ID substitution and
 *      without invoking DispatchAtTickBoundary, while omitted/null id remains accepted.
 */
import assert from 'node:assert/strict';

// Minimal browser globals so the real Browser/wwwroot-debug/automation-adapter.js runs in Node.
globalThis.location = { hash: '', pathname: '/', search: '' };
globalThis.history = { replaceState() {} };

const { installAutomationAdapter } = await import('./Browser/wwwroot-debug/automation-adapter.js');

let tick = 0;
const completed = [];
const activeWaits = [];
const dispatchedCommands = [];

const mockEntry = {
    GetRenderFrameJson() {
        return JSON.stringify({ version: 1, tick, width: 64, height: 32, spriteX: 8, spriteY: 8 });
    },
    DispatchAtTickBoundary(raw) {
        const req = JSON.parse(raw);
        dispatchedCommands.push(req);
        if (req.cmd === 'sim.wait') {
            const targetTick = req.args?.until?.tick ?? 0;
            if (req.timeoutMs === 1) {
                // Simulate a wait that parks (returns "") and expires immediately into C# completion queue.
                completed.push(JSON.stringify({
                    v: 1,
                    id: req.id,
                    ok: false,
                    tick,
                    error: { code: 'TIMEOUT', stage: 'wait', tick, message: 'wait expired immediately' },
                    meta: { transport: 'web-relay', host: 'browser-wasm', elapsedMs: 1, captureAvailable: false, domMirrorAvailable: true },
                }));
                return '';
            }
            if (tick >= targetTick) {
                return JSON.stringify({
                    v: 1,
                    id: req.id,
                    ok: true,
                    tick,
                    result: { tick, satisfied: true },
                    meta: { transport: 'web-relay', host: 'browser-wasm', elapsedMs: 0.1, captureAvailable: false, domMirrorAvailable: true },
                });
            }
            activeWaits.push({ id: req.id, targetTick });
            return '';
        }
        if (req.cmd === 'sim.step') {
            tick += req.args.ticks;
            for (let i = activeWaits.length - 1; i >= 0; i--) {
                if (tick >= activeWaits[i].targetTick) {
                    const w = activeWaits.splice(i, 1)[0];
                    completed.push(JSON.stringify({
                        v: 1,
                        id: w.id,
                        ok: true,
                        tick,
                        result: { tick, satisfied: true },
                        meta: { transport: 'web-relay', host: 'browser-wasm', elapsedMs: 0.2, captureAvailable: false, domMirrorAvailable: true },
                    }));
                }
            }
            return JSON.stringify({
                v: 1,
                id: req.id ?? '',
                ok: true,
                tick,
                result: { tick },
                meta: { transport: 'web-relay', host: 'browser-wasm', elapsedMs: 0.1, captureAvailable: false, domMirrorAvailable: true },
            });
        }
        throw new Error(`Unexpected mock cmd: ${req.cmd}`);
    },
    DrainDeferredResponses() {
        if (completed.length === 0) return '';
        const out = completed.join('\n');
        completed.length = 0;
        return out;
    },
    AdvanceRealtimeFrame() {
        return 0;
    },
};

installAutomationAdapter({
    entry: mockEntry,
    gpu: { available: false, adapterInfo: null },
    width: 64,
    height: 32,
    stepMode: 'manual',
    relayEnabled: false,
});

const api = globalThis.ludivium.automation;

// ---------------------------------------------------------------------------
// Test 1: Second sim.wait expires immediately while first sim.wait is pending
// ---------------------------------------------------------------------------
let wait1Count = 0;
let wait2Count = 0;
let wait1Resp = null;
let wait2Resp = null;

const p1 = api.dispatch({ v: 1, id: 'wait-1', cmd: 'sim.wait', args: { until: { tick: 10 } }, timeoutMs: 2000 }).then(r => {
    wait1Count++;
    wait1Resp = r;
    return r;
});
const p2 = api.dispatch({ v: 1, id: 'wait-2', cmd: 'sim.wait', args: { until: { tick: 20 } }, timeoutMs: 1 }).then(r => {
    wait2Count++;
    wait2Resp = r;
    return r;
});

const r2 = await Promise.race([
    p2,
    new Promise((_, rej) => setTimeout(() => rej(new Error('wait-2 response was dropped and hung')), 500)),
]);
assert.equal(wait2Count, 1, 'wait-2 must resolve exactly once');
assert.equal(r2.ok, false);
assert.equal(r2.id, 'wait-2');
assert.equal(r2.error.code, 'TIMEOUT');
assert.equal(r2.error.stage, 'wait');
assert.equal(wait1Count, 0, 'wait-1 must remain pending until tick 10');

const stepResp = await api.dispatch({ v: 1, id: 'step-10', cmd: 'sim.step', args: { ticks: 10 } });
assert.equal(stepResp.ok, true);
assert.equal(stepResp.tick, 10);

const r1 = await Promise.race([
    p1,
    new Promise((_, rej) => setTimeout(() => rej(new Error('wait-1 did not resolve after step 10')), 500)),
]);
assert.equal(wait1Count, 1, 'wait-1 must resolve exactly once');
assert.equal(wait2Count, 1, 'wait-2 count must remain 1');
assert.equal(r1.ok, true);
assert.equal(r1.id, 'wait-1');
assert.equal(r1.tick, 10);

// ---------------------------------------------------------------------------
// Test 2: Non-string id rejection on sim.wait vs omitted/null id acceptance
// ---------------------------------------------------------------------------
const beforeCount = dispatchedCommands.length;
for (const badId of [123, { nested: true }, [1, 2], true]) {
    const resp = await api.dispatch({ v: 1, id: badId, cmd: 'sim.wait', args: { until: { tick: 10 } }, timeoutMs: 100 });
    assert.equal(resp.ok, false, `non-string id ${JSON.stringify(badId)} must fail`);
    assert.equal(resp.id, '');
    assert.equal(resp.error.code, 'INVALID_ARGS');
    assert.equal(resp.error.stage, 'protocol');
    assert.equal(resp.tick, 10);
}
assert.equal(dispatchedCommands.length, beforeCount, 'non-string id must be rejected before DispatchAtTickBoundary');

const omittedResp = await api.dispatch({ v: 1, cmd: 'sim.wait', args: { until: { tick: 10 } }, timeoutMs: 100 });
assert.equal(omittedResp.ok, true);
assert.equal(omittedResp.id, '');
assert.equal(omittedResp.tick, 10);

const nullIdResp = await api.dispatch({ v: 1, id: null, cmd: 'sim.wait', args: { until: { tick: 10 } }, timeoutMs: 100 });
assert.equal(nullIdResp.ok, true);
assert.equal(nullIdResp.id, '');
assert.equal(nullIdResp.tick, 10);

console.log(JSON.stringify({
    passed: true,
    immediateExpiryWhilePending: { wait1Count, wait2Count, wait2Code: wait2Resp.error.code, wait1Tick: wait1Resp.tick },
    nonStringIdRejectedBeforeDispatch: true,
    omittedAndNullIdAccepted: true,
}));
process.exit(0);
