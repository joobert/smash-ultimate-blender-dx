//! The pose of a skeleton while a `.nuanmb` file plays, with the helper bones of a
//! `.nuhlpb` file. Taken from the MIT licensed `ssbh_wgpu` of Ultimate Studio, without
//! everything that only a renderer needs.
use self::constraints::{apply_aim_constraint, apply_orient_constraint};
use glam::{Mat4, Quat, Vec3};
use ssbh_data::{
    anim_data::{GroupType, TrackValues, TransformFlags},
    prelude::*,
    skel_data::BoneData,
};

mod constraints;

pub use super::MAX_BONE_COUNT;

#[derive(Debug, Clone)]
struct AnimatedBone<'a> {
    bone: &'a BoneData,
    anim_transform: Option<AnimTransform>,
    compensate_scale: bool,
    flags: TransformFlags,
}

impl AnimatedBone<'_> {
    fn animated_transform(&self, scale_compensation: Vec3) -> Mat4 {
        self.anim_transform
            .as_ref()
            .map(|t| {
                // Decompose the default "rest" pose from the skeleton.
                // Transform flags allow some parts of the transform to be set externally.
                // For example, suppose Mario throws a different fighter like Bowser.
                // Mario's "thrown" anim needs to use some transforms from Bowser's skel.
                let (skel_scale, skel_rot, scale_trans) =
                    self.bone.transform.to_scale_rotation_translation();

                let adjusted_transform = AnimTransform {
                    translation: if self.flags.override_translation {
                        scale_trans
                    } else {
                        t.translation
                    },
                    rotation: if self.flags.override_rotation {
                        skel_rot
                    } else {
                        t.rotation
                    },
                    scale: if self.flags.override_scale {
                        skel_scale
                    } else {
                        t.scale
                    },
                };

                adjusted_transform.to_mat4(scale_compensation)
            })
            .unwrap_or(self.bone.transform)
    }
}

#[derive(Debug, Clone, Copy)]
struct AnimTransform {
    translation: Vec3,
    rotation: Quat,
    scale: Vec3,
}

impl From<ssbh_data::anim_data::Transform> for AnimTransform {
    fn from(value: ssbh_data::anim_data::Transform) -> Self {
        Self {
            translation: value.translation.to_array().into(),
            rotation: Quat::from_array(value.rotation.to_array()),
            scale: value.scale.to_array().into(),
        }
    }
}

impl AnimTransform {
    fn to_mat4(self, scale_compensation: Vec3) -> Mat4 {
        let translation = Mat4::from_translation(self.translation);
        let rotation = Mat4::from_quat(self.rotation);
        let scale = Mat4::from_scale(self.scale);
        // The application order is scale -> rotation -> compensation -> translation.
        // The order is reversed here since glam is column-major.
        translation * Mat4::from_scale(scale_compensation) * rotation * scale
    }
}

/// The animated world transform of every bone.
pub struct AnimationTransforms {
    pub world_transforms: Vec<Mat4>,
}

impl AnimationTransforms {
    pub fn identity() -> Self {
        Self {
            world_transforms: vec![Mat4::IDENTITY; MAX_BONE_COUNT],
        }
    }
}

pub fn animate_skel<'a>(
    result: &mut AnimationTransforms,
    skel: &SkelData,
    anims: impl Iterator<Item = &'a AnimData>,
    hlpb: Option<&HlpbData>,
    frame: f32,
) {
    let mut bones: Vec<AnimatedBone> = skel
        .bones
        .iter()
        .take(MAX_BONE_COUNT)
        .map(|bone| AnimatedBone {
            bone,
            compensate_scale: false,
            anim_transform: None,
            flags: TransformFlags::default(),
        })
        .collect();
    // The orient solver needs the source track to distinguish a turn past 180 degrees
    // from a turn in the opposite direction.
    let mut rotations = vec![None; bones.len()];
    for anim in anims {
        apply_transforms(&mut bones, anim, frame, &mut rotations);
    }
    // The scale of each bone that its children with scale compensation undo.
    let scales: Vec<Vec3> = bones
        .iter()
        .map(|bone| bone.anim_transform.map_or(Vec3::ONE, |t| t.scale))
        .collect();
    let order = parents_first(&bones);
    for &i in &order {
        let (parent, current) = calculate_world_transform(&scales, &bones[i], result);
        result.world_transforms[i] = parent * current;
    }
    let Some(hlpb) = hlpb else { return };
    for &i in &order {
        let (parent, mut current) = calculate_world_transform(&scales, &bones[i], result);
        apply_constraints(
            &mut current,
            hlpb,
            &bones[i],
            result,
            &skel.bones,
            &rotations,
        );
        result.world_transforms[i] = parent * current;
    }
}

type RotationTrack<'a> = (&'a [ssbh_data::anim_data::Transform], f32);

