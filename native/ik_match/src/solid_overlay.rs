// SPDX-License-Identifier: GPL-2.0-or-later
//! Workbench animated overlay. Keep bilinear samples and compositing in registers.
type Pixel = [f32; 4];

#[inline(always)]
fn axis(mut u: f32, size: usize, mode: u32) -> (usize, usize, f32) {
    u = match mode {
        1 => u - u.floor(),
        2 => 1.0 - (u.rem_euclid(2.0) - 1.0).abs(),
        _ => u.clamp(0.0, 1.0),
    };
    let pos = u * size as f32 - 0.5;
    let i = pos.floor();
    let lo = i as i64;
    let index = |x: i64| {
        if mode == 1 {
            if x < 0 {
                size - 1
            } else if x >= size as i64 {
                0
            } else {
                x as usize
            }
        } else {
            x.clamp(0, size as i64 - 1) as usize
        }
    };
    (index(lo), index(lo + 1), pos - i)
}

/// # Safety
/// src holds width * height RGBA pixels, uv holds count UV pairs, transform
/// holds four floats, and dst holds count writable, non-aliasing base pixels.
#[no_mangle]
pub unsafe extern "C" fn sub_solid_overlay_v1(
    src: *const Pixel,
    width: usize,
    height: usize,
    uv: *const [f32; 2],
    transform: *const Pixel,
    mode_x: u32,
    mode_y: u32,
    dst: *mut Pixel,
    count: usize,
) {
    let pixels = std::slice::from_raw_parts(src, width * height);
    let coords = std::slice::from_raw_parts(uv, count);
    let output = std::slice::from_raw_parts_mut(dst, count);
    let [sx, sy, tx, ty] = *transform;
    for (&[u, v], base) in coords.iter().zip(output) {
        let (x0, x1, fx) = axis((u - tx) * sx, width, mode_x);
        let (y0, y1, fy) = axis((v - ty) * sy, height, mode_y);
        let a = pixels[y0 * width + x0];
        let b = pixels[y0 * width + x1];
        let c = pixels[y1 * width + x0];
        let d = pixels[y1 * width + x1];
        let mut rgba = [0.0; 4];
        for i in 0..4 {
            let top = a[i] * (1.0 - fx) + b[i] * fx;
            let bottom = c[i] * (1.0 - fx) + d[i] * fx;
            rgba[i] = top * (1.0 - fy) + bottom * fy;
        }
        for i in 0..3 {
            base[i] = base[i] * (1.0 - rgba[3]) + rgba[i] * rgba[3];
        }
    }
}
