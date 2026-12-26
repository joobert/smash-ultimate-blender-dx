//! Plays animations through the solver and judges the result: how deep the cloth
//! goes into the body or through the cloth under it, and how much it trembles.
use super::{
    body::{Body, Fit, PartPose, Skin},
    layers::{Layer, LayerPose},
    plan::Group,
    rig::Rig,
    scene::{Clip, Frame, SETTLE, Slim},
    setup::carriers,
};
use crate::swing::native::{
    basis_rotation, binding, contacts::Shape, ground::GroundLine, model::Model, solver,
};
use crate::swing::prc::SwingPrc;
use glam::{Mat4, Vec3};
use ssbh_data::skel_data::SkelData;
use std::collections::BTreeMap;

/// Points per bone that stand for the cloth.
const SAMPLES_PER_BONE: usize = 28;

/// A point of the cloth mesh.
struct Sample {
    weights: [(usize, f32); 4],
    local: [Vec3; 4],
    /// Depth in every body part that the model already has in the rest pose.
    allowed: Vec<f32>,
    /// The same for the cloth under it.
    allowed_layer: f32,
    chain: usize,
    bone: usize,
    /// Order in which the samples of a bone were picked. The first ones already
    /// cover the bone evenly.
    rank: usize,
}

pub struct Cloth {
    samples: Vec<Sample>,
    /// Places where the cloth can tear, if it is a sheet.
    edges: Vec<Edge>,
}

/// An edge of the mesh whose ends follow different bones.
struct Edge {
    ends: [Sample; 2],
    length: f32,
    chain: usize,
    rank: usize,
}

const EDGES_PER_BONE: usize = 8;
/// Vanilla cloth stretches this much without looking torn.
const STRETCH: f32 = 1.3;

impl Sample {
    fn position(&self, worlds: &[Mat4]) -> Vec3 {
        skinned(&self.weights, &self.local, worlds)
    }
}

impl Cloth {
    pub fn new(rig: &Rig, skin: &Skin, body: &Body, group: &Group) -> Self {
        let carrier = carriers(rig, &group.chains);
        let mut lists: Vec<Vec<Vec<(Vec3, [(usize, f32); 4])>>> = group
            .chains
            .iter()
            .map(|bones| vec![Vec::new(); bones.len()])
            .collect();
        let mut consider = |position: Vec3, weights: [(usize, f32); 4]| {
            let mut share = 0.0;
            let mut best: Option<(f32, usize, usize)> = None;
            for &(bone, weight) in &weights {
                if weight <= 0.0 {
                    continue;
                }
                let Some((chain, index, _)) = carrier[bone] else {
                    continue;
                };
                share += weight;
                if best.is_none_or(|b| weight > b.0) {
                    best = Some((weight, chain, index));
                }
            }
            if share >= 0.4
                && let Some((_, chain, index)) = best
            {
                let weights = weights.map(|(bone, weight)| {
                    (carrier[bone].map_or(bone, |(_, _, bone)| bone), weight)
                });
                lists[chain][index].push((position, weights));
            }
        };
        for triangle in &skin.triangles {
            let corners = triangle.map(|i| skin.positions[i as usize]);
            let weights = triangle.map(|i| skin.weights[i as usize]);
            for (corner, weight) in corners.iter().zip(weights) {
                consider(*corner, weight);
            }
            // The middle of a triangle can clip while its corners are clear.
            let mut merged: Vec<(usize, f32)> = Vec::new();
            for &(bone, weight) in weights.iter().flatten() {
                match merged.iter_mut().find(|m| m.0 == bone) {
                    Some(m) => m.1 += weight / 3.0,
                    None => merged.push((bone, weight / 3.0)),
                }
            }
            merged.sort_by(|a, b| b.1.total_cmp(&a.1));
            merged.truncate(4);
            let sum: f32 = merged.iter().map(|m| m.1).sum();
            if sum > 0.0 {
                let mut four = [(0, 0.0); 4];
                for (slot, (bone, weight)) in four.iter_mut().zip(merged) {
                    *slot = (bone, weight / sum);
                }
                consider(corners.iter().sum::<Vec3>() / 3.0, four);
            }
        }
        let rest = body.pose(&rig.rest, |bone| bone);
        let mut samples = Vec::new();
        for (chain, bones) in lists.into_iter().enumerate() {
            for (bone, points) in bones.into_iter().enumerate() {
                for (rank, i) in spread(&points, SAMPLES_PER_BONE).into_iter().enumerate() {
                    let (position, weights) = points[i];
                    let allowed = body
                        .parts
                        .iter()
                        .zip(&rest)
                        .map(|(part, pose)| part.depth(pose.inverse.transform_point3(position)))
                        .collect();
                    samples.push(Sample {
                        weights,
                        local: weights
                            .map(|(bone, _)| rig.inverse_rest[bone].transform_point3(position)),
                        allowed,
                        allowed_layer: 0.0,
                        chain,
                        bone,
                        rank,
                    });
                }
            }
        }
        samples.sort_by_key(|s| s.rank);
        let edges = if group.kind.is_sheet() {
            edges(rig, skin, group, &carrier)
        } else {
            Vec::new()
        };
        Self { samples, edges }
    }

