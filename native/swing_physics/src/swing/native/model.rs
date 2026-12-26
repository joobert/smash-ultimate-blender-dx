//! Bind authored Swing PRC data to one skeleton. No asset names or numerical
//! values from the reference character are special-cased here.
use super::{
    AngularLimits, TimestepHistory, binding,
    contacts::{Body, Collider, Connection, Endpoint, Shape},
    output::PoseWeight,
    solver::{Chain, Particle, Pose, State},
    walls::{self, Walls},
};
use crate::swing::prc::{RotateOrder, SwingPrc};
use glam::{Mat4, Quat, Vec3};
use prc::hash40::Hash40;
use ssbh_data::skel_data::SkelData;
use std::collections::{HashMap, HashSet};

#[derive(Clone, Debug)]
pub enum LocalShape {
    Sphere {
        bone: usize,
        center: Vec3,
        radius: f32,
    },
    Capsule {
        start: usize,
        end: usize,
        start_offset: Vec3,
        end_offset: Vec3,
        start_radius: f32,
        end_radius: f32,
    },
    Oval {
        start: usize,
        end: usize,
        start_offset: Vec3,
        end_offset: Vec3,
        radius: f32,
    },
    Plane {
        bone: usize,
        normal: Vec3,
        distance: f32,
    },
    Ellipsoid {
        bone: usize,
        center: Vec3,
        rotation: Vec3,
        axes: Vec3,
    },
}

#[derive(Clone, Debug)]
pub struct BoundCollider {
    pub name: Hash40,
    pub mask: u128,
    pub shape: LocalShape,
}
impl BoundCollider {
    pub fn world(&self, worlds: &[Mat4]) -> Collider {
        let shape = match self.shape {
            LocalShape::Sphere {
                bone,
                center,
                radius,
            } => {
                let (center, radius) = binding::sphere(center, radius, worlds[bone]);
                Shape::Sphere { center, radius }
            }
            LocalShape::Capsule {
                start,
                end,
                start_offset,
                end_offset,
                start_radius,
                end_radius,
            } => {
                let (start, end, start_radius, end_radius) = binding::capsule(
                    start_offset,
                    end_offset,
                    start_radius,
                    end_radius,
                    worlds[start],
                    worlds[end],
                );
                Shape::Capsule {
                    start,
                    end,
                    start_radius,
                    end_radius,
                }
            }
            LocalShape::Oval {
                start,
                end,
                start_offset,
                end_offset,
                radius,
            } => {
                let (start, end, radius) =
                    binding::oval(start_offset, end_offset, radius, worlds[start], worlds[end]);
                Shape::Oval { start, end, radius }
            }
            LocalShape::Plane {
                bone,
                normal,
                distance,
            } => {
                let (point, normal) = binding::plane(normal, distance, worlds[bone]);
                Shape::Plane { point, normal }
            }
            LocalShape::Ellipsoid {
                bone,
                center,
                rotation,
                axes,
            } => Shape::Ellipsoid(binding::ellipsoid(center, rotation, axes, worlds[bone])),
        };
        Collider {
            mask: self.mask,
            shape,
        }
    }
}

#[derive(Clone, Debug)]
pub struct Model {
    /// Nonfatal asset references omitted from the preview binding.
    pub warnings: Vec<String>,
    pub state: State,
    pub poses: Vec<Pose>,
    pub colliders: Vec<BoundCollider>,
    /// Shapes no bone uses, for the overlay.
    pub unassigned_colliders: Vec<BoundCollider>,
    /// Up to two keep-out planes per runtime bone, see [super::walls].
    pub walls: Vec<Walls>,
    pub bone_hashes: Vec<Hash40>,
    pub end_markers: Vec<(usize, usize)>,
}

