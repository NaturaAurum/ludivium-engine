export const width = 64, height = 32;

export async function createRenderer(device, canvas, surfaceFormat) {
    const context = canvas.getContext('webgpu');
    if (!context) throw new Error('WebGPU 캔버스 컨텍스트를 얻지 못했습니다.');
    const shader = await fetch(new URL('./scene.wgsl', import.meta.url));
    if (!shader.ok) throw new Error(`scene.wgsl: HTTP ${shader.status}`);
    const module = device.createShaderModule({ code: await shader.text() });
    const sceneFormat = 'rgba8unorm';
    const pipeline = (vertex, fragment, format, topology = 'triangle-list') => device.createRenderPipelineAsync({
        layout: 'auto', vertex: { module, entryPoint: vertex },
        fragment: { module, entryPoint: fragment, targets: [{ format }] }, primitive: { topology },
    });
    const [triangle, sprite, screen] = await Promise.all([
        pipeline('triangle', 'orange', sceneFormat),
        pipeline('sprite', 'spritePixel', sceneFormat, 'triangle-strip'),
        pipeline('screen', 'screenPixel', surfaceFormat),
    ]);

    const image = new Image();
    image.src = './sprite.svg';
    await image.decode();
    if (image.naturalWidth !== 4 || image.naturalHeight !== 4) throw new Error('SVG 크기가 4×4가 아닙니다.');
    const spriteImage = device.createTexture({ size: [4, 4], format: sceneFormat,
        usage: GPUTextureUsage.TEXTURE_BINDING | GPUTextureUsage.COPY_DST | GPUTextureUsage.RENDER_ATTACHMENT });
    const bitmap = await createImageBitmap(image);
    try {
        device.queue.copyExternalImageToTexture({ source: bitmap }, { texture: spriteImage, colorSpace: 'srgb' }, [4, 4]);
    } finally {
        bitmap.close();
    }

    const position = new Float32Array(2);
    const origin = device.createBuffer({ size: position.byteLength, usage: GPUBufferUsage.UNIFORM | GPUBufferUsage.COPY_DST });
    const scene = device.createTexture({ size: [width, height], format: sceneFormat,
        usage: GPUTextureUsage.RENDER_ATTACHMENT | GPUTextureUsage.TEXTURE_BINDING | GPUTextureUsage.COPY_SRC });
    const sceneView = scene.createView();
    const spriteGroup = device.createBindGroup({ layout: sprite.getBindGroupLayout(0), entries: [
        { binding: 0, resource: { buffer: origin } }, { binding: 1, resource: spriteImage.createView() },
    ] });
    const screenGroup = device.createBindGroup({ layout: screen.getBindGroupLayout(0), entries: [{ binding: 2, resource: sceneView }] });

    context.configure({ device, format: surfaceFormat, alphaMode: 'premultiplied' });
    const limit = device.limits.maxTextureDimension2D;
    function pendingSize() {
        const w = Math.max(1, Math.min(limit, Math.round(canvas.clientWidth * devicePixelRatio)));
        const h = Math.max(1, Math.min(limit, Math.round(canvas.clientHeight * devicePixelRatio)));
        if (w !== canvas.width || h !== canvas.height) return [w, h];
    }
    function resize(size = pendingSize()) {
        if (size) [canvas.width, canvas.height] = size;
    }

    const attachment = view => ({ view, loadOp: 'clear', storeOp: 'store', clearValue: [0, 0, 0, 0] });
    const scenePass = { colorAttachments: [attachment(sceneView)] };
    const screenAttachment = attachment(null);
    const screenPass = { colorAttachments: [screenAttachment] };
    const counts = { jsToCs: 0, csToJs: 0, sceneDraws: 0, presentDraws: 0 };
    let pass;

    function encodeDraw(kind, packed) {
        switch (kind) {
            case 0:
                pass.setPipeline(triangle);
                pass.draw(3);
                break;
            case 1:
                position[0] = packed & 255;
                position[1] = packed >>> 8;
                device.queue.writeBuffer(origin, 0, position);
                pass.setPipeline(sprite);
                pass.setBindGroup(0, spriteGroup);
                pass.draw(4);
                break;
            default:
                throw new Error(`알 수 없는 draw 명령: ${kind}`);
        }
        counts.sceneDraws++;
    }

    function draw(kind, data) {
        counts.csToJs++;
        encodeDraw(kind, data);
    }

    function drawBatch(firstKind, firstData, secondKind, secondData) {
        counts.csToJs++;
        encodeDraw(firstKind, firstData);
        encodeDraw(secondKind, secondData);
    }

    function render(frame, tick, batched, measureAllocations = false) {
        const encoder = device.createCommandEncoder();
        pass = encoder.beginRenderPass(scenePass);
        let allocated;
        try {
            counts.jsToCs++;
            allocated = frame(tick, batched, measureAllocations);
        } finally {
            pass.end();
            pass = undefined;
        }
        screenAttachment.view = context.getCurrentTexture().createView();
        const present = encoder.beginRenderPass(screenPass);
        present.setPipeline(screen);
        present.setBindGroup(0, screenGroup);
        present.draw(3);
        counts.presentDraws++;
        present.end();
        device.queue.submit([encoder.finish()]);
        return allocated;
    }

    async function readScene() {
        const bytesPerRow = width * 4;
        const buffer = device.createBuffer({ size: bytesPerRow * height, usage: GPUBufferUsage.COPY_DST | GPUBufferUsage.MAP_READ });
        try {
            const encoder = device.createCommandEncoder();
            encoder.copyTextureToBuffer({ texture: scene }, { buffer, bytesPerRow }, [width, height]);
            device.queue.submit([encoder.finish()]);
            await buffer.mapAsync(GPUMapMode.READ);
            return new Uint8Array(buffer.getMappedRange()).slice();
        } finally {
            buffer.destroy();
        }
    }

    resize();
    return { draw, drawBatch, render, readScene, counts, pendingSize, resize, close: () => context.unconfigure() };
}