    /// Notes how deep the samples already are in the cloth under them. For the full
    /// skeleton, before [Self::slim].
    pub fn rest_on(&mut self, rig: &Rig, layer: &Layer) {
        let pose = layer.pose(&rig.rest);
        for sample in &mut self.samples {
            let height = layer.height(&pose, sample.position(&rig.rest));
            sample.allowed_layer = height.map_or(0.0, |(height, _)| (-height).max(0.0));
        }
    }

    /// The samples in the rest pose of the full skeleton.
    pub fn at_rest<'a>(&'a self, rest: &'a [Mat4]) -> impl Iterator<Item = Vec3> + 'a {
        self.samples.iter().map(|s| s.position(rest))
    }

    /// Every bone the samples follow.
    pub fn bones(&self) -> impl Iterator<Item = usize> + '_ {
        let ends = self.edges.iter().flat_map(|e| &e.ends);
        self.samples
            .iter()
            .chain(ends)
            .flat_map(|s| s.weights.iter().filter(|w| w.1 > 0.0).map(|w| w.0))
    }

    /// Switches the samples to the bones of a slim skeleton.
    pub fn slim(&mut self, slim: &Slim) {
        let ends = self.edges.iter_mut().flat_map(|e| &mut e.ends);
        for sample in self.samples.iter_mut().chain(ends) {
            for weight in &mut sample.weights {
                weight.0 = slim.index[weight.0];
            }
        }
    }

    pub fn is_empty(&self) -> bool {
        self.samples.is_empty()
    }
}

/// Edges between parts of the cloth that can move apart, evenly spread over every bone.
fn edges(
    rig: &Rig,
    skin: &Skin,
    group: &Group,
    carrier: &[Option<(usize, usize, usize)>],
) -> Vec<Edge> {
    type Ends = [(Vec3, [(usize, f32); 4]); 2];
    let mut lists: BTreeMap<(usize, usize), Vec<(Vec3, Ends)>> = BTreeMap::new();
    let mut known = std::collections::HashSet::new();
    for triangle in &skin.triangles {
        for (a, b) in [(0, 1), (1, 2), (2, 0)] {
            let ends = [triangle[a], triangle[b]].map(|i| i as usize);
            if !known.insert((ends[0].min(ends[1]), ends[0].max(ends[1]))) {
                continue;
            }
            let ends = ends.map(|i| (skin.positions[i], skin.weights[i]));
            if ends[0].0.distance(ends[1].0) < rig.height * 0.004 {
                continue;
            }
            let share = |end: usize, bone: usize| {
                let weights = ends[end].1.iter().filter(|w| w.0 == bone);
                weights.map(|w| w.1).sum::<f32>()
            };
            let bones = ends.iter().flat_map(|e| e.1).map(|w| w.0);
            let bones: std::collections::BTreeSet<usize> = bones.collect();
            let apart: f32 = bones
                .iter()
                .map(|&b| (share(0, b) - share(1, b)).abs())
                .sum();
            let own = bones
                .iter()
                .filter_map(|&b| Some((carrier[b]?, share(0, b) + share(1, b))))
                .max_by(|a, b| a.1.total_cmp(&b.1));
            if let Some(((chain, index, _), weight)) = own
                && weight >= 0.5
                && apart > 0.1
            {
                let list = lists.entry((chain, index)).or_default();
                list.push(((ends[0].0 + ends[1].0) * 0.5, ends));
            }
        }
    }
    let mut edges = Vec::new();
    for ((chain, bone), list) in lists {
        for (rank, i) in spread(&list, EDGES_PER_BONE).into_iter().enumerate() {
            let ends = list[i].1;
            edges.push(Edge {
                length: ends[0].0.distance(ends[1].0),
                chain,
                rank,
                ends: ends.map(|(position, weights)| {
                    let weights =
                        weights.map(|(bone, weight)| (carrier[bone].map_or(bone, |c| c.2), weight));
                    Sample {
                        weights,
                        local: weights
                            .map(|(bone, _)| rig.inverse_rest[bone].transform_point3(position)),
                        allowed: Vec::new(),
                        allowed_layer: 0.0,
                        chain,
                        bone,
                        rank,
                    }
                }),
            });
        }
    }
    debug_assert!(edges.iter().all(|e| e.chain < group.chains.len()));
    edges.sort_by_key(|e| e.rank);
    edges
}

