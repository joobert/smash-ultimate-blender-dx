//! Individually verified numerical pieces of the 13.0.4 native update.
//!
//! This is not a complete solver. See docs/swing-native-spec.md for provenance.
use glam::Vec3;

pub mod binding;
pub mod blend;
pub mod chain;
pub mod collision;
pub mod contacts;
mod float;
pub mod ground;
pub mod model;
pub mod output;
pub mod preparation;
pub mod solver;
pub mod walls;

/// Userdata +0xe18 and +0xe1c..+0xe3c. Initialization is explicit because
/// constructing a history must not invent the game's reset/warm-up policy.
#[derive(Clone, Debug)]
pub struct TimestepHistory {
    pub samples: [f32; 8],
    pub index: usize,
}

impl Default for TimestepHistory {
    fn default() -> Self {
        // Constructor 0x3697b10 initializes all eight samples to 1/60.
        Self {
            samples: [f32::from_bits(0x3c888889); 8],
            index: 0,
        }
    }
}

impl TimestepHistory {
    /// Port of main+0x3691f00's positive-rate branch. Input is in seconds.
    pub fn update(&mut self, seconds: f32) -> f32 {
        if !(seconds > 0.0) {
            return 0.0;
        }
        self.samples[self.index & 7] = seconds;
        // Preserve the native left-to-right sum, including its initial +0.
        let mut sum = self.samples[0] + 0.0;
        for value in &self.samples[1..] {
            sum += value;
        }
        self.index = self.index.wrapping_add(1) & 7;
        sum * 0.125
    }
}

/// Final velocity reconstruction in main+0x3691f00 (after constraints).
/// Caller supplies the actual smoothed timestep and collision-contact flag.
pub fn reconstruct_velocity(
    tip: Vec3,
    previous_tip: Vec3,
    timestep: f32,
    friction: f32,
    contact: bool,
) -> Vec3 {
    let velocity = (tip - previous_tip) / timestep;
    if contact {
        velocity * (1.0 - timestep * friction)
    } else {
        velocity
    }
}

/// Rotation of a world/local matrix as the native update extracts it at
/// main+0x3694c50..0x3694eb0. Each basis axis is normalized on its own, with no
/// orthogonalization. The four candidate terms 1 +/- m00 +/- m11 +/- m22 use the
/// sign tables at 0x4467200, 0x4469e60 and 0x4468b50. The largest is kept with
/// `<=` comparisons in x, y, z, w order (ties go to the later term). The quaternion
/// is assembled from off-diagonal sums/differences and renormalized twice with
/// refined reciprocal square roots.
///
/// Always returns a unit-length quaternion; glam's `from_mat3` does not for
/// sheared matrices, which pushes local directions past x = 1, where the angular
/// clamp snaps them onto the rest axis.
pub fn basis_rotation(matrix: glam::Mat4) -> glam::Quat {
    let axis = |v: glam::Vec4| {
        let v = v.truncate();
        let squared = v * v;
        v * (1.0 / ((squared.z + squared.x) + (0.0 + squared.y)).sqrt())
    };
    let (x, y, z) = (
        axis(matrix.x_axis),
        axis(matrix.y_axis),
        axis(matrix.z_axis),
    );
    let terms = [
        ((x.x - y.y) - z.z) + 1.0,
        ((-x.x + y.y) - z.z) + 1.0,
        ((-x.x - y.y) + z.z) + 1.0,
        ((x.x + y.y) + z.z) + 1.0,
    ];
    let mut branch = 0;
    for (k, &term) in terms.iter().enumerate().skip(1) {
        if terms[branch] <= term {
            branch = k;
        }
    }
    let q = match branch {
        0 => glam::Vec4::new(terms[0], y.x + x.y, z.x + x.z, y.z - z.y),
        1 => glam::Vec4::new(y.x + x.y, terms[1], z.y + y.z, z.x - x.z),
        2 => glam::Vec4::new(z.x + x.z, z.y + y.z, terms[2], x.y - y.x),
        _ => glam::Vec4::new(y.z - z.y, z.x - x.z, x.y - y.x, terms[3]),
    };
    let normalize = |q: glam::Vec4| {
        let squared = q * q;
        let length2 = (squared.z + squared.x) + (squared.w + squared.y);
        if length2 == 0.0 {
            glam::Vec4::ZERO
        } else {
            q * float::inverse_sqrt(length2)
        }
    };
    let q = normalize(normalize(q));
    if q == glam::Vec4::ZERO || !q.is_finite() {
        glam::Quat::IDENTITY
    } else {
        glam::Quat::from_vec4(q)
    }
}

