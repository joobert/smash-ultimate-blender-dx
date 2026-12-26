//! Cloth that lies on other cloth, like a cape over a coat.
//!
//! The game moves the chains in file order and a shape can hang on a cloth bone, so the
//! outer piece can rest on the inner one if that comes first. Vanilla does this for
//! Zelda's cape on her skirt or Meta Knight's cape on his collar.
use super::{
    body::{Fit, Skin},
    rig::Rig,
    scene::Slim,
    setup::carriers,
    trial::{Cloth, spread},
};
use glam::{Mat4, Vec3};

/// Enough patches per bone to rest on a sheet, and to tell the side of it a leg is on.
pub const FINE: usize = 16;
pub const COARSE: usize = 9;

/// A point on the inner cloth and the direction away from the body there.
struct Patch {
    weights: [(usize, f32); 4],
    local: [Vec3; 4],
    normal: [Vec3; 4],
}

/// The cloth one swing bone moves.
pub struct Strip {
    pub bone: usize,
    pub fit: Fit,
    /// Chain and index in it.
    pub place: (usize, usize),
    /// First and last patch.
    patches: (usize, usize),
}

/// The outer side of the cloth under another piece.
pub struct Layer {
    pub strips: Vec<Strip>,
    patches: Vec<Patch>,
    /// How far apart the patches are.
    spacing: f32,
    /// Points farther away than this have nothing to do with the cloth.
    reach: f32,
}

impl Layer {
    /// None if no mesh follows the chains.
    pub fn new(rig: &Rig, skin: &Skin, chains: &[Vec<usize>], patches: usize) -> Option<Self> {
        let carrier = carriers(rig, chains);
        let first: Vec<usize> = chains.iter().map(|c| c[0]).collect();
        let outward = |chain: usize, index: usize| {
            let bone = chains[chain][index];
            rig.outward(bone).or_else(|| {
                let away = rig.position(bone) - rig.position(rig.body[first[chain]]);
                Vec3::new(away.x, 0.0, away.z).try_normalize()
            })
        };
        let owner = |weights: &[(usize, f32); 4]| {
            let share: f32 = weights
                .iter()
                .filter(|w| w.1 > 0.0 && carrier[w.0].is_some())
                .map(|w| w.1)
                .sum();
            weights
                .iter()
                .filter(|w| w.1 > 0.0 && carrier[w.0].is_some())
                .max_by(|a, b| a.1.total_cmp(&b.1))
                .filter(|_| share >= 0.4)
                .and_then(|w| carrier[w.0])
                .map(|(chain, index, _)| (chain, index))
        };
        // Which side of a triangle is the front is not reliable for cloth, so every normal
        // is turned away from the body.
        let mut normals = vec![Vec3::ZERO; skin.positions.len()];
        for triangle in &skin.triangles {
            let [a, b, c] = triangle.map(|i| skin.positions[i as usize]);
            let normal = (b - a).cross(c - a);
            let away = triangle
                .iter()
                .find_map(|&i| owner(&skin.weights[i as usize]))
                .and_then(|(chain, index)| outward(chain, index));
            if let Some(away) = away {
                let facing = normal.normalize_or_zero().dot(away);
                for &i in triangle {
                    normals[i as usize] += normal * facing;
                }
            }
        }
        let mut lists: Vec<Vec<Vec<(Vec3, usize)>>> =
            chains.iter().map(|c| vec![Vec::new(); c.len()]).collect();
        for (i, weights) in skin.weights.iter().enumerate() {
            if normals[i].length_squared() > 0.0
                && let Some((chain, index)) = owner(weights)
            {
                lists[chain][index].push((skin.positions[i], i));
            }
        }
        let mut layer = Self {
            strips: Vec::new(),
            patches: Vec::new(),
            spacing: 0.0,
            reach: rig.height * 0.15,
        };
        let mut gaps = Vec::new();
        for (chain, bones) in chains.iter().enumerate() {
            for (index, &bone) in bones.iter().enumerate() {
                let points = &lists[chain][index];
                let (Some(tail), Some(away)) = (rig.tail(bone), outward(chain, index)) else {
                    continue;
                };
                if points.len() < 3 {
                    continue;
                }
                let start = layer.patches.len();
                let picked = spread(points, patches);
                gaps.extend(picked.iter().map(|&i| {
                    let others = picked.iter().filter(|&&j| j != i);
                    others
                        .map(|&j| points[i].0.distance(points[j].0))
                        .fold(f32::MAX, f32::min)
                }));
                for &i in &picked {
                    let (position, vertex) = points[i];
                    let weights =
                        skin.weights[vertex].map(|(b, w)| (carrier[b].map_or(b, |c| c.2), w));
                    let normal = normals[vertex].normalize();
                    layer.patches.push(Patch {
                        weights,
                        local: weights.map(|(b, _)| rig.inverse_rest[b].transform_point3(position)),
                        normal: weights.map(|(b, _)| rig.inverse_rest[b].transform_vector3(normal)),
                    });
                }
                layer.strips.push(Strip {
                    bone,
                    place: (chain, index),
                    fit: capsule(rig, bone, tail, away, points),
                    patches: (start, layer.patches.len()),
                });
            }
        }
        gaps.sort_by(f32::total_cmp);
        layer.spacing = gaps.get(gaps.len() / 2)? * 1.5;
        Some(layer)
    }

