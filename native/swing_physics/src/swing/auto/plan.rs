//! The swing data Auto Swing works on, in terms of the body and not of one skeleton.
use super::{
    body::Fit,
    reference::{BoneValues, Kind, facing},
    rig::Rig,
};
use crate::swing::native::{binding, collision::Segment, contacts::Shape, model::LocalShape};
use crate::swing::prc::{Capsule, Connection, Ellipsoid, RotateOrder, SwingBone, SwingPrc};
use glam::Vec3;
use prc::hash40::Hash40;

/// One collision shape, fitted to a body part and then scaled.
#[derive(Clone, Debug, PartialEq)]
pub struct ShapePlan {
    pub part: usize,
    pub fit: Fit,
    pub scale: f32,
}

#[derive(Clone, Debug, PartialEq)]
pub struct BonePlan {
    pub values: BoneValues,
    /// Bit `i` collides with `Plan::shapes[i]`.
    pub shapes: u128,
}

#[derive(Clone, Debug, PartialEq)]
pub struct ChainPlan {
    pub bones: Vec<BonePlan>,
    pub is_skirt: bool,
    pub rotate_order: i8,
    pub curve_rotate_x: i8,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct LinkPlan {
    /// Chain and bone index at both ends.
    pub ends: [(usize, usize); 2],
    /// Length over the rest distance.
    pub slack: f32,
    pub radius: f32,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct Plan {
    pub chains: Vec<ChainPlan>,
    pub shapes: Vec<ShapePlan>,
    pub links: Vec<LinkPlan>,
}

/// What the user wants to stay as it is.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct Options {
    /// Chains of different sets are never one piece.
    pub set: usize,
    /// Only change the collisions.
    pub keep_physics: bool,
    /// Only use the connections that are there.
    pub keep_links: bool,
}

/// A set of chains that move as one piece of cloth or hair.
pub struct Group {
    pub kind: Kind,
    pub label: String,
    /// Skeleton bones of every chain, from root to tip.
    pub chains: Vec<Vec<usize>>,
    /// Index of every chain in the input of the run.
    pub inputs: Vec<usize>,
    /// The chain on the other side of the body, itself for a centre chain.
    pub mirror: Vec<usize>,
    pub options: Options,
}

impl ShapePlan {
    pub fn local(&self) -> LocalShape {
        // Numbers a person can read; the tests use the same ones.
        let round = |v: f32| (v * 1000.0).round() / 1000.0;
        let round3 = |v: Vec3| Vec3::new(round(v.x), round(v.y), round(v.z));
        match self.fit {
            Fit::Capsule {
                start,
                end,
                start_offset,
                end_offset,
                start_radius,
                end_radius,
            } => LocalShape::Capsule {
                start,
                end,
                start_offset: round3(start_offset),
                end_offset: round3(end_offset),
                start_radius: round(start_radius * self.scale),
                end_radius: round(end_radius * self.scale),
            },
            Fit::Ellipsoid { bone, center, axes } => LocalShape::Ellipsoid {
                bone,
                center: round3(center),
                rotation: Vec3::ZERO,
                axes: round3(axes * self.scale),
            },
        }
    }

    /// The shape in the rest pose.
    pub fn at_rest(&self, rig: &Rig) -> Shape {
        crate::swing::native::model::BoundCollider {
            name: Hash40(0),
            mask: 0,
            shape: self.local(),
        }
        .world(&rig.rest)
        .shape
    }

    pub fn name(&self, rig: &Rig) -> String {
        match self.fit {
            Fit::Capsule { start, .. } => format!("{}_capsule", rig.names[start]),
            Fit::Ellipsoid { bone, .. } => format!("{}_ellipsoid", rig.names[bone]),
        }
    }
}

/// The largest share of a bone's thickness that does not touch `shape` in the rest pose.
fn room(rig: &Rig, bone: usize, values: &BoneValues, shape: Shape) -> f32 {
    let Some(tail) = rig.tail(bone) else {
        return 0.0;
    };
    let scale = binding::scale(rig.rest[bone]);
    let touches = |share: f32| {
        shape
            .query(Segment {
                start: rig.position(bone),
                end: tail,
                start_radius: values.root_radius * share,
                end_radius: values.tip_radius * share,
                scale,
            })
            .is_some_and(|c| c.correction.length() > rig.height * 1e-4)
    };
    if !touches(1.0) {
        return 1.0;
    }
    if touches(0.0) {
        return 0.0;
    }
    let (mut low, mut high) = (0.0, 1.0);
    for _ in 0..8 {
        let middle = (low + high) * 0.5;
        if touches(middle) {
            high = middle;
        } else {
            low = middle;
        }
    }
    low
}

/// A shape that leaves less room than this would push the cloth out while standing.
const LEAST_ROOM: f32 = 0.3;

impl Plan {
    /// The bones, with every shape that would push a bone in the rest pose left out
    /// and every bone thin enough to clear the others.
    pub fn resolve(&self, rig: &Rig, group: &Group) -> Vec<Vec<(BoneValues, Vec<usize>)>> {
        let at_rest: Vec<Shape> = self.shapes.iter().map(|s| s.at_rest(rig)).collect();
        self.chains
            .iter()
            .zip(&group.chains)
            .map(|(chain, bones)| {
                chain
                    .bones
                    .iter()
                    .zip(bones)
                    .map(|(plan, &bone)| {
                        let mut values = plan.values;
                        let mut used = Vec::new();
                        let mut share: f32 = 1.0;
                        for (i, shape) in at_rest.iter().enumerate() {
                            if plan.shapes & (1 << i) == 0 {
                                continue;
                            }
                            let room = room(rig, bone, &values, *shape);
                            if room >= LEAST_ROOM {
                                used.push(i);
                                share = share.min(room);
                            }
                        }
                        if share < 1.0 {
                            values.tip_radius *= share;
                            values.root_radius *= share;
                        }
                        (values, used)
                    })
                    .collect()
            })
            .collect()
    }