#[derive(Clone, Debug)]
pub struct ForceBone {
    pub tip: Vec3,
    pub acceleration: Vec3,
    /// Runtime +0x130, PRC hash 0x0cc10e5d3a.
    pub child_response: f32,
}

/// main+0x36934ec..0x36935f4: pass child acceleration to the parent when
/// the child's tip is below it. Visit pairs from root to tip, exactly once.
pub fn propagate_child_acceleration(bones: &mut [ForceBone]) {
    for child in 1..bones.len() {
        let parent_tip = bones[child - 1].tip;
        let child_tip = bones[child].tip;
        if parent_tip.y - child_tip.y > 0.0 {
            let delta = child_tip - parent_tip;
            let squared = delta * delta;
            let length2 = (squared.z + squared.x) + (0.0 + squared.y);
            let direction = if length2 == 0.0 {
                Vec3::ZERO
            } else {
                delta * float::inverse_sqrt(length2)
            };
            let products = ((child_tip + bones[child].acceleration) - parent_tip) * direction;
            let projection = (products.z + products.x) + (0.0 + products.y);
            let response =
                ((parent_tip + projection * direction) - child_tip) * bones[child].child_response;
            bones[child - 1].acceleration += response;
        }
    }
}

/// Wind displacement at main+0x3693f88..0x3693ff0. Wind is added after
/// integration, so it does not alter the gravity/child-force seed. The caller
/// clears runtime +0x188 after this phase, including when the skip gate is set.
pub fn apply_wind(
    tip: Vec3,
    force: Vec3,
    affect: f32,
    dt: f32,
    acceleration_scale: f32,
    skip: bool,
    redirect: bool,
) -> Vec3 {
    if skip {
        tip
    } else {
        let displacement = ((force * affect) * (dt * dt)) * acceleration_scale;
        // Native redirect multiplies by zero, rather than bypassing arithmetic;
        // retain that behavior for unordered/infinite input components.
        tip + if redirect {
            displacement * Vec3::ZERO
        } else {
            displacement
        }
    }
}

/// Goal and maximum-length phase, main+0x36941c8..0x369430c. Inputs are
/// explicitly world-space; producing the animated goal direction is separate.
#[derive(Clone, Debug)]
pub struct GoalInput {
    pub tip: Vec3,
    pub root: Vec3,
    pub goal_direction: Vec3,
    pub rest_direction: Vec3,
    pub goal_strength: f32,
    pub rest_strength: f32,
    pub timestep: f32,
    pub world_scale: f32,
    pub length: f32,
}

pub fn apply_goal(input: &GoalInput) -> Vec3 {
    let dt2 = input.timestep * input.timestep;
    let squared = input.goal_direction * input.goal_direction;
    let goal_length2 = (squared.z + squared.x) + (0.0 + squared.y);
    let goal = float::normalize(input.goal_direction, goal_length2);
    let rest_force =
        ((Vec3::splat(dt2) * input.world_scale) * input.rest_direction) * input.rest_strength;
    let goal_force = ((Vec3::splat(dt2) * input.goal_strength) * input.world_scale) * goal;
    let tip = (input.tip + rest_force) + goal_force;
    let delta = tip - input.root;
    let squared = delta * delta;
    let distance2 = (squared.z + squared.x) + (0.0 + squared.y);
    let length = input.world_scale * input.length;
    if length * length < distance2 {
        input.root + delta * (length / distance2.sqrt())
    } else {
        tip
    }
}

