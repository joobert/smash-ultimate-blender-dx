//! The movement Auto Swing tests against: the fighter's own animations plus the
//! speed the game gives the fighter while they play.
use super::rig::Rig;
use crate::swing::animation::{AnimationTransforms, animate_skel};
use glam::{Mat4, Vec3};
use ssbh_data::{anim_data::AnimData, hlpb_data::HlpbData, skel_data::SkelData};

/// Ticks the first pose is held so that the cloth settles. They are not judged.
pub const SETTLE: usize = 20;
/// Longer clips repeat themselves; this keeps every clip about equally important.
const MAX_FRAMES: usize = 150;

/// The skeleton without the bones no test looks at, such as fingers and the face.
/// A step then costs a third of the time.
pub struct Slim {
    pub skel: SkelData,
    /// Full index of every slim bone.
    pub kept: Vec<usize>,
    /// Slim index of every full bone, the closest kept bone above it if left out.
    pub index: Vec<usize>,
}

impl Slim {
    pub fn new(skel: &SkelData, rig: &Rig, wanted: impl Iterator<Item = usize>) -> Self {
        let mut keep = vec![false; skel.bones.len()];
        if let Some(root) = keep.first_mut() {
            *root = true;
        }
        for bone in wanted {
            keep[bone] = true;
            if let Some(parent) = rig.parents[bone] {
                keep[parent] = true;
            }
        }
        let kept: Vec<usize> = (0..keep.len()).filter(|&i| keep[i]).collect();
        let above = |bone: usize| {
            let mut at = bone;
            for _ in 0..keep.len() {
                if keep[at] {
                    return Some(at);
                }
                at = rig.parents[at]?;
            }
            None
        };
        let slim = |bone: usize| kept.binary_search(&bone).unwrap_or(0);
        let index = (0..keep.len()).map(|i| above(i).map_or(0, slim)).collect();
        let bones = kept
            .iter()
            .map(|&i| {
                let mut bone = skel.bones[i].clone();
                let parent = rig.parents[i].and_then(above);
                bone.parent_index = parent.map(slim);
                if parent != rig.parents[i] {
                    let world = rig.rest[i];
                    bone.transform = parent.map_or(world, |p| rig.inverse_rest[p] * world);
                }
                bone
            })
            .collect();
        Self {
            skel: SkelData {
                bones,
                ..skel.clone()
            },
            kept,
            index,
        }
    }
}

pub struct Frame {
    /// In the order of [Slim::kept].
    pub worlds: Vec<Mat4>,
    /// Movement of the fighter since the last frame.
    pub motion: Vec3,
}

pub struct Clip {
    pub name: String,
    pub frames: Vec<Frame>,
    /// Frames after which the animation starts again.
    pub length: usize,
}

/// What the fighter does while an animation plays, from the game's file names.
#[derive(Clone, Copy, Debug, PartialEq)]
enum Travel {
    None,
    Steady(Vec3),
    /// Takes off with this speed and falls.
    Leap(Vec3),
}

const GRAVITY: f32 = 0.09;
const FALL_SPEED: f32 = 1.6;

fn travel(name: &str) -> Travel {
    let has = |words: &[&str]| words.iter().any(|w| name.contains(w));
    let direction = if name.ends_with('b') || name.ends_with('f') {
        if name.ends_with('b') { -0.8 } else { 0.8 }
    } else {
        0.0
    };
    if has(&[
        "jumpsquat",
        "landing",
        "brake",
        "turn",
        "swim",
        "ladder",
        "cliff",
    ]) {
        Travel::None
    } else if has(&["damagefly"]) {
        Travel::Leap(Vec3::new(0.0, 2.4, -2.0))
    } else if has(&["jump"]) {
        Travel::Leap(Vec3::new(0.0, 2.2, direction))
    } else if has(&["fall"]) {
        Travel::Steady(Vec3::new(0.0, -FALL_SPEED, direction))
    } else if has(&["escapeair", "attackair", "specialair"]) {
        Travel::Leap(Vec3::new(0.0, 0.8, 0.5))
    } else if has(&["run", "dash"]) {
        Travel::Steady(Vec3::new(0.0, 0.0, 1.8))
    } else if has(&["walkfast"]) {
        Travel::Steady(Vec3::new(0.0, 0.0, 1.1))
    } else if has(&["walkmiddle"]) {
        Travel::Steady(Vec3::new(0.0, 0.0, 0.7))
    } else if has(&["walkslow"]) {
        Travel::Steady(Vec3::new(0.0, 0.0, 0.3))
    } else {
        Travel::None
    }
}

fn loops(name: &str) -> bool {
    [
        "wait", "run", "walk", "swimf", "fall", "furafura", "loop", "guard",
    ]
    .iter()
    .any(|w| name.ends_with(w) || name.contains("walk") || name.contains("wait"))
}

impl Clip {
    /// Makes the movement of `chains` part of the animation, for cloth that lies on them.
    pub fn bake(&mut self, slim: &Slim, chains: &[Vec<usize>], solved: Vec<Vec<Mat4>>) {
        let parent = |i: usize| slim.skel.bones[i].parent_index;
        let mut own = vec![false; slim.kept.len()];
        for &bone in chains.iter().flatten() {
            own[slim.index[bone]] = true;
        }
        // Bones that hang on the chains, from the top down.
        let depth = |i: usize| std::iter::successors(Some(i), |&i| parent(i)).count();
        let mut below: Vec<usize> = (0..own.len())
            .filter(|&i| {
                !own[i] && std::iter::successors(parent(i), |&i| parent(i)).any(|i| own[i])
            })
            .collect();
        below.sort_by_key(|&i| depth(i));
        for (frame, solved) in self.frames.iter_mut().zip(solved) {
            let old = frame.worlds.clone();
            for (i, _) in own.iter().enumerate().filter(|o| *o.1) {
                frame.worlds[i] = solved[i];
            }
            for &i in &below {
                if let Some(above) = parent(i) {
                    frame.worlds[i] = frame.worlds[above] * old[above].inverse() * old[i];
                }
            }
        }
    }

