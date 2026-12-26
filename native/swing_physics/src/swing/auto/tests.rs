//! Auto Swing on a small made-up model: a hip with two legs and a skirt of four strips
//! that starts out inside the thighs as soon as the fighter moves.
use super::{
    CANCELLED,
    job::{self, Input, Output, Prepared, Progress},
    plan::Options,
    reference::{self, BoneValues, Kind},
    scene::Clip,
    setup::ChainInput,
};
use crate::swing::prc::{RotateOrder, SwingBone, SwingPrc};
use glam::{Mat4, Quat, Vec3};
use prc::hash40::Hash40;
use ssbh_data::{
    mesh_data::{AttributeData, BoneInfluence, MeshObjectData, VectorData, VertexWeight},
    prelude::*,
    skel_data::{BillboardType, BoneData},
};
use std::sync::atomic::Ordering;

struct Model {
    skel: SkelData,
    worlds: Vec<Mat4>,
    mesh: MeshData,
}

impl Model {
    fn new() -> Self {
        let mut model = Self {
            skel: SkelData {
                major_version: 1,
                minor_version: 0,
                bones: Vec::new(),
            },
            worlds: Vec::new(),
            mesh: MeshData {
                major_version: 1,
                minor_version: 10,
                objects: Vec::new(),
            },
        };
        let up = Vec3::Y;
        model.bone("Trans", None, Vec3::ZERO, up);
        let hip = model.bone("Hip", Some(0), Vec3::new(0.0, 8.0, 0.0), up);
        let waist = model.bone("Waist", Some(hip), Vec3::new(0.0, 9.5, 0.0), up);
        let bust = model.bone("Bust", Some(waist), Vec3::new(0.0, 11.0, 0.0), up);
        let neck = model.bone("Neck", Some(bust), Vec3::new(0.0, 13.0, 0.0), up);
        let head = model.bone("Head", Some(neck), Vec3::new(0.0, 14.0, 0.0), up);
        model.tube(
            "body",
            &[(hip, 7.5, 9.5), (waist, 9.5, 11.0), (bust, 11.0, 13.0)],
            0.0,
            1.3,
        );
        model.tube("head", &[(head, 14.0, 16.0)], 0.0, 1.0);
        for (side, x) in [("L", 0.7), ("R", -0.7)] {
            let at = |y: f32| Vec3::new(x, y, 0.0);
            let leg = model.bone(&format!("Leg{side}"), Some(hip), at(7.5), -up);
            let knee = model.bone(&format!("Knee{side}"), Some(leg), at(4.0), -up);
            let foot = model.bone(&format!("Foot{side}"), Some(knee), at(0.5), -up);
            model.tube(
                "legs",
                &[(foot, 0.0, 0.5), (knee, 0.5, 4.0), (leg, 4.0, 7.5)],
                x,
                0.6,
            );
        }
        model
    }

    fn bone(&mut self, name: &str, parent: Option<usize>, at: Vec3, along: Vec3) -> usize {
        let world = Mat4::from_rotation_translation(Quat::from_rotation_arc(Vec3::X, along), at);
        let above = parent.map_or(Mat4::IDENTITY, |p| self.worlds[p]);
        self.skel.bones.push(BoneData {
            name: name.into(),
            transform: above.inverse() * world,
            parent_index: parent,
            billboard_type: BillboardType::Disabled,
        });
        self.worlds.push(world);
        self.worlds.len() - 1
    }

    /// Rings of eight points around a vertical axis, one bone per piece.
    fn tube(&mut self, name: &str, pieces: &[(usize, f32, f32)], x: f32, radius: f32) {
        let mut object = Sheet::default();
        for &(bone, low, high) in pieces {
            let rings: Vec<Vec<(Vec3, usize)>> = [low, high]
                .iter()
                .map(|&y| {
                    (0..=8)
                        .map(|i| {
                            let (sin, cos) = (i as f32 * std::f32::consts::FRAC_PI_4).sin_cos();
                            (Vec3::new(x + cos * radius, y, sin * radius), bone)
                        })
                        .collect()
                })
                .collect();
            object.add(&rings);
        }
        self.finish(name, object);
    }

