struct Vertex {
    @builtin(position) position: vec4f,
    @location(0) uv: vec2f,
}

fn clip(pixel: vec2f) -> vec4f {
    let uv = pixel / vec2f(64.0, 32.0);
    return vec4f(uv * vec2f(2, -2) + vec2f(-1, 1), 0, 1);
}

@vertex fn triangle(@builtin(vertex_index) i: u32) -> @builtin(position) vec4f {
    let points = array(vec2f(38, 6), vec2f(58.5, 6), vec2f(38, 26.5));
    return clip(points[i]);
}

@fragment fn orange() -> @location(0) vec4f {
    return vec4f(1, 128.0 / 255.0, 0, 1);
}

@group(0) @binding(0) var<uniform> origin: vec2f;
@group(0) @binding(1) var spriteImage: texture_2d<f32>;

@vertex fn sprite(@builtin(vertex_index) i: u32) -> Vertex {
    let corners = array(vec2f(0, 0), vec2f(4, 0), vec2f(0, 4), vec2f(4, 4));
    let uv = corners[i];
    return Vertex(clip(origin + uv), uv);
}
@fragment fn spritePixel(@location(0) uv: vec2f) -> @location(0) vec4f {
    return textureLoad(spriteImage, vec2i(uv), 0);
}

@group(0) @binding(2) var sceneImage: texture_2d<f32>;

@vertex fn screen(@builtin(vertex_index) i: u32) -> Vertex {
    let uv = vec2f(f32((i << 1u) & 2u), f32(i & 2u));
    return Vertex(vec4f(uv * vec2f(2, -2) + vec2f(-1, 1), 0, 1), uv);
}
@fragment fn screenPixel(@location(0) uv: vec2f) -> @location(0) vec4f {
    let size = textureDimensions(sceneImage);
    let pixel = min(vec2u(uv * vec2f(size)), size - vec2u(1));
    return textureLoad(sceneImage, vec2i(pixel), 0);
}
