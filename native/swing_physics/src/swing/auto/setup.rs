//! Finds the pieces of cloth and hair in a model and gives each its first plan.
use super::{
    body::Skin,
    plan::{BonePlan, ChainPlan, Group, LinkPlan, Options, Plan},
    reference::{self, BoneValues, Kind, Reference},
    rig::Rig,
};
use crate::swing::prc::{RotateOrder, SwingPrc};
use prc::hash40::Hash40;
use std::collections::BTreeMap;

/// One swing chain to set up: its bones from root to tip.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ChainInput {
    pub bones: Vec<usize>,
    /// None picks the kind from the bone name.
    pub kind: Option<Kind>,
    pub options: Options,
}

/// Chains of the same kind on the same part of the body move as one piece, and so do
/// sheets that the mesh joins: a cape can hang on the chest and on both shoulders.
pub fn groups(rig: &Rig, skin: &Skin, chains: &[ChainInput]) -> Vec<Group> {
    type Key = (Kind, Options, String);
    let mut keys: Vec<(usize, Key)> = Vec::new();
    for (input, chain) in chains.iter().enumerate() {
        let Some(&first) = chain.bones.first() else {
            continue;
        };
        let kind = chain
            .kind
            .unwrap_or_else(|| Kind::from_name(&rig.names[first]));
        // Both sides belong together, so that they get the same values.
        let body = &rig.names[rig.body[first]];
        let side = rig.mirror_name(body).is_some();
        let body = if side { &body[..body.len() - 1] } else { body };
        let key = if kind == Kind::Other {
            format!("{body} {}", reference::tokens(&rig.names[first]).join(" "))
        } else {
            body.to_owned()
        };
        keys.push((input, (kind, chain.options, key)));
    }
    let bones: Vec<Vec<usize>> = chains.iter().map(|c| c.bones.clone()).collect();
    for (a, b) in seams(rig, skin, &bones).into_iter().map(|s| s.0) {
        let at = |chain: usize| keys.iter().position(|k| k.0 == chain);
        let (Some(a), Some(b)) = (at(a), at(b)) else {
            continue;
        };
        let (from, to) = (keys[a].1.clone(), keys[b].1.clone());
        if (from.0, from.1) == (to.0, to.1) && from.0.is_sheet() {
            let (from, to) = (from.clone().max(to.clone()), from.min(to));
            for key in keys.iter_mut().filter(|k| k.1 == from) {
                key.1 = to.clone();
            }
        }
    }
    let mut found: BTreeMap<Key, Vec<(usize, &ChainInput)>> = BTreeMap::new();
    for (input, key) in keys {
        found.entry(key).or_default().push((input, &chains[input]));
    }
    found
        .into_iter()
        .map(|((kind, options, _), chains)| {
            let inputs = chains.iter().map(|c| c.0).collect();
            let chains: Vec<Vec<usize>> = chains.iter().map(|c| c.1.bones.clone()).collect();
            let mirror = chains
                .iter()
                .enumerate()
                .map(|(i, bones)| {
                    rig.mirror(bones[0])
                        .and_then(|other| {
                            chains
                                .iter()
                                .position(|c| c[0] == other && c.len() == bones.len())
                        })
                        .unwrap_or(i)
                })
                .collect();
            let label = if kind == Kind::Other {
                let words = reference::tokens(&rig.names[chains[0][0]]).join(" ");
                let mut letters = words.chars();
                letters
                    .next()
                    .map(|c| c.to_uppercase().chain(letters).collect())
                    .unwrap_or_else(|| kind.label().to_owned())
            } else {
                kind.label().to_owned()
            };
            Group {
                kind,
                label,
                chains,
                inputs,
                mirror,
                options,
            }
        })
        .collect()
}