/// Body points that a sheet of cloth covers in the rest pose, and the sheet. A leg that
/// went all the way through a skirt is not inside the cloth any more, but on the wrong
/// side of it.
pub struct Cover {
    points: Vec<Covered>,
    pub layer: Layer,
}

struct Covered {
    weights: [(usize, f32); 4],
    local: [Vec3; 4],
    part: usize,
    rank: usize,
    /// The bone the point follows the most and the direction away from the body there.
    out: (usize, Vec3),
    /// The chain that covers it.
    chain: usize,
}

const COVERED_PER_PART: usize = 30;

impl Cover {
    pub fn new(rig: &Rig, skin: &Skin, body: &Body, moving: &[bool], layer: Layer) -> Self {
        let pose = layer.pose(&rig.rest);
        let mut lists = vec![Vec::new(); body.parts.len()];
        for (&position, &weights) in skin.positions.iter().zip(&skin.weights) {
            let used = || weights.iter().filter(|w| w.1 > 0.0);
            if used().any(|w| moving[w.0]) {
                continue;
            }
            let part = used()
                .max_by(|a, b| a.1.total_cmp(&b.1))
                .and_then(|w| Body::owner(rig, w.0))
                .and_then(|bone| body.parts.iter().position(|p| p.bone == bone));
            if let Some(part) = part
                && let Some((height, strip)) = layer.height(&pose, position)
                && height < 0.0
            {
                lists[part].push((position, (weights, layer.strips[strip].place.0)));
            }
        }
        let mut points = Vec::new();
        for (part, list) in lists.iter().enumerate().filter(|l| !l.1.is_empty()) {
            for (rank, i) in spread(list, COVERED_PER_PART).into_iter().enumerate() {
                let (position, (weights, chain)) = list[i];
                let bone = weights.iter().max_by(|a, b| a.1.total_cmp(&b.1));
                let bone = bone.map_or(0, |w| w.0);
                let away = body.parts[part].away(rig, position);
                points.push(Covered {
                    out: (bone, rig.inverse_rest[bone].transform_vector3(away)),
                    chain,
                    weights,
                    local: weights
                        .map(|(bone, _)| rig.inverse_rest[bone].transform_point3(position)),
                    part,
                    rank,
                });
            }
        }
        points.sort_by_key(|p| p.rank);
        Self { points, layer }
    }

    /// Every bone that the points and the sheet follow.
    pub fn bones(&self) -> impl Iterator<Item = usize> + '_ {
        let points = self.points.iter().flat_map(|p| &p.weights);
        let points = points.filter(|w| w.1 > 0.0).map(|w| w.0);
        points.chain(self.layer.bones())
    }

    pub fn slim(&mut self, slim: &Slim) {
        for weight in self.points.iter_mut().flat_map(|p| &mut p.weights) {
            weight.0 = slim.index[weight.0];
        }
        for point in &mut self.points {
            point.out.0 = slim.index[point.out.0];
        }
        self.layer.slim(slim);
    }
}

fn skinned(weights: &[(usize, f32); 4], local: &[Vec3; 4], worlds: &[Mat4]) -> Vec3 {
    weights
        .iter()
        .zip(local)
        .filter(|(w, _)| w.1 > 0.0)
        .map(|(&(bone, weight), &local)| worlds[bone].transform_point3(local) * weight)
        .sum()
}

