//! C interface of Auto Swing. A run works on its own thread; the host asks for its
//! progress, may cancel it and reads the result as JSON.
use crate::{bytes, write};
use glam::Mat4;
use prc::{Prc, hash40::Hash40};
use serde::Deserialize;
use serde_json::{Value, json};
use ssbh_data::{
    hlpb_data::HlpbData,
    mesh_data::{AttributeData, BoneInfluence, MeshData, MeshObjectData, VectorData, VertexWeight},
    skel_data::SkelData,
};
use std::{
    io::Cursor,
    panic::{AssertUnwindSafe, catch_unwind},
    path::PathBuf,
    ptr,
};

use crate::swing::{
    SkeletonInput,
    auto::{
        job::{GroupReport, Input, Output, Task},
        plan::Options,
        reference::Kind,
        setup::ChainInput,
        trial::ChainScore,
    },
    is_valid_transform,
    prc::SwingPrc,
};

pub struct AutoRun {
    task: Task,
    result: Option<Result<String, String>>,
}

/// First word and number of words in the data buffer.
type Span = (usize, usize);

#[derive(Deserialize)]
struct Request {
    #[serde(flatten)]
    skeleton: SkeletonInput,
    meshes: Vec<MeshRequest>,
    chains: Vec<ChainRequest>,
    #[serde(default)]
    animations: Vec<PathBuf>,
    /// A `.nuhlpb` file with the helper bones.
    helpers: Option<PathBuf>,
    #[serde(default)]
    poses: Vec<PoseRequest>,
    /// Collision names that must stay free.
    #[serde(default)]
    taken: Vec<String>,
}

#[derive(Deserialize)]
struct MeshRequest {
    name: String,
    /// Three floats per vertex.
    positions: Span,
    /// Three vertex indices per triangle.
    triangles: Span,
    /// Vertex index, bone index and weight.
    weights: Span,
}

#[derive(Deserialize)]
struct ChainRequest {
    bones: Vec<usize>,
    kind: Option<String>,
    #[serde(default)]
    set: usize,
    #[serde(default)]
    keep_physics: bool,
    #[serde(default)]
    keep_links: bool,
}

#[derive(Deserialize)]
struct PoseRequest {
    name: String,
    /// Column-major world matrices, bone after bone, frame after frame.
    matrices: Span,
}

fn kind(name: &str) -> Result<Kind, String> {
    Kind::ALL
        .into_iter()
        .find(|kind| format!("{kind:?}").eq_ignore_ascii_case(name))
        .ok_or_else(|| format!("Unknown kind of swing chain {name:?}"))
}

struct Words<'a>(&'a [u8]);

impl Words<'_> {
    fn u32s(&self, (start, count): Span) -> Result<Vec<u32>, String> {
        let end = start.checked_add(count).and_then(|end| end.checked_mul(4));
        let data = end.and_then(|end| self.0.get(start * 4..end));
        let words = data.ok_or("Auto Swing data is incomplete")?.chunks_exact(4);
        Ok(words
            .map(|word| u32::from_le_bytes(word.try_into().unwrap()))
            .collect())
    }

    fn f32s(&self, span: Span) -> Result<Vec<f32>, String> {
        let values: Vec<f32> = self.u32s(span)?.into_iter().map(f32::from_bits).collect();
        if values.iter().all(|v| v.is_finite()) {
            Ok(values)
        } else {
            Err("Auto Swing data must be finite".into())
        }
    }
}

