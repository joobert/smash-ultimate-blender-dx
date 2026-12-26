//! The body under the cloth: a radial map of the mesh around every body bone.
//!
//! Each map answers "how deep is this point inside the leg" in constant time, which
//! makes it cheap to check every cloth point in every frame of many animations. The
//! collision shapes are fitted to the same maps.
use super::rig::Rig;
use glam::{Mat4, Vec3};
use ssbh_data::mesh_data::{MeshData, VectorData};
use std::collections::HashMap;

const RINGS: usize = 14;
const SECTORS: usize = 20;

/// Bones that own a part of the body. Fingers, face and helper bones join the part
/// they hang on.
const PART_BONES: [&str; 18] = [
    "hip",
    "waist",
    "bust",
    "neck",
    "head",
    "shoulderl",
    "shoulderr",
    "arml",
    "armr",
    "handl",
    "handr",
    "legl",
    "legr",
    "kneel",
    "kneer",
    "footl",
    "footr",
    "body",
];

fn points(data: &VectorData) -> Vec<Vec3> {
    match data {
        VectorData::Vector2(v) => v.iter().map(|v| v.extend(0.0)).collect(),
        VectorData::Vector3(v) => v.clone(),
        VectorData::Vector4(v) => v.iter().map(|v| v.truncate()).collect(),
    }
    .into_iter()
    .map(|v| Vec3::from_array(v.to_array()))
    .collect()
}

/// All meshes of a model in the rest pose with up to four bones per vertex.
#[derive(Default)]
pub struct Skin {
    pub positions: Vec<Vec3>,
    pub weights: Vec<[(usize, f32); 4]>,
    pub triangles: Vec<[u32; 3]>,
}

impl Skin {
    pub fn new(mesh: &MeshData, rig: &Rig, visible: impl Fn(&str) -> bool) -> Self {
        let bones: HashMap<_, _> = rig.names.iter().enumerate().map(|(i, n)| (n, i)).collect();
        let mut skin = Self::default();
        for object in mesh.objects.iter().filter(|o| visible(&o.name)) {
            let Some(positions) = object.positions.first() else {
                continue;
            };
            let positions = points(&positions.data);
            let parent = bones.get(&object.parent_bone_name.to_lowercase()).copied();
            let mut weights = vec![Vec::new(); positions.len()];
            for influence in &object.bone_influences {
                let Some(&bone) = bones.get(&influence.bone_name.to_lowercase()) else {
                    continue;
                };
                for weight in &influence.vertex_weights {
                    if let Some(list) = weights.get_mut(weight.vertex_index as usize) {
                        list.push((bone, weight.vertex_weight));
                    }
                }
            }
            let base = skin.positions.len() as u32;
            let rigid = object.bone_influences.is_empty();
            for (position, mut list) in positions.iter().zip(weights) {
                let mut position = *position;
                if rigid && let Some(parent) = parent {
                    position = rig.rest[parent].transform_point3(position);
                    list = vec![(parent, 1.0)];
                }
                list.sort_by(|a, b| b.1.total_cmp(&a.1));
                list.truncate(4);
                let sum: f32 = list.iter().map(|w| w.1).sum();
                let mut four = [(0, 0.0); 4];
                if sum > 0.0 {
                    for (slot, (bone, weight)) in four.iter_mut().zip(list) {
                        *slot = (bone, weight / sum);
                    }
                }
                skin.positions.push(position);
                skin.weights.push(four);
            }
            let count = positions.len() as u32;
            skin.triangles.extend(
                object
                    .vertex_indices
                    .chunks_exact(3)
                    .filter(|t| t.iter().all(|&i| i < count))
                    .map(|t| [base + t[0], base + t[1], base + t[2]]),
            );
        }
        skin
    }
}

/// The surface around one body bone, rigid to that bone.
pub struct Part {
    pub bone: usize,
    /// The bone at the other end, if the part is a limb or a piece of the spine.
    pub child: Option<usize>,
    axis: Vec3,
    side: Vec3,
    front: Vec3,
    range: (f32, f32),
    /// Distance from the axis to the surface.
    radius: [[f32; SECTORS]; RINGS],
    max_radius: f32,
    /// A ball around the whole part.
    center: Vec3,
    reach: f32,
    /// Free ends (head, hand, foot) are closed, the others continue in the next part.
    closed: bool,
    /// Surface points in the space of `bone`.
    shell: Vec<Vec3>,
}

