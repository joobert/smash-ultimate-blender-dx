//! Host interface for the native live swing physics solver.
mod auto_run;
pub mod swing;

use glam::{Mat4, Vec3};
use prc::{ParamStruct, Prc, hash40::Hash40};
use ssbh_data::skel_data::SkelData;
use std::{
    io::Cursor,
    panic::{AssertUnwindSafe, catch_unwind},
    ptr, slice,
};
use swing::native::contacts::Shape;
use swing::{
    SkeletonInput, is_valid_transform,
    prc::SwingPrc,
    preview::{Preview, Sample},
};

pub struct Session {
    skel: SkelData,
    data: SwingPrc,
    blend: Option<ParamStruct>,
    preview: Preview,
    error: Option<String>,
}

fn write(buffer: *mut u8, capacity: usize, text: &str) -> usize {
    if !buffer.is_null() && capacity != 0 {
        let count = text.len().min(capacity - 1);
        unsafe {
            ptr::copy_nonoverlapping(text.as_ptr(), buffer, count);
            *buffer.add(count) = 0;
        }
    }
    text.len()
}

unsafe fn bytes<'a>(p: *const u8, len: usize) -> Result<&'a [u8], String> {
    if len == 0 {
        return Ok(&[]);
    }
    if p.is_null() || len > 256 * 1024 * 1024 {
        return Err("Invalid input buffer".into());
    }
    Ok(unsafe { slice::from_raw_parts(p, len) })
}

unsafe fn matrices(session: &Session, p: *const f32, len: usize) -> Result<Vec<Mat4>, String> {
    if p.is_null() || !p.is_aligned() || len != session.skel.bones.len() * 16 {
        return Err("Invalid animated matrix buffer for the skeleton".into());
    }
    let data = unsafe { slice::from_raw_parts(p, len) };
    let worlds = data
        .chunks_exact(16)
        .map(|row| Mat4::from_cols_array(row.try_into().unwrap()))
        .collect::<Vec<_>>();
    if worlds.iter().any(|&m| !is_valid_transform(m)) {
        return Err("Animated bone matrices must be finite and invertible".into());
    }
    Ok(worlds)
}

fn call(handle: *mut Session, work: impl FnOnce(&mut Session) -> Result<(), String>) -> i32 {
    let Some(session) = (unsafe { handle.as_mut() }) else {
        return -1;
    };
    session.error = match catch_unwind(AssertUnwindSafe(|| work(session))) {
        Ok(Ok(())) => None,
        Ok(Err(error)) => Some(error),
        Err(_) => {
            session.preview.invalidate();
            Some("Unexpected failure in the swing solver".into())
        }
    };
    if session.error.is_none() { 0 } else { -1 }
}

#[unsafe(no_mangle)]
pub extern "C" fn sub_swing_abi_version() -> u32 {
    1
}

/// All nonempty inputs must be readable for their passed byte length.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sub_swing_create(
    metadata: *const u8,
    metadata_len: usize,
    data: *const u8,
    data_len: usize,
    blend: *const u8,
    blend_len: usize,
    error: *mut u8,
    error_cap: usize,
) -> *mut Session {
    let result = catch_unwind(|| -> Result<Session, String> {
        let skel = SkeletonInput::from_json(unsafe { bytes(metadata, metadata_len)? })?;
        let data = SwingPrc::read_file(&mut Cursor::new(unsafe { bytes(data, data_len)? }))
            .map_err(|e| format!("Invalid swing PRC: {e:?}"))?;
        let blend = unsafe { bytes(blend, blend_len)? };
        let blend = if blend.is_empty() {
            None
        } else {
            Some(
                prc::read_stream(&mut Cursor::new(blend))
                    .map_err(|e| format!("Invalid swingblend PRC: {e:?}"))?,
            )
        };
        let mut preview = Preview::default();
        preview.enabled = true;
        Ok(Session {
            skel,
            data,
            blend,
            preview,
            error: None,
        })
    });
    match result {
        Ok(Ok(session)) => Box::into_raw(Box::new(session)),
        failure => {
            let message = failure
                .ok()
                .and_then(Result::err)
                .unwrap_or_else(|| "Unexpected error reading swing data".into());
            write(error, error_cap, &message);
            ptr::null_mut()
        }
    }
}

/// Free an owned session once, after all its calls have finished.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sub_swing_free(handle: *mut Session) {
    if !handle.is_null() {
        drop(unsafe { Box::from_raw(handle) });
    }
}