    /// Every bone the patches follow.
    pub fn bones(&self) -> impl Iterator<Item = usize> + '_ {
        self.patches
            .iter()
            .flat_map(|p| p.weights.iter().filter(|w| w.1 > 0.0).map(|w| w.0))
    }

    /// Switches the patches to the bones of a slim skeleton.
    pub fn slim(&mut self, slim: &Slim) {
        for weight in self.patches.iter_mut().flat_map(|p| &mut p.weights) {
            weight.0 = slim.index[weight.0];
        }
    }

    pub fn pose(&self, worlds: &[Mat4]) -> LayerPose {
        let mut points = Vec::with_capacity(self.patches.len());
        for patch in &self.patches {
            let (mut position, mut normal) = (Vec3::ZERO, Vec3::ZERO);
            for (i, &(bone, weight)) in patch.weights.iter().enumerate() {
                if weight > 0.0 {
                    position += worlds[bone].transform_point3(patch.local[i]) * weight;
                    normal += worlds[bone].transform_vector3(patch.normal[i]) * weight;
                }
            }
            points.push((position, normal.normalize_or_zero()));
        }
        let balls = self
            .strips
            .iter()
            .map(|strip| {
                let points = &points[strip.patches.0..strip.patches.1];
                let center = points.iter().map(|p| p.0).sum::<Vec3>() / points.len() as f32;
                let reach = points.iter().map(|p| p.0.distance(center));
                (center, reach.fold(0.0, f32::max))
            })
            .collect();
        LayerPose { points, balls }
    }

    /// Whether the cloth hides a point from somebody who looks from far away in `view`.
    pub fn hides(&self, pose: &LayerPose, point: Vec3, view: Vec3) -> bool {
        // The error of the patches must not make a point visible that touches the cloth.
        let start = point - view * (self.spacing * 0.5);
        let beside = |other: Vec3, reach: f32| {
            let to = other - start;
            let along = to.dot(view);
            along > -reach && to.length_squared() - along * along < reach * reach
        };
        self.strips.iter().zip(&pose.balls).any(|(strip, ball)| {
            beside(ball.0, ball.1 + self.spacing)
                && pose.points[strip.patches.0..strip.patches.1]
                    .iter()
                    .any(|p| (p.0 - start).dot(view) > 0.0 && beside(p.0, self.spacing))
        })
    }

    /// Height of a point over the cloth, negative under it, and the strip it is at.
    /// None if there is no cloth above or below the point.
    pub fn height(&self, pose: &LayerPose, point: Vec3) -> Option<(f32, usize)> {
        // The closest strip first: it rules out most of the others.
        let (first, _) = pose
            .balls
            .iter()
            .map(|ball| point.distance_squared(ball.0))
            .enumerate()
            .min_by(|a, b| a.1.total_cmp(&b.1))?;
        let mut nearest = self.reach * self.reach;
        let mut limit = self.reach;
        let mut found = None;
        let rest = (0..self.strips.len()).filter(|&i| i != first);
        for i in std::iter::once(first).chain(rest) {
            let ball = &pose.balls[i];
            if point.distance_squared(ball.0) >= (limit + ball.1).powi(2) {
                continue;
            }
            let (start, end) = self.strips[i].patches;
            for patch in &pose.points[start..end] {
                let distance = point.distance_squared(patch.0);
                if distance < nearest {
                    nearest = distance;
                    found = Some((patch, i));
                }
            }
            limit = nearest.sqrt();
        }
        let ((position, normal), strip) = found?;
        let height = (point - *position).dot(*normal);
        let beside = (nearest - height * height).max(0.0).sqrt();
        (beside <= self.spacing + height.abs() * 0.15).then_some((height, strip))
    }
}