fn mesh(
    request: MeshRequest,
    index: u64,
    words: &Words,
    skel: &SkelData,
) -> Result<MeshObjectData, String> {
    let positions: Vec<_> = words
        .f32s(request.positions)?
        .chunks_exact(3)
        .map(|p| [p[0], p[1], p[2]].into())
        .collect();
    let vertex_indices = words.u32s(request.triangles)?;
    if vertex_indices
        .iter()
        .any(|&i| i as usize >= positions.len())
    {
        return Err(format!("Mesh {} has an invalid triangle", request.name));
    }
    let mut weights: Vec<Vec<VertexWeight>> = vec![Vec::new(); skel.bones.len()];
    for weight in words.u32s(request.weights)?.chunks_exact(3) {
        let vertex_weight = f32::from_bits(weight[2]);
        let list = weights.get_mut(weight[1] as usize);
        match list {
            Some(list) if (weight[0] as usize) < positions.len() && vertex_weight.is_finite() => {
                list.push(VertexWeight {
                    vertex_index: weight[0],
                    vertex_weight,
                });
            }
            _ => return Err(format!("Mesh {} has an invalid weight", request.name)),
        }
    }
    let influences = weights.into_iter().zip(&skel.bones);
    Ok(MeshObjectData {
        name: request.name,
        subindex: index,
        parent_bone_name: String::new(),
        sort_bias: 0,
        disable_depth_write: false,
        disable_depth_test: false,
        vertex_indices,
        positions: vec![AttributeData {
            name: "Position0".into(),
            data: VectorData::Vector3(positions),
        }],
        normals: Vec::new(),
        binormals: Vec::new(),
        tangents: Vec::new(),
        texture_coordinates: Vec::new(),
        color_sets: Vec::new(),
        bone_influences: influences
            .filter(|(weights, _)| !weights.is_empty())
            .map(|(vertex_weights, bone)| BoneInfluence {
                bone_name: bone.name.clone(),
                vertex_weights,
            })
            .collect(),
    })
}

fn read(request: &[u8], data: &[u8], swing: &[u8]) -> Result<Input, String> {
    let request: Request = serde_json::from_slice(request)
        .map_err(|error| format!("Invalid Auto Swing request: {error}"))?;
    let words = Words(data);
    let skel = request.skeleton.build()?;
    let count = skel.bones.len();
    let objects = request
        .meshes
        .into_iter()
        .enumerate()
        .map(|(i, request)| mesh(request, i as u64, &words, &skel))
        .collect::<Result<_, _>>()?;
    let mut chains = Vec::new();
    for chain in request.chains {
        for (i, &bone) in chain.bones.iter().enumerate() {
            if bone >= count || i > 0 && skel.bones[bone].parent_index != Some(chain.bones[i - 1]) {
                return Err("A swing chain does not follow the skeleton".into());
            }
        }
        if chain.bones.is_empty() {
            return Err("A swing chain has no bones".into());
        }
        chains.push(ChainInput {
            bones: chain.bones,
            kind: chain.kind.as_deref().map(kind).transpose()?,
            options: Options {
                set: chain.set,
                keep_physics: chain.keep_physics,
                keep_links: chain.keep_links,
            },
        });
    }
    let mut poses = Vec::new();
    for pose in request.poses {
        let matrices: Vec<Mat4> = words
            .f32s(pose.matrices)?
            .chunks_exact(16)
            .map(|m| Mat4::from_cols_array(m.try_into().unwrap()))
            .collect();
        if matrices.iter().any(|&m| !is_valid_transform(m)) {
            return Err("Animated bone matrices must be finite and invertible".into());
        }
        let frames = matrices.chunks_exact(count).map(<[Mat4]>::to_vec).collect();
        poses.push((pose.name, frames));
    }
    let hlpb = request
        .helpers
        .map(|path| HlpbData::from_file(path).map_err(|e| format!("Invalid helper bones: {e}")))
        .transpose()?;
    Ok(Input {
        skel,
        mesh: MeshData {
            major_version: 1,
            minor_version: 10,
            objects,
        },
        hlpb,
        animations: request.animations,
        poses,
        chains,
        current: Some(
            SwingPrc::read_file(&mut Cursor::new(swing))
                .map_err(|e| format!("Invalid swing PRC: {e:?}"))?,
        ),
        taken: request.taken.iter().map(|name| hash(name)).collect(),
    })
}

/// A name, or the hash itself where the name is not known.
fn hash(name: &str) -> Hash40 {
    let number = name.strip_prefix("0x").filter(|digits| digits.len() == 10);
    number
        .and_then(|digits| u64::from_str_radix(digits, 16).ok())
        .map_or_else(|| Hash40::new(name), Hash40)
}

fn name(hash: Hash40) -> String {
    format!("0x{:010x}", hash.0)
}

fn score(score: &ChainScore) -> Value {
    json!({
        "clipping": score.clipping,
        "trembling": score.trembling,
        "sway": score.sway,
        "bare": score.bare,
        "torn": score.torn,
        "cost": score.cost(),
    })
}