/// How much cloth every two chains share. Weak seams are left out.
pub fn seams(rig: &Rig, skin: &Skin, chains: &[Vec<usize>]) -> Vec<((usize, usize), f32)> {
    let carrier = carriers(rig, chains);
    let mut seams = BTreeMap::<(usize, usize), f32>::new();
    for triangle in &skin.triangles {
        let [a, b, c] = triangle.map(|i| skin.positions[i as usize]);
        let area = (b - a).cross(c - a).length() / 6.0;
        for corner in triangle {
            let own = skin.weights[*corner as usize]
                .map(|(bone, weight)| (carrier[bone].map(|c| c.0), weight));
            for (i, a) in own.iter().enumerate() {
                for b in &own[i + 1..] {
                    if let (Some(from), Some(to)) = (a.0, b.0)
                        && from != to
                    {
                        *seams.entry((from.min(to), from.max(to))).or_default() +=
                            a.1.min(b.1) * area;
                    }
                }
            }
        }
    }
    let strongest = seams.values().copied().fold(0.0f32, f32::max);
    seams
        .into_iter()
        .filter(|s| s.1 > strongest * 0.05)
        .collect()
}

/// The chain, the index in it and the chain bone that moves each bone. Bones that hang
/// on a chain bone without being part of a chain follow it.
pub fn carriers(rig: &Rig, chains: &[Vec<usize>]) -> Vec<Option<(usize, usize, usize)>> {
    let mut carrier = vec![None; rig.names.len()];
    for (chain, bones) in chains.iter().enumerate() {
        for (index, &bone) in bones.iter().enumerate() {
            carrier[bone] = Some((chain, index, bone));
        }
    }
    for bone in 0..carrier.len() {
        let mut at = bone;
        for _ in 0..carrier.len() {
            if carrier[at].is_some() {
                carrier[bone] = carrier[at];
                break;
            }
            let Some(parent) = rig.parents[at] else { break };
            at = parent;
        }
    }
    carrier
}

/// Neighbours in the cloth. The solver allows two connections per bone, so every
/// chain keeps the two it shares the most cloth with. An open front stays open.
fn neighbours(group: &Group, seams: &[((usize, usize), f32)]) -> Vec<(usize, usize)> {
    let mut seams = seams.to_vec();
    seams.sort_by(|a, b| b.1.total_cmp(&a.1).then(a.0.cmp(&b.0)));
    let mut links = vec![0; group.chains.len()];
    let mut result = Vec::new();
    for ((a, b), _) in seams {
        if links[a] < 2 && links[b] < 2 {
            links[a] += 1;
            links[b] += 1;
            result.push((a, b));
        }
    }
    result.sort();
    result
}

/// Plans with the values of similar vanilla chains, the most typical one first, and the
/// chains they come from. They have no collisions yet.
pub fn first_plans(
    rig: &Rig,
    group: &Group,
    seams: &[((usize, usize), f32)],
    allowed: impl Fn(&Reference) -> bool,
) -> Vec<(Plan, &'static Reference)> {
    let links = if group.kind.is_sheet() {
        neighbours(group, seams)
    } else {
        Vec::new()
    };
    // One look for the whole piece: the middle chain in length stands for all.
    let mut order: Vec<usize> = (0..group.chains.len()).collect();
    let shapes: Vec<_> = group
        .chains
        .iter()
        .map(|bones| reference::shape(rig, bones, !links.is_empty()))
        .collect();
    if group.chains.is_empty() || shapes.iter().any(Option::is_none) {
        return Vec::new();
    }
    let shapes: Vec<_> = shapes.into_iter().flatten().collect();
    order.sort_by(|&a, &b| {
        shapes[a]
            .length
            .total_cmp(&shapes[b].length)
            .then(a.cmp(&b))
    });
    let middle = order[order.len() / 2];
    reference::candidates(group.kind, &shapes[middle], allowed)
        .into_iter()
        .map(|shared| (plan_like(group, shared, &links), shared))
        .collect()
}