/// Loader 0x36c21d0: one ordered minimum-label pass through each bone's first
/// and second connections. Retain empty labels instead of changing how many
/// global connection passes the native update executes.
fn groups(chains: &[Chain], bodies: &[Body], connections: &[Connection]) -> Vec<Vec<usize>> {
    let mut owner = vec![0; bodies.len()];
    for (c, chain) in chains.iter().enumerate() {
        for &i in &chain.bones {
            owner[i] = c;
        }
    }
    let mut labels = vec![None; chains.len()];
    let mut next = 0;
    for (c, chain) in chains.iter().enumerate() {
        if labels[c].is_none() {
            labels[c] = Some(next);
        }
        for &i in &chain.bones {
            for link in bodies[i].links.iter().flatten() {
                let connection = &connections[link.connection];
                let other = owner[if connection.start == i {
                    connection.end
                } else {
                    connection.start
                }];
                let label = labels[c].unwrap();
                if labels[other].is_none_or(|v| label < v) {
                    labels[other] = Some(label);
                } else if labels[other].unwrap() < label {
                    labels[c] = labels[other];
                }
            }
        }
        next = labels
            .iter()
            .flatten()
            .max()
            .copied()
            .map(|v| v + 1)
            .unwrap_or(0);
    }
    let mut result = vec![Vec::new(); next];
    for (c, label) in labels.into_iter().enumerate() {
        result[label.unwrap()].push(c);
    }
    result
}