impl Part {
    fn new(rig: &Rig, bone: usize, points: Vec<Vec3>) -> Option<Self> {
        if points.len() < 24 {
            return None;
        }
        let child = rig.axis_child(bone);
        let average = points.iter().sum::<Vec3>() / points.len() as f32;
        let towards = child
            .map(|c| rig.inverse_rest[bone].transform_point3(rig.position(c)))
            .unwrap_or(average);
        let axis = towards.try_normalize().unwrap_or(Vec3::X);
        let (side, front) = axis.any_orthonormal_pair();
        let mut along: Vec<f32> = points.iter().map(|p| p.dot(axis)).collect();
        along.sort_by(f32::total_cmp);
        let at = |f: f32| along[((along.len() - 1) as f32 * f) as usize];
        let range = (at(0.005), at(0.995));
        if range.1 - range.0 < 1e-3 {
            return None;
        }
        let mut part = Self {
            bone,
            child,
            axis,
            side,
            front,
            range,
            radius: [[0.0; SECTORS]; RINGS],
            max_radius: 0.0,
            center: axis * ((range.0 + range.1) * 0.5),
            reach: 0.0,
            closed: child.is_none(),
            shell: Vec::new(),
        };
        let mut bins = vec![Vec::new(); RINGS * SECTORS];
        for &point in &points {
            let (t, angle, distance) = part.cylinder(point);
            if (0.0..=1.0).contains(&t) {
                let ring = ((t * RINGS as f32) as usize).min(RINGS - 1);
                let sector = (angle * SECTORS as f32) as usize % SECTORS;
                bins[ring * SECTORS + sector].push(distance);
            }
        }
        let mut known = vec![None; RINGS * SECTORS];
        for (bin, known) in bins.iter_mut().zip(&mut known) {
            if !bin.is_empty() {
                bin.sort_by(f32::total_cmp);
                // The outer layer without the odd spike (a buckle, a strand of hair).
                *known = Some(bin[((bin.len() - 1) as f32 * 0.9) as usize]);
            }
        }
        // Holes in the mesh take the value of the closest known bins.
        for ring in 0..RINGS {
            for sector in 0..SECTORS {
                let mut sum = 0.0;
                let mut total = 0.0;
                for (i, value) in known.iter().enumerate() {
                    let Some(value) = value else { continue };
                    let rings = (i / SECTORS).abs_diff(ring) as f32;
                    let turn = (i % SECTORS).abs_diff(sector);
                    let sectors = turn.min(SECTORS - turn) as f32;
                    let weight = 1.0 / (rings * rings + sectors * sectors + 0.02).powi(3);
                    sum += value * weight;
                    total += weight;
                }
                part.radius[ring][sector] = sum / total.max(1e-20);
            }
        }
        part.max_radius = part.radius.iter().flatten().copied().fold(0.0, f32::max);
        part.reach = ((range.1 - range.0) * 0.5).hypot(part.max_radius) * 1.01;
        part.shell = points
            .into_iter()
            .filter(|&p| {
                let (t, _, distance) = part.cylinder(p);
                (0.0..=1.0).contains(&t) && distance > part.surface(p) * 0.85
            })
            .collect();
        Some(part)
    }

    /// Position along the axis (0..1 inside the part), turn (0..1) and distance.
    fn cylinder(&self, point: Vec3) -> (f32, f32, f32) {
        let t = (point.dot(self.axis) - self.range.0) / (self.range.1 - self.range.0);
        let (x, y) = (point.dot(self.side), point.dot(self.front));
        let turn = y.atan2(x) / std::f32::consts::TAU;
        (t, turn.rem_euclid(1.0), x.hypot(y))
    }

    fn surface(&self, point: Vec3) -> f32 {
        let (t, turn, _) = self.cylinder(point);
        self.lookup(t, turn)
    }

    fn lookup(&self, t: f32, turn: f32) -> f32 {
        let ring = (t * RINGS as f32 - 0.5).clamp(0.0, (RINGS - 1) as f32);
        let sector = turn * SECTORS as f32 - 0.5 + SECTORS as f32;
        let (r0, s0) = (ring as usize, sector as usize);
        let (rf, sf) = (ring - r0 as f32, sector - s0 as f32);
        let r1 = (r0 + 1).min(RINGS - 1);
        let row = |r: usize| {
            let (a, b) = (
                self.radius[r][s0 % SECTORS],
                self.radius[r][(s0 + 1) % SECTORS],
            );
            a + (b - a) * sf
        };
        let (a, b) = (row(r0), row(r1));
        a + (b - a) * rf
    }

