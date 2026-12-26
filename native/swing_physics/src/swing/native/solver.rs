//! Stateful ordinary native update. Environment acquisition and PRC/skeleton
//! binding supply resolved inputs; this module does not read capture files.
use super::basis_rotation;
use super::{
    AngularLimits, ForceBone, GoalInput, IntegrationInput, TimestepHistory, TipProjection, binding,
    chain, contacts, ground, output, preparation,
};
use glam::{Mat4, Quat, Vec3};

#[derive(Clone, Debug)]
pub struct Particle {
    pub velocity: Vec3,
    pub previous_tip: Vec3,
    pub stored_length: f32,
    pub local_rotation: Quat,
    pub redirect_wind: bool,
    pub gravity_multiplier: Vec3,
    pub child_response: f32,
    pub local_tail: Vec3,
    pub air_resistance: f32,
    pub water_resistance: f32,
    pub fall_speed_scale: f32,
    pub wind_affect: f32,
    pub goal_strength: f32,
    pub friction: f32,
    pub additional_velocity: Vec3,
    pub limits: AngularLimits,
    pub pose_weight: output::PoseWeight,
    pub ground_hit: bool,
    pub ground_radius: f32,
}

#[derive(Clone, Debug)]
pub struct Chain {
    pub bones: Vec<usize>,
    pub parent_model_index: Option<usize>,
    pub end_marker: Option<usize>,
    pub scale: f32,
    pub suppress_root_motion: bool,
    pub rotate_order: u8,
    pub alternate_aim: bool,
    pub alternate_mode: bool,
}

#[derive(Clone, Debug)]
pub struct State {
    pub bodies: Vec<contacts::Body>,
    pub particles: Vec<Particle>,
    pub chains: Vec<Chain>,
    /// Chain indices, in native dependency-group order.
    pub groups: Vec<Vec<usize>>,
    pub connections: Vec<contacts::Connection>,
    pub history: TimestepHistory,
    pub previous_model_translation: Vec3,
    /// Native userdata +319, set by the reset branch.
    pub first_gravity: bool,
}

#[derive(Clone, Debug)]
pub struct Pose {
    pub model_index: usize,
    pub local_translation: Vec3,
    pub local_rotation: Quat,
}

pub struct Frame<'a> {
    pub animated_worlds: &'a [Mat4],
    /// One pose per runtime particle, in the same order as State::particles.
    pub poses: &'a [Pose],
    pub colliders: &'a [contacts::Collider],
    pub collider_bindings: Option<&'a [super::model::BoundCollider]>,
    pub environment: &'a [[contacts::Shape; 2]],
    /// The walls of isskirt chains, one entry per runtime particle. They take
    /// the same two plane slots as `environment` and win over it.
    pub walls: &'a [super::walls::Walls],
    pub ground: &'a [Vec<ground::GroundLine>],
    pub wind: &'a [Vec3],
    pub seconds: f32,
    pub gravity: Vec3,
    pub acceleration_scale: f32,
    pub terminal_rate: f32,
    pub motion: Vec3,
    pub pose_time: f32,
    pub pose_duration: f32,
}

#[derive(Clone, Debug, PartialEq)]
pub enum StepError {
    InvalidBinding,
    NonFinite,
    InvalidTimestep,
    UnsupportedRotationOrder,
    UnsupportedChainMode,
    UnsupportedBoneFlags,
    ShortDirection(usize),
}

impl State {
    /// Transactional: a rejected native branch cannot leave half an update in
    /// persistent state or publish partially solved matrices to skinning.
    pub fn advance(&mut self, frame: &Frame<'_>) -> Result<Vec<Mat4>, StepError> {
        self.validate(frame)?;
        // Snapshot only mutable simulation fields — `chains` and `groups` topology are immutable.
        let saved_bodies = self.bodies.clone();
        let saved_particles = self.particles.clone();
        let saved_connections = self.connections.clone();
        let saved_history = self.history.clone();
        let saved_prev_translation = self.previous_model_translation;
        let saved_first_gravity = self.first_gravity;

        match self.advance_inner(frame) {
            Ok(result)
                if result.iter().all(|m| m.is_finite())
                    && self
                        .bodies
                        .iter()
                        .all(|b| b.tip.is_finite() && b.root.is_finite())
                    && self
                        .particles
                        .iter()
                        .all(|p| p.velocity.is_finite() && p.local_rotation.is_finite()) =>
            {
                Ok(result)
            }
            Ok(_) => {
                self.bodies = saved_bodies;
                self.particles = saved_particles;
                self.connections = saved_connections;
                self.history = saved_history;
                self.previous_model_translation = saved_prev_translation;
                self.first_gravity = saved_first_gravity;
                Err(StepError::NonFinite)
            }
            Err(err) => {
                self.bodies = saved_bodies;
                self.particles = saved_particles;
                self.connections = saved_connections;
                self.history = saved_history;
                self.previous_model_translation = saved_prev_translation;
                self.first_gravity = saved_first_gravity;
                Err(err)
            }
        }
    }