/// Picks points that cover a cloud evenly: each new one is the farthest from the rest.
pub fn spread<T>(points: &[(Vec3, T)], count: usize) -> Vec<usize> {
    if points.len() <= count {
        return (0..points.len()).collect();
    }
    let center = points.iter().map(|p| p.0).sum::<Vec3>() / points.len() as f32;
    let mut distance: Vec<f32> = points.iter().map(|p| -p.0.distance(center)).collect();
    let farthest = |d: &[f32]| (0..d.len()).max_by(|&a, &b| d[a].total_cmp(&d[b])).unwrap();
    // Start with the most central point.
    let mut picked = vec![farthest(&distance)];
    distance.fill(f32::MAX);
    while picked.len() < count {
        let last = points[*picked.last().unwrap()].0;
        for (d, p) in distance.iter_mut().zip(points) {
            *d = d.min(p.0.distance_squared(last));
        }
        picked.push(farthest(&distance));
    }
    picked
}

/// The deepest place of a clip.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Worst {
    /// Depth in head heights.
    pub depth: f32,
    /// Animation frame, before looping.
    pub frame: usize,
    pub part: usize,
    pub chain: usize,
    pub bone: usize,
}

/// How one chain did in a clip.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct ChainScore {
    /// Depth of the cloth in the body, averaged over the points and frames, in
    /// hundredths of a head height.
    pub clipping: f32,
    /// Share of points that are visibly inside the body.
    pub inside: f32,
    /// Sudden back and forth movement.
    pub trembling: f32,
    /// Mean angle between the cloth and the animated pose, in radians.
    pub sway: f32,
    /// How much the cloth stands up against gravity while the fighter is calm.
    pub lift: f32,
    /// How far the cloth points up (1) or down (-1).
    pub rise: f32,
    /// Share of the body under the cloth that can be seen from around the fighter.
    pub bare: f32,
    /// How far the cloth is stretched over what looks whole.
    pub torn: f32,
}

/// Cost of a body that is not covered any more, and of cloth that is pulled apart.
const BARE: f32 = 2.0;
const TORN: f32 = 3.0;

impl ChainScore {
    pub fn cost(&self) -> f32 {
        self.clipping + self.trembling * 0.5 + self.lift * 4.0 + self.bare * BARE + self.torn * TORN
    }
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct Score {
    pub chains: Vec<ChainScore>,
    pub worst: Worst,
    /// Clipping per chain bone and body part.
    pub contacts: Vec<((usize, usize, usize), f32)>,
}

impl Score {
    /// Mean of all chains.
    pub fn total(&self) -> ChainScore {
        let count = self.chains.len().max(1) as f32;
        let mean = |f: fn(&ChainScore) -> f32| self.chains.iter().map(f).sum::<f32>() / count;
        ChainScore {
            clipping: mean(|c| c.clipping),
            inside: mean(|c| c.inside),
            trembling: mean(|c| c.trembling),
            sway: mean(|c| c.sway),
            lift: mean(|c| c.lift),
            rise: mean(|c| c.rise),
            bare: mean(|c| c.bare),
            torn: mean(|c| c.torn),
        }
    }
}

#[derive(Clone, Copy)]
pub struct Trial<'a> {
    pub rig: &'a Rig,
    pub slim: &'a Slim,
    pub body: &'a Body,
    /// The cloth under this one. The clips already move it.
    pub layer: Option<&'a Layer>,
    pub cloth: &'a Cloth,
    pub cover: Option<&'a Cover>,
    pub group: &'a Group,
}

/// Things to collide with are numbered: first the body parts, then the strips of the
/// cloth under this one.
impl<'a> Trial<'a> {
    pub fn part_count(&self) -> usize {
        self.body.parts.len() + self.layer.map_or(0, |l| l.strips.len())
    }

    /// Whether the part is other cloth.
    pub fn is_cloth(&self, part: usize) -> bool {
        part >= self.body.parts.len()
    }

    pub fn part_bone(&self, part: usize) -> usize {
        match self.layer {
            Some(layer) if self.is_cloth(part) => layer.strips[part - self.body.parts.len()].bone,
            _ => self.body.parts[part].bone,
        }
    }

    pub fn fit(&self, part: usize) -> Fit {
        match self.layer {
            Some(layer) if self.is_cloth(part) => layer.strips[part - self.body.parts.len()].fit,
            _ => self.body.parts[part].fit(self.rig),
        }
    }