    /// How deep a point in the space of the part's bone is under the surface.
    pub fn depth(&self, point: Vec3) -> f32 {
        let along = point.dot(self.axis);
        if along < self.range.0 || along > self.range.1 {
            return 0.0;
        }
        let around = (point - self.axis * along).length_squared();
        if around > self.max_radius * self.max_radius {
            return 0.0;
        }
        let (t, turn, distance) = self.cylinder(point);
        let mut depth = self.lookup(t, turn) - distance;
        if self.closed {
            depth = depth.min(along - self.range.0).min(self.range.1 - along);
        }
        depth.max(0.0)
    }

    /// The direction from the axis of the part to a point near it, both in the rest pose.
    pub fn away(&self, rig: &Rig, point: Vec3) -> Vec3 {
        let local = rig.inverse_rest[self.bone].transform_point3(point);
        let out = local - self.axis * local.dot(self.axis);
        rig.rest[self.bone]
            .transform_vector3(out)
            .normalize_or_zero()
    }

    pub fn is_limb(&self, rig: &Rig) -> bool {
        self.child.is_some() && !matches!(rig.names[self.bone].as_str(), "hip" | "waist" | "bust")
    }

    /// A collision shape that follows the surface.
    pub fn fit(&self, rig: &Rig) -> Fit {
        if self.is_limb(rig) {
            self.capsule(rig)
        } else {
            self.ellipsoid()
        }
    }

    /// Centre and mean radius of the surface around one place on the axis.
    fn section(&self, from: f32, to: f32) -> Option<(Vec3, f32)> {
        let points: Vec<Vec3> = self
            .shell
            .iter()
            .copied()
            .filter(|p| (from..=to).contains(&p.dot(self.axis)))
            .collect();
        if points.len() < 8 {
            return None;
        }
        let flat = |p: Vec3| p - self.axis * p.dot(self.axis);
        let bound = |axis: Vec3| {
            let mut values: Vec<f32> = points.iter().map(|p| p.dot(axis)).collect();
            values.sort_by(f32::total_cmp);
            let at = |f: f32| values[((values.len() - 1) as f32 * f) as usize];
            (at(0.03) + at(0.97)) * 0.5
        };
        let center = self.side * bound(self.side) + self.front * bound(self.front);
        let mut distances: Vec<f32> = points.iter().map(|&p| flat(p).distance(center)).collect();
        distances.sort_by(f32::total_cmp);
        Some((center, distances[(distances.len() - 1) * 6 / 10]))
    }

    fn capsule(&self, rig: &Rig) -> Fit {
        let child = self.child.unwrap_or(self.bone);
        let length = rig.position(self.bone).distance(rig.position(child));
        let mean = self.radius.iter().flatten().sum::<f32>() / (RINGS * SECTORS) as f32;
        let whole = self
            .section(self.range.0, self.range.1)
            .unwrap_or((Vec3::ZERO, mean));
        let start = self.section(-length * 0.05, length * 0.35).unwrap_or(whole);
        let end = self.section(length * 0.65, length * 1.05).unwrap_or(whole);
        // The end point is written in the space of the child bone.
        let end_point = rig.rest[self.bone].transform_point3(self.axis * length + end.0);
        Fit::Capsule {
            start: self.bone,
            end: child,
            start_offset: start.0,
            end_offset: rig.inverse_rest[child].transform_point3(end_point),
            start_radius: start.1,
            end_radius: end.1,
        }
    }