fn parents_first(bones: &[AnimatedBone]) -> Vec<usize> {
    let depth = |bone: usize| {
        let parent = |&i: &usize| bones[i].bone.parent_index.filter(|&p| p < bones.len());
        std::iter::successors(Some(bone), parent)
            .take(bones.len())
            .count()
    };
    let mut order: Vec<usize> = (0..bones.len()).collect();
    order.sort_by_key(|&i| depth(i));
    order
}

fn apply_constraints(
    current: &mut Mat4,
    hlpb: &HlpbData,
    bone: &AnimatedBone,
    result: &AnimationTransforms,
    bones: &[BoneData],
    rotations: &[Option<RotationTrack>],
) {
    if let Some(constraint) = hlpb
        .orient_constraints
        .iter()
        .find(|o| o.target_bone_name == bone.bone.name)
    {
        if let Some(new_current) = apply_orient_constraint(
            &result.world_transforms,
            bones,
            constraint,
            *current,
            rotations,
        ) {
            *current = new_current;
        }
    }
    if let Some(constraint) = hlpb
        .aim_constraints
        .iter()
        .find(|a| a.target_bone_name1 == bone.bone.name)
    {
        if let Some(new_current) =
            apply_aim_constraint(&result.world_transforms, bones, constraint, *current)
        {
            *current = new_current;
        }
    }
}

fn calculate_world_transform(
    compensated: &[Vec3],
    bone: &AnimatedBone,
    result: &AnimationTransforms,
) -> (Mat4, Mat4) {
    if let Some(parent_index) = bone.bone.parent_index {
        let parent_transform = result.world_transforms[parent_index];

        let scale_compensation = if bone.compensate_scale {
            // Compensate scale uses the parent's non accumulated scale.
            1.0 / compensated[parent_index]
        } else {
            Vec3::ONE
        };

        let current_transform = bone.animated_transform(scale_compensation);
        (parent_transform, current_transform)
    } else {
        (Mat4::IDENTITY, bone.animated_transform(Vec3::ONE))
    }
}

fn apply_transforms<'a>(
    bones: &mut [AnimatedBone],
    anim: &'a AnimData,
    frame: f32,
    rotations: &mut [Option<RotationTrack<'a>>],
) {
    let mut index = std::collections::HashMap::with_capacity(bones.len());
    for (i, bone) in bones.iter().enumerate() {
        index.entry(bone.bone.name.as_str()).or_insert(i);
    }
    for node in anim
        .groups
        .iter()
        .filter(|g| g.group_type == GroupType::Transform)
        .flat_map(|g| &g.nodes)
    {
        if let Some(&i) = index.get(node.name.as_str())
            && let Some(track) = node.tracks.first()
            && let TrackValues::Transform(values) = &track.values
            && !values.is_empty()
        {
            bones[i].anim_transform = Some(transform_at(values, frame));
            bones[i].compensate_scale = track.compensate_scale;
            bones[i].flags = track.transform_flags;
            rotations[i] = (!track.transform_flags.override_rotation).then_some((values, frame));
        }
    }
}

fn keys(count: usize, frame: f32) -> (usize, usize, f32) {
    // Force the frame to be in bounds.
    let key = |frame: f32| (frame as usize).clamp(0, count - 1);
    (key(frame.floor()), key(frame.ceil()), frame.fract())
}

fn transform_at(values: &[ssbh_data::anim_data::Transform], frame: f32) -> AnimTransform {
    let (from, to, factor) = keys(values.len(), frame);
    let (a, b) = (
        AnimTransform::from(values[from]),
        AnimTransform::from(values[to]),
    );
    AnimTransform {
        translation: a.translation.lerp(b.translation, factor),
        rotation: a.rotation.lerp(b.rotation, factor),
        scale: a.scale.lerp(b.scale, factor),
    }
}

fn find_ascii_case_insensitive(haystack: &str, needle_lower: &[u8]) -> Option<usize> {
    let bytes = haystack.as_bytes();
    if needle_lower.is_empty() || needle_lower.len() > bytes.len() {
        return None;
    }
    bytes
        .windows(needle_lower.len())
        .position(|w| w.eq_ignore_ascii_case(needle_lower))
}

/// The visibility track name of a mesh: its name up to the first `Shape`, `_VIS_` or `_O_`,
/// ignoring case (`pickaxe_VIS_O_OBJShape` is `pickaxe`, `bodyShape` is `body`).
pub fn visibility_name(mesh_name: &str) -> &str {
    let end = [b"shape".as_slice(), b"_vis_".as_slice(), b"_o_".as_slice()]
        .iter()
        .filter_map(|tag| find_ascii_case_insensitive(mesh_name, tag))
        .min()
        .unwrap_or(mesh_name.len());
    &mesh_name[..end]
}

/// Whether the visibility track `track` drives the mesh `mesh_name`.
pub fn track_drives_mesh(track: &str, mesh_name: &str) -> bool {
    visibility_name(mesh_name).eq_ignore_ascii_case(track)
}

/// A visibility track's value at `frame`, `values` is not empty.
pub fn visibility_at(values: &[bool], frame: f32) -> bool {
    values[keys(values.len(), frame).0]
}