    fn place(&self, worlds: &[Mat4]) -> Obstacles {
        Obstacles {
            parts: self.body.pose(worlds, |bone| self.slim.index[bone]),
            under: self.layer.map(|layer| layer.pose(worlds)),
            covered: self.cover.map_or(Vec::new(), |cover| {
                let points = cover.points.iter();
                let out = |p: &Covered| worlds[p.out.0].transform_vector3(p.out.1);
                points
                    .map(|p| (skinned(&p.weights, &p.local, worlds), out(p)))
                    .collect()
            }),
        }
    }

    /// The obstacles in every frame that counts, for clips that are played many times.
    pub fn obstacles(&self, clip: &Clip) -> Vec<Obstacles> {
        let frames = clip.frames.iter().skip(SETTLE);
        frames.map(|frame| self.place(&frame.worlds)).collect()
    }

    /// Plays one clip. With `contacts` it also notes which bone met which body part.
    /// A quick run judges every third frame at fewer points. The physics always runs
    /// in full.
    pub fn run(
        &self,
        swing: Option<&SwingPrc>,
        clip: &Clip,
        contacts: bool,
        quick: bool,
        obstacles: Option<&[Obstacles]>,
    ) -> Result<Score, String> {
        let mut simulation = Simulation::new(swing, &self.slim.skel, clip)?;
        let mut judge = Judge::new(*self, contacts, quick);
        for (tick, frame) in clip.frames.iter().enumerate() {
            let solved = simulation.step(tick, frame)?;
            let known = obstacles.and_then(|o| o.get(tick.checked_sub(SETTLE)?));
            judge.step(tick, frame, &solved, known);
        }
        Ok(judge.finish())
    }
}

/// Everything the cloth can hit in one frame. The cloth itself does not move it.
pub struct Obstacles {
    parts: Vec<PartPose>,
    under: Option<LayerPose>,
    /// The points of [Cover] and the directions away from the body.
    covered: Vec<(Vec3, Vec3)>,
}

/// The physics of one clip.
pub struct Simulation<'a> {
    skel: &'a SkelData,
    model: Option<Model>,
    environment: Vec<[Shape; 2]>,
    ground: Vec<Vec<GroundLine>>,
    wind: Vec<Vec3>,
}

impl<'a> Simulation<'a> {
    pub fn new(swing: Option<&SwingPrc>, skel: &'a SkelData, clip: &Clip) -> Result<Self, String> {
        let model = match swing {
            Some(swing) => Some(Model::bind(swing, skel, &clip.frames[0].worlds)?),
            None => None,
        }
        .filter(|m| !m.state.chains.is_empty());
        let count = model.as_ref().map_or(0, |m| m.state.bodies.len());
        let chains = model.as_ref().map_or(0, |m| m.state.chains.len());
        Ok(Self {
            skel,
            model,
            environment: vec![[Shape::Inactive; 2]; count],
            ground: vec![Vec::new(); count],
            wind: vec![Vec3::ZERO; chains],
        })
    }

    pub fn step(&mut self, tick: usize, frame: &Frame) -> Result<Vec<Mat4>, String> {
        let animated = &frame.worlds;
        let Some(model) = &mut self.model else {
            return Ok(animated.clone());
        };
        for pose in &mut model.poses {
            let parent = self.skel.bones[pose.model_index]
                .parent_index
                .map_or(Mat4::IDENTITY, |i| animated[i]);
            let local = parent.inverse() * animated[pose.model_index];
            pose.local_translation = local.w_axis.truncate();
            pose.local_rotation = basis_rotation(local);
        }
        model
            .state
            .advance(&solver::Frame {
                animated_worlds: animated,
                poses: &model.poses,
                colliders: &[],
                collider_bindings: Some(&model.colliders),
                environment: &self.environment,
                walls: &model.walls,
                ground: &self.ground,
                wind: &self.wind,
                seconds: 1.0 / 60.0,
                gravity: Vec3::new(0.0, -98.0, 0.0),
                acceleration_scale: 10.0,
                terminal_rate: 0.0,
                motion: frame.motion,
                pose_time: tick as f32,
                pose_duration: 1e6,
            })
            .map_err(|e| format!("{e:?}"))
    }
}

/// Follows the end of one bone.
struct Tip {
    chain: usize,
    bone: usize,
    body: usize,
    local: Vec3,
    last: Vec3,
    speed: Vec3,
}