    fn validate(&self, frame: &Frame<'_>) -> Result<(), StepError> {
        let count = self.bodies.len();
        if frame.animated_worlds.iter().any(|m| !m.is_finite())
            || frame.wind.iter().any(|v| !v.is_finite())
            || !frame.gravity.is_finite()
            || !frame.motion.is_finite()
            || !frame.acceleration_scale.is_finite()
            || !frame.terminal_rate.is_finite()
            || !frame.pose_time.is_finite()
            || !frame.pose_duration.is_finite()
        {
            return Err(StepError::NonFinite);
        }
        if !(frame.seconds.is_finite() && frame.seconds > 0.0) {
            return Err(StepError::InvalidTimestep);
        }
        if count != self.particles.len()
            || count != frame.poses.len()
            || count != frame.environment.len()
            || count != frame.walls.len()
            || count != frame.ground.len()
            || frame.wind.len() != self.chains.len()
            || frame.animated_worlds.is_empty()
            || frame
                .poses
                .iter()
                .any(|p| p.model_index >= frame.animated_worlds.len())
            || self.chains.iter().any(|c| {
                c.bones.is_empty()
                    || c.bones.iter().any(|&i| i >= count)
                    || c.parent_model_index
                        .is_some_and(|i| i >= frame.animated_worlds.len())
                    || c.end_marker
                        .is_some_and(|i| i >= frame.animated_worlds.len())
            })
            || self
                .groups
                .iter()
                .flatten()
                .any(|&i| i >= self.chains.len())
            || self
                .connections
                .iter()
                .any(|c| c.start >= count || c.end >= count)
            || self.bodies.iter().any(|b| {
                b.parent.is_some_and(|i| i >= count)
                    || b.links
                        .iter()
                        .flatten()
                        .any(|e| e.connection >= self.connections.len() || e.end >= 2)
            })
        {
            return Err(StepError::InvalidBinding);
        }
        if self.chains.iter().any(|c| c.rotate_order > 1) {
            return Err(StepError::UnsupportedRotationOrder);
        }
        if self
            .chains
            .iter()
            .any(|c| c.alternate_mode || c.alternate_aim)
        {
            return Err(StepError::UnsupportedChainMode);
        }
        // Bit 2 of +169 changes the local-rotation and animated-pose path.
        if self.bodies.iter().any(|b| b.flags & (1 << 10) != 0) {
            return Err(StepError::UnsupportedBoneFlags);
        }
        Ok(())
    }

