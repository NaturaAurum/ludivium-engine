#!/usr/bin/env node
/**
 * Zero-dependency headless Chrome CDP driver for PoC (--remote-debugging-pipe).
 *
 * Modes:
 *   --hold <url> [--vulkan] [--ready-file <path>]
 *       Opens <url> in headless Chrome, waits until #status != 'booting', writes ready JSON,
 *       then reads JSON action lines from stdin (eval-domparser, eval-mirror, bench-idle, eval-inpage, quit)
 *       so Python can run S4 DOMParser checks, in-page API checks, and S7 WASM benchmarks on the live page!
 *
 *   --check-release <url> [--vulkan]
 *       Opens a Release publish URL, waits for __ludiviumReleaseBoot, verifies
 *       globalThis.ludivium?.automation === undefined, and prints JSON report.
 */
import { spawn } from 'node:child_process';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { setTimeout as delay } from 'node:timers/promises';

const BASE_FLAGS = [
    '--headless=new',
    '--remote-debugging-pipe',
    '--no-first-run',
    '--no-default-browser-check',
    '--disable-background-networking',
    '--disable-extensions',
    '--disable-sync',
    '--disable-component-update',
    '--metrics-recording-only',
    '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
];

const VULKAN_FLAGS = [
    '--enable-features=Vulkan',
    '--use-angle=vulkan',
];

function parseArgs(argv) {
    const out = { mode: null, url: null, vulkan: false, readyFile: null, sessionFile: null };
    for (let i = 2; i < argv.length; i++) {
        const a = argv[i];
        if (a === '--hold') {
            out.mode = 'hold';
            out.url = argv[++i];
        } else if (a === '--check-release') {
            out.mode = 'check-release';
            out.url = argv[++i];
        } else if (a === '--vulkan') {
            out.vulkan = true;
        } else if (a === '--ready-file') {
            out.readyFile = argv[++i];
        } else if (a === '--session-file') {
            out.sessionFile = argv[++i];
        }
    }
    if (!out.mode || !out.url) {
        console.error('Usage: node chrome_driver.mjs (--hold <url> | --check-release <url>) [--vulkan] [--session-file <path>]');
        process.exit(2);
    }
    return out;
}

async function withChrome(vulkan, fn) {
    const chromeBin = process.env.CHROME || 'chrome';
    const tmp = await mkdtemp(join(tmpdir(), 'ludivium-90-chrome-'));
    const profile = join(tmp, 'profile');
    const flags = [
        ...BASE_FLAGS,
        `--user-data-dir=${profile}`,
        ...(vulkan ? VULKAN_FLAGS : []),
        'about:blank',
    ];

    const chrome = spawn(chromeBin, flags, {
        stdio: ['ignore', 'ignore', 'pipe', 'pipe', 'pipe'],
    });

    const stderrLines = [];
    chrome.stderr.on('data', chunk => {
        if (stderrLines.length < 100) stderrLines.push(chunk.toString('utf8'));
    });

    let nextId = 0;
    let sessionId = null;
    let buf = '';
    let disconnected = null;
    const pending = new Map();

    const failAll = err => {
        if (disconnected) return;
        disconnected = err;
        for (const { reject } of pending.values()) reject(err);
        pending.clear();
    };

    chrome.once('error', failAll);
    chrome.stdio[3].on('error', failAll);
    const stopped = new Promise(resolve => {
        chrome.once('close', (code, sig) => {
            failAll(new Error(`Chrome exited (${code ?? sig})`));
            resolve({ code, sig });
        });
    });

    chrome.stdio[4].setEncoding('utf8').on('data', chunk => {
        buf += chunk;
        let idx;
        while ((idx = buf.indexOf('\0')) !== -1) {
            const msg = JSON.parse(buf.slice(0, idx));
            buf = buf.slice(idx + 1);
            const entry = pending.get(msg.id);
            if (!entry) continue;
            pending.delete(msg.id);
            if (msg.error) entry.reject(new Error(msg.error.message));
            else entry.resolve(msg.result);
        }
    });

    function send(method, params = {}, useSession = true) {
        if (disconnected) return Promise.reject(disconnected);
        return new Promise((resolve, reject) => {
            const id = ++nextId;
            pending.set(id, { resolve, reject });
            const payload = useSession && sessionId ? { id, method, params, sessionId } : { id, method, params };
            chrome.stdio[3].write(JSON.stringify(payload) + '\0');
        });
    }

    async function evalPage(expression, awaitPromise = false) {
        const reply = await send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise });
        if (reply.exceptionDetails) {
            throw new Error(reply.exceptionDetails.exception?.description ?? reply.exceptionDetails.text);
        }
        return reply.result.value;
    }

    try {
        const version = await send('Browser.getVersion', {}, false);
        const { targetId } = await send('Target.createTarget', { url: 'about:blank' }, false);
        ({ sessionId } = await send('Target.attachToTarget', { targetId, flatten: true }, false));
        await send('Page.enable');
        await send('Emulation.setDeviceMetricsOverride', { width: 640, height: 360, deviceScaleFactor: 1, mobile: false });
        return await fn({ version, flags, send, evalPage, chrome, getStderr: () => stderrLines.join('') });
    } finally {
        try { await send('Browser.close', {}, false); } catch { /* ignore */ }
        const raced = await Promise.race([stopped, delay(2500).then(() => 'timeout')]);
        if (raced === 'timeout') {
            chrome.kill('SIGTERM');
            const raced2 = await Promise.race([stopped, delay(1500).then(() => 'timeout')]);
            if (raced2 === 'timeout') {
                chrome.kill('SIGKILL');
                await stopped;
            }
        }
        await rm(tmp, { recursive: true, force: true, maxRetries: 8, retryDelay: 100 });
    }
}