/// A capsule along the bone whose outside is flush with the cloth. It is wide enough to
/// meet the ones of the next chains without a deep valley between them.
fn capsule(rig: &Rig, bone: usize, tail: Vec3, away: Vec3, points: &[(Vec3, usize)]) -> Fit {
    let root = rig.position(bone);
    let along = (tail - root).normalize_or_zero();
    let side = along.cross(away);
    let at = |values: &[f32], share: f32| values[((values.len() - 1) as f32 * share) as usize];
    // Distance from the middle of the strip and height over the bone.
    let mut places: Vec<(f32, f32)> = points
        .iter()
        .map(|p| ((p.0 - root).dot(side).abs(), (p.0 - root).dot(away)))
        .collect();
    places.sort_by(|a, b| a.0.total_cmp(&b.0));
    let widths: Vec<f32> = places.iter().map(|p| p.0).collect();
    let width = at(&widths, 0.9);
    // The half that is closest to the middle.
    let mut heights: Vec<f32> = places[..places.len().div_ceil(2)]
        .iter()
        .map(|p| p.1)
        .collect();
    heights.sort_by(f32::total_cmp);
    let surface = at(&heights, 0.6);
    let radius = (width * 1.5).clamp(rig.height * 0.01, rig.height * 0.08);
    let offset = away * (surface - radius);
    let end = rig.children[bone][0];
    Fit::Capsule {
        start: bone,
        end,
        start_offset: rig.inverse_rest[bone].transform_point3(root + offset),
        end_offset: rig.inverse_rest[end].transform_point3(tail + offset),
        start_radius: radius,
        end_radius: radius,
    }
}

/// A layer in one frame of an animation.
pub struct LayerPose {
    /// Position and direction of every patch.
    points: Vec<(Vec3, Vec3)>,
    /// A ball around the patches of every strip.
    balls: Vec<(Vec3, f32)>,
}

/// Which pieces lie on which: `(inner, outer)`. `layers[i]` is None for pieces that
/// nothing can lie on.
pub fn stack(rig: &Rig, cloths: &[Cloth], layers: &[Option<Layer>]) -> Vec<(usize, usize)> {
    let near = rig.height * 0.15;
    // Points of `outer` over `inner`, minus the ones under it, as a share of all.
    let above = |outer: usize, inner: usize| {
        let Some(layer) = &layers[inner] else {
            return 0.0;
        };
        let pose = layer.pose(&rig.rest);
        let mut count = 0i32;
        let mut all = 0;
        for point in cloths[outer].at_rest(&rig.rest) {
            all += 1;
            match layer.height(&pose, point) {
                Some((height, _)) if height.abs() < near => count += height.signum() as i32,
                _ => {}
            }
        }
        count as f32 / all.max(1) as f32
    };
    let mut pairs = Vec::new();
    for a in 0..cloths.len() {
        for b in a + 1..cloths.len() {
            let score = above(b, a) - above(a, b);
            if score > 0.08 && layers[a].is_some() {
                pairs.push((score, a, b));
            } else if score < -0.08 && layers[b].is_some() {
                pairs.push((-score, b, a));
            }
        }
    }
    // The clearest pairs first. One that contradicts them is left out.
    pairs.sort_by(|a, b| b.0.total_cmp(&a.0));
    let mut stack: Vec<(usize, usize)> = Vec::new();
    for (_, inner, outer) in pairs {
        if !is_above(&stack, inner, outer) {
            stack.push((inner, outer));
        }
    }
    stack
}

/// Whether `outer` lies on `inner`, directly or with others in between.
fn is_above(stack: &[(usize, usize)], outer: usize, inner: usize) -> bool {
    stack
        .iter()
        .any(|&(i, o)| i == inner && (o == outer || is_above(stack, outer, o)))
}

/// All `count` pieces from the inside out.
pub fn inside_out(stack: &[(usize, usize)], count: usize) -> Vec<usize> {
    let mut order = Vec::new();
    while order.len() < count {
        let next = (0..count).find(|i| {
            !order.contains(i)
                && stack
                    .iter()
                    .all(|(inner, outer)| outer != i || order.contains(inner))
        });
        match next {
            Some(next) => order.push(next),
            None => break,
        }
    }
    order
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pieces_go_from_the_inside_out() {
        // 0 lies on 2, 2 on 1.
        let stack = [(2, 0), (1, 2)];
        assert!(is_above(&stack, 0, 1) && !is_above(&stack, 1, 0));
        assert_eq!(inside_out(&stack, 4), [1, 2, 0, 3]);
    }
}