    fn advance_inner(&mut self, frame: &Frame<'_>) -> Result<Vec<Mat4>, StepError> {
        let dt = self.history.update(frame.seconds);
        let mut worlds = frame.animated_worlds.to_vec();
        let gravity = if self.first_gravity {
            self.first_gravity = false;
            frame.gravity * 36.0
        } else {
            frame.gravity
        };
        let model_scale = binding::scale(worlds[0]);
        let root_delta = self.previous_model_translation - worlds[0].w_axis.truncate();
        self.previous_model_translation = worlds[0].w_axis.truncate();
        let (translation, cancellation) =
            preparation::translation(frame.motion, root_delta, frame.seconds, dt);
        let mut goals = Vec::new();
        let mut forces = Vec::new();
        let mut positions = Vec::new();
        let mut selected = Vec::new();
        let mut prepared_colliders = Vec::new();
        let mut bone_frames = Vec::new();
        for group_index in 0..self.groups.len() {
            let group_len = self.groups[group_index].len();
            for group_pos in 0..group_len {
                let chain_index = self.groups[group_index][group_pos];
                let chain = &self.chains[chain_index];
                let parent = chain
                    .parent_model_index
                    .map(|i| worlds[i])
                    .unwrap_or(Mat4::IDENTITY);
                let scale = binding::scale(parent);
                goals.clear();
                goals.reserve(chain.bones.len());
                for &index in &chain.bones {
                    let b = &mut self.bodies[index];
                    let p = &mut self.particles[index];
                    let pose = &frame.poses[index];
                    let prepared = preparation::prepare_bone(
                        b.tip,
                        p.previous_tip,
                        p.stored_length,
                        worlds[pose.model_index],
                        translation,
                        cancellation,
                        chain.suppress_root_motion,
                    );
                    b.tip = prepared.tip;
                    p.previous_tip = prepared.previous_tip;
                    goals.push(prepared.goal);
                    b.scale = scale;
                }
                let first = chain.bones[0];
                self.bodies[first].root =
                    preparation::animated_point(parent, frame.poses[first].local_translation);
                forces.clear();
                forces.extend(chain.bones.iter().map(|&index| {
                    let b = &mut self.bodies[index];
                    b.contact = false;
                    let mut acceleration = if b.flags & 4 == 0 {
                        gravity
                    } else {
                        Vec3::ZERO
                    };
                    if b.flags & 2 == 0 {
                        acceleration *= self.particles[index].gravity_multiplier;
                    }
                    ForceBone {
                        tip: b.tip,
                        acceleration,
                        child_response: self.particles[index].child_response,
                    }
                }));
                super::propagate_child_acceleration(&mut forces);
                for (&index, force) in chain.bones.iter().zip(forces.iter()) {
                    let b = &mut self.bodies[index];
                    let p = &mut self.particles[index];
                    p.previous_tip = b.tip;
                    let terminal = ((p.fall_speed_scale * frame.terminal_rate)
                        * frame.acceleration_scale)
                        / dt;
                    b.tip = super::predict_tip(&IntegrationInput {
                        tip: b.tip,
                        velocity: p.velocity,
                        acceleration: force.acceleration,
                        additional_velocity: p.additional_velocity,
                        air_resistance: p.air_resistance,
                        water_resistance: p.water_resistance,
                        timestep: dt,
                        model_scale: frame.acceleration_scale,
                        acceleration_scale: frame.acceleration_scale,
                        terminal_displacement_y: terminal,
                        chain_scale: chain.scale,
                        skip_drag: b.flags & (1 << 9) != 0,
                    });
                }
                positions.clear();
                positions.extend(chain.bones.iter().map(|&i| chain::BonePosition {
                    root: self.bodies[i].root,
                    tip: self.bodies[i].tip,
                    rest_length: self.particles[i].local_tail.x,
                }));
                chain::project_lengths(&mut positions, scale);
                for (&i, position) in chain.bones.iter().zip(positions.iter()) {
                    self.bodies[i].root = position.root;
                    self.bodies[i].tip = position.tip;
                }
                let mut root = self.bodies[first].root;
                for (&index, &goal) in chain.bones.iter().zip(goals.iter()) {
                    let b = &mut self.bodies[index];
                    let p = &mut self.particles[index];
                    b.tip = super::apply_wind(
                        b.tip,
                        frame.wind[chain_index],
                        p.wind_affect,
                        dt,
                        frame.acceleration_scale,
                        b.flags & (1 << 8) != 0,
                        p.redirect_wind,
                    );
                    p.redirect_wind = false;
                    b.tip = super::apply_goal(&GoalInput {
                        tip: b.tip,
                        root,
                        goal_direction: goal,
                        rest_direction: Vec3::ZERO,
                        goal_strength: p.goal_strength,
                        rest_strength: 0.0,
                        timestep: dt,
                        world_scale: scale,
                        length: p.local_tail.x,
                    });
                    b.root = root;
                    root = b.tip;
                }
            }
            selected.clear();
            for &i in &self.groups[group_index] {
                selected.extend(self.chains[i].bones.iter().copied());
            }
            // A preceding dependency group may move a collider's attachment bone.
            let colliders = if let Some(bindings) = frame.collider_bindings {
                prepared_colliders.clear();
                prepared_colliders.extend(bindings.iter().map(|b| b.world(&worlds)));
                prepared_colliders.as_slice()
            } else {
                frame.colliders
            };
            contacts::collide_bones(&mut self.bodies, &selected, colliders);
            contacts::collide_connections(
                &mut self.bodies,
                &self.connections,
                colliders,
                model_scale,
            );
            contacts::cache_connection_targets(&self.bodies, &mut self.connections, model_scale);
            contacts::apply_connection_targets(&mut self.bodies, &selected, &self.connections);
            for &index in &selected {
                let walls = &frame.walls[index];
                if walls.is_empty() {
                    contacts::collide_environment(
                        &mut self.bodies[index],
                        &frame.environment[index],
                    );
                } else {
                    contacts::collide_environment(&mut self.bodies[index], &walls.world(&worlds));
                }
            }
            for group_pos in 0..group_len {
                let chain_index = self.groups[group_index][group_pos];
                let chain = &self.chains[chain_index];
                let parent = chain
                    .parent_model_index
                    .map(|i| worlds[i])
                    .unwrap_or(Mat4::IDENTITY);
                let scale = binding::scale(parent);
                let first = chain.bones[0];
                let mut root =
                    preparation::animated_point(parent, frame.poses[first].local_translation);
                let mut parent_rotation = basis_rotation(parent);
                for &index in &chain.bones {
                    let b = &mut self.bodies[index];
                    let p = &mut self.particles[index];
                    let pose = &frame.poses[index];
                    b.root = root;
                    let weight =
                        output::pose_weight(&p.pose_weight, frame.pose_time, frame.pose_duration);
                    let reference = parent_rotation * pose.local_rotation;
                    let delta = b.tip - root;
                    let squares = delta * delta;
                    let distance = ((squares.z + squares.x) + (0. + squares.y)).sqrt();
                    if distance < 0.001 {
                        // Native 0x3694fd8 -> 0x3694ff4 keeps the previous length
                        // and tip, skips projection/terrain, and writes identity.
                        p.local_rotation = Quat::IDENTITY;
                        root = b.tip;
                        continue;
                    }
                    let projected = super::project_tip(&TipProjection {
                        root,
                        tip: b.tip,
                        animated_world_rotation: reference,
                        animated_world: frame.animated_worlds[pose.model_index],
                        local_tail: p.local_tail,
                        world_scale: scale,
                        limits: p.limits.clone(),
                        timestep: dt,
                        bypass_limits: b.flags & 128 != 0,
                        skip_pose_blend: false,
                        pose_weight: weight,
                    })
                    .ok_or(StepError::ShortDirection(index))?;
                    b.tip = projected.tip;
                    p.stored_length = projected.length;
                    if p.ground_hit {
                        let mut ground_state = ground::GroundState {
                            tip: b.tip,
                            previous_tip: p.previous_tip,
                            redirect_wind: p.redirect_wind,
                            penetration: 0.0,
                        };
                        ground::project_ground(
                            &mut ground_state,
                            &frame.ground[index],
                            p.ground_radius,
                            scale,
                            b.flags & ((1 << 3) | (1 << 11)) != 0,
                        );
                        b.tip = ground_state.tip;
                        p.previous_tip = ground_state.previous_tip;
                        p.redirect_wind = ground_state.redirect_wind;
                    }
                    // Native 0x3696040 normalizes in world space before the
                    // inverse reference rotation; normalizing afterwards changes
                    // rounding and assumes the accumulated quaternion is exact.
                    let delta = b.tip - root;
                    let squared = delta * delta;
                    let norm = (squared.z + squared.x) + (0. + squared.y);
                    let direction =
                        reference.conjugate() * (delta * super::float::inverse_sqrt(norm));
                    let aim = if chain.rotate_order == 0 {
                        output::arc_aim_rotation
                    } else {
                        output::ordered_aim_rotation
                    };
                    p.local_rotation = aim(
                        pose.local_rotation,
                        direction,
                        parent_rotation,
                        frame.animated_worlds[pose.model_index],
                        b.flags & (1 << 12) == 0,
                    );
                    parent_rotation *= p.local_rotation;
                    root = b.tip;
                }
                bone_frames.clear();
                bone_frames.extend(chain.bones.iter().map(|&i| output::BoneFrame {
                    local_rotation: self.particles[i].local_rotation,
                    length: self.particles[i].stored_length,
                }));
                let frames = output::chain_frames(
                    parent,
                    frame.poses[first].local_translation,
                    &bone_frames,
                );
                if let Some(marker) = chain.end_marker {
                    let last = *chain.bones.last().unwrap();
                    // The native end marker is written even when the final
                    // particle's animation write weight is zero.
                    worlds[marker] = *frames.last().unwrap()
                        * Mat4::from_translation(Vec3::X * self.particles[last].stored_length);
                }
                for (&index, world) in chain.bones.iter().zip(frames) {
                    let p = &mut self.particles[index];
                    let b = &self.bodies[index];
                    p.velocity = super::reconstruct_velocity(
                        b.tip,
                        p.previous_tip,
                        dt,
                        p.friction,
                        b.contact,
                    );
                    if output::pose_weight(&p.pose_weight, frame.pose_time, frame.pose_duration)
                        > 0.0
                    {
                        worlds[frame.poses[index].model_index] = world;
                    }
                }
            }
        }
        Ok(worlds)
    }
}