#[derive(Clone, Debug)]
pub struct AngularLimits {
    pub min_z: f32,
    pub max_z: f32,
    pub min_y: f32,
    pub max_y: f32,
    pub resistance_z: f32,
    pub resistance_y: f32,
}

/// Native local-direction angular projection at main+0x3695bd0..0x3695dac.
/// Angles are radians, not Euler rotations. Caller supplies a unit direction;
/// the skirt flag can bypass this entire branch in the native update.
pub fn clamp_angular_direction(
    direction: Vec3,
    limits: &AngularLimits,
    dt: f32,
    bypass: bool,
) -> Vec3 {
    if bypass {
        return direction;
    }
    let sine2 = 1.0 - direction.x * direction.x;
    let angle = if sine2 >= 0.0 { sine2.sqrt() } else { 0.0 }.atan2(direction.x);
    let transverse2 = direction.y * direction.y + direction.z * direction.z;
    let transverse = float::normalize(Vec3::splat(transverse2), transverse2).x;
    if transverse <= 1e-5 {
        return direction;
    }
    let inverse = 1.0 / transverse;
    let z = (((1.0 - limits.resistance_z).powf(dt) * direction.y) * angle) * inverse;
    let y = (((1.0 - limits.resistance_y).powf(dt) * direction.z) * angle) * inverse;
    // Preserve native compare order, including unordered limit behavior.
    let clamp = |value: f32, min: f32, max: f32| {
        if min <= value {
            if max < value { max } else { value }
        } else {
            min
        }
    };
    let mut z = clamp(z, limits.min_z, limits.max_z);
    let mut y = clamp(y, limits.min_y, limits.max_y);
    let squared = z * z + y * y;
    let angle = float::normalize(Vec3::splat(squared), squared).x;
    if angle > 0.0 {
        let inverse = 1.0 / angle;
        z *= inverse;
        y *= inverse;
    }
    let sine = angle.sin();
    Vec3::new(angle.cos(), sine * z, sine * y)
}

/// Ordinary direction/pose projection at main+0x3694f8c..0x3695ffc.
/// Native terrain contact and the alternate chain mode run separately.
#[derive(Clone, Debug)]
pub struct TipProjection {
    pub root: Vec3,
    pub tip: Vec3,
    pub animated_world_rotation: glam::Quat,
    pub animated_world: glam::Mat4,
    pub local_tail: Vec3,
    pub world_scale: f32,
    pub limits: AngularLimits,
    pub timestep: f32,
    pub bypass_limits: bool,
    pub skip_pose_blend: bool,
    pub pose_weight: f32,
}

#[derive(Clone, Debug)]
pub struct ProjectedTip {
    pub tip: Vec3,
    /// Native +0xa0 is measured before the animation blend changes the tip.
    pub length: f32,
}

