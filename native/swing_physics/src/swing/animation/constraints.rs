use glam::{Mat4, Quat, Vec3, Vec4Swizzles, vec4};
use ssbh_data::{hlpb_data::*, skel_data::BoneData};

// TODO: Improve tests.
// TODO: Fix evaluation order when siblings are constrained to each other?
pub fn apply_aim_constraint(
    world_transforms: &[Mat4],
    bones: &[BoneData],
    constraint: &AimConstraintData,
    target_transform: Mat4,
) -> Option<Mat4> {
    // TODO: Investigate the remaining bone name fields.
    let source = bones
        .iter()
        .position(|b| b.name == constraint.aim_bone_name1)?;

    // We want the target bone to point at the source bone.
    let source_world = *world_transforms.get(source).unwrap_or(&Mat4::IDENTITY);

    let target = bones
        .iter()
        .position(|b| b.name == constraint.target_bone_name1)?;

    let target_world = *world_transforms.get(target).unwrap_or(&Mat4::IDENTITY);

    // TODO: Can a bone not affected by the anim be the source?
    // TODO: Will the target of a constraint ever be animated?
    let src_pos = source_world.col(3);
    let target_pos = target_world.col(3);

    // Get the local axes of the bone to constrain.
    let aim = (target_world * vec4(constraint.aim.x, constraint.aim.y, constraint.aim.z, 0.0))
        .xyz()
        .normalize();
    let up = (target_world * vec4(constraint.up.x, constraint.up.y, constraint.up.z, 0.0))
        .xyz()
        .normalize();

    let reference_up = (target_world * vec4(0.0, 1.0, 0.0, 0.0)).xyz().normalize();

    // Get the vector pointing to the desired bone.
    let v = (src_pos.xyz() - target_pos.xyz()).normalize();

    // TODO: Is it correct to assume the target transform is always relative to the target parent?
    // Apply an additional rotation to orient the local axes towards the desired bone.
    let (target_s, mut target_r, target_t) = target_transform.to_scale_rotation_translation();
    target_r *= Quat::from_rotation_arc(aim, v);

    // Apply a rotation based on the up vector.
    // TODO: What space should the reference up vector use?
    // This won't always work perfectly in general for all aim and up vectors.
    // Rotate along the vector v to "roll" the bone while still aiming at the desired bone.
    let angle = signed_angle(up, reference_up, v);
    target_r *= Quat::from_axis_angle(v, angle);

    Some(Mat4::from_scale_rotation_translation(
        target_s, target_r, target_t,
    ))
}

fn signed_angle(a: Vec3, b: Vec3, axis: Vec3) -> f32 {
    // Find the signed angle between a and b relative to axis.
    f32::atan2(a.cross(b).dot(axis), a.dot(b))
}

/// The rest pose world transform of `index`, walking the skeleton's parents.
fn rest_world_transform(bones: &[BoneData], index: usize) -> Mat4 {
    let mut world = bones[index].transform;
    let mut parent = bones[index].parent_index;
    // A malformed skeleton could loop, so stop after visiting every bone once.
    for _ in 0..bones.len() {
        let Some(p) = parent else { break };
        let Some(bone) = bones.get(p) else { break };
        world = bone.transform * world;
        parent = bone.parent_index;
    }
    world
}

fn rotation(transform: Mat4) -> Quat {
    transform.to_scale_rotation_translation().1
}

// Orient q and -q consistently along the track, starting from the rest pose.
// The result depends only on the requested frame, even when scrubbing backwards.
fn track_turn(rest: Quat, (keys, frame): super::RotationTrack) -> Quat {
    let last = (frame as usize).min(keys.len() - 1);
    let mut previous = rest;
    for key in &keys[..=last] {
        let q = Quat::from_array(key.rotation.to_array());
        previous = if previous.dot(q) < 0.0 { -q } else { q };
    }
    rest.inverse() * previous
}

/// Turns the target bone by a fraction of how far the source bone has turned from its rest pose.
///
/// Both turns are measured against `parent_bone_name1`. The target is placed as if its parent
/// kept its rest pose relative to that bone, so a helper parented to the source doesn't inherit
/// the source's whole turn.
///
/// The turn is measured in the source bone's own axes, and `constraint_axes` gives the fraction
/// for each axis. Fighters use `(1, 0, 0)` to follow only the twist along a bone (its X axis)
/// and `(0, 1, 1)` to follow only the swing, so the weights can't be applied to world angles.
/// Scale the rotation vector in bone space to avoid Euler singularities.
pub fn apply_orient_constraint(
    world_transforms: &[Mat4],
    bones: &[BoneData],
    constraint: &OrientConstraintData,
    target_transform: Mat4,
    rotations: &[Option<super::RotationTrack>],
) -> Option<Mat4> {
    // TODO: quat2, unk_type and the ranges aren't used yet.
    // quat1 often matches the source's rest rotation relative to parent_bone_name1,
    // which the skeleton's rest pose gives here.
    let find = |name: &str| bones.iter().position(|b| b.name == name);
    let source = find(&constraint.source_bone_name)?;
    let target = find(&constraint.target_bone_name)?;
    let target_parent = bones[target].parent_index;
    // Vanilla constraints always name the same bone for both parents.
    let reference = find(&constraint.parent_bone_name1).or(target_parent);

    let world = |i: Option<usize>| {
        i.and_then(|i| world_transforms.get(i))
            .copied()
            .unwrap_or(Mat4::IDENTITY)
    };
    let rest = |i: Option<usize>| {
        i.map(|i| rotation(rest_world_transform(bones, i)))
            .unwrap_or(Quat::IDENTITY)
    };

    let reference_world = rotation(world(reference));
    let reference_rest = rest(reference);
    let source_rest = rest(Some(source));

    // How far the source has turned from its rest pose relative to the reference, in its own axes.
    // The weights apply to these axes.
    let mut source_turn = ((reference_rest.inverse() * source_rest).inverse()
        * reference_world.inverse()
        * rotation(world(Some(source))))
    .normalize();
    // For a direct child, the local animation is in exactly the constraint's
    // reference space. A matrix alone loses the direction at a half turn.
    let hint = rotations
        .get(source)
        .copied()
        .flatten()
        .filter(|_| bones[source].parent_index == reference)
        .map(|track| track_turn(rotation(bones[source].transform), track))
        .unwrap_or(Quat::IDENTITY);
    if source_turn.dot(hint) < 0.0 {
        source_turn = -source_turn;
    }
    let partial = Quat::from_scaled_axis(source_turn.to_scaled_axis() * constraint.constraint_axes);

    // The same partial turn in the target's axes.
    let source_to_target = source_rest.inverse() * rest(Some(target));
    let partial = source_to_target.inverse() * partial * source_to_target;

    // Keep the target's own animated rotation, with its parent at rest relative to the reference.
    let held = reference_world
        * reference_rest.inverse()
        * rest(target_parent)
        * rotation(target_transform);
    let new_rotation = (held * partial).normalize();

    let target_parent_world = world(target_parent);
    let (target_s, _, target_t) =
        (target_parent_world * target_transform).to_scale_rotation_translation();
    let new_transform = Mat4::from_scale_rotation_translation(target_s, new_rotation, target_t);
    Some(target_parent_world.inverse() * new_transform)
}