    fn finish(&mut self, name: &str, sheet: Sheet) {
        let mut influences: Vec<BoneInfluence> = Vec::new();
        for (i, bone) in sheet.bones.iter().enumerate() {
            let bone_name = &self.skel.bones[*bone].name;
            let weight = VertexWeight {
                vertex_index: i as u32,
                vertex_weight: 1.0,
            };
            match influences.iter_mut().find(|b| b.bone_name == *bone_name) {
                Some(influence) => influence.vertex_weights.push(weight),
                None => influences.push(BoneInfluence {
                    bone_name: bone_name.clone(),
                    vertex_weights: vec![weight],
                }),
            }
        }
        self.mesh.objects.push(MeshObjectData {
            name: name.into(),
            subindex: self.mesh.objects.len() as u64,
            parent_bone_name: String::new(),
            sort_bias: 0,
            disable_depth_write: false,
            disable_depth_test: false,
            vertex_indices: sheet.triangles,
            positions: vec![AttributeData {
                name: "Position0".into(),
                data: VectorData::Vector3(
                    sheet.points.iter().map(|p| p.to_array().into()).collect(),
                ),
            }],
            normals: Vec::new(),
            binormals: Vec::new(),
            tangents: Vec::new(),
            texture_coordinates: Vec::new(),
            color_sets: Vec::new(),
            bone_influences: influences,
        });
    }

    /// A skirt around both legs, `ends` says whether the chains have an end bone.
    fn skirt(&mut self, ends: bool) -> Vec<ChainInput> {
        let mut chains = Vec::new();
        for (name, angle) in [("F", 0.0f32), ("L", 90.0), ("B", 180.0), ("R", 270.0)] {
            let (sin, cos) = angle.to_radians().sin_cos();
            let at = |y: f32| Vec3::new(sin * 1.6, y, cos * 1.6);
            let names = [
                format!("S_Skirt{name}1"),
                format!("S_Skirt{name}2"),
                format!("S_Skirt{name}2_null"),
            ];
            let mut parent = 1;
            let mut bones = Vec::new();
            for (name, y) in names
                .iter()
                .zip([8.0, 6.0, 4.0])
                .take(if ends { 3 } else { 2 })
            {
                parent = self.bone(name, Some(parent), at(y), -Vec3::Y);
                bones.push(parent);
            }
            bones.truncate(2);
            let mut strip = Sheet::default();
            let row = |y: f32, bone: usize| -> Vec<(Vec3, usize)> {
                [-40.0f32, 0.0, 40.0]
                    .iter()
                    .map(|turn| {
                        let (sin, cos) = (angle + turn).to_radians().sin_cos();
                        (Vec3::new(sin * 1.6, y, cos * 1.6), bone)
                    })
                    .collect()
            };
            strip.add(&[row(8.0, bones[0]), row(6.0, bones[0])]);
            strip.add(&[row(6.0, bones[1]), row(4.0, bones[1])]);
            self.finish("skirt", strip);
            chains.push(ChainInput {
                bones,
                kind: None,
                options: Options::default(),
            });
        }
        chains
    }

    /// A cape that hangs from the chest over the back of the skirt.
    fn cape(&mut self) -> ChainInput {
        let bust = 3;
        let mut parent = bust;
        let mut bones = Vec::new();
        for (name, y) in [
            ("S_CapeC1", 12.5),
            ("S_CapeC2", 8.0),
            ("S_CapeC3", 5.5),
            ("S_CapeC3_null", 3.0),
        ] {
            parent = self.bone(name, Some(parent), Vec3::new(0.0, y, -2.0), -Vec3::Y);
            bones.push(parent);
        }
        bones.truncate(3);
        let mut sheet = Sheet::default();
        for (bone, high, low) in [
            (bones[0], 12.5, 8.0),
            (bones[1], 8.0, 5.5),
            (bones[2], 5.5, 3.0),
        ] {
            let row = |y: f32| {
                [-1.0, 0.0, 1.0]
                    .map(|x| (Vec3::new(x, y, -2.0), bone))
                    .to_vec()
            };
            sheet.add(&[row(high), row((high + low) * 0.5), row(low)]);
        }
        self.finish("cape", sheet);
        ChainInput {
            bones,
            kind: None,
            options: Options::default(),
        }
    }

    fn input(self, chains: Vec<ChainInput>) -> Input {
        Input {
            skel: self.skel,
            mesh: self.mesh,
            hlpb: None,
            animations: Vec::new(),
            poses: Vec::new(),
            chains,
            current: None,
            taken: Default::default(),
        }
    }
}

#[derive(Default)]
struct Sheet {
    points: Vec<Vec3>,
    bones: Vec<usize>,
    triangles: Vec<u32>,
}