/// Returns None for the native short-direction branch (distance < 0.001)
/// or a nonpositive parent scale; those require separate caller state handling.
pub fn project_tip(input: &TipProjection) -> Option<ProjectedTip> {
    let delta = input.tip - input.root;
    let squared = delta * delta;
    let distance = ((squared.z + squared.x) + (0.0 + squared.y)).sqrt();
    if !(distance >= 0.001 && input.world_scale > 0.0) {
        return None;
    }
    let maximum = input.world_scale * input.local_tail.x;
    let length = if maximum <= distance {
        maximum
    } else {
        distance
    };
    let unit = delta * (1.0 / distance);
    let local = input.animated_world_rotation.conjugate() * unit;
    let local = clamp_angular_direction(local, &input.limits, input.timestep, input.bypass_limits);
    // Position projection always uses the rest length, even when +0xa0 keeps
    // the shorter input length for final chain matrix propagation.
    let mut tip = input.root + input.animated_world_rotation * (local * maximum);
    if !input.skip_pose_blend && input.timestep > 0.0 {
        let weight = (input.pose_weight * 1.25) / (input.pose_weight + 0.25);
        // This basis transform uses FMLA, unlike the collider point helper.
        let animated = input.animated_world.x_axis.truncate() * input.local_tail.x;
        let animated = input
            .animated_world
            .y_axis
            .truncate()
            .mul_add(Vec3::splat(input.local_tail.y), animated);
        let animated = input
            .animated_world
            .z_axis
            .truncate()
            .mul_add(Vec3::splat(input.local_tail.z), animated);
        let target = animated + input.root;
        tip = tip * weight + target * (1.0 - weight);
    }
    Some(ProjectedTip {
        tip,
        length: length / input.world_scale,
    })
}

/// Inputs immediately before main+0x3693714. No UI or renderer state is used.
#[derive(Clone, Debug)]
pub struct IntegrationInput {
    pub tip: Vec3,
    pub velocity: Vec3,
    pub acceleration: Vec3,
    pub additional_velocity: Vec3,
    pub air_resistance: f32,
    pub water_resistance: f32,
    pub timestep: f32,
    pub model_scale: f32,
    pub acceleration_scale: f32,
    pub chain_scale: f32,
    pub terminal_displacement_y: f32,
    pub skip_drag: bool,
}

