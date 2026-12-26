//! Viewport state and timeline sampling for the native solver.
use super::native::{contacts::Shape, model::Model, solver};
use super::prc::SwingPrc;
use glam::{Mat4, Vec3};
use prc::{ParamStruct, hash40::Hash40};
use ssbh_data::skel_data::SkelData;

#[derive(Default)]
pub struct Clock {
    previous: Option<f32>,
    remainder: f32,
    playback: Option<(f32, Option<f32>)>,
}
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Sample {
    pub frame: f32,
    pub seconds: f32,
    pub reset: bool,
}
impl Clock {
    pub fn seek(&mut self) {
        self.previous = None;
        self.remainder = 0.;
        self.playback = None;
    }

    /// Progress before the animation timeline wraps, already scaled by playback speed.
    /// This distinguishes even multiple natural loops from explicit backward seeks.
    pub fn advance_playback(&mut self, frames: f32, loop_length: Option<f32>) {
        let pending = self.playback.map_or(0., |(frames, _)| frames);
        self.playback = Some((pending + frames, loop_length));
    }

    pub fn interpolation(&self) -> f32 {
        self.remainder
    }

    pub fn samples(&mut self, target: f32, playing: bool, changed: bool) -> Vec<Sample> {
        let previous = self.previous.replace(target);
        let playback = self.playback.take();
        let delta = playback
            .map(|p| p.0)
            .unwrap_or_else(|| previous.map_or(0., |v| target - v));
        if previous.is_none()
            || (changed && previous != Some(target))
            || !target.is_finite()
            || !delta.is_finite()
            || delta < 0.
            || delta > 15.
            || (!playing && previous != Some(target) && playback.is_none())
        {
            self.remainder = 0.;
            return vec![Sample {
                frame: target,
                seconds: 0.,
                reset: true,
            }];
        }
        // A pause can occur after the UI has already advanced this frame. Consume
        // that queued progress once; subsequent paused repaints don't advance.
        if !playing && playback.is_none() {
            return vec![Sample {
                frame: target,
                seconds: 0.,
                reset: false,
            }];
        }
        let accumulated = self.remainder + delta;
        let count = accumulated.floor() as usize;
        self.remainder = accumulated - count as f32;
        let loop_length = playback.and_then(|p| p.1);
        let mut result = Vec::with_capacity(count + 1);
        for i in 0..count {
            let frame = target - self.remainder - (count - 1 - i) as f32;
            let frame = match loop_length {
                Some(length) if length > 0. && (frame < 0. || frame > length) => {
                    frame.rem_euclid(length)
                }
                Some(length) if length <= 0. => 0.,
                _ => frame,
            };
            result.push(Sample {
                frame,
                seconds: 1. / 60.,
                reset: false,
            });
        }
        if result.last().is_none_or(|s| s.frame != target) {
            result.push(Sample {
                frame: target,
                seconds: 0.,
                reset: false,
            });
        }
        result
    }
}

#[derive(Default)]
pub struct Preview {
    pub enabled: bool,
    pub paused: bool,
    pub reset: bool,
    pub single_step: bool,
    pub error: Option<String>,
    pub warnings: Vec<String>,
    pub wind: Vec3,
    model: Option<Model>,
    initial_state: Option<solver::State>,
    solved: Vec<Mat4>,
    previous_offsets: Vec<Mat4>,
    current_offsets: Vec<Mat4>,
    displayed: Vec<Mat4>,
    display_alpha: f32,
    motion: Option<Hash40>,
    blend: Option<ParamStruct>,
    animation_sources: Option<Vec<(usize, usize)>>,
    blend_folder: Option<std::path::PathBuf>,
}
impl Preview {
    pub fn overrides(&self) -> Vec<usize> {
        self.model.as_ref().map_or_else(Vec::new, |model| {
            let mut seen = std::collections::HashSet::new();
            model
                .poses
                .iter()
                .map(|pose| pose.model_index)
                .chain(model.end_markers.iter().map(|&(_, marker)| marker))
                .filter(|index| seen.insert(*index))
                .collect()
        })
    }

    pub fn collider_shapes(&self, worlds: &[Mat4]) -> Vec<(Hash40, Shape)> {
        self.model
            .as_ref()
            .map_or_else(Vec::new, |model| model.world_colliders(worlds))
    }

    pub fn sync_blend_folder(&mut self, folder: Option<std::path::PathBuf>) {
        if self.blend_folder != folder {
            self.invalidate();
            self.blend_folder = folder;
        }
    }
    /// Track selected clips by identity, not just their motion name or frame.
    /// Include every enabled slot so layer changes and deselection count too.
    pub fn sync_animation_sources(&mut self, sources: Vec<(usize, usize)>) -> bool {
        let changed = self
            .animation_sources
            .as_ref()
            .is_some_and(|old| old != &sources);
        self.animation_sources = Some(sources);
        changed
    }

