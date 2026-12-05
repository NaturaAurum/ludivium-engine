import { dotnet } from './_framework/dotnet.js';

const output = document.querySelector('output');
try {
    const runtime = await dotnet.create();
    const { MyGame } = await runtime.getAssemblyExports('MyGame.Browser.dll');
    const replay = await (await fetch('./assets/replay/sample.json')).text();
    const result = JSON.parse(MyGame.Entry.Run(replay, 7));
    if (result.error) throw Error(result.error.code);

    const sprite = new Image();
    sprite.src = './assets/sprites/sprite.svg';
    await sprite.decode();
    const context = document.querySelector('canvas').getContext('2d', { willReadFrequently: true });
    context.drawImage(sprite, result.frame.spriteX, result.frame.spriteY);
    output.value = JSON.stringify(result.final);
    const { spriteX, spriteY } = result.frame;
    const alpha = (x, y) => context.getImageData(x, y, 1, 1).data[3];
    await report({ ok: true, final: result.final, spriteAlpha: alpha(spriteX, spriteY), originAlpha: alpha(0, 0) });
} catch (error) {
    output.value = String(error.message ?? error);
    await report({ ok: false, error: String(error.message ?? error) });
}

// Used only by the template smoke script (?smoke). Not part of the dev server contract.
async function report(body) {
    if (location.search !== '?smoke') return;
    await fetch('/smoke-result', { method: 'POST', body: JSON.stringify(body) });
}
