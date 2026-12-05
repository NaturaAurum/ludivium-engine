function bytesToHex(buffer) {
    const view = new Uint8Array(buffer);
    let hex = '';
    for (let i = 0; i < view.length; i++) {
        hex += view[i].toString(16).padStart(2, '0');
    }
    return hex;
}

function bytesToBase64(bytes) {
    if (typeof bytes.toBase64 === 'function') {
        return bytes.toBase64();
    }
    let binary = '';
    for (let i = 0; i < bytes.length; i++) {
        binary += String.fromCharCode(bytes[i]);
    }
    return btoa(binary);
}

export function installAutomationAdapter({ entry, gpu, width, height, stepMode, relayEnabled }) {
    let busy = false;
    let captureInProgress = false;
    let deferredSeq = 0;
    const queue = [];
    const pendingDeferred = new Map();
    const clientId = `browser-${Math.random().toString(16).slice(2, 10)}`;

    // Read session-bound page token from URL fragment and immediately scrub it from the URL.
    let pageToken = '';
    if (location.hash.length > 1) {
        const hashParams = new URLSearchParams(location.hash.slice(1));
        pageToken = hashParams.get('pageToken') ?? '';
        history.replaceState(null, '', location.pathname + location.search);
    }

    function pageHeaders() {
        const headers = { 'Content-Type': 'application/json' };
        if (pageToken) {
            headers['X-Ludivium-Page-Token'] = pageToken;
        }
        return headers;
    }

    function makeMeta(elapsedMs, transport) {
        return {
            transport,
            host: 'browser-wasm',
            elapsedMs: Math.round(elapsedMs * 10000) / 10000,
            captureAvailable: gpu.available,
            domMirrorAvailable: true,
        };
    }

    function makeError(id, tick, code, stage, errTick, message, elapsedMs, transport) {
        return {
            v: 1,
            id: id ?? '',
            ok: false,
            tick,
            error: { code, stage, tick: errTick, message },
            meta: makeMeta(elapsedMs, transport),
        };
    }

    async function handleCapture(req, transport, started) {
        const encoding = req.args?.encoding ?? 'sha256';
        const frame = JSON.parse(entry.GetRenderFrameJson());
        if (encoding !== 'sha256' && encoding !== 'base64') {
            return makeError(
                req.id, frame.tick, 'INVALID_ARGS', 'capture', frame.tick,
                `unsupported capture encoding '${encoding}'`, performance.now() - started, transport);
        }
        if (!gpu.available || !gpu.device || !gpu.renderer) {
            return makeError(
                req.id, frame.tick, 'CAPTURE_FAILED', 'capture', frame.tick,
                `WebGPU capture unavailable: ${gpu.reason ?? 'no device'}`, performance.now() - started, transport);
        }
        if (frame.width !== width || frame.height !== height) {
            return makeError(
                req.id, frame.tick, 'CAPTURE_FAILED', 'capture', frame.tick,
                `frame size mismatch ${frame.width}x${frame.height}`, performance.now() - started, transport);
        }

        try {
            gpu.device.pushErrorScope('validation');
            gpu.renderer.render(() => gpu.renderer.drawBatch(0, 0, 1, frame.spriteY * 256 + frame.spriteX), frame.tick, true);
            const bytes = await gpu.renderer.readScene();
            const gpuErr = await gpu.device.popErrorScope();
            if (gpuErr) {
                return makeError(
                    req.id, frame.tick, 'CAPTURE_FAILED', 'capture', frame.tick,
                    `GPU validation error: ${gpuErr.message}`, performance.now() - started, transport);
            }
            const hashBuf = await crypto.subtle.digest('SHA-256', bytes);
            const sha256 = bytesToHex(hashBuf);
            const result = {
                width,
                height,
                format: 'rgba8unorm',
                rowBytes: width * 4,
                bytes: bytes.byteLength,
                sha256,
            };
            if (encoding === 'base64') {
                result.base64 = bytesToBase64(bytes);
            }
            return {
                v: 1,
                id: req.id ?? '',
                ok: true,
                tick: frame.tick,
                result,
                meta: makeMeta(performance.now() - started, transport),
            };
        } catch (err) {
            return makeError(
                req.id, frame.tick, 'CAPTURE_FAILED', 'capture', frame.tick,
                String(err), performance.now() - started, transport);
        }
    }

    function handleDomMirror(req, transport, started) {
        const action = req.args?.action;
        const frame = JSON.parse(entry.GetRenderFrameJson());
        if (action !== 'attach' && action !== 'detach') {
            return makeError(
                req.id, frame.tick, 'INVALID_ARGS', 'dom', frame.tick,
                "dom.mirror requires args.action 'attach' or 'detach'", performance.now() - started, transport);
        }
        const existing = document.getElementById('ludivium-automation-mirror');
        if (action === 'detach') {
            existing?.remove();
            return {
                v: 1,
                id: req.id ?? '',
                ok: true,
                tick: frame.tick,
                result: { attached: false, tick: frame.tick },
                meta: makeMeta(performance.now() - started, transport),
            };
        }

        // Request-scoped HTML snapshot generated once on demand (no per-frame sync).
        const snapResp = JSON.parse(entry.DispatchAtTickBoundary(JSON.stringify({
            v: 1, id: `${req.id ?? 'mirror'}-snap`, cmd: 'scene.snapshot', args: { format: 'html' },
        })));
        const html = snapResp.result.content;
        const container = existing ?? document.createElement('div');
        container.id = 'ludivium-automation-mirror';
        container.hidden = true;
        container.setAttribute('aria-hidden', 'true');
        container.setAttribute('data-tick', String(frame.tick));
        container.innerHTML = html;
        if (!existing) {
            document.body.appendChild(container);
        }
        return {
            v: 1,
            id: req.id ?? '',
            ok: true,
            tick: frame.tick,
            result: { attached: true, tick: frame.tick },
            meta: makeMeta(performance.now() - started, transport),
        };
    }

    function flushDeferred() {
        if (pendingDeferred.size === 0) return;
        const raw = entry.DrainDeferredResponses();
        if (!raw) return;
        for (const line of raw.split('\n')) {
            if (!line) continue;
            const resp = JSON.parse(line);
            const rec = pendingDeferred.get(resp.id);
            if (rec) {
                pendingDeferred.delete(resp.id);
                resp.id = rec.originalId;
                if (resp.meta) resp.meta.transport = rec.transport;
                rec.resolve(resp);
            }
        }
    }

    async function processOne(rawJson, transport) {
        const started = performance.now();
        let req;
        try {
            req = typeof rawJson === 'string' ? JSON.parse(rawJson) : rawJson;
        } catch (err) {
            const frame = JSON.parse(entry.GetRenderFrameJson());
            return {
                deferred: false,
                response: makeError('', frame.tick, 'INVALID_ARGS', 'protocol', frame.tick, `invalid json: ${err.message}`, performance.now() - started, transport),
            };
        }

        if (req !== null && typeof req === 'object' && !Array.isArray(req)
            && req.id !== undefined && req.id !== null && typeof req.id !== 'string') {
            const frame = JSON.parse(entry.GetRenderFrameJson());
            const gotType = Array.isArray(req.id) ? 'array' : typeof req.id;
            return {
                deferred: false,
                response: makeError(
                    '',
                    frame.tick,
                    'INVALID_ARGS',
                    'protocol',
                    frame.tick,
                    `invalid id type: expected string or null, got ${gotType}`,
                    performance.now() - started,
                    transport,
                ),
            };
        }

        if (req && req.v === 1 && req.cmd === 'screen.capture') {
            captureInProgress = true;
            try {
                return { deferred: false, response: await handleCapture(req, transport, started) };
            } finally {
                captureInProgress = false;
            }
        }
        if (req && req.v === 1 && req.cmd === 'dom.mirror') {
            return { deferred: false, response: handleDomMirror(req, transport, started) };
        }

        if (req && req.v === 1 && req.cmd === 'sim.wait') {
            const originalId = typeof req.id === 'string' ? req.id : '';
            const internalId = `__ld_wait_${++deferredSeq}__`;
            const wirePayload = JSON.stringify({ ...req, id: internalId });

            // Register receiver BEFORE dispatching or flushing so an immediately-expired wait
            // is never dropped when flushDeferred() drains the C# completion queue.
            const deferredPromise = new Promise(resolve => {
                pendingDeferred.set(internalId, { originalId, transport, resolve });
            });

            let immediate;
            try {
                immediate = entry.DispatchAtTickBoundary(wirePayload);
            } catch (err) {
                pendingDeferred.delete(internalId);
                throw err;
            }

            if (immediate) {
                pendingDeferred.delete(internalId);
                flushDeferred();
                const resp = JSON.parse(immediate);
                resp.id = originalId;
                if (resp.meta) resp.meta.transport = transport;
                return { deferred: false, response: resp };
            }

            flushDeferred();
            return { deferred: true, promise: deferredPromise };
        }

        const payload = typeof rawJson === 'string' ? rawJson : JSON.stringify(rawJson);
        const immediate = entry.DispatchAtTickBoundary(payload);
        flushDeferred();
        if (immediate) {
            const resp = JSON.parse(immediate);
            if (resp.meta) resp.meta.transport = transport;
            return { deferred: false, response: resp };
        }

        return {
            deferred: false,
            response: makeError(typeof req?.id === 'string' ? req.id : '', null, 'INVALID_ARGS', 'protocol', null, 'unexpected deferred command', performance.now() - started, transport),
        };
    }

    async function drainQueue() {
        if (busy) return;
        busy = true;
        try {
            while (queue.length > 0) {
                const item = queue.shift();
                try {
                    const outcome = await processOne(item.rawJson, item.transport);
                    if (outcome.deferred) {
                        // Resolve caller's promise when the wait eventually completes,
                        // while immediately continuing to drain subsequent commands (e.g. sim.step).
                        outcome.promise.then(item.resolve, item.reject);
                    } else {
                        item.resolve(outcome.response);
                    }
                } catch (err) {
                    item.reject(err);
                }
            }
            flushDeferred();
        } finally {
            busy = false;
        }
    }

    function enqueueCommand(rawJson, transport = 'in-page') {
        return new Promise((resolve, reject) => {
            queue.push({ rawJson, transport, resolve, reject });
            void drainQueue();
        });
    }

    // Periodic tick-boundary pump for realtime stepping (Q5) and deferred sim.wait timeouts.
    let lastTs = performance.now();
    function tickPump() {
        const now = performance.now();
        const deltaMs = now - lastTs;
        lastTs = now;
        // Never advance ticks while a WebGPU capture is in flight (§6.1-6).
        if (!captureInProgress && stepMode === 'realtime') {
            entry.AdvanceRealtimeFrame(deltaMs);
        }
        flushDeferred();
        setTimeout(tickPump, 5);
    }
    setTimeout(tickPump, 5);

    // Expose debug-only in-page API (internal/diagnostic path).
    globalThis.ludivium = globalThis.ludivium || {};
    globalThis.ludivium.automation = Object.freeze({
        version: 1,
        clientId,
        stepMode,
        captureAvailable: gpu.available,
        adapterInfo: gpu.adapterInfo,
        dispatch: cmd => enqueueCommand(cmd, 'in-page'),
    });

    async function pollRelayLoop() {
        async function postReply(reqId, execStart, response) {
            const pageElapsedMs = Math.round((performance.now() - execStart) * 10000) / 10000;
            if (response && response.meta) {
                response.meta.pageElapsedMs = pageElapsedMs;
            }
            try {
                await fetch('/__dev/automation/reply', {
                    method: 'POST',
                    headers: pageHeaders(),
                    body: JSON.stringify({ client: clientId, reqId, response }),
                });
            } catch {
                // Relay closed or unreachable
            }
        }

        while (true) {
            try {
                const res = await fetch('/__dev/automation/poll', {
                    method: 'POST',
                    headers: pageHeaders(),
                    body: JSON.stringify({ client: clientId, captureAvailable: gpu.available, stepMode }),
                });
                if (!res.ok) {
                    await new Promise(r => setTimeout(r, 150));
                    continue;
                }
                const msg = await res.json();
                if (msg.action !== 'command') {
                    continue;
                }
                const execStart = performance.now();
                const responsePromise = enqueueCommand(msg.payload, 'web-relay');
                if (msg.payload?.cmd === 'sim.wait') {
                    // Do not block the relay poll loop while a deferred sim.wait awaits subsequent sim.step commands.
                    void responsePromise.then(resp => postReply(msg.reqId, execStart, resp));
                } else {
                    const response = await responsePromise;
                    await postReply(msg.reqId, execStart, response);
                }
            } catch {
                await new Promise(r => setTimeout(r, 150));
            }
        }
    }

    if (relayEnabled) {
        void pollRelayLoop();
    }
}