impl Sheet {
    fn add(&mut self, rows: &[Vec<(Vec3, usize)>]) {
        let width = rows[0].len() as u32;
        let base = self.points.len() as u32;
        for (point, bone) in rows.iter().flatten() {
            self.points.push(*point);
            self.bones.push(*bone);
        }
        for row in 0..rows.len() as u32 - 1 {
            for i in 0..width - 1 {
                let a = base + row * width + i;
                self.triangles
                    .extend([a, a + 1, a + width, a + 1, a + width + 1, a + width]);
            }
        }
    }
}

fn run(input: &Input) -> Output {
    job::run(input, &Progress::default(), |_| true).unwrap()
}

#[test]
fn a_skirt_gets_values_limits_and_shapes() {
    let mut model = Model::new();
    let chains = model.skirt(true);
    let input = model.input(chains);
    let output = run(&input);
    assert_eq!(output.animations, 0);
    assert_eq!(output.groups.len(), 1);
    let group = &output.groups[0];
    assert_eq!((group.kind, group.chains), (Kind::Skirt, 4));
    assert!(group.skipped.is_none() && group.like.is_some());
    assert!(group.worst.is_empty(), "no real animation to point at");
    assert_eq!(output.chains.len(), 4);
    for (i, chain) in output.chains.iter().enumerate() {
        assert_eq!(chain.input, i);
        assert_eq!(chain.params.len(), 2);
        for param in &chain.params {
            assert!(param.minanglez <= param.maxanglez && param.minangley <= param.maxangley);
            assert!(param.goalstrength.is_finite() && param.airresistance.is_finite());
            // Every collision is one of the shapes that come with the result.
            for hash in &param.collisions {
                assert!(
                    output.capsules.iter().any(|s| s.name == *hash)
                        || output.ellipsoids.iter().any(|s| s.name == *hash)
                );
            }
        }
    }
    assert!(output.names.iter().all(|n| n.starts_with(job::PREFIX)));
    // Both sides are the same.
    let (left, right) = (&output.chains[1].params, &output.chains[3].params);
    for (l, r) in left.iter().zip(right) {
        assert_eq!(l.goalstrength, r.goalstrength);
        assert_eq!(l.collisions.len(), r.collisions.len());
    }
    // The same input always gives the same file.
    let again = run(&input);
    assert_eq!(
        format!("{:?}", output.chains),
        format!("{:?}", again.chains)
    );
    assert_eq!(output.names, again.names);
}

#[test]
fn a_cape_rests_on_the_skirt_under_it() {
    let mut model = Model::new();
    // The cape is first in the file.
    let mut chains = vec![model.cape()];
    chains.extend(model.skirt(true));
    let first_bone =
        |c: &ChainInput| Hash40::new(&model.skel.bones[c.bones[0]].name.to_lowercase());
    let cape = first_bone(&chains[0]);
    let skirt: Vec<Hash40> = chains[1..].iter().map(first_bone).collect();
    let input = model.input(chains);
    let prepared = Prepared::new(&input, &Progress::default()).unwrap();
    let kind = |group: usize| prepared.groups[group].kind;
    assert_eq!(prepared.stack.len(), 1);
    let (inner, outer) = prepared.stack[0];
    assert_eq!((kind(inner), kind(outer)), (Kind::Skirt, Kind::Cape));
    let trial = prepared.trial(outer);
    assert!((0..trial.part_count()).any(|p| trial.is_cloth(p)));

    let output = run(&input);
    assert_eq!(output.order.len(), 4);
    for (before, after) in &output.order {
        assert!(skirt.contains(before) && *after == cape);
    }
}

#[test]
fn a_leg_outside_the_skirt_counts() {
    let mut model = Model::new();
    let chains = model.skirt(true);
    let input = model.input(chains);
    let prepared = Prepared::new(&input, &Progress::default()).unwrap();
    let trial = prepared.trial(0);
    let mut clip = Clip::rest(&prepared.rig, &prepared.slim).remove(0);
    let clean = trial.run(None, &clip, true, false, None).unwrap();
    assert_eq!(clean.total().clipping, 0.0);
    // Both legs move forward, out of the cloth, which stays where it is.
    let rig = &prepared.rig;
    let legs = ["leg", "knee", "foot"];
    move_bones(&prepared, &mut clip, &legs, Vec3::Z * 2.4);
    let score = trial.run(None, &clip, true, false, None).unwrap();
    assert!(score.total().clipping > 0.5, "{score:?}");
    let front = |c: &((usize, usize, usize), f32)| prepared.groups[0].chains[c.0.0][0];
    assert!(
        score
            .contacts
            .iter()
            .any(|c| rig.names[front(c)] == "s_skirtf1")
    );
}