    /// The rest pose, moved like a run, a jump and a fall. For models without animations.
    pub fn rest(rig: &Rig, slim: &Slim) -> Vec<Self> {
        let pose: Vec<Mat4> = slim.kept.iter().map(|&i| rig.rest[i]).collect();
        Self::still(&pose)
    }

    fn still(rest: &[Mat4]) -> Vec<Self> {
        ["wait", "run", "jumpf", "fall"]
            .iter()
            .map(|name| Self::build(name, vec![rest.to_vec(); 60]))
            .collect()
    }

    pub fn new(
        name: &str,
        anim: &AnimData,
        skel: &SkelData,
        hlpb: Option<&HlpbData>,
        slim: &Slim,
    ) -> Option<Self> {
        let count = (anim.final_frame_index.max(0.0) as usize + 1).min(MAX_FRAMES);
        let mut transforms = AnimationTransforms::identity();
        let mut poses = Vec::with_capacity(count);
        for frame in 0..count {
            animate_skel(
                &mut transforms,
                skel,
                std::iter::once(anim),
                hlpb,
                frame as f32,
            );
            let worlds: Vec<Mat4> = slim
                .kept
                .iter()
                .map(|&i| transforms.world_transforms[i])
                .collect();
            if worlds.iter().any(|m| !m.is_finite()) {
                return None;
            }
            poses.push(worlds);
        }
        Some(Self::build(name, poses))
    }

    /// A clip from the poses of the full skeleton, one per frame.
    pub fn from_poses(name: &str, poses: &[Vec<Mat4>], slim: &Slim) -> Option<Self> {
        let poses: Vec<Vec<Mat4>> = poses
            .iter()
            .take(MAX_FRAMES)
            .map(|pose| slim.kept.iter().map(|&i| pose[i]).collect())
            .collect();
        (!poses.is_empty()).then(|| Self::build(name, poses))
    }

    fn build(name: &str, poses: Vec<Vec<Mat4>>) -> Self {
        let name = name.to_lowercase();
        let root = |i: usize| poses[i][0].w_axis.truncate();
        let last = poses.len() - 1;
        let own_travel = root(last) - root(0);
        let moves = (0..=last).any(|i| root(i).distance(root(0)) > 1.0);
        let travel = if moves { Travel::None } else { travel(&name) };
        // Short loops play twice, because the cloth needs a moment to follow.
        let cycles = if loops(&name) && (2..60).contains(&last) {
            2
        } else {
            1
        };
        let mut frames = Vec::with_capacity(SETTLE + cycles * poses.len());
        let mut offset = Vec3::ZERO;
        let mut speed = match travel {
            Travel::Leap(speed) => speed,
            Travel::Steady(speed) => speed,
            Travel::None => Vec3::ZERO,
        };
        let mut previous: Option<Vec3> = None;
        let mut push = |pose: &[Mat4], offset: Vec3| {
            let position = pose[0].w_axis.truncate() + offset;
            let motion = previous.map_or(Vec3::ZERO, |p| position - p);
            previous = Some(position);
            let shift = Mat4::from_translation(offset);
            frames.push(Frame {
                worlds: pose.iter().map(|&world| shift * world).collect(),
                motion,
            });
        };
        for _ in 0..SETTLE {
            if let Travel::Steady(speed) = travel {
                offset += speed;
            }
            push(&poses[0], offset);
        }
        for cycle in 0..cycles {
            // The last frame of a loop is the first one again.
            let end = if cycle + 1 < cycles { last } else { last + 1 };
            for pose in &poses[..end] {
                if let Travel::Leap(_) = travel {
                    speed.y = (speed.y - GRAVITY).max(-FALL_SPEED);
                }
                offset += speed;
                push(pose, offset);
            }
            offset += own_travel;
        }
        let length = if cycles > 1 { last } else { poses.len() };
        Self {
            name,
            frames,
            length,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn clips_move_like_their_name() {
        let clips = Clip::still(&[Mat4::IDENTITY]);
        let end = |i: usize| {
            let clip: &Clip = &clips[i];
            clip.frames.last().unwrap().worlds[0].w_axis.truncate()
        };
        assert_eq!(end(0), Vec3::ZERO);
        assert!(end(1).z > 50.0);
        assert!(end(3).y < -50.0);
        let jump = &clips[2].frames;
        assert!(jump[SETTLE + 10].worlds[0].w_axis.y > 5.0);
        for pair in jump.windows(2) {
            let moved = pair[1].worlds[0].w_axis - pair[0].worlds[0].w_axis;
            assert!((moved.truncate() - pair[1].motion).length() < 1e-4);
        }
    }

    #[test]
    fn names_choose_the_travel() {
        assert_eq!(travel("a00wait1"), Travel::None);
        assert_eq!(travel("a05landinglight"), Travel::None);
        assert!(matches!(travel("a03jumpaerialb"), Travel::Leap(v) if v.z < 0.0));
        assert!(matches!(travel("a02run"), Travel::Steady(v) if v.z > 1.0));
        assert!(matches!(travel("a04fallspecial"), Travel::Steady(v) if v.y < 0.0));
    }
}