impl Model {
    pub fn bind(swing: &SwingPrc, skel: &SkelData, worlds: &[Mat4]) -> Result<Self, String> {
        if skel.bones.len() > crate::swing::animation::MAX_BONE_COUNT {
            return Err("Skeleton exceeds the swing preview bone limit".into());
        }
        if worlds.len() < skel.bones.len() {
            return Err("Incomplete animated skeleton".into());
        }
        // Resolve names once per binding, retaining ambiguity errors.
        let mut indices = HashMap::new();
        for (i, bone) in skel.bones.iter().enumerate() {
            indices
                .entry(Hash40::new(&bone.name.to_lowercase()))
                .and_modify(|index| *index = None)
                .or_insert(Some(i));
        }
        let resolve = |hash: Hash40| match indices.get(&hash) {
            Some(Some(i)) => Ok(*i),
            Some(None) => Err(format!("Ambiguous bone {hash}")),
            None => Err(format!("Unresolved bone {hash}")),
        };
        let missing_bone = |bones: &[Hash40]| {
            bones
                .iter()
                .copied()
                .find(|hash| !indices.contains_key(hash))
        };
        let mut warnings = Vec::new();
        let mut bound_chains = Vec::new();
        for (i, c) in swing.swingbones.iter().enumerate() {
            // The native loader skips a chain if either endpoint lookup fails.
            if let Some(hash) = missing_bone(&[c.start_bonename, c.end_bonename]) {
                warnings.push(format!(
                    "swingbones[{i}] ({}) skipped: missing bone {hash}",
                    c.name
                ));
                continue;
            }
            let bones = crate::swing::resolve_chain(skel, c.start_bonename, c.end_bonename)
                .map_err(|e| format!("swingbones[{i}] ({}): {e}", c.name))?;
            bound_chains.push((c, bones));
        }
        let used: HashSet<_> = bound_chains
            .iter()
            .flat_map(|(c, _)| c.params.iter().flat_map(|p| p.collisions.iter().copied()))
            // A zero hash is an empty collision slot, not a shape reference.
            .filter(|name| name.0 != 0)
            .collect();
        let mut colliders = Vec::new();
        let mut unassigned_colliders = Vec::new();
        let mut names = HashMap::new();
        let mut skipped_colliders = HashSet::new();
        let mut should_bind_collider = |name, bones: &[Hash40]| {
            if !used.contains(&name) {
                // Unassigned shapes have no effect on masks or solver errors.
                return bones
                    .iter()
                    .all(|hash| matches!(indices.get(hash), Some(Some(_))));
            }
            if let Some(hash) = missing_bone(bones) {
                warnings.push(format!("Collider {name} skipped: missing bone {hash}"));
                skipped_colliders.insert(name);
                return false;
            }
            true
        };
        let mut add = |name: Hash40, shape: LocalShape| -> Result<(), String> {
            if !used.contains(&name) {
                unassigned_colliders.push(BoundCollider {
                    name,
                    mask: 0,
                    shape,
                });
                return Ok(());
            }
            if names.contains_key(&name) {
                return Err(format!("Ambiguous collider name {name}"));
            }
            if colliders.len() >= 128 {
                return Err("Native collision masks support at most 128 bound colliders".into());
            }
            let mask = 1u128 << colliders.len();
            names.insert(name, mask);
            colliders.push(BoundCollider { name, mask, shape });
            Ok(())
        };
        // Native loader order, retaining PRC list order and excluding unused shapes.
        for s in &swing.spheres {
            if should_bind_collider(s.name, &[s.bonename]) {
                add(
                    s.name,
                    LocalShape::Sphere {
                        bone: resolve(s.bonename)?,
                        center: Vec3::new(s.cx, s.cy, s.cz),
                        radius: s.radius,
                    },
                )?;
            }
        }
        for s in &swing.ovals {
            if should_bind_collider(s.name, &[s.start_bonename, s.end_bonename]) {
                add(
                    s.name,
                    LocalShape::Oval {
                        start: resolve(s.start_bonename)?,
                        end: resolve(s.end_bonename)?,
                        start_offset: Vec3::new(
                            s.start_offset_x,
                            s.start_offset_y,
                            s.start_offset_z,
                        ),
                        end_offset: Vec3::new(s.end_offset_x, s.end_offset_y, s.end_offset_z),
                        radius: s.radius,
                    },
                )?;
            }
        }
        for s in &swing.ellipsoids {
            if should_bind_collider(s.name, &[s.bonename]) {
                add(
                    s.name,
                    LocalShape::Ellipsoid {
                        bone: resolve(s.bonename)?,
                        center: Vec3::new(s.cx, s.cy, s.cz),
                        rotation: Vec3::new(s.rx, s.ry, s.rz),
                        axes: Vec3::new(s.sx, s.sy, s.sz),
                    },
                )?;
            }
        }
        for s in &swing.capsules {
            if should_bind_collider(s.name, &[s.start_bonename, s.end_bonename]) {
                add(
                    s.name,
                    LocalShape::Capsule {
                        start: resolve(s.start_bonename)?,
                        end: resolve(s.end_bonename)?,
                        start_offset: Vec3::new(
                            s.start_offset_x,
                            s.start_offset_y,
                            s.start_offset_z,
                        ),
                        end_offset: Vec3::new(s.end_offset_x, s.end_offset_y, s.end_offset_z),
                        start_radius: s.start_radius,
                        end_radius: s.end_radius,
                    },
                )?;
            }
        }
        for s in &swing.planes {
            if should_bind_collider(s.name, &[s.bonename]) {
                add(
                    s.name,
                    LocalShape::Plane {
                        bone: resolve(s.bonename)?,
                        normal: Vec3::new(s.nx, s.ny, s.nz),
                        distance: s.distance,
                    },
                )?;
            }
        }
        for name in &used {
            if !names.contains_key(name) && !skipped_colliders.contains(name) {
                return Err(format!("Unresolved collider {name}"));
            }
        }
        let mut poses = Vec::new();
        let mut bodies = Vec::new();
        let mut particles = Vec::new();
        let mut chains = Vec::new();
        let mut bone_hashes = Vec::new();
        let mut runtime = HashMap::new();
        let mut end_markers = Vec::new();
        let mut bone_walls: Vec<Walls> = Vec::new();
        let mut rest: Option<Vec<Mat4>> = None;
        for (c, indices) in bound_chains {
            if indices.len() != c.params.len() {
                return Err(format!(
                    "Swing chain {} has {} bones and {} parameter records",
                    c.name,
                    indices.len(),
                    c.params.len()
                ));
            }
            let mut chain = Vec::new();
            for (&model_index, param) in indices.iter().zip(&c.params) {
                if runtime.contains_key(&model_index) {
                    return Err(format!(
                        "Bone {} belongs to multiple swing chains",
                        skel.bones[model_index].name
                    ));
                }
                let children: Vec<_> = skel
                    .bones
                    .iter()
                    .enumerate()
                    .filter(|(_, b)| b.parent_index == Some(model_index))
                    .map(|(i, _)| i)
                    .collect();
                let child = *children.first().ok_or_else(|| {
                    format!(
                        "Bone {} has no tail/end marker",
                        skel.bones[model_index].name
                    )
                })?;
                if children.len() != 1 {
                    return Err(format!(
                        "Bone {} has an ambiguous tail",
                        skel.bones[model_index].name
                    ));
                }
                let local = skel.bones[model_index].transform;
                let tail = skel.bones[child].transform.w_axis.truncate();
                let rotation = super::basis_rotation(local);
                let translation = local.w_axis.truncate();
                let index = bodies.len();
                runtime.insert(model_index, index);
                chain.push(index);
                poses.push(Pose {
                    model_index,
                    local_translation: translation,
                    local_rotation: rotation,
                });
                bone_hashes.push(Hash40::new(&skel.bones[model_index].name.to_lowercase()));
                let tip = binding::point(worlds[model_index], tail);
                let mut mask = param
                    .collisions
                    .iter()
                    .filter_map(|name| names.get(name))
                    .fold(0, |mask, &bit| mask | bit);
                // The loader replaces the colliders of an isskirt chain with walls
                // and leaves the bone's collider mask empty.
                bone_walls.push(if c.isskirt != 0 {
                    let rest = rest.get_or_insert_with(|| walls::rest_worlds(skel));
                    let used = param.collisions.iter().filter_map(|name| {
                        colliders
                            .iter()
                            .find(|collider| collider.name == *name)
                            .map(|collider| &collider.shape)
                    });
                    mask = 0;
                    walls::build(rest, binding::point(rest[model_index], tail), used)
                } else {
                    Walls::default()
                });
                let flags = if c.curverotatex == 0 { 1 << 12 } else { 0 };
                bodies.push(Body {
                    root: worlds[model_index].w_axis.truncate(),
                    tip,
                    parent: chain.iter().rev().nth(1).copied(),
                    root_radius: param.collisionsizeroot,
                    tip_radius: param.collisionsizetip,
                    scale: 1.,
                    flags,
                    mask,
                    contact: false,
                    links: [None, None],
                    collision_tip: tip,
                    connection_tip: tip,
                });
                particles.push(Particle {
                    velocity: Vec3::ZERO,
                    previous_tip: tip,
                    stored_length: tail.length(),
                    local_rotation: Quat::IDENTITY,
                    redirect_wind: false,
                    gravity_multiplier: Vec3::new(
                        1.,
                        if param.localgravity == 0. {
                            1.
                        } else {
                            param.localgravity
                        },
                        1.,
                    ),
                    child_response: param.unk,
                    local_tail: tail,
                    air_resistance: param.airresistance,
                    water_resistance: param.waterresistance,
                    fall_speed_scale: param.fallspeedscale,
                    wind_affect: param.windaffect,
                    goal_strength: param.goalstrength,
                    friction: param.frictionrate,
                    additional_velocity: Vec3::ZERO,
                    limits: AngularLimits {
                        min_z: param.minanglez.to_radians(),
                        max_z: param.maxanglez.to_radians(),
                        min_y: param.minangley.to_radians(),
                        max_y: param.maxangley.to_radians(),
                        resistance_z: 0.,
                        resistance_y: 0.,
                    },
                    pose_weight: PoseWeight {
                        steady: 1.,
                        final_weight: 1.,
                        fade_in: 0.,
                        fade_out: 0.,
                        initial: 0.,
                    },
                    ground_hit: param.groundhit != 0,
                    ground_radius: param.collisionsizetip,
                });
                if model_index == *indices.last().unwrap() {
                    end_markers.push((index, child));
                }
            }
            let parent_model_index = skel.bones[indices[0]].parent_index.map(|i| i as usize);
            let rotate_order = match c.rotateorder {
                RotateOrder::I8(v) => u8::from(v != 0),
                RotateOrder::I32(v) => u8::from(v != 0),
            };
            chains.push(Chain {
                bones: chain,
                parent_model_index,
                end_marker: Some(end_markers.last().unwrap().1),
                scale: 1.,
                // Native loader 0x36c2e34..0x36c2f14 classifies the first bone name.
                suppress_root_motion: ["Skirt", "skirt"]
                    .iter()
                    .any(|s| skel.bones[indices[0]].name.contains(s)),
                rotate_order,
                alternate_aim: false,
                // Explicit character-specific loader case 0x36ba204..0x36ba228.
                alternate_mode: indices.len() == 1 && skel.bones[indices[0]].name == "S_P3_Cakram1",
            });
        }
        let mut connections = Vec::new();
        for (i, c) in swing.connections.iter().flatten().enumerate() {
            // Mods can retain connections for bones removed from the costume.
            // Omit only the unusable connection; do not invent an endpoint or
            // prevent the remaining chains from simulating.
            if missing_bone(&[c.start_bonename, c.end_bonename]).is_some() {
                warnings.push(format!(
                    "connections[{i}] skipped: endpoint bone is missing from this skeleton"
                ));
                continue;
            }
            let start_model = resolve(c.start_bonename)?;
            let end_model = resolve(c.end_bonename)?;
            let (Some(&start), Some(&end)) = (runtime.get(&start_model), runtime.get(&end_model))
            else {
                warnings.push(format!(
                    "connections[{i}] skipped: endpoint is outside the swing chains"
                ));
                continue;
            };
            let free_slots =
                |body: usize| bodies[body].links.iter().filter(|v| v.is_none()).count();
            if free_slots(start) < if start == end { 2 } else { 1 } || free_slots(end) == 0 {
                warnings.push(format!(
                    "connections[{i}] skipped: endpoint exceeds the two-connection limit"
                ));
                continue;
            }
            let index = connections.len();
            for (body, end) in [(start, 0), (end, 1)] {
                let slot = bodies[body]
                    .links
                    .iter_mut()
                    .find(|v| v.is_none())
                    .ok_or_else(|| {
                        "A native swing bone supports at most two connections".to_owned()
                    })?;
                *slot = Some(Endpoint {
                    connection: index,
                    end,
                });
            }
            connections.push(Connection {
                start,
                end,
                root_radius: c.radius,
                tip_radius: c.radius,
                length: c.length,
                mask: bodies[start].mask | bodies[end].mask,
                targets: [bodies[start].tip, bodies[end].tip],
            });
        }
        let groups = groups(&chains, &bodies, &connections);
        Ok(Self {
            warnings,
            state: State {
                bodies,
                particles,
                chains,
                groups,
                connections,
                history: TimestepHistory::default(),
                previous_model_translation: worlds
                    .first()
                    .copied()
                    .unwrap_or(Mat4::IDENTITY)
                    .w_axis
                    .truncate(),
                first_gravity: true,
            },
            poses,
            colliders,
            unassigned_colliders,
            walls: bone_walls,
            bone_hashes,
            end_markers,
        })
    }

    pub fn apply_blend(
        &mut self,
        data: &prc::ParamStruct,
        motion: Hash40,
    ) -> Result<(), super::blend::SelectionError> {
        let selected = super::blend::select(data, motion)?;
        for (i, &name) in self.bone_hashes.iter().enumerate() {
            if let Some(entry) = selected.bone(name) {
                super::blend::apply(
                    entry,
                    &mut self.state.particles[i].pose_weight,
                    &mut self.state.bodies[i].flags,
                    true,
                );
            }
        }
        Ok(())
    }

    pub fn world_colliders(&self, worlds: &[Mat4]) -> Vec<(Hash40, Shape)> {
        self.colliders
            .iter()
            .chain(&self.unassigned_colliders)
            .map(|c| (c.name, c.world(worlds).shape))
            .collect()
    }
}