/// Moves the bones whose names start with one of `names` in every frame of a clip.
fn move_bones(prepared: &Prepared, clip: &mut Clip, names: &[&str], by: Vec3) {
    for (i, &bone) in prepared.slim.kept.iter().enumerate() {
        let name = &prepared.rig.names[bone];
        if names.iter().any(|n| name.starts_with(n)) {
            for frame in &mut clip.frames {
                frame.worlds[i] = Mat4::from_translation(by) * frame.worlds[i];
            }
        }
    }
}

#[test]
fn a_gap_that_shows_the_legs_counts() {
    let mut model = Model::new();
    let chains = model.skirt(true);
    let prepared = Prepared::new(&model.input(chains), &Progress::default()).unwrap();
    let trial = prepared.trial(0);
    let rest = Clip::rest(&prepared.rig, &prepared.slim).remove(0);
    let closed = trial.run(None, &rest, true, false, None).unwrap();
    // The front panel goes away without touching a leg.
    let mut clip = rest;
    move_bones(&prepared, &mut clip, &["s_skirtf"], Vec3::Y * 20.0);
    let open = trial.run(None, &clip, true, false, None).unwrap();
    assert_eq!(open.total().clipping, 0.0);
    // It counts against the panel that is missing.
    assert_eq!(closed.total().bare, 0.0);
    let bare: Vec<f32> = open.chains.iter().map(|c| c.bare).collect();
    assert!(bare[0] > 0.02 && bare[1..] == [0.0; 3], "{bare:?}");
    assert!(open.total().cost() > closed.total().cost());
}

#[test]
fn cloth_that_is_pulled_apart_counts() {
    let mut model = Model::new();
    let chains = model.skirt(true);
    // A piece of cloth between the front and the left panel.
    let mut seam = Sheet::default();
    let row = |y: f32| {
        [(35.0f32, chains[0].bones[1]), (55.0, chains[1].bones[1])]
            .map(|(turn, bone)| {
                let (sin, cos) = turn.to_radians().sin_cos();
                (Vec3::new(sin * 1.6, y, cos * 1.6), bone)
            })
            .to_vec()
    };
    seam.add(&[row(6.0), row(4.0)]);
    model.finish("skirt", seam);
    let prepared = Prepared::new(&model.input(chains), &Progress::default()).unwrap();
    let trial = prepared.trial(0);
    let mut clip = Clip::rest(&prepared.rig, &prepared.slim).remove(0);
    let whole = trial.run(None, &clip, true, false, None).unwrap();
    assert_eq!(whole.total().torn, 0.0);
    move_bones(&prepared, &mut clip, &["s_skirtf"], Vec3::Z);
    let torn = trial.run(None, &clip, true, false, None).unwrap();
    assert!(torn.total().torn > 0.1, "{torn:?}");
}

#[test]
fn values_that_are_already_good_are_kept() {
    let mut model = Model::new();
    let chains = model.skirt(true);
    let names: Vec<[Hash40; 2]> = chains
        .iter()
        .map(|c| [c.bones[0], c.bones[1]])
        .map(|ends| ends.map(|b| Hash40::new(&model.skel.bones[b].name.to_lowercase())))
        .collect();
    let mut input = model.input(chains);
    let first = run(&input);
    assert!(!first.groups[0].kept);
    input.current = Some(SwingPrc {
        swingbones: first
            .chains
            .iter()
            .map(|chain| SwingBone {
                name: names[chain.input][0],
                start_bonename: names[chain.input][0],
                end_bonename: names[chain.input][1],
                params: chain.params.clone(),
                isskirt: i8::from(chain.is_skirt),
                rotateorder: RotateOrder::I8(chain.rotate_order),
                curverotatex: chain.curve_rotate_x,
                unk: None,
            })
            .collect(),
        spheres: Vec::new(),
        ovals: Vec::new(),
        ellipsoids: first.ellipsoids.clone(),
        capsules: first.capsules.clone(),
        planes: Vec::new(),
        connections: Some(first.connections.clone()),
    });
    let second = run(&input);
    assert!(second.groups[0].kept, "{:?}", second.groups[0]);
    assert!(second.chains.is_empty() && second.names.is_empty());
}

