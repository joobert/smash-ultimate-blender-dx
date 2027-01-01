//! Final parent-relative chain reconstruction, main+0x36969b4..0x3696cbc.
//! Rotation generation and the alternate userdata+0x31a frame are separate.
use glam::{Mat4, Quat, Vec3};

#[derive(Clone, Debug)]
pub struct BoneFrame {
    /// Final local quaternion, runtime bone +0x1a0. Do not renormalize here.
    pub local_rotation: Quat,
    /// Runtime bone +0xa0. This becomes the next bone's local X translation.
    pub length: f32,
}

/// Rebuild the entire chain, including frames whose native write mask is off.
/// The caller applies that mask when writing model matrices, while every frame
/// still participates in propagation to the next bone.
///
/// `root_translation` is the first bone's +0x190 in parent space. The native
/// output uses neither each child's +0x190 nor the stored +0x1b0 scale here.
/// Parent scale remains in `parent_world`; local output scale is identity.
pub fn chain_frames(parent_world: Mat4, root_translation: Vec3, bones: &[BoneFrame]) -> Vec<Mat4> {
    let mut frame = parent_world * Mat4::from_translation(root_translation);
    let mut previous_length = 0.0;
    bones
        .iter()
        .map(|bone| {
            frame = (frame * Mat4::from_translation(Vec3::X * previous_length))
                * Mat4::from_quat(bone.local_rotation);
            previous_length = bone.length;
            frame
        })
        .collect()
}

/// Rotation-order 1 branch, main+0x3696134..0x36968b4. `direction` is the unit
/// tip direction after angular projection, expressed in the animated bone frame.
/// The native angular projection and position correction must precede this.
///
/// Twist references the incoming animated world matrix, using the solved parent
/// rotation and animated local rotation to form its reference Z axis. This is
/// distinct from a shortest-arc rotation, even when both point X at the tip.
/// `correct_twist` represents the ordinary +0x169 bit-2/bit-4 gates; special
/// branches that skip the animated local rotation require separate handling.
pub fn ordered_aim_rotation(
    animated_local: Quat,
    direction: Vec3,
    parent_rotation: Quat,
    animated_world: Mat4,
    correct_twist: bool,
) -> Quat {
    let z = direction.y.atan2(direction.x);
    let y = (-direction.z).atan2((direction.x * direction.x + direction.y * direction.y).sqrt());
    let aim = (animated_local * Quat::from_rotation_z(z)) * Quat::from_rotation_y(y);
    if !correct_twist {
        return aim;
    }
    let reference_z = (parent_rotation * animated_local) * Vec3::Z;
    let twist = reference_z
        .dot(animated_world.y_axis.truncate())
        .atan2(reference_z.dot(animated_world.z_axis.truncate()));
    aim * Quat::from_rotation_x(twist)
}

/// Direct unit-X specialization of native helper 0x04b06e0.
pub fn arc_from_x(direction: Vec3) -> Quat {
    let threshold = f32::from_bits(0x358637bd);
    let span = (direction.x + 1.) * 2.;
    if span > threshold {
        if (direction.x - 1.).abs() < threshold {
            Quat::IDENTITY
        } else {
            let root = span.sqrt();
            Quat::from_xyzw(0., -direction.z / root, direction.y / root, root * 0.5)
        }
    } else {
        // Unit X is neither +Y nor -Y: the native fallback uses X cross Y.
        Quat::from_rotation_z(std::f32::consts::PI)
    }
}

