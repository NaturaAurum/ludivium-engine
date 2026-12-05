// Serves a published browser host from 127.0.0.1 and loads it once in headless Chrome.
// Usage: node smoke.mjs <wwwroot directory> [expected-x expected-y]
// The page posts its result to /smoke-result when the URL has ?smoke. Exit code 0 means Pass.
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { extname, join, resolve, sep } from 'node:path';

const [directory, expectedX = '10', expectedY = '9'] = process.argv.slice(2);
if (!directory) throw Error('Usage: node smoke.mjs <wwwroot> [x y]');
const root = resolve(directory);
const chromePath = process.env.CHROME;
if (!chromePath) throw Error('Set CHROME to the Chrome binary');
await readFile(join(root, 'index.html'));

const types = { '.html': 'text/html', '.js': 'text/javascript', '.mjs': 'text/javascript', '.wasm': 'application/wasm',
    '.json': 'application/json', '.svg': 'image/svg+xml', '.dll': 'application/octet-stream' };
const profile = await mkdtemp(join(tmpdir(), 'ludivium-template-smoke-'));
const { promise: reported, resolve: accept } = Promise.withResolvers();
let origin;
const server = createServer(async (request, response) => {
    try {
        const path = decodeURIComponent(new URL(request.url, origin).pathname);
        if (request.method === 'POST' && path === '/smoke-result' && request.headers.origin === origin) {
            let body = '';
            for await (const chunk of request) {
                body += chunk;
                if (body.length > 65536) throw Error('Result too large');
            }
            response.writeHead(204).end();
            accept(JSON.parse(body));
            return;
        }
        const file = resolve(root, '.' + (path === '/' ? '/index.html' : path));
        if (request.method !== 'GET' || !file.startsWith(root + sep)) throw Error('Invalid request');
        const bytes = await readFile(file);
        response.writeHead(200, { 'Content-Type': types[extname(file)] ?? 'application/octet-stream',
            'Cache-Control': 'no-store' }).end(bytes);
    } catch {
        response.writeHead(404).end();
    }
});

let chrome;
let timeout;
let exitCode = 1;
try {
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    origin = 'http://127.0.0.1:' + server.address().port;
    chrome = spawn(chromePath, ['--headless=new', '--user-data-dir=' + profile, '--no-first-run',
        '--no-default-browser-check', '--disable-background-networking', '--disable-extensions', '--disable-sync',
        '--disable-component-update', '--metrics-recording-only',
        '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1', origin + '/?smoke'], { stdio: 'ignore' });
    const closed = once(chrome, 'close');
    const report = await Promise.race([
        reported,
        closed.then(([code]) => { throw Error('Chrome exited before reporting: ' + code); }),
        new Promise((_, reject) => { timeout = setTimeout(() => reject(Error('Browser report timed out')), 60000); }),
    ]);
    const pass = report.ok === true && report.final?.tick === 7 && report.final.x === Number(expectedX)
        && report.final.y === Number(expectedY) && report.spriteAlpha === 255 && report.originAlpha === 0;
    console.log(JSON.stringify({ verdict: pass ? 'Pass' : 'Fail', expected: { x: Number(expectedX), y: Number(expectedY) },
        report }));
    exitCode = pass ? 0 : 1;
} catch (error) {
    console.log(JSON.stringify({ verdict: 'Fail', error: String(error.message) }));
} finally {
    clearTimeout(timeout);
    if (chrome && chrome.exitCode === null) {
        const closed = once(chrome, 'close');
        chrome.kill();
        await closed;
    }
    server.close();
    await rm(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
}
process.exit(exitCode);