    /// Every shape that a bone really collides with, None for the others.
    pub fn used_shapes(&self, rig: &Rig, group: &Group) -> Vec<Option<&ShapePlan>> {
        let mut used = vec![None; self.shapes.len()];
        for (_, shapes) in self.resolve(rig, group).iter().flatten() {
            for &i in shapes {
                used[i] = Some(&self.shapes[i]);
            }
        }
        used
    }

    /// The solver's view of the plan. `name` gives the name of `shapes[i]`.
    pub fn to_swing(&self, rig: &Rig, group: &Group, name: impl Fn(usize) -> Hash40) -> SwingPrc {
        let hash = |bone: usize| Hash40::new(&rig.names[bone]);
        let names: Vec<Hash40> = (0..self.shapes.len()).map(name).collect();
        let resolved = self.resolve(rig, group);
        let mut used = vec![false; self.shapes.len()];
        let mut swing = SwingPrc {
            swingbones: Vec::new(),
            spheres: Vec::new(),
            ovals: Vec::new(),
            ellipsoids: Vec::new(),
            capsules: Vec::new(),
            planes: Vec::new(),
            connections: Some(Vec::new()),
        };
        for ((chain, bones), resolved) in self.chains.iter().zip(&group.chains).zip(resolved) {
            let params = bones
                .iter()
                .zip(resolved)
                .map(|(&bone, (values, shapes))| {
                    let (y, z) = facing(rig, bone);
                    let mut param = values.write(y, z);
                    for i in shapes {
                        used[i] = true;
                        param.collisions.push(names[i]);
                    }
                    param
                })
                .collect();
            swing.swingbones.push(SwingBone {
                name: hash(bones[0]),
                start_bonename: hash(bones[0]),
                end_bonename: hash(*bones.last().unwrap()),
                params,
                isskirt: i8::from(chain.is_skirt),
                rotateorder: RotateOrder::I8(chain.rotate_order),
                curverotatex: chain.curve_rotate_x,
                unk: None,
            });
        }
        for ((shape, &name), used) in self.shapes.iter().zip(&names).zip(used) {
            if !used {
                continue;
            }
            match shape.local() {
                LocalShape::Capsule {
                    start,
                    end,
                    start_offset,
                    end_offset,
                    start_radius,
                    end_radius,
                } => swing.capsules.push(Capsule {
                    name,
                    start_bonename: hash(start),
                    end_bonename: hash(end),
                    start_offset_x: start_offset.x,
                    start_offset_y: start_offset.y,
                    start_offset_z: start_offset.z,
                    end_offset_x: end_offset.x,
                    end_offset_y: end_offset.y,
                    end_offset_z: end_offset.z,
                    start_radius,
                    end_radius,
                }),
                LocalShape::Ellipsoid {
                    bone,
                    center,
                    rotation,
                    axes,
                } => swing.ellipsoids.push(Ellipsoid {
                    name,
                    bonename: hash(bone),
                    cx: center.x,
                    cy: center.y,
                    cz: center.z,
                    rx: rotation.x,
                    ry: rotation.y,
                    rz: rotation.z,
                    sx: axes.x,
                    sy: axes.y,
                    sz: axes.z,
                }),
                _ => {}
            }
        }
        let tip = |(chain, bone): (usize, usize)| rig.tail(group.chains[chain][bone]);
        for link in &self.links {
            let [a, b] = link.ends;
            let (Some(from), Some(to)) = (tip(a), tip(b)) else {
                continue;
            };
            swing.connections.as_mut().unwrap().push(Connection {
                start_bonename: hash(group.chains[a.0][a.1]),
                end_bonename: hash(group.chains[b.0][b.1]),
                radius: link.radius,
                length: (from.distance(to) * link.slack * 1000.0).round() / 1000.0,
            });
        }
        swing
    }

    /// The shape of a part, added if the plan has none yet.
    pub fn shape_for(&mut self, part: usize, fit: impl FnOnce() -> Fit) -> usize {
        if let Some(i) = self.shapes.iter().position(|s| s.part == part) {
            return i;
        }
        self.shapes.push(ShapePlan {
            part,
            fit: fit(),
            scale: 1.0,
        });
        self.shapes.len() - 1
    }
}