    pub fn needs_binding(&self) -> bool {
        self.model.is_none()
    }
    pub fn invalidate(&mut self) {
        self.model = None;
        self.initial_state = None;
        self.solved.clear();
        self.previous_offsets.clear();
        self.current_offsets.clear();
        self.displayed.clear();
        self.display_alpha = 0.;
        self.error = None;
        self.warnings.clear();
        self.motion = None;
        self.blend = None;
    }
    pub fn sample(
        &mut self,
        swing: &SwingPrc,
        skel: &SkelData,
        animated: &[Mat4],
        mut sample: Sample,
        motion: Hash40,
        duration: f32,
        blend: Option<&ParamStruct>,
    ) -> Option<&[Mat4]> {
        if !self.enabled {
            self.invalidate();
            return None;
        }
        let reset = std::mem::take(&mut self.reset);
        let motion_changed = self.motion.is_some_and(|previous| previous != motion);
        // Reset actions publish the requested animated pose with zero velocity.
        // Never integrate queued playback time from the old clip on that frame.
        if reset || sample.reset || motion_changed || self.needs_binding() {
            sample.seconds = 0.;
            self.single_step = false;
        }
        if reset {
            self.invalidate();
        } else if sample.reset || motion_changed {
            // Explicit seeks reset dynamics, not validated topology or blend data.
            if let (Some(model), Some(initial)) = (&mut self.model, &self.initial_state) {
                model.state.clone_from(initial);
                for (i, pose) in model.poses.iter().enumerate() {
                    let body = &mut model.state.bodies[i];
                    let particle = &mut model.state.particles[i];
                    let tip = super::native::binding::point(
                        animated[pose.model_index],
                        particle.local_tail,
                    );
                    body.root = animated[pose.model_index].w_axis.truncate();
                    body.tip = tip;
                    body.collision_tip = tip;
                    body.connection_tip = tip;
                    particle.previous_tip = tip;
                }
                for connection in &mut model.state.connections {
                    connection.targets = [
                        model.state.bodies[connection.start].tip,
                        model.state.bodies[connection.end].tip,
                    ];
                }
                model.state.previous_model_translation = animated
                    .first()
                    .copied()
                    .unwrap_or(Mat4::IDENTITY)
                    .w_axis
                    .truncate();
                self.solved.clear();
                self.previous_offsets.clear();
                self.current_offsets.clear();
                self.displayed.clear();
                self.display_alpha = 0.;
                self.motion = None;
                self.error = None;
            } else {
                self.invalidate();
            }
        }
        if self.error.is_some() {
            return None;
        }
        let result = self.sample_inner(swing, skel, animated, sample, motion, duration, blend);
        if let Err(e) = result {
            self.error = Some(e);
            self.solved.clear();
            return None;
        }
        if self.solved.is_empty() {
            return None;
        }
        if let Err(error) = Self::carry_descendants(
            self.model.as_ref().unwrap(),
            skel,
            animated,
            &mut self.solved,
        ) {
            self.error = Some(error);
            self.solved.clear();
            return None;
        }
        Some(&self.solved)
    }
    fn sample_inner(
        &mut self,
        swing: &SwingPrc,
        skel: &SkelData,
        animated: &[Mat4],
        sample: Sample,
        motion: Hash40,
        duration: f32,
        blend: Option<&ParamStruct>,
    ) -> Result<(), String> {
        if self.model.is_none() {
            let model = Model::bind(swing, skel, animated)?;
            self.warnings.clone_from(&model.warnings);
            self.initial_state = Some(model.state.clone());
            self.model = Some(model);
            self.blend = blend.cloned();
        }
        let model = self.model.as_mut().unwrap();
        let manual_step = std::mem::take(&mut self.single_step);
        if model.state.chains.is_empty() {
            return Ok(());
        }
        if self.motion != Some(motion) {
            if let Some(data) = self.blend.as_ref() {
                model
                    .apply_blend(data, motion)
                    .map_err(|e| format!("Swing blend: {e:?}"))?;
            }
            self.motion = Some(motion);
        }
        let seconds = if manual_step {
            1. / 60.
        } else if self.paused {
            0.
        } else {
            sample.seconds
        };
        if seconds == 0. {
            return Ok(());
        }
        let mut poses = model.poses.clone();
        for pose in &mut poses {
            let parent = skel.bones[pose.model_index]
                .parent_index
                .map(|i| animated[i])
                .unwrap_or(Mat4::IDENTITY);
            let local = parent.inverse() * animated[pose.model_index];
            pose.local_translation = local.w_axis.truncate();
            pose.local_rotation = super::native::basis_rotation(local);
        }
        let count = model.state.bodies.len();
        // The viewport has no native stage environment. Wind is explicitly supplied
        // by the preview controls; no floor or stage wind is inferred.
        let environment = vec![[Shape::Inactive; 2]; count];
        let ground = vec![Vec::new(); count];
        let wind = vec![self.wind; model.state.chains.len()];
        let solved = model
            .state
            .advance(&solver::Frame {
                animated_worlds: animated,
                poses: &poses,
                colliders: &[],
                collider_bindings: Some(&model.colliders),
                environment: &environment,
                walls: &model.walls,
                ground: &ground,
                wind: &wind,
                seconds,
                gravity: Vec3::new(0., -98., 0.),
                acceleration_scale: 10.,
                terminal_rate: 0.,
                motion: Vec3::ZERO,
                pose_time: sample.frame,
                pose_duration: duration,
            })
            .map_err(|e| format!("Swing update: {e:?}"))?;
        self.previous_offsets.resize(animated.len(), Mat4::IDENTITY);
        self.current_offsets.resize(animated.len(), Mat4::IDENTITY);
        std::mem::swap(&mut self.previous_offsets, &mut self.current_offsets);
        for index in model
            .poses
            .iter()
            .map(|p| p.model_index)
            .chain(model.end_markers.iter().map(|&(_, marker)| marker))
        {
            self.current_offsets[index] = animated[index].inverse() * solved[index];
        }
        if manual_step {
            self.previous_offsets.clone_from(&self.current_offsets);
        }
        self.solved = solved;
        Ok(())
    }