/// Watches the cloth of one group during a clip.
pub struct Judge<'a> {
    trial: Trial<'a>,
    samples: &'a [Sample],
    stride: usize,
    /// How many of the points of [Cover] count.
    covered: usize,
    /// Samples per chain.
    points: Vec<f32>,
    edges: &'a [Edge],
    /// Edges per chain.
    lengths: Vec<f32>,
    tips: Vec<Tip>,
    deepest: Vec<f32>,
    score: Score,
    contacts: Option<BTreeMap<(usize, usize, usize), f32>>,
    judged: usize,
    played: usize,
}

impl<'a> Judge<'a> {
    pub fn new(trial: Trial<'a>, contacts: bool, quick: bool) -> Self {
        let (stride, ranks) = if quick {
            (3, SAMPLES_PER_BONE * 2 / 5)
        } else {
            (1, SAMPLES_PER_BONE)
        };
        let covered = trial.cover.map_or(0, |cover| {
            let most = COVERED_PER_PART * ranks / SAMPLES_PER_BONE;
            cover.points.partition_point(|p| p.rank < most)
        });
        let samples = &trial.cloth.samples;
        let samples = &samples[..samples.partition_point(|s| s.rank < ranks)];
        let edges = &trial.cloth.edges;
        let most = (EDGES_PER_BONE * ranks).div_ceil(SAMPLES_PER_BONE);
        let edges = &edges[..edges.partition_point(|e| e.rank < most)];
        let chains = &trial.group.chains;
        let mut lengths = vec![0.0f32; chains.len()];
        for edge in edges {
            lengths[edge.chain] += 1.0;
        }
        let mut points = vec![0.0f32; chains.len()];
        for sample in samples {
            points[sample.chain] += 1.0;
        }
        let mut tips = Vec::new();
        for (chain, bones) in chains.iter().enumerate() {
            for &bone in bones {
                tips.extend(trial.rig.tail(bone).map(|tail| Tip {
                    chain,
                    bone: trial.slim.index[bone],
                    body: trial.slim.index[trial.rig.body[bone]],
                    local: trial.rig.inverse_rest[bone].transform_point3(tail),
                    last: Vec3::ZERO,
                    speed: Vec3::ZERO,
                }));
            }
        }
        Self {
            trial,
            samples,
            stride,
            covered,
            deepest: vec![0.0; chains.len()],
            score: Score {
                chains: vec![ChainScore::default(); chains.len()],
                ..Default::default()
            },
            points,
            edges,
            lengths,
            tips,
            contacts: contacts.then(BTreeMap::new),
            judged: 0,
            played: 0,
        }
    }