/// A plan with the values `swing` already has for these chains, without its collisions.
pub fn current_plan(
    rig: &Rig,
    group: &Group,
    seams: &[((usize, usize), f32)],
    swing: &SwingPrc,
) -> Option<Plan> {
    let hash = |bone: usize| Hash40::new(&rig.names[bone]);
    let mut plan = Plan::default();
    for bones in &group.chains {
        let chain = swing.swingbones.iter().find(|c| {
            c.start_bonename == hash(bones[0]) && c.end_bonename == hash(bones[bones.len() - 1])
        })?;
        if chain.params.len() < bones.len() {
            return None;
        }
        plan.chains.push(ChainPlan {
            bones: bones
                .iter()
                .zip(&chain.params)
                .map(|(&bone, param)| {
                    let (y, z) = reference::facing(rig, bone);
                    BonePlan {
                        values: BoneValues::read(param, y, z),
                        shapes: 0,
                    }
                })
                .collect(),
            is_skirt: chain.isskirt != 0,
            rotate_order: match chain.rotateorder {
                RotateOrder::I8(v) => v,
                RotateOrder::I32(v) => v as i8,
            },
            curve_rotate_x: chain.curverotatex,
        });
    }
    if group.kind.is_sheet() {
        let at = |name: Hash40| {
            group.chains.iter().enumerate().find_map(|(chain, bones)| {
                let index = bones.iter().position(|&b| hash(b) == name)?;
                Some((chain, index))
            })
        };
        let (mut slack, mut radius, mut count) = (0.0, 0.0, 0.0);
        for link in swing.connections.iter().flatten() {
            if let (Some(a), Some(b)) = (at(link.start_bonename), at(link.end_bonename))
                && let Some(from) = rig.tail(group.chains[a.0][a.1])
                && let Some(to) = rig.tail(group.chains[b.0][b.1])
            {
                slack += (link.length / from.distance(to).max(1e-3)).clamp(1.0, 1.3);
                radius += link.radius;
                count += 1.0;
            }
        }
        let (slack, radius) = if count > 0.0 {
            (slack / count, radius / count)
        } else {
            (1.0, 0.0)
        };
        link(&mut plan, group, &neighbours(group, seams), slack, radius);
    }
    Some(plan)
}

/// The connections `swing` already has between these chains.
pub fn current_links(rig: &Rig, group: &Group, swing: &SwingPrc) -> Vec<LinkPlan> {
    let at = |name: Hash40| {
        group.chains.iter().enumerate().find_map(|(chain, bones)| {
            let index = bones
                .iter()
                .position(|&b| Hash40::new(&rig.names[b]) == name)?;
            Some((chain, index))
        })
    };
    let links = swing.connections.iter().flatten().filter_map(|link| {
        let ends = [at(link.start_bonename)?, at(link.end_bonename)?];
        let [from, to] = ends.map(|(chain, bone)| rig.tail(group.chains[chain][bone]));
        Some(LinkPlan {
            ends,
            slack: link.length / from?.distance(to?).max(1e-3),
            radius: link.radius,
        })
    });
    links.collect()
}

/// Connects neighbours bone by bone.
fn link(plan: &mut Plan, group: &Group, links: &[(usize, usize)], slack: f32, radius: f32) {
    for &(a, b) in links {
        let count = group.chains[a].len().min(group.chains[b].len());
        for i in 0..count {
            plan.links.push(LinkPlan {
                ends: [(a, i), (b, i)],
                slack,
                radius,
            });
        }
    }
}

fn plan_like(group: &Group, shared: &Reference, links: &[(usize, usize)]) -> Plan {
    let mut plan = Plan::default();
    for bones in &group.chains {
        let count = bones.len();
        plan.chains.push(ChainPlan {
            bones: (0..count)
                .map(|i| BonePlan {
                    values: shared.bone(i, count),
                    shapes: 0,
                })
                .collect(),
            is_skirt: false,
            rotate_order: shared.rotate_order,
            curve_rotate_x: shared.curve_rotate_x,
        });
    }
    let (slack, radius) = shared.connection.unwrap_or((1.0, 0.0));
    link(&mut plan, group, links, slack.clamp(1.0, 1.3), radius);
    plan
}
