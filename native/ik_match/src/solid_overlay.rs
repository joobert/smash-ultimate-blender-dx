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
    let Some(len) = width.checked_mul(height) else {
        return;
    };
    let max_pixels = isize::MAX as usize / std::mem::size_of::<Pixel>();
    if len == 0
        || count == 0
        || len > max_pixels
        || count > max_pixels
        || src.is_null()
        || uv.is_null()
        || transform.is_null()
        || dst.is_null()
        || !src.is_aligned()
        || !uv.is_aligned()
        || !transform.is_aligned()
        || !dst.is_aligned()
    {
        return;
    }
    let _ = std::panic::catch_unwind(|| {
        let pixels = std::slice::from_raw_parts(src, len);
        let coords = std::slice::from_raw_parts(uv, count);
        let output = std::slice::from_raw_parts_mut(dst, count);
        let [sx, sy, tx, ty] = *transform;
        if !(*transform).iter().all(|v| v.is_finite()) {
            return;
        }
        for (&[u, v], base) in coords.iter().zip(output) {
            let x = (u - tx) * sx;
            let y = (v - ty) * sy;
            if !x.is_finite() || !y.is_finite() {
                continue;
            }
            let (x0, x1, fx) = axis(x, width, mode_x);
            let (y0, y1, fy) = axis(y, height, mode_y);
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
            if !rgba.iter().all(|v| v.is_finite()) {
                continue;
            }
            for i in 0..3 {
                base[i] = base[i] * (1.0 - rgba[3]) + rgba[i] * rgba[3];
            }
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    const BASE: Pixel = [0., 0., 1., 0.25];
    const ID: Pixel = [1., 1., 0., 0.];

    #[test]
    fn blends_bilinear_samples_and_keeps_alpha() {
        let src = [[1., 0., 0., 0.5], [0., 1., 0., 0.5]];
        let mut dst = [BASE; 2];
        let uv = [[0.5, 0.5], [1.25, 0.5]];
        unsafe {
            sub_solid_overlay_v1(
                src.as_ptr(),
                2,
                1,
                uv.as_ptr(),
                &ID,
                1,
                0,
                dst.as_mut_ptr(),
                2,
            );
        }
        assert_eq!(dst, [[0.25, 0.25, 0.5, 0.25], [0.5, 0., 0.5, 0.25]]);
    }

    #[test]
    fn invalid_inputs_leave_destination_unchanged() {
        let mut dst = BASE;
        let src = [1.; 4];
        let uv = [0.; 2];
        unsafe {
            for (w, h, n) in [
                (0, 1, 1),
                (1, 0, 1),
                (1, 1, 0),
                (usize::MAX, 2, 1),
                (usize::MAX, 1, 1),
                (1, 1, usize::MAX),
            ] {
                sub_solid_overlay_v1(&src, w, h, &uv, &ID, 0, 0, &mut dst, n);
            }
            sub_solid_overlay_v1(std::ptr::null(), 1, 1, &uv, &ID, 0, 0, &mut dst, 1);
            sub_solid_overlay_v1(&src, 1, 1, &[f32::NAN, 0.], &ID, 0, 0, &mut dst, 1);
            sub_solid_overlay_v1(&src, 1, 1, &uv, &[f32::INFINITY; 4], 0, 0, &mut dst, 1);
            sub_solid_overlay_v1(&[f32::NAN; 4], 1, 1, &uv, &ID, 0, 0, &mut dst, 1);
        }
        assert_eq!(dst, BASE);
    }
}