    fn ellipsoid(&self) -> Fit {
        let bound = |axis: Vec3| {
            let mut values: Vec<f32> = self.shell.iter().map(|p| p.dot(axis)).collect();
            values.sort_by(f32::total_cmp);
            let at = |f: f32| values[((values.len() - 1) as f32 * f) as usize];
            ((at(0.02) + at(0.98)) * 0.5, (at(0.98) - at(0.02)) * 0.5)
        };
        let (x, y, z) = (bound(Vec3::X), bound(Vec3::Y), bound(Vec3::Z));
        let center = Vec3::new(x.0, y.0, z.0);
        let half = Vec3::new(x.1, y.1, z.1).max(Vec3::splat(1e-2));
        // A box-like body is wider than the ellipsoid between its faces.
        let mut scales: Vec<f32> = self
            .shell
            .iter()
            .map(|&p| ((p - center) / half).length())
            .collect();
        scales.sort_by(f32::total_cmp);
        let scale = scales.get(scales.len() / 2).copied().unwrap_or(1.0);
        Fit::Ellipsoid {
            bone: self.bone,
            center,
            axes: half * scale.clamp(0.7, 1.2),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Fit {
    Capsule {
        start: usize,
        end: usize,
        start_offset: Vec3,
        end_offset: Vec3,
        start_radius: f32,
        end_radius: f32,
    },
    Ellipsoid {
        bone: usize,
        center: Vec3,
        axes: Vec3,
    },
}

pub struct Body {
    pub parts: Vec<Part>,
}

impl Body {
    /// The body bone whose part a bone belongs to. None for things the fighter
    /// holds or wears on a bone of their own, like a shield: they are not round
    /// the body and would only hide what is.
    pub fn owner(rig: &Rig, bone: usize) -> Option<usize> {
        let mut at = rig.body[bone];
        if rig.find("hip").is_none() {
            return Some(at);
        }
        for _ in 0..rig.names.len() {
            let name = rig.names[at].as_str();
            if PART_BONES.contains(&name) {
                return Some(at);
            }
            let parent = rig.body[rig.parents[at]?];
            let inside_head = || {
                let mut up = Some(at);
                while let Some(i) = up {
                    if rig.names[i] == "head" {
                        return true;
                    }
                    up = rig.parents[i];
                }
                false
            };
            let flesh = ["finger", "thumb", "toe", "clavicle", "palm"];
            if !flesh.iter().any(|w| name.contains(w)) && !inside_head() {
                return None;
            }
            at = parent;
        }
        None
    }

    pub fn new(rig: &Rig, skin: &Skin, is_swing: &[bool]) -> Self {
        let owners: Vec<Option<usize>> =
            (0..rig.names.len()).map(|i| Self::owner(rig, i)).collect();
        let owner = |vertex: u32| {
            let weights = &skin.weights[vertex as usize];
            let cloth: f32 = weights.iter().filter(|w| is_swing[w.0]).map(|w| w.1).sum();
            if cloth >= 0.5 {
                return None;
            }
            weights
                .iter()
                .filter(|w| w.1 > 0.0 && !is_swing[w.0])
                .max_by(|a, b| a.1.total_cmp(&b.1))
                .and_then(|w| owners[w.0])
        };
        let mut points: HashMap<usize, Vec<Vec3>> = HashMap::new();
        let spacing = rig.height * 0.02;
        for triangle in &skin.triangles {
            let Some(bone) = owner(triangle[0]) else {
                continue;
            };
            if owner(triangle[1]).is_none() || owner(triangle[2]).is_none() {
                continue;
            }
            let [a, b, c] = triangle.map(|i| skin.positions[i as usize]);
            // Fill large triangles so that the maps have no holes.
            let size = a.distance(b).max(b.distance(c)).max(c.distance(a));
            let steps = ((size / spacing).ceil() as usize).clamp(1, 12);
            let list = points.entry(bone).or_default();
            for i in 0..=steps {
                for j in 0..=steps - i {
                    let (u, v) = (i as f32 / steps as f32, j as f32 / steps as f32);
                    let point = a + (b - a) * u + (c - a) * v;
                    list.push(rig.inverse_rest[bone].transform_point3(point));
                }
            }
        }
        let mut parts: Vec<Part> = points
            .into_iter()
            .filter_map(|(bone, points)| Part::new(rig, bone, points))
            .collect();
        parts.sort_by_key(|p| p.bone);
        Self { parts }
    }

    pub fn pose(&self, worlds: &[Mat4], index: impl Fn(usize) -> usize) -> Vec<PartPose> {
        self.parts
            .iter()
            .map(|part| {
                let world = worlds[index(part.bone)];
                let scale = crate::swing::native::binding::scale(world);
                PartPose {
                    inverse: world.inverse(),
                    center: world.transform_point3(part.center),
                    reach: (part.reach * scale).powi(2),
                }
            })
            .collect()
    }
}

/// A part in one frame of an animation.
pub struct PartPose {
    pub inverse: Mat4,
    center: Vec3,
    reach: f32,
}

impl PartPose {
    /// False if the point is certainly outside.
    pub fn reaches(&self, point: Vec3) -> bool {
        point.distance_squared(self.center) < self.reach
    }
}