    /// `obstacles` saves the time to find them again if they are known.
    pub fn step(
        &mut self,
        tick: usize,
        frame: &Frame,
        solved: &[Mat4],
        obstacles: Option<&Obstacles>,
    ) {
        let trial = &self.trial;
        let height = trial.rig.height;
        let animated = &frame.worlds;
        let score = &mut self.score;
        for tip in &mut self.tips {
            let count = trial.group.chains[tip.chain].len() as f32;
            let world = solved[tip.bone];
            let now = binding::point(animated[tip.body].inverse() * world, tip.local);
            let chain = &mut score.chains[tip.chain];
            if tick >= SETTLE {
                let posed = animated[tip.bone].x_axis.normalize_or_zero();
                let moved = world.x_axis.normalize_or_zero();
                chain.sway += moved.dot(posed).clamp(-1.0, 1.0).acos() / count;
                if frame.motion.length() < 0.5 {
                    chain.lift += (moved.y - posed.y.max(0.0) - 0.1).max(0.0) / count;
                }
                chain.rise += moved.y / count;
            }
            let speed = now - tip.last;
            if tick > SETTLE + 1 {
                let reversal = (-speed.dot(tip.speed)).max(0.0).sqrt() / height * 100.0;
                chain.trembling += (reversal - 0.15).max(0.0) / count;
            }
            tip.speed = speed;
            tip.last = now;
        }
        if tick < SETTLE {
            return;
        }
        self.played += 1;
        if !(tick - SETTLE).is_multiple_of(self.stride) {
            return;
        }
        self.judged += 1;
        // Less than this is invisible and also the error of the radial maps.
        let tolerance = height * 0.004;
        let placed;
        let Obstacles {
            parts,
            under,
            covered,
        } = match obstacles {
            Some(known) => known,
            None => {
                placed = trial.place(solved);
                &placed
            }
        };
        self.deepest.fill(0.0);
        // Body points that came out of the cloth, as a share of all of them.
        if let Some(cover) = trial.cover {
            let sheet = cover.layer.pose(solved);
            let share = self.points.len() as f32 / self.covered.max(1) as f32;
            // Looks from three sides at once, from the other three the next time.
            let turn = if self.judged.is_multiple_of(2) {
                0.0
            } else {
                0.5
            };
            let views = [0.0, 1.0, 2.0].map(|k: f32| {
                let (z, x) = ((k + turn) * std::f32::consts::TAU / 3.0).sin_cos();
                Vec3::new(x, 0.0, z)
            });
            for ((point, away), known) in covered.iter().zip(&cover.points[..self.covered]) {
                for view in views {
                    if away.dot(view) > 0.35 && !cover.layer.hides(&sheet, *point, view) {
                        score.chains[known.chain].bare += share / views.len() as f32;
                    }
                }
                let Some((out, strip)) = cover.layer.height(&sheet, *point) else {
                    continue;
                };
                let depth = (out - tolerance) / height;
                if depth <= 0.0 {
                    continue;
                }
                let (chain, bone) = cover.layer.strips[strip].place;
                score.chains[chain].clipping += (depth * 100.0).min(12.0) * share;
                self.deepest[chain] = self.deepest[chain].max(depth);
                if let Some(contacts) = &mut self.contacts {
                    *contacts.entry((chain, bone, known.part)).or_default() += depth * 100.0;
                }
                if depth > score.worst.depth {
                    score.worst = Worst {
                        depth,
                        frame: tick - SETTLE,
                        part: known.part,
                        chain,
                        bone,
                    };
                }
            }
        }
        for edge in self.edges {
            let [a, b] = [0, 1].map(|i| edge.ends[i].position(solved));
            let stretch = (a.distance(b) / edge.length - STRETCH).clamp(0.0, 3.0);
            score.chains[edge.chain].torn += stretch / self.lengths[edge.chain];
        }
        for sample in self.samples {
            let position = sample.position(solved);
            let mut depth = 0.0f32;
            let mut part = 0;
            for (i, pose) in parts.iter().enumerate() {
                if !pose.reaches(position) {
                    continue;
                }
                let local = pose.inverse.transform_point3a(position.into());
                let d = trial.body.parts[i].depth(local.into()) - sample.allowed[i];
                if d > depth {
                    depth = d;
                    part = i;
                }
            }
            if let Some((over, strip)) = under
                .as_ref()
                .zip(trial.layer)
                .and_then(|(pose, layer)| layer.height(pose, position))
            {
                let d = -over - sample.allowed_layer;
                if d > depth {
                    depth = d;
                    part = parts.len() + strip;
                }
            }
            let depth = depth - tolerance;
            if depth <= 0.0 {
                continue;
            }
            let chain = &mut score.chains[sample.chain];
            chain.inside += 1.0 / self.points[sample.chain];
            let depth = depth / height;
            chain.clipping += (depth * 100.0).min(12.0) / self.points[sample.chain];
            self.deepest[sample.chain] = self.deepest[sample.chain].max(depth);
            if let Some(contacts) = &mut self.contacts {
                *contacts
                    .entry((sample.chain, sample.bone, part))
                    .or_default() += depth * 100.0;
            }
            if depth > score.worst.depth {
                score.worst = Worst {
                    depth,
                    frame: tick - SETTLE,
                    part,
                    chain: sample.chain,
                    bone: sample.bone,
                };
            }
        }
        for (chain, deepest) in score.chains.iter_mut().zip(&self.deepest) {
            chain.clipping += (deepest * 100.0).min(12.0) * 0.03;
        }
    }

    pub fn finish(self) -> Score {
        let mut score = self.score;
        let judged = self.judged.max(1) as f32;
        let played = self.played.max(1) as f32;
        for chain in &mut score.chains {
            chain.clipping /= judged;
            chain.inside /= judged;
            chain.bare /= judged;
            chain.torn /= judged;
            chain.trembling /= played;
            chain.sway /= played;
            chain.lift /= played;
            chain.rise /= played;
        }
        let contacts = self.contacts.unwrap_or_default();
        score.contacts = contacts.into_iter().map(|(k, v)| (k, v / judged)).collect();
        score
    }
}
