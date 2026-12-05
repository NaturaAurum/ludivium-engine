import { width, height, createRenderer } from './renderer.js';
import { installAutomationAdapter } from './automation-adapter.js';

const canvas = document.querySelector('canvas');
const statusEl = document.querySelector('#status');

async function initGpu() {
    if (!navigator.gpu) {
        return { available: false, reason: 'WEBGPU_UNAVAILABLE', adapterInfo: null, device: null, renderer: null };
    }
    const adapter = await navigator.gpu.requestAdapter();
    if (!adapter) {
        return { available: false, reason: 'ADAPTER_UNAVAILABLE', adapterInfo: null, device: null, renderer: null };
    }
    const adapterInfo = {
        vendor: adapter.info.vendor,
        architecture: adapter.info.architecture,
        isFallbackAdapter: adapter.info.isFallbackAdapter,
    };
    if (adapterInfo.isFallbackAdapter !== false) {
        return { available: false, reason: 'HARDWARE_ADAPTER_UNAVAILABLE', adapterInfo, device: null, renderer: null };
    }
    const device = await adapter.requestDevice();
    const renderer = await createRenderer(device, canvas, navigator.gpu.getPreferredCanvasFormat());
    return { available: true, reason: null, adapterInfo, device, renderer };
}

async function boot() {
    const params = new URLSearchParams(location.search);
    const stepMode = params.get('mode') === 'realtime' ? 'realtime' : 'manual';
    const relayEnabled = params.get('relay') !== '0';

    const { dotnet } = await import('./_framework/dotnet.js');
    const runtime = await dotnet.create();
    const { Ludivium } = await runtime.getAssemblyExports('Ludivium.Baseline.Browser.dll');
    const entry = Ludivium.Baseline.Browser.Entry;

    const gpu = await initGpu();
    entry.InitAutomation(stepMode, gpu.available, true);

    installAutomationAdapter({
        entry,
        gpu,
        width,
        height,
        stepMode,
        relayEnabled,
    });

    globalThis.__ludiviumBench = {
        benchIdleTicks: (warmup, samples, ticksPerSample) =>
            JSON.parse(entry.BenchIdleTicks(warmup, samples, ticksPerSample)),
    };
    statusEl.textContent = gpu.available ? 'ready' : `ready-no-gpu:${gpu.reason}`;
}

boot().catch(err => {
    globalThis.__ludiviumBootError = String(err);
    statusEl.textContent = 'error';
});