fn group(report: &GroupReport) -> Value {
    json!({
        "label": report.label,
        "kind": format!("{:?}", report.kind),
        "chains": report.inputs,
        "like": report.like,
        "before": report.before.as_ref().map(score),
        "after": report.after.as_ref().map(score),
        "kept": report.kept,
        "skipped": report.skipped,
        "worst": report.worst.iter().map(|t| json!({
            "animation": t.animation,
            "frame": t.frame,
            "bone": t.bone,
            "part": t.part,
        })).collect::<Vec<_>>(),
    })
}

/// Everything in game space. Angles are in degrees, like in the file.
fn describe(output: &Output) -> String {
    let chains = output.chains.iter().map(|chain| {
        let params = chain.params.iter().map(|p| {
            json!({
                "air_resistance": p.airresistance,
                "water_resistance": p.waterresistance,
                "angle_z": [p.minanglez, p.maxanglez],
                "angle_y": [p.minangley, p.maxangley],
                "collision_size": [p.collisionsizeroot, p.collisionsizetip],
                "friction_rate": p.frictionrate,
                "goal_strength": p.goalstrength,
                "inertial_mass": p.unk,
                "local_gravity": p.localgravity,
                "fall_speed_scale": p.fallspeedscale,
                "ground_hit": p.groundhit != 0,
                "wind_affect": p.windaffect,
                "collisions": p.collisions.iter().filter(|c| c.0 != 0)
                    .map(|&c| name(c)).collect::<Vec<_>>(),
            })
        });
        json!({
            "input": chain.input,
            "is_skirt": chain.is_skirt,
            "rotate_order": chain.rotate_order,
            "curve_rotate_x": chain.curve_rotate_x,
            "params": params.collect::<Vec<_>>(),
        })
    });
    let capsules = output.capsules.iter().map(|c| {
        json!({
            "name": name(c.name),
            "bones": [name(c.start_bonename), name(c.end_bonename)],
            "start_offset": [c.start_offset_x, c.start_offset_y, c.start_offset_z],
            "end_offset": [c.end_offset_x, c.end_offset_y, c.end_offset_z],
            "start_radius": c.start_radius,
            "end_radius": c.end_radius,
        })
    });
    let ellipsoids = output.ellipsoids.iter().map(|e| {
        json!({
            "name": name(e.name),
            "bone": name(e.bonename),
            "offset": [e.cx, e.cy, e.cz],
            "rotation": [e.rx, e.ry, e.rz],
            "scale": [e.sx, e.sy, e.sz],
        })
    });
    let connections = output.connections.iter().map(|c| {
        json!({
            "bones": [name(c.start_bonename), name(c.end_bonename)],
            "radius": c.radius,
            "length": c.length,
        })
    });
    json!({
        "chains": chains.collect::<Vec<_>>(),
        "capsules": capsules.collect::<Vec<_>>(),
        "ellipsoids": ellipsoids.collect::<Vec<_>>(),
        "connections": connections.collect::<Vec<_>>(),
        "names": output.names,
        "groups": output.groups.iter().map(group).collect::<Vec<_>>(),
        "order": output.order.iter().map(|o| [name(o.0), name(o.1)]).collect::<Vec<_>>(),
        "animations": output.animations,
    })
    .to_string()
}

/// Start a run. All nonempty inputs must be readable for their passed byte length.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sub_swing_auto_start(
    request: *const u8,
    request_len: usize,
    data: *const u8,
    data_len: usize,
    swing: *const u8,
    swing_len: usize,
    error: *mut u8,
    error_cap: usize,
) -> *mut AutoRun {
    let result = catch_unwind(|| {
        let input = unsafe {
            read(
                bytes(request, request_len)?,
                bytes(data, data_len)?,
                bytes(swing, swing_len)?,
            )?
        };
        Ok::<_, String>(AutoRun {
            task: Task::spawn(input),
            result: None,
        })
    });
    match result {
        Ok(Ok(run)) => Box::into_raw(Box::new(run)),
        failure => {
            let message = failure.ok().and_then(Result::err);
            let message = message.unwrap_or_else(|| "Unexpected error in Auto Swing".into());
            write(error, error_cap, &message);
            ptr::null_mut()
        }
    }
}

