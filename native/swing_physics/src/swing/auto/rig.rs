//! The rest skeleton, split into body bones and cloth bones.
use crate::swing::native::walls::rest_worlds;
use glam::{Mat4, Vec3};
use ssbh_data::skel_data::SkelData;

/// Body axes, as bone pairs of the fighter skeleton. The first bone owns the axis.
const AXES: [(&str, &str); 14] = [
    ("hip", "waist"),
    ("waist", "bust"),
    ("bust", "neck"),
    ("neck", "head"),
    ("legl", "kneel"),
    ("kneel", "footl"),
    ("legr", "kneer"),
    ("kneer", "footr"),
    ("shoulderl", "arml"),
    ("arml", "handl"),
    ("shoulderr", "armr"),
    ("armr", "handr"),
    ("claviclel", "shoulderl"),
    ("clavicler", "shoulderr"),
];

pub struct Rig {
    /// Lowercase names, as the game hashes them.
    pub names: Vec<String>,
    pub parents: Vec<Option<usize>>,
    pub children: Vec<Vec<usize>>,
    pub rest: Vec<Mat4>,
    pub inverse_rest: Vec<Mat4>,
    /// The closest body bone at or above each bone. Cloth (`S_`) and helper (`H_`)
    /// bones belong to the body bone that carries them.
    pub body: Vec<usize>,
    /// Height of the head bone, the unit for sizes that depend on the character.
    pub height: f32,
}

pub fn is_swing_name(name: &str) -> bool {
    name.starts_with("s_")
}

fn is_helper_name(name: &str) -> bool {
    name.starts_with("h_")
}

impl Rig {
    pub fn new(skel: &SkelData, swing_bones: &[bool]) -> Self {
        let names: Vec<String> = skel.bones.iter().map(|b| b.name.to_lowercase()).collect();
        let parents: Vec<_> = skel
            .bones
            .iter()
            .map(|b| b.parent_index.filter(|&i| i < skel.bones.len()))
            .collect();
        let mut children = vec![Vec::new(); names.len()];
        for (i, parent) in parents.iter().enumerate() {
            if let Some(parent) = parent {
                children[*parent].push(i);
            }
        }
        let rest = rest_worlds(skel);
        let inverse_rest = rest.iter().map(Mat4::inverse).collect();
        let body = (0..names.len())
            .map(|i| {
                let mut at = i;
                for _ in 0..names.len() {
                    let cloth = swing_bones.get(at).copied().unwrap_or(false)
                        || is_swing_name(&names[at])
                        || is_helper_name(&names[at]);
                    match parents[at] {
                        Some(parent) if cloth => at = parent,
                        _ => break,
                    }
                }
                at
            })
            .collect();
        let find = |name: &str| names.iter().position(|n| n == name);
        let top = rest.iter().map(|m| m.w_axis.y).fold(0.0f32, f32::max);
        let height = find("head").map_or(top, |i| rest[i].w_axis.y).max(1.0);
        Self {
            names,
            parents,
            children,
            rest,
            inverse_rest,
            body,
            height,
        }
    }

    pub fn find(&self, name: &str) -> Option<usize> {
        self.names.iter().position(|n| n == name)
    }

    pub fn position(&self, bone: usize) -> Vec3 {
        self.rest[bone].w_axis.truncate()
    }

    /// The end of `bone`: its only child, like the solver binds it.
    pub fn tail(&self, bone: usize) -> Option<Vec3> {
        match self.children[bone].as_slice() {
            [child] => Some(self.position(*child)),
            _ => None,
        }
    }

    /// The bone that carries `bone` along a limb or the spine.
    pub fn axis_child(&self, bone: usize) -> Option<usize> {
        AXES.iter()
            .find(|(start, _)| *start == self.names[bone])
            .and_then(|(_, end)| self.find(end))
    }

    /// The direction away from the body at a cloth bone, in model space.
    /// None if the bone lies on the body axis or runs along it.
    pub fn outward(&self, bone: usize) -> Option<Vec3> {
        let start = self.position(bone);
        let along = (self.tail(bone)? - start).try_normalize()?;
        let body = self.body[bone];
        let away = if self.names[body] == "head" {
            // The head bone sits at the bottom of the skull.
            let head = self.position(body);
            let neck = self
                .find("neck")
                .map_or(head - Vec3::Y, |i| self.position(i));
            start - (head + Vec3::Y * (head - neck).y)
        } else {
            let axis = match self.axis_child(body) {
                Some(end) => Some((body, end)),
                None => AXES[..3]
                    .iter()
                    .find_map(|(a, b)| Some((self.find(a)?, self.find(b)?))),
            };
            let (a, b) = axis?;
            let (a, b) = (self.position(a), self.position(b));
            let axis = b - a;
            let t = (start - a).dot(axis) / axis.length_squared().max(1e-9);
            start - (a + axis * t)
        };
        let away = away - along * away.dot(along);
        (away.length() > 1e-3).then(|| away.normalize())
    }

    /// The body bone on the other side: `legl` for `legr`.
    pub fn mirror_name(&self, name: &str) -> Option<usize> {
        let stem = name.strip_suffix(['l', 'r'])?;
        let other = if name.ends_with('l') { 'r' } else { 'l' };
        self.find(&format!("{stem}{other}"))
    }

    /// `s_skirtfl1` to `s_skirtfr1` and back. None for a centre bone.
    pub fn mirror(&self, bone: usize) -> Option<usize> {
        let position = self.position(bone);
        let flipped = Vec3::new(-position.x, position.y, position.z);
        let limit = self.height * 0.02;
        let name = &self.names[bone];
        let mut found = None;
        for (i, other) in self.names.iter().enumerate() {
            if i == bone || other.len() != name.len() {
                continue;
            }
            let mut swaps = 0;
            let same = name.bytes().zip(other.bytes()).all(|(a, b)| {
                let swap = matches!((a, b), (b'l', b'r') | (b'r', b'l'));
                swaps += usize::from(swap);
                a == b || swap
            });
            if same && swaps == 1 && self.position(i).distance(flipped) < limit {
                found = Some(i);
            }
        }
        found
    }
}