/// Rotation-order zero uses helper 0x04b06e0 from unit X to the solved
/// direction. The helper's parallel/antiparallel threshold is 0x4471e24.
/// The caller then composes the animated local pose and applies the same twist.
pub fn arc_aim_rotation(
    animated_local: Quat,
    direction: Vec3,
    parent_rotation: Quat,
    animated_world: Mat4,
    correct_twist: bool,
) -> Quat {
    let arc = arc_from_x(direction);
    let aim = animated_local * arc;
    let squares = aim.to_array().map(|v| v * v);
    let norm = (squares[2] + squares[0]) + (squares[3] + squares[1]);
    let aim = aim * super::float::inverse_sqrt(norm);
    if !correct_twist {
        return aim;
    }
    let reference_z = (parent_rotation * animated_local) * Vec3::Z;
    let twist = reference_z
        .dot(animated_world.y_axis.truncate())
        .atan2(reference_z.dot(animated_world.z_axis.truncate()));
    aim * Quat::from_rotation_x(twist)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    #[ignore = "set SSBU_SWING_NATIVE_TRACE to an arc=1 capture"]
    fn local_native_arc_helper() {
        let trace: serde_json::Value = serde_json::from_slice(
            &std::fs::read(std::env::var("SSBU_SWING_NATIVE_TRACE").unwrap()).unwrap(),
        )
        .unwrap();
        let first = trace["samples"]
            .as_object()
            .unwrap()
            .values()
            .next()
            .unwrap();
        let hex = first["after"]["arc_cases"]["hex"]
            .as_str()
            .expect("requires arc=1 tracer capture");
        let data: Vec<u8> = hex
            .as_bytes()
            .chunks_exact(2)
            .map(|b| u8::from_str_radix(std::str::from_utf8(b).unwrap(), 16).unwrap())
            .collect();
        let f = |b: &[u8], offset| f32::from_le_bytes(b[offset..offset + 4].try_into().unwrap());
        let mut checked = 0;
        let mut max_error = 0.0f32;
        for b in data.chunks_exact(32) {
            let actual = arc_from_x(Vec3::new(f(b, 0), f(b, 4), f(b, 8)));
            for (i, a) in actual.to_array().into_iter().enumerate() {
                let error = (a - f(b, 16 + i * 4)).abs();
                max_error = max_error.max(error);
                assert!(
                    error <= 1e-6,
                    "arc case {checked}, component {i}: {a} != {}",
                    f(b, 16 + i * 4)
                );
            }
            checked += 1;
        }
        assert!(checked >= 50);
        println!("Verified {checked} direct native arc-helper cases; max error {max_error}");
    }

    #[test]
    fn order_zero_aim_handles_axis_and_antiparallel_branches() {
        let local = Quat::from_rotation_y(0.6);
        for direction in [
            Vec3::X,
            -Vec3::X,
            Vec3::Y,
            Vec3::Z,
            Vec3::new(0.2, 0.4, -0.8).normalize(),
        ] {
            let rotation =
                arc_aim_rotation(local, direction, Quat::IDENTITY, Mat4::IDENTITY, false);
            assert!((rotation * Vec3::X - local * direction).length() < 1e-5);
            assert!((rotation.length() - 1.).abs() < 1e-6);
        }
    }
}

/// Animation-controlled pose weight, runtime +0x170..+0x180. These values do
/// not come from the ordinary Swing PRC parameter fields.
#[derive(Clone, Debug)]
pub struct PoseWeight {
    pub steady: f32,
    pub final_weight: f32,
    pub fade_in: f32,
    pub fade_out: f32,
    pub initial: f32,
}

/// main+0x3695ee0..0x3695f60. Native pose time/duration and external multipliers
/// are supplied by the caller; this function only evaluates the weight curve.
pub fn pose_weight(curve: &PoseWeight, time: f32, duration: f32) -> f32 {
    let clamp = |value: f32| {
        let capped = if 1.0 < value { 1.0 } else { value };
        if 0.0 <= value { capped } else { 0.0 }
    };
    if curve.fade_in <= time {
        let start = duration - curve.fade_out;
        if 0.0 < start && start < time {
            let t = clamp((time - start) / curve.fade_out);
            curve.steady - t * (curve.steady - curve.final_weight)
        } else {
            curve.steady
        }
    } else {
        let t = clamp(time / (curve.fade_in + 0.0));
        curve.initial - t * (curve.initial - curve.steady)
    }
}