/// Port of verified instructions main+0x3693714..0x369382c. This predicts the
/// tip before native connections, collisions and angular constraints run.
pub fn predict_tip(input: &IntegrationInput) -> Vec3 {
    let dt = input.timestep;
    let mut displacement = input.velocity * dt;
    if !input.skip_drag {
        let squared = displacement * displacement;
        let speed = ((squared.x + squared.z) + (squared.y + 0.0)).sqrt() / input.model_scale;
        let drag = (((input.air_resistance * (speed * speed)) * 0.1) / dt) * input.chain_scale;
        let air = 1.0 - drag.min(1.0);
        displacement *= air;
        let water = 1.0 - (input.water_resistance * input.chain_scale) * dt;
        displacement *= water;
    }
    if displacement.y < input.terminal_displacement_y && input.terminal_displacement_y < 0.0 {
        displacement.y = input.terminal_displacement_y;
    }
    // Match the SIMD instruction grouping, not the decompiler's C expression.
    let force = ((input.acceleration * dt) * dt) * input.acceleration_scale;
    let increment = (displacement + force) + input.additional_velocity * dt;
    input.tip + increment
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn sheared_parent_rotation_is_unit_and_does_not_snap_to_rest_axis() {
        use glam::{Mat4, Quat};
        // Non-uniform child scale under a rotated parent produces inherited shear.
        let parent = Mat4::from_quat(Quat::from_rotation_z(0.7))
            * Mat4::from_scale(Vec3::new(1.0, 1.6, 0.8))
            * Mat4::from_quat(Quat::from_rotation_y(0.9));
        assert!((parent.to_scale_rotation_translation().1.length() - 1.0).abs() > 1e-3);
        let rotation = basis_rotation(parent);
        assert!(
            (rotation.length() - 1.0).abs() < 1e-6,
            "{}",
            rotation.length()
        );
        // A direction 3 degrees from the rest axis must keep its offset rather
        // than being collapsed onto the axis by x > 1 in the native atan2.
        let world = rotation * Quat::from_rotation_z(3f32.to_radians()) * Vec3::X;
        let local = rotation.conjugate() * world;
        let limits = AngularLimits {
            min_z: -1.0,
            max_z: 1.0,
            min_y: -1.0,
            max_y: 1.0,
            resistance_z: 0.0,
            resistance_y: 0.0,
        };
        let clamped = clamp_angular_direction(local, &limits, 1.0 / 60.0, false);
        assert!(
            (clamped.y.asin().to_degrees() - 3.0).abs() < 0.01,
            "{clamped:?}"
        );
    }

    #[test]
    fn basis_rotation_matches_glam_for_rigid_matrices() {
        use glam::{EulerRot, Mat4, Quat};
        for i in 0..200 {
            let t = i as f32 * 0.37;
            let q = Quat::from_euler(EulerRot::ZYX, t, t * 1.7 - 2.0, t * 0.53 + 1.0);
            let m = Mat4::from_scale_rotation_translation(Vec3::splat(1.3), q, Vec3::ONE);
            let r = basis_rotation(m);
            assert!(r.dot(q).abs() > 1.0 - 1e-5, "{i}: {r:?} vs {q:?}");
        }
    }

    #[test]
    fn zero_rate_preserves_history() {
        let mut history = TimestepHistory {
            samples: [1.0 / 60.0; 8],
            index: 3,
        };
        let before = history.samples;
        assert_eq!(0.0, history.update(0.0));
        assert_eq!(before, history.samples);
        assert_eq!(3, history.index);
    }

    #[test]
    fn child_force_is_one_forward_pass_and_only_for_lower_children() {
        let mut bones: Vec<_> = [2.0, 1.0, 0.0]
            .into_iter()
            .map(|y| ForceBone {
                tip: Vec3::Y * y,
                acceleration: -Vec3::Y,
                child_response: 0.5,
            })
            .collect();
        propagate_child_acceleration(&mut bones);
        assert_eq!(-Vec3::Y * 1.5, bones[0].acceleration);
        assert_eq!(-Vec3::Y * 1.5, bones[1].acceleration);
        assert_eq!(-Vec3::Y, bones[2].acceleration);
        bones[1].tip = Vec3::Y * 3.0;
        let unchanged = bones[0].acceleration;
        propagate_child_acceleration(&mut bones[..2]);
        assert_eq!(unchanged, bones[0].acceleration);
    }

    #[test]
    fn angular_zero_limits_skirt_bypass_and_opposite_axis_match_native_branches() {
        let limits = AngularLimits {
            min_z: 0.0,
            max_z: 0.0,
            min_y: 0.0,
            max_y: 0.0,
            resistance_z: 0.0,
            resistance_y: 0.0,
        };
        assert_eq!(
            Vec3::X,
            clamp_angular_direction(Vec3::Y, &limits, 1.0 / 60.0, false)
        );
        assert_eq!(
            Vec3::Y,
            clamp_angular_direction(Vec3::Y, &limits, 1.0 / 60.0, true)
        );
        assert_eq!(
            -Vec3::X,
            clamp_angular_direction(-Vec3::X, &limits, 1.0 / 60.0, false)
        );
    }

    #[test]
    fn goal_force_respects_maximum_length_without_expanding_shorter_tips() {
        let mut input = GoalInput {
            tip: Vec3::ZERO,
            root: Vec3::ZERO,
            goal_direction: Vec3::Y,
            rest_direction: Vec3::ZERO,
            goal_strength: 25.0,
            rest_strength: 0.0,
            timestep: 0.1,
            world_scale: 2.0,
            length: 1.0,
        };
        assert!((apply_goal(&input) - Vec3::Y * 0.5).abs().max_element() < 1e-6);
        input.goal_strength = 250.0;
        assert!((apply_goal(&input) - Vec3::Y * 2.0).abs().max_element() < 1e-6);
    }

    #[test]
    fn unordered_rate_does_not_poison_history() {
        let mut history = TimestepHistory {
            samples: [1.0 / 60.0; 8],
            index: 0,
        };
        let before = history.samples;
        assert_eq!(0.0, history.update(f32::NAN));
        assert_eq!(before, history.samples);
        assert_eq!(0, history.index);
    }
}