    /// Blend presentation only. Never feed interpolated matrices back into dynamics.
    /// Offsets relative to the sampled animation keep roots attached to the current
    /// animation pose rather than delaying the character's rigid motion by one tick.
    pub fn interpolated(
        &mut self,
        skel: &SkelData,
        animated: &[Mat4],
        alpha: f32,
    ) -> Option<&[Mat4]> {
        if self.error.is_some() || self.current_offsets.len() != animated.len() {
            return None;
        }
        let model = self.model.as_ref()?;
        if !self.paused {
            self.display_alpha = alpha.clamp(0., 1.);
        }
        self.displayed.clear();
        self.displayed.extend_from_slice(animated);
        for index in model
            .poses
            .iter()
            .map(|p| p.model_index)
            .chain(model.end_markers.iter().map(|&(_, marker)| marker))
        {
            self.displayed[index] = animated[index]
                * interpolate_transform(
                    self.previous_offsets[index],
                    self.current_offsets[index],
                    self.display_alpha,
                );
        }
        if let Err(error) = Self::carry_descendants(model, skel, animated, &mut self.displayed) {
            self.error = Some(error);
            return None;
        }
        Some(&self.displayed)
    }

    fn carry_descendants(
        model: &Model,
        skel: &SkelData,
        animated: &[Mat4],
        solved: &mut [Mat4],
    ) -> Result<(), String> {
        // Carry ordinary descendants with their solved parent, retaining incoming
        // animation locals. Native chain bones and explicit end markers override.
        let mut explicit = vec![false; skel.bones.len()];
        for pose in &model.poses {
            explicit[pose.model_index] = true;
        }
        for &(_, marker) in &model.end_markers {
            explicit[marker] = true;
        }
        for i in 0..explicit.len() {
            if !explicit[i] {
                solved[i] = animated[i];
            }
        }
        let mut done = explicit.clone();
        for _ in 0..skel.bones.len() {
            let mut progress = false;
            for (i, bone) in skel.bones.iter().enumerate() {
                if done[i] {
                    continue;
                }
                if let Some(parent) = bone.parent_index {
                    if parent >= done.len() {
                        return Err("Invalid skeleton parent".into());
                    }
                    if !done[parent] {
                        continue;
                    }
                    if solved[parent] != animated[parent] {
                        solved[i] = solved[parent] * (animated[parent].inverse() * animated[i]);
                    }
                }
                done[i] = true;
                progress = true;
            }
            if done.iter().all(|v| *v) {
                break;
            }
            if !progress {
                return Err("Cyclic skeleton hierarchy".into());
            }
        }
        Ok(())
    }
}
fn interpolate_transform(previous: Mat4, current: Mat4, alpha: f32) -> Mat4 {
    if alpha <= 0. {
        return previous;
    }
    if alpha >= 1. {
        return current;
    }
    let (ps, pr, pt) = previous.to_scale_rotation_translation();
    let (cs, cr, ct) = current.to_scale_rotation_translation();
    Mat4::from_scale_rotation_translation(
        ps.lerp(cs, alpha),
        pr.slerp(cr, alpha),
        pt.lerp(ct, alpha),
    )
}