async function waitForStatus(evalPage, timeoutMs = 45000) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
        const st = await evalPage('document.querySelector("#status")?.textContent ?? null');
        if (st && st !== 'booting') return st;
        await delay(50);
    }
    throw new Error('Timed out waiting for page boot');
}

const opts = parseArgs(process.argv);

if (opts.mode === 'check-release') {
    const report = await withChrome(opts.vulkan, async ctx => {
        await ctx.send('Page.navigate', { url: opts.url });
        const status = await waitForStatus(ctx.evalPage);
        const check = await ctx.evalPage(`({
            status: document.querySelector('#status')?.textContent ?? null,
            hasLudiviumGlobal: typeof globalThis.ludivium !== 'undefined',
            hasAutomationGlobal: typeof globalThis.ludivium?.automation !== 'undefined',
            releaseBoot: globalThis.__ludiviumReleaseBoot ?? null,
        })`);
        return { version: ctx.version, flags: ctx.flags, status, ...check };
    });
    console.log(JSON.stringify(report));
    process.exit(report.hasAutomationGlobal || !report.releaseBoot?.ready ? 1 : 0);
}

if (opts.mode === 'hold') {
    let navUrl = opts.url;
    if (opts.sessionFile) {
        const session = JSON.parse(await readFile(opts.sessionFile, 'utf8'));
        if (session.pageToken) {
            navUrl = `${opts.url}#pageToken=${encodeURIComponent(session.pageToken)}`;
        }
    }
    await withChrome(opts.vulkan, async ctx => {
        await ctx.send('Page.navigate', { url: navUrl });
        const status = await waitForStatus(ctx.evalPage);
        const ready = {
            ready: true,
            status,
            chromePid: ctx.chrome.pid,
            version: ctx.version,
            flags: ctx.flags,
            hashScrubbed: await ctx.evalPage('location.hash === ""'),
            automationMeta: await ctx.evalPage(`globalThis.ludivium?.automation ? {
                version: globalThis.ludivium.automation.version,
                clientId: globalThis.ludivium.automation.clientId,
                stepMode: globalThis.ludivium.automation.stepMode,
                captureAvailable: globalThis.ludivium.automation.captureAvailable,
                adapterInfo: globalThis.ludivium.automation.adapterInfo,
            } : null`),
            bootError: await ctx.evalPage('globalThis.__ludiviumBootError ?? null'),
        };
        if (opts.readyFile) {
            await writeFile(opts.readyFile, JSON.stringify(ready) + '\n', 'utf8');
        }
        console.log(JSON.stringify(ready));

        const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
        for await (const line of rl) {
            const trimmed = line.trim();
            if (!trimmed) continue;
            let cmd;
            try {
                cmd = JSON.parse(trimmed);
            } catch (err) {
                console.log(JSON.stringify({ ok: false, error: `bad json: ${err.message}` }));
                continue;
            }
            if (cmd.op === 'quit') {
                console.log(JSON.stringify({ ok: true, op: 'quit' }));
                break;
            }
            if (cmd.op === 'kill-chrome') {
                ctx.chrome.kill('SIGKILL');
                console.log(JSON.stringify({ ok: true, op: 'kill-chrome' }));
                break;
            }
            try {
                if (cmd.op === 'domparser') {
                    const htmlJson = JSON.stringify(cmd.html);
                    const selectorJson = JSON.stringify(cmd.selector || '[data-testid="player"]');
                    const parsed = await ctx.evalPage(`(() => {
                        const doc = new DOMParser().parseFromString(${htmlJson}, 'text/html');
                        const el = doc.querySelector(${selectorJson});
                        if (!el) return null;
                        return {
                            id: el.id,
                            testId: el.getAttribute('data-testid'),
                            type: el.getAttribute('data-ld-type'),
                            x: Number(el.getAttribute('data-x')),
                            y: Number(el.getAttribute('data-y')),
                            width: Number(el.getAttribute('data-width')),
                            height: Number(el.getAttribute('data-height')),
                            visible: el.getAttribute('data-visible') === 'true',
                            sceneTick: Number(doc.querySelector('#baseline')?.getAttribute('data-tick')),
                        };
                    })()`);
                    console.log(JSON.stringify({ ok: true, result: parsed }));
                } else if (cmd.op === 'query-mirror') {
                    const selectorJson = JSON.stringify(cmd.selector || '#ludivium-automation-mirror [data-testid="player"]');
                    const parsed = await ctx.evalPage(`(() => {
                        const container = document.getElementById('ludivium-automation-mirror');
                        const el = document.querySelector(${selectorJson});
                        return {
                            mirrorExists: Boolean(container),
                            mirrorHidden: container ? container.hidden : null,
                            mirrorTick: container ? Number(container.getAttribute('data-tick')) : null,
                            node: el ? {
                                id: el.id,
                                testId: el.getAttribute('data-testid'),
                                type: el.getAttribute('data-ld-type'),
                                x: Number(el.getAttribute('data-x')),
                                y: Number(el.getAttribute('data-y')),
                                width: Number(el.getAttribute('data-width')),
                                height: Number(el.getAttribute('data-height')),
                                visible: el.getAttribute('data-visible') === 'true',
                            } : null,
                        };
                    })()`);
                    console.log(JSON.stringify({ ok: true, result: parsed }));
                } else if (cmd.op === 'inpage-dispatch') {
                    const payloadJson = JSON.stringify(cmd.payload);
                    const res = await ctx.evalPage(`globalThis.ludivium.automation.dispatch(${payloadJson})`, true);
                    console.log(JSON.stringify({ ok: true, result: res }));
                } else if (cmd.op === 'inpage-wait-then-step') {
                    const waitJson = JSON.stringify(cmd.waitPayload);
                    const stepJson = JSON.stringify(cmd.stepPayload);
                    const res = await ctx.evalPage(`(async () => {
                        const waitP = globalThis.ludivium.automation.dispatch(${waitJson});
                        const stepP = globalThis.ludivium.automation.dispatch(${stepJson});
                        const [waitResp, stepResp] = await Promise.all([waitP, stepP]);
                        return { waitResp, stepResp };
                    })()`, true);
                    console.log(JSON.stringify({ ok: true, result: res }));
                } else if (cmd.op === 'inpage-concurrent-waits') {
                    const res = await ctx.evalPage(`(async () => {
                        async function runPair(sharedId) {
                            await globalThis.ludivium.automation.dispatch({ v: 1, id: 'rst', cmd: 'sim.reset', args: {} });
                            const makeWait = tick => {
                                const payload = { v: 1, cmd: 'sim.wait', args: { until: { tick } }, timeoutMs: 2500 };
                                if (sharedId !== null) payload.id = sharedId;
                                return payload;
                            };
                            const order = [];
                            let wait10Done = false;
                            let wait1Done = false;
                            const p10 = globalThis.ludivium.automation.dispatch(makeWait(10)).then(r => {
                                wait10Done = true;
                                order.push({ target: 10, id: r.id, tick: r.tick, ok: r.ok });
                                return r;
                            });
                            const p1 = globalThis.ludivium.automation.dispatch(makeWait(1)).then(r => {
                                wait1Done = true;
                                order.push({ target: 1, id: r.id, tick: r.tick, ok: r.ok });
                                return r;
                            });
                            const step1 = await globalThis.ludivium.automation.dispatch({ v: 1, id: 'st1', cmd: 'sim.step', args: { ticks: 1 } });
                            const r1 = await p1;
                            const wait10StillPendingAfterStep1 = !wait10Done;
                            const step9 = await globalThis.ludivium.automation.dispatch({ v: 1, id: 'st9', cmd: 'sim.step', args: { ticks: 9 } });
                            const r10 = await p10;
                            return {
                                sharedId,
                                step1Tick: step1.tick,
                                step9Tick: step9.tick,
                                wait1: { ok: r1.ok, id: r1.id, tick: r1.tick },
                                wait10: { ok: r10.ok, id: r10.id, tick: r10.tick },
                                wait10StillPendingAfterStep1,
                                wait1Done,
                                wait10Done,
                                completionOrder: order,
                            };
                        }
                        return {
                            duplicateId: await runPair('dup-wait-id'),
                            omittedId: await runPair(null),
                        };
                    })()`, true);
                    console.log(JSON.stringify({ ok: true, result: res }));
                } else if (cmd.op === 'bench-idle') {
                    const w = Number(cmd.warmup ?? 8);
                    const s = Number(cmd.samples ?? 60);
                    const t = Number(cmd.ticksPerSample ?? 2048);
                    const res = await ctx.evalPage(`(globalThis.__ludiviumBench ?? globalThis.__ludiviumReleaseBoot).benchIdleTicks(${w}, ${s}, ${t})`);
                    console.log(JSON.stringify({ ok: true, result: res }));
                } else {
                    console.log(JSON.stringify({ ok: false, error: `unknown op ${cmd.op}` }));
                }
            } catch (err) {
                console.log(JSON.stringify({ ok: false, error: String(err) }));
            }
        }
    });
}