/// Update a session with the current animated game-space world matrices.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sub_swing_sample(
    session: *mut Session,
    animated: *const f32,
    len: usize,
    frame: f32,
    duration: f32,
    motion: u64,
    mode: u32,
    wind_x: f32,
    wind_y: f32,
    wind_z: f32,
) -> i32 {
    call(session, |s| {
        let worlds = unsafe { matrices(s, animated, len)? };
        let wind = Vec3::new(wind_x, wind_y, wind_z);
        if mode > 4 || !frame.is_finite() || !duration.is_finite() || !wind.is_finite() {
            return Err("Invalid live swing time, mode, or wind".into());
        }
        s.preview.wind = wind;
        s.preview.reset = mode == 3;
        s.preview.single_step = mode == 4;
        s.preview.paused = false;
        let time = Sample {
            frame,
            seconds: if mode == 1 { 1. / 60. } else { 0. },
            reset: mode == 2,
        };
        s.preview.sample(
            &s.data,
            &s.skel,
            &worlds,
            time,
            Hash40(motion),
            duration,
            s.blend.as_ref(),
        );
        s.preview.error.clone().map_or(Ok(()), Err)
    })
}

/// Write the interpolated pose into a buffer with the same layout as the input.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sub_swing_pose(
    session: *mut Session,
    animated: *const f32,
    len: usize,
    alpha: f32,
    paused: u32,
    output: *mut f32,
    output_len: usize,
) -> i32 {
    call(session, |s| {
        let worlds = unsafe { matrices(s, animated, len)? };
        if output.is_null() || !output.is_aligned() || output_len != len || !alpha.is_finite() {
            return Err("Invalid output matrix buffer or interpolation factor".into());
        }
        s.preview.paused = paused != 0;
        let pose = s
            .preview
            .interpolated(&s.skel, &worlds, alpha)
            .unwrap_or(&worlds);
        let output = unsafe { slice::from_raw_parts_mut(output, output_len) };
        for (target, matrix) in output.chunks_exact_mut(16).zip(pose) {
            target.copy_from_slice(&matrix.to_cols_array());
        }
        s.preview.error.clone().map_or(Ok(()), Err)
    })
}

/// Query the size with a null buffer before copying the null-terminated JSON.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sub_swing_status(
    handle: *const Session,
    output: *mut u8,
    capacity: usize,
) -> usize {
    let Some(s) = (unsafe { handle.as_ref() }) else {
        return 0;
    };
    let text = serde_json::json!({
        "error": s.error.as_ref().or(s.preview.error.as_ref()),
        "warnings": s.preview.warnings,
        "overrides": s.preview.overrides(),
    })
    .to_string();
    write(output, capacity, &text)
}

/// World-space collision shapes bound to the skeleton. The caller
/// supplies the displayed transforms, so shape overlays follow skinned bones.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sub_swing_colliders(
    handle: *const Session,
    pose: *const f32,
    len: usize,
    output: *mut u8,
    capacity: usize,
) -> usize {
    let Some(s) = (unsafe { handle.as_ref() }) else {
        return 0;
    };
    let Ok(worlds) = (unsafe { matrices(s, pose, len) }) else {
        return 0;
    };
    let shapes: Vec<_> = s
        .preview
        .collider_shapes(&worlds)
        .into_iter()
        .filter_map(|(hash, shape)| {
            use serde_json::json;
            let name = format!("0x{:010x}", hash.0);
            Some(match shape {
                Shape::Inactive => return None,
                Shape::Sphere { center, radius } => {
                    json!([name, "sphere", center.to_array(), radius])
                }
                Shape::Capsule {
                    start,
                    end,
                    start_radius,
                    end_radius,
                } => json!([
                    name,
                    "capsule",
                    start.to_array(),
                    end.to_array(),
                    start_radius,
                    end_radius
                ]),
                Shape::Plane { point, normal } => {
                    json!([name, "plane", point.to_array(), normal.to_array()])
                }
                Shape::Oval { start, end, radius } => {
                    json!([name, "oval", start.to_array(), end.to_array(), radius])
                }
                Shape::Ellipsoid(e) => {
                    let center = e.inverse.inverse().w_axis.truncate();
                    let axes = [
                        e.basis.x_axis * e.axes.x,
                        e.basis.y_axis * e.axes.y,
                        e.basis.z_axis * e.axes.z,
                    ];
                    json!([
                        name,
                        "ellipsoid",
                        center.to_array(),
                        axes.map(|axis| axis.to_array())
                    ])
                }
            })
        })
        .collect();
    write(
        output,
        capacity,
        &serde_json::Value::Array(shapes).to_string(),
    )
}