/// Progress from 0 to 1 and what the run is doing. Returns 1 while it runs, 0 when the
/// result can be read and -1 when it failed; the text is the reason then.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sub_swing_auto_poll(
    run: *mut AutoRun,
    progress: *mut f32,
    text: *mut u8,
    capacity: usize,
) -> i32 {
    let Some(run) = (unsafe { run.as_mut() }) else {
        return -1;
    };
    let state = catch_unwind(AssertUnwindSafe(|| {
        if run.result.is_none() {
            run.result = run
                .task
                .take()
                .map(|result| result.map(|output| describe(&output)));
        }
        if let Some(progress) = unsafe { progress.as_mut() } {
            *progress = run.task.progress.fraction();
        }
        match &run.result {
            None => {
                write(text, capacity, &run.task.progress.step());
                1
            }
            Some(Ok(_)) => 0,
            Some(Err(error)) => {
                write(text, capacity, error);
                -1
            }
        }
    }));
    state.unwrap_or(-1)
}

/// Ask a run to stop. It ends soon after, with an error.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sub_swing_auto_cancel(run: *const AutoRun) {
    if let Some(run) = unsafe { run.as_ref() } {
        let cancel = &run.task.progress.cancel;
        cancel.store(true, std::sync::atomic::Ordering::Relaxed);
    }
}

/// Query the size with a null buffer before copying the null-terminated JSON.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sub_swing_auto_result(
    run: *const AutoRun,
    output: *mut u8,
    capacity: usize,
) -> usize {
    match unsafe { run.as_ref() }.and_then(|run| run.result.as_ref()) {
        Some(Ok(text)) => write(output, capacity, text),
        _ => 0,
    }
}

