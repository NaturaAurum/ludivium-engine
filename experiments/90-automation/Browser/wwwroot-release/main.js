import { width, height, createRenderer } from './renderer.js';

const canvas = document.querySelector('canvas');
const statusEl = document.querySelector('#status');

async function boot() {
    const { dotnet } = await import('./_framework/dotnet.js');
    const runtime = await dotnet.create();
    const { Ludivium } = await runtime.getAssemblyExports('Ludivium.Baseline.Browser.dll');
    const entry = Ludivium.Baseline.Browser.Entry;

    const replay = JSON.parse(entry.RunBaselineReplay());
    let adapterInfo = null;
    if (navigator.gpu) {
        const adapter = await navigator.gpu.requestAdapter();
        if (adapter) {
            adapterInfo = {
                vendor: adapter.info.vendor,
                architecture: adapter.info.architecture,
                isFallbackAdapter: adapter.info.isFallbackAdapter,
            };
            const device = await adapter.requestDevice();
            let renderer;
            try {
                renderer = await createRenderer(device, canvas, navigator.gpu.getPreferredCanvasFormat());
                if (replay.ok && replay.width === width && replay.height === height) {
                    renderer.render(() => renderer.drawBatch(0, 0, 1, replay.spriteY * 256 + replay.spriteX), replay.tick, true);
                }
            } finally {
                renderer?.close();
                device.destroy();
            }
        }
    }

    globalThis.__ludiviumReleaseBoot = {
        ready: true,
        replay,
        adapter: adapterInfo,
        benchIdleTicks: (warmup, samples, ticksPerSample) =>
            JSON.parse(entry.BenchIdleTicks(warmup, samples, ticksPerSample)),
    };
    statusEl.textContent = replay.ok ? 'ready' : 'failed';
}

boot().catch(err => {
    globalThis.__ludiviumReleaseBoot = { ready: false, error: String(err) };
    statusEl.textContent = 'error';
});