#[test]
fn taken_names_stay_free() {
    let mut model = Model::new();
    let chains = model.skirt(true);
    let mut input = model.input(chains);
    let first = run(&input);
    input.taken = first
        .names
        .iter()
        .map(|n| prc::hash40::Hash40::new(n))
        .collect();
    let second = run(&input);
    assert_eq!(first.names.len(), second.names.len());
    assert!(second.names.iter().all(|n| !first.names.contains(n)));
}

#[test]
fn chains_without_an_end_bone_are_left_alone() {
    let mut model = Model::new();
    let chains = model.skirt(false);
    let output = run(&model.input(chains));
    assert!(output.chains.is_empty() && output.capsules.is_empty());
    let reason = output.groups[0].skipped.as_deref().unwrap();
    assert!(reason.contains("no end bone"), "{reason}");
}

#[test]
fn a_run_can_be_cancelled() {
    let mut model = Model::new();
    let chains = model.skirt(true);
    let progress = Progress::default();
    progress.cancel.store(true, Ordering::Relaxed);
    let result = job::run(&model.input(chains), &progress, |_| true);
    assert_eq!(result.unwrap_err(), CANCELLED);
}

#[test]
fn a_model_without_a_body_says_so() {
    let mut model = Model::new();
    let chains = model.skirt(true);
    model.mesh.objects.clear();
    let result = job::run(&model.input(chains), &Progress::default(), |_| true);
    assert!(result.unwrap_err().contains("no body mesh"));
}

#[test]
fn the_kind_can_be_chosen() {
    let mut model = Model::new();
    let mut chains = model.skirt(true);
    chains.iter_mut().for_each(|c| c.kind = Some(Kind::Coat));
    let groups = job::find_groups(&model.skel, &model.mesh, &chains);
    assert_eq!(groups.len(), 1);
    assert_eq!(groups[0].kind, Kind::Coat);
    assert_eq!(groups[0].mirror, [0, 3, 2, 1]);
}

#[test]
fn the_reference_table_is_complete() {
    let lines = include_str!("reference.tsv")
        .lines()
        .filter(|l| !l.starts_with('#'))
        .count();
    assert_eq!(reference::all().len(), lines);
    assert!(lines > 600);
    assert!(reference::all().iter().all(|r| !r.values.is_empty()));
}

#[test]
fn similar_chains_are_of_the_same_kind() {
    let soft = reference::all()
        .iter()
        .find(|r| r.shape.kind == Kind::Jiggle)
        .unwrap();
    let near = reference::candidates(Kind::Jiggle, &soft.shape, |r| r.fighter != soft.fighter);
    assert_eq!(near[0].shape.kind, Kind::Jiggle);
    assert_eq!(near.len(), 5, "other kinds fill up a rare one");
    let hair = reference::all()
        .iter()
        .find(|r| r.shape.kind == Kind::Hair)
        .unwrap();
    let near = reference::candidates(Kind::Hair, &hair.shape, |_| true);
    assert!(near.len() == 7 && near.iter().all(|r| r.shape.kind == Kind::Hair));
}

#[test]
fn kinds_come_from_bone_names() {
    for (name, kind) in [
        ("S_SkirtFL1", Kind::Skirt),
        ("s_mantlec1", Kind::Cape),
        ("S_HairB1", Kind::Hair),
        ("s_shirttailbl1", Kind::Flap),
        ("s_beard1", Kind::from_name("s_mustache1")),
    ] {
        assert_eq!(Kind::from_name(name), kind, "{name}");
    }
    assert_eq!(reference::tokens("S_SkirtFL1"), ["skirt"]);
}

#[test]
fn limits_turn_with_the_bone() {
    let values = BoneValues {
        limit_out: 90.0,
        limit_in: 5.0,
        limit_side: 30.0,
        ..Default::default()
    };
    // The bone's Y axis points away from the body.
    let param = values.write(1.0, 0.0);
    assert_eq!((param.minanglez, param.maxanglez), (-5.0, 90.0));
    assert_eq!((param.minangley, param.maxangley), (-30.0, 30.0));
    let back = BoneValues::read(&param, 1.0, 0.0);
    assert_eq!(
        (back.limit_out, back.limit_in, back.limit_side),
        (90.0, 5.0, 30.0)
    );
    // Turned around, the limits swap.
    let param = values.write(-1.0, 0.0);
    assert_eq!((param.minanglez, param.maxanglez), (-90.0, 5.0));
}