/// Free a run once, after all its calls have finished. A run that is still going stops.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sub_swing_auto_free(run: *mut AutoRun) {
    if !run.is_null() {
        drop(unsafe { Box::from_raw(run) });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A box with a leg-like bone inside and a strip of cloth on two swing bones.
    fn request() -> (Value, Vec<u8>) {
        let bone = |name: &str, parent: Option<usize>, y: f32| {
            let transform = Mat4::from_translation(glam::Vec3::new(0.0, y, 0.0));
            json!({"name": name, "parent_index": parent, "transform": transform.to_cols_array()})
        };
        let mut words: Vec<u32> = Vec::new();
        let mut add = |values: Vec<u32>| {
            let span = (words.len(), values.len());
            words.extend(values);
            span
        };
        let floats = |values: &[f32]| values.iter().map(|v| v.to_bits()).collect::<Vec<_>>();
        let body = [
            [-1.0, 0.0, -1.0f32],
            [1.0, 0.0, -1.0],
            [1.0, 0.0, 1.0],
            [-1.0, 0.0, 1.0],
        ];
        let corners: Vec<f32> = [8.0f32, 11.0]
            .iter()
            .flat_map(|y| body.iter().flat_map(move |p| [p[0], *y, p[2]]))
            .collect();
        let sides: Vec<u32> = (0..4u32)
            .flat_map(|i| {
                let next = (i + 1) % 4;
                [i, next, i + 4, next, next + 4, i + 4]
            })
            .collect();
        let whole = |vertex: u32, bone: u32| [vertex, bone, 1.0f32.to_bits()];
        let mut meshes = vec![json!({
            "name": "body",
            "positions": add(floats(&corners)),
            "triangles": add(sides),
            "weights": add((0..8).flat_map(|v| whole(v, 1)).collect()),
        })];
        let cloth: Vec<f32> = [10.0f32, 8.0, 6.0]
            .iter()
            .flat_map(|&y| [-0.5, y, 1.2, 0.5, y, 1.2])
            .collect();
        let rows = [0u32, 1, 2, 1, 3, 2, 2, 3, 4, 3, 5, 4];
        meshes.push(json!({
            "name": "cloth",
            "positions": add(floats(&cloth)),
            "triangles": add(rows.to_vec()),
            "weights": add((0..6).flat_map(|v| whole(v, 2 + v / 4)).collect()),
        }));
        let poses: Vec<f32> = (0..30)
            .flat_map(|_| [0.0f32, 10.0, 10.0, 8.0, 6.0])
            .flat_map(|y| Mat4::from_translation(glam::Vec3::Y * y).to_cols_array())
            .collect();
        let poses = json!([{"name": "scene", "matrices": add(floats(&poses))}]);
        let request = json!({
            "bones": [
                bone("Trans", None, 0.0),
                bone("Hip", Some(0), 10.0),
                bone("S_SkirtF1", Some(1), 0.0),
                bone("S_SkirtF2", Some(2), -2.0),
                bone("S_SkirtF2_null", Some(3), -2.0),
            ],
            "meshes": meshes,
            "poses": poses,
            "chains": [{"bones": [2, 3], "kind": "Skirt"}],
        });
        let words = words.iter().flat_map(|w| w.to_le_bytes()).collect();
        (request, words)
    }

    fn empty() -> Vec<u8> {
        use prc::{ParamKind, ParamList, ParamStruct, hash40::hash40};
        let lists = [
            "swingbones",
            "spheres",
            "ovals",
            "ellipsoids",
            "capsules",
            "planes",
            "connections",
        ]
        .map(|name| (hash40(name), ParamKind::List(ParamList(Vec::new()))));
        let mut swing = Cursor::new(Vec::new());
        prc::write_stream(&mut swing, &ParamStruct(lists.into())).unwrap();
        swing.into_inner()
    }

    fn start(request: &Value, words: &[u8]) -> Result<*mut AutoRun, String> {
        let (request, swing) = (request.to_string(), empty());
        let mut error = [0u8; 256];
        let run = unsafe {
            sub_swing_auto_start(
                request.as_ptr(),
                request.len(),
                words.as_ptr(),
                words.len(),
                swing.as_ptr(),
                swing.len(),
                error.as_mut_ptr(),
                error.len(),
            )
        };
        if run.is_null() {
            let end = error.iter().position(|&b| b == 0).unwrap();
            return Err(String::from_utf8_lossy(&error[..end]).into_owned());
        }
        Ok(run)
    }

    fn wait(run: *mut AutoRun) -> (i32, String) {
        let mut text = [0u8; 256];
        loop {
            let mut progress = 0.0;
            let state =
                unsafe { sub_swing_auto_poll(run, &mut progress, text.as_mut_ptr(), text.len()) };
            assert!((0.0..=1.0).contains(&progress));
            if state != 1 {
                let end = text.iter().position(|&b| b == 0).unwrap();
                return (state, String::from_utf8_lossy(&text[..end]).into_owned());
            }
            std::thread::sleep(std::time::Duration::from_millis(5));
        }
    }

    #[test]
    fn a_run_gives_a_result() {
        let (request, words) = request();
        let run = start(&request, &words).unwrap();
        assert_eq!(wait(run).0, 0);
        let size = unsafe { sub_swing_auto_result(run, ptr::null_mut(), 0) };
        let mut text = vec![0u8; size + 1];
        unsafe { sub_swing_auto_result(run, text.as_mut_ptr(), text.len()) };
        unsafe { sub_swing_auto_free(run) };
        let result: Value = serde_json::from_slice(&text[..size]).unwrap();
        assert_eq!(result["animations"], 1);
        assert_eq!(result["groups"][0]["chains"], json!([0]));
        assert_eq!(result["groups"][0]["kind"], "Skirt");
        assert_eq!(result["chains"][0]["params"].as_array().unwrap().len(), 2);
    }

    #[test]
    fn a_run_can_be_cancelled_and_freed() {
        let (request, words) = request();
        let run = start(&request, &words).unwrap();
        unsafe { sub_swing_auto_cancel(run) };
        let (state, reason) = wait(run);
        assert!(state == 0 || reason == "Cancelled", "{state} {reason}");
        unsafe { sub_swing_auto_free(run) };
        unsafe { sub_swing_auto_free(start(&request, &words).unwrap()) };
    }

    #[test]
    fn bad_input_is_refused() {
        let (good, words) = request();
        for (change, reason) in [
            ("/chains/0/kind", "Unknown kind"),
            ("/chains/0/bones", "does not follow"),
            ("/meshes/0/triangles", "incomplete"),
            ("/poses/0/matrices", "incomplete"),
        ] {
            let mut bad = good.clone();
            *bad.pointer_mut(change).unwrap() = match change {
                "/chains/0/kind" => json!("Trousers"),
                "/chains/0/bones" => json!([3, 2]),
                _ => json!([0, 1u64 << 40]),
            };
            let error = start(&bad, &words).unwrap_err();
            assert!(error.contains(reason), "{change}: {error}");
        }
    }
}
