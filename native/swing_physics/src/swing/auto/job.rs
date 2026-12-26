//! One Auto Swing run from files to finished values.
use super::{
    CANCELLED,
    body::{Body, Skin},
    layers::{self, Layer},
    plan::{Group, Options, Plan},
    reference::{Kind, Reference},
    rig::Rig,
    scene::{Clip, Slim},
    setup::{self, ChainInput},
    trial::{ChainScore, Cloth, Cover, Judge, Score, Simulation, Trial},
    tune::{self, MAX_SHAPES, Tuner, importance},
};
use crate::swing::animation::{track_drives_mesh, visibility_at};
use crate::swing::prc::{Capsule, Connection, Ellipsoid, Param, SwingBone, SwingPrc};
use glam::Mat4;
use prc::hash40::Hash40;
use rayon::prelude::*;
use ssbh_data::{
    anim_data::{GroupType, TrackValues},
    prelude::*,
};
use std::{
    collections::{HashMap, HashSet},
    path::PathBuf,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, AtomicU32, Ordering},
    },
    thread::JoinHandle,
};

pub struct Input {
    pub skel: SkelData,
    pub mesh: MeshData,
    pub hlpb: Option<HlpbData>,
    pub animations: Vec<PathBuf>,
    /// Movement that is not in a file: a name and the pose of every bone for every frame.
    pub poses: Vec<(String, Vec<Vec<Mat4>>)>,
    pub chains: Vec<ChainInput>,
    /// The swing data in use, for the comparison in the report.
    pub current: Option<SwingPrc>,
    /// Shape names that must stay free.
    pub taken: HashSet<Hash40>,
}

/// Shared with the user interface while a run is going.
#[derive(Default)]
pub struct Progress {
    pub cancel: AtomicBool,
    done: AtomicU32,
    step: Mutex<String>,
}

impl Progress {
    /// From 0 to 1.
    pub fn fraction(&self) -> f32 {
        f32::from_bits(self.done.load(Ordering::Relaxed))
    }

    pub fn step(&self) -> String {
        self.step.lock().map(|s| s.clone()).unwrap_or_default()
    }

    fn set(&self, fraction: f32) {
        self.done.store(fraction.to_bits(), Ordering::Relaxed);
    }

    fn start(&self, fraction: f32, step: String) {
        self.set(fraction);
        if let Ok(mut current) = self.step.lock() {
            *current = step;
        }
    }

    fn check(&self) -> Result<(), String> {
        if self.cancel.load(Ordering::Relaxed) {
            Err(CANCELLED.to_owned())
        } else {
            Ok(())
        }
    }
}

/// Mesh objects that the standing pose does not show, such as other expressions.
pub fn hidden_meshes(mesh: &MeshData, animations: &[PathBuf]) -> HashSet<String> {
    let name = |path: &PathBuf| {
        path.file_stem()
            .map(|n| n.to_string_lossy().to_lowercase())
            .unwrap_or_default()
    };
    let standing = animations
        .iter()
        .filter(|p| name(p).contains("wait"))
        .min_by_key(|p| (!name(p).starts_with("a00wait"), name(p)));
    let Some(anim) = standing.and_then(|p| AnimData::from_file(p).ok()) else {
        return HashSet::new();
    };
    let names: HashSet<&str> = mesh.objects.iter().map(|o| o.name.as_str()).collect();
    let mut hidden = HashSet::new();
    for node in anim
        .groups
        .iter()
        .filter(|g| g.group_type == GroupType::Visibility)
        .flat_map(|g| &g.nodes)
    {
        let Some(TrackValues::Boolean(values)) = node.tracks.first().map(|t| &t.values) else {
            continue;
        };
        if values.is_empty() || visibility_at(values, 0.0) {
            continue;
        }
        hidden.extend(
            names
                .iter()
                .filter(|mesh| track_drives_mesh(&node.name, mesh))
                .map(|mesh| mesh.to_string()),
        );
    }
    if names.iter().all(|name| hidden.contains(*name)) {
        return HashSet::new();
    }
    hidden
}

/// The pieces of cloth and hair a run would work on, to choose from before it starts.
pub fn find_groups(skel: &SkelData, mesh: &MeshData, chains: &[ChainInput]) -> Vec<Group> {
    let mut is_swing = vec![false; skel.bones.len()];
    for &bone in chains.iter().flat_map(|c| &c.bones) {
        is_swing[bone] = true;
    }
    let rig = Rig::new(skel, &is_swing);
    setup::groups(&rig, &Skin::new(mesh, &rig, |_| true), chains)
}

/// A run on its own thread.
pub struct Task {
    pub progress: Arc<Progress>,
    thread: Option<JoinHandle<Result<Output, String>>>,
}

impl Task {
    pub fn spawn(input: Input) -> Self {
        let progress = Arc::new(Progress::default());
        let shared = progress.clone();
        let thread = std::thread::spawn(move || {
            // The app stays smooth with two cores left for it.
            let cores = std::thread::available_parallelism().map_or(4, |n| n.get());
            rayon::ThreadPoolBuilder::new()
                .num_threads(cores.saturating_sub(2).max(1))
                .build()
                .map_err(|e| e.to_string())?
                .install(|| run(&input, &shared, |_| true))
        });
        Self {
            progress,
            thread: Some(thread),
        }
    }

    /// The result, once, when the run is over.
    pub fn take(&mut self) -> Option<Result<Output, String>> {
        self.thread.as_ref().filter(|t| t.is_finished())?;
        let result = self.thread.take()?.join();
        Some(result.unwrap_or_else(|_| Err("Auto Swing stopped because of an error.".into())))
    }
}

impl Drop for Task {
    fn drop(&mut self) {
        self.progress.cancel.store(true, Ordering::Relaxed);
    }
}

/// Everything a run needs to know about the model, ready to test swing data.
pub struct Prepared {
    pub rig: Rig,
    pub slim: Slim,
    pub body: Body,
    /// The groups of the run, then the ones that stay as they are.
    pub groups: Vec<Group>,
    /// How many of the groups are part of the run.
    pub own: usize,
    pub cloths: Vec<Cloth>,
    /// Which group lies on which: `(inner, outer)`.
    pub stack: Vec<(usize, usize)>,
    /// What lies under every group.
    pub layers: Vec<Option<Layer>>,
    /// What every group covers.
    pub covers: Vec<Option<Cover>>,
    /// Cloth shared by the chains of every group.
    pub seams: Vec<Vec<((usize, usize), f32)>>,
    pub clips: Vec<Clip>,
    /// How many of the clips are real animations.
    pub animations: usize,
}

impl Prepared {
    pub fn new(input: &Input, progress: &Progress) -> Result<Self, String> {
        let bones = input.skel.bones.len();
        let mut is_swing = vec![false; bones];
        for &bone in input.chains.iter().flat_map(|c| &c.bones) {
            is_swing[bone] = true;
        }
        let mut current = vec![false; bones];
        let mut others: Vec<ChainInput> = Vec::new();
        // Chains that are not part of this run are cloth too, not body.
        if let Some(swing) = &input.current {
            for chain in &swing.swingbones {
                let found = crate::swing::resolve_chain(
                    &input.skel,
                    chain.start_bonename,
                    chain.end_bonename,
                );
                let found = found.unwrap_or_default();
                for &bone in &found {
                    current[bone] = true;
                }
                let free = |c: &ChainInput| c.bones.iter().all(|b| !found.contains(b));
                if !found.is_empty() && input.chains.iter().chain(&others).all(free) {
                    others.push(ChainInput {
                        bones: found,
                        kind: None,
                        options: Options::default(),
                    });
                }
            }
        }
        let cloth_bones: Vec<bool> = is_swing
            .iter()
            .zip(&current)
            .map(|(a, b)| *a || *b)
            .collect();
        let rig = Rig::new(&input.skel, &cloth_bones);
        // The bones below a swing bone move with it.
        let mut moving = cloth_bones.clone();
        for bone in 0..bones {
            let mut at = bone;
            for _ in 0..bones {
                if cloth_bones[at] {
                    moving[bone] = true;
                    break;
                }
                let Some(parent) = rig.parents[at] else { break };
                at = parent;
            }
        }
        let hidden = hidden_meshes(&input.mesh, &input.animations);
        let skin = Skin::new(&input.mesh, &rig, |name| !hidden.contains(name));
        let body = Body::new(&rig, &skin, &moving);
        if body.parts.is_empty() {
            return Err("The model has no body mesh to test against.".into());
        }
        let mut groups = setup::groups(&rig, &skin, &input.chains);
        let own = groups.len();
        groups.extend(setup::groups(&rig, &skin, &others));
        let seams = groups
            .iter()
            .map(|g| setup::seams(&rig, &skin, &g.chains))
            .collect();
        let mut cloths: Vec<Cloth> = groups
            .par_iter()
            .map(|g| Cloth::new(&rig, &skin, &body, g))
            .collect();
        let whole = |g: &Group| g.chains.iter().flatten().all(|&b| rig.tail(b).is_some());
        let single: Vec<Option<Layer>> = groups
            .par_iter()
            .map(|g| {
                (g.kind.is_sheet() && whole(g))
                    .then(|| Layer::new(&rig, &skin, &g.chains, layers::COARSE))
                    .flatten()
            })
            .collect();
        let stack = layers::stack(&rig, &cloths, &single);
        let mut layers: Vec<Option<Layer>> = (0..groups.len())
            .map(|outer| {
                let under: Vec<Vec<usize>> = stack
                    .iter()
                    .filter(|s| s.1 == outer)
                    .flat_map(|s| groups[s.0].chains.iter().cloned())
                    .collect();
                Layer::new(&rig, &skin, &under, layers::FINE)
            })
            .collect();
        for (cloth, layer) in cloths.iter_mut().zip(&layers) {
            if let Some(layer) = layer {
                cloth.rest_on(&rig, layer);
            }
        }
        let mut covers: Vec<Option<Cover>> = single
            .into_par_iter()
            .map(|layer| Some(Cover::new(&rig, &skin, &body, &moving, layer?)))
            .collect();
        let mut wanted = vec![false; bones];
        for bone in covers.iter().flatten().flat_map(Cover::bones) {
            wanted[bone] = true;
        }
        for bone in layers.iter().flatten().flat_map(Layer::bones) {
            wanted[bone] = true;
        }
        for bone in cloths.iter().flat_map(Cloth::bones) {
            wanted[bone] = true;
        }
        for part in &body.parts {
            for bone in [Some(part.bone), part.child].into_iter().flatten() {
                wanted[bone] = true;
            }
        }
        for bone in 0..bones {
            if cloth_bones[bone] {
                wanted[bone] = true;
                wanted[rig.body[bone]] = true;
                for &child in &rig.children[bone] {
                    wanted[child] = true;
                }
            }
        }
        let slim = Slim::new(&input.skel, &rig, (0..bones).filter(|&i| wanted[i]));
        for cloth in &mut cloths {
            cloth.slim(&slim);
        }
        for layer in layers.iter_mut().flatten() {
            layer.slim(&slim);
        }
        for cover in covers.iter_mut().flatten() {
            cover.slim(&slim);
        }
        progress.check()?;
        progress.start(0.02, "Reading animations".into());
        let mut clips: Vec<Clip> = input
            .animations
            .par_iter()
            .filter_map(|path| {
                progress.check().ok()?;
                let name = path.file_stem()?.to_string_lossy().to_lowercase();
                if importance(&name) <= 0.0 {
                    return None;
                }
                let anim = AnimData::from_file(path).ok()?;
                Clip::new(&name, &anim, &input.skel, input.hlpb.as_ref(), &slim)
            })
            .collect();
        progress.check()?;
        for (name, poses) in &input.poses {
            clips.extend(Clip::from_poses(name, poses, &slim));
        }
        let animations = clips.len();
        if clips.is_empty() {
            clips = Clip::rest(&rig, &slim);
        }
        Ok(Self {
            rig,
            slim,
            body,
            groups,
            own,
            cloths,
            stack,
            layers,
            covers,
            seams,
            clips,
            animations,
        })
    }

    pub fn trial(&self, group: usize) -> Trial<'_> {
        Trial {
            rig: &self.rig,
            slim: &self.slim,
            body: &self.body,
            layer: self.layers[group].as_ref(),
            cloth: &self.cloths[group],
            cover: self.covers[group].as_ref(),
            group: &self.groups[group],
        }
    }

    /// The chains of one group from `swing`, in the order of the group, so that scores
    /// belong to the right chain.
    fn part(&self, group: usize, swing: &SwingPrc) -> Option<SwingPrc> {
        let mut part = swing.clone();
        part.swingbones = self.groups[group]
            .chains
            .iter()
            .map(|bones| {
                let hash = |bone: usize| Hash40::new(&self.rig.names[bone]);
                swing
                    .swingbones
                    .iter()
                    .find(|c| {
                        c.start_bonename == hash(bones[0])
                            && c.end_bonename == hash(bones[bones.len() - 1])
                    })
                    .cloned()
            })
            .collect::<Option<Vec<_>>>()?;
        Some(part)
    }

    /// Plays every clip with the chains of one group from `swing`.
    pub fn judge(&self, group: usize, swing: &SwingPrc) -> Option<Vec<Score>> {
        let part = self.part(group, swing)?;
        let trial = self.trial(group);
        self.clips
            .par_iter()
            .map(|clip| trial.run(Some(&part), clip, false, false, None).ok())
            .collect()
    }

    /// Plays every clip with all of `swing` at once, like the game does with the file, and
    /// judges the groups of the run. Only right before the first [Self::bake].
    pub fn judge_file(&self, swing: &SwingPrc) -> Option<Vec<Vec<Score>>> {
        let scores: Vec<Vec<Score>> = self
            .clips
            .par_iter()
            .map(|clip| {
                let mut simulation = Simulation::new(Some(swing), &self.slim.skel, clip).ok()?;
                let mut judges: Vec<Judge> = (0..self.own)
                    .map(|group| Judge::new(self.trial(group), false, false))
                    .collect();
                for (tick, frame) in clip.frames.iter().enumerate() {
                    let solved = simulation.step(tick, frame).ok()?;
                    for judge in &mut judges {
                        judge.step(tick, frame, &solved, None);
                    }
                }
                Some(judges.into_iter().map(Judge::finish).collect())
            })
            .collect::<Option<_>>()?;
        let group = |i: usize| scores.iter().map(|clip| clip[i].clone()).collect();
        Some((0..self.own).map(group).collect())
    }

    /// Makes the movement of a finished group part of the clips, for the ones on top of it.
    pub fn bake(&mut self, group: usize, swing: &SwingPrc) {
        if self.stack.iter().all(|s| s.0 != group) {
            return;
        }
        let Some(part) = self.part(group, swing) else {
            return;
        };
        let (slim, chains) = (&self.slim, &self.groups[group].chains);
        self.clips.par_iter_mut().for_each(|clip| {
            let solved = Simulation::new(Some(&part), &slim.skel, clip).and_then(|mut s| {
                let steps = clip.frames.iter().enumerate();
                steps.map(|(tick, frame)| s.step(tick, frame)).collect()
            });
            if let Ok(solved) = solved {
                clip.bake(slim, chains, solved);
            }
        });
    }

    /// The scores of all clips as one, by how much each clip counts.
    pub fn mean(&self, scores: &[Score]) -> ChainScore {
        let mut mean = ChainScore::default();
        let mut weight = 0.0;
        for (clip, score) in self.clips.iter().zip(scores) {
            let share = importance(&clip.name);
            let total = score.total();
            weight += share;
            mean.clipping += total.clipping * share;
            mean.inside += total.inside * share;
            mean.trembling += total.trembling * share;
            mean.sway += total.sway * share;
            mean.lift += total.lift * share;
            mean.rise += total.rise * share;
            mean.bare += total.bare * share;
            mean.torn += total.torn * share;
        }
        let weight = weight.max(1e-6);
        ChainScore {
            clipping: mean.clipping / weight,
            inside: mean.inside / weight,
            trembling: mean.trembling / weight,
            sway: mean.sway / weight,
            lift: mean.lift / weight,
            rise: mean.rise / weight,
            bare: mean.bare / weight,
            torn: mean.torn / weight,
        }
    }

    /// The clips with the most clipping left.
    fn worst(&self, group: usize, scores: &[Score]) -> Vec<Trouble> {
        let mut order: Vec<(f32, usize)> = scores
            .iter()
            .enumerate()
            .map(|(i, s)| (s.total().clipping * importance(&self.clips[i].name), i))
            .filter(|v| v.0 > 0.02)
            .collect();
        order.sort_by(|a, b| b.0.total_cmp(&a.0));
        order
            .into_iter()
            .take(5)
            .map(|(_, i)| {
                let worst = scores[i].worst;
                Trouble {
                    animation: self.clips[i].name.clone(),
                    frame: worst.frame % self.clips[i].length,
                    bone: self.rig.names[self.groups[group].chains[worst.chain][worst.bone]]
                        .clone(),
                    part: self.rig.names[self.trial(group).part_bone(worst.part)].clone(),
                }
            })
            .collect()
    }
}

/// A place where the cloth still goes into the body or the cloth under it.
#[derive(Clone, Debug, PartialEq)]
pub struct Trouble {
    pub animation: String,
    /// Counted from 0.
    pub frame: usize,
    pub bone: String,
    pub part: String,
}

#[derive(Clone, Debug)]
pub struct GroupReport {
    pub label: String,
    pub kind: Kind,
    pub chains: usize,
    /// Index of every chain in the input.
    pub inputs: Vec<usize>,
    /// The vanilla chain the values come from: fighter folder and bone.
    pub like: Option<(String, String)>,
    pub before: Option<ChainScore>,
    pub after: Option<ChainScore>,
    pub worst: Vec<Trouble>,
    /// Nothing clearly better than the values the chains had was found, so they
    /// were not touched.
    pub kept: bool,
    /// Why the group was left alone.
    pub skipped: Option<String>,
}

/// Whether the old values are at least about as good, without being stiff. New values have
/// to be a visible gain: somebody may have put work into the old ones. If they show more of
/// the body or pull the cloth apart more, they have to make up for it.
fn is_good(old: &ChainScore, new: &ChainScore) -> bool {
    let open = |score: &ChainScore| score.bare + score.torn;
    let share = if open(new) > open(old) * 1.15 + 0.01 {
        0.5
    } else {
        0.8
    };
    // Under about 3 degrees. Snug cloth, like Link's sleeves, moves a little more than that.
    let stiff = old.sway < (new.sway * 0.7).min(0.05);
    old.cost() * share < new.cost() + 0.005 && !stiff
}

#[derive(Clone, Debug)]
pub struct ChainOutput {
    /// Index in [Input::chains].
    pub input: usize,
    pub is_skirt: bool,
    pub rotate_order: i8,
    pub curve_rotate_x: i8,
    pub params: Vec<Param>,
}

#[derive(Clone, Debug, Default)]
pub struct Output {
    pub chains: Vec<ChainOutput>,
    pub capsules: Vec<Capsule>,
    pub ellipsoids: Vec<Ellipsoid>,
    pub connections: Vec<Connection>,
    /// Names of the shapes, to show them instead of their hashes.
    pub names: Vec<String>,
    pub groups: Vec<GroupReport>,
    /// First bones of chains that depend on each other: the first of a pair has to come
    /// before the second in the file, because the second rests on it.
    pub order: Vec<(Hash40, Hash40)>,
    /// How many animations were played. 0 when only the rest pose was there to test.
    pub animations: usize,
}

/// Shapes made by Auto Swing start with this, so that a later run can replace them.
pub const PREFIX: &str = "auto_";

/// Names for shapes: the same shape in two groups is written once.
struct Names {
    taken: HashSet<Hash40>,
    known: HashMap<String, Vec<(String, super::plan::ShapePlan)>>,
}

impl Names {
    fn get(&mut self, rig: &Rig, shape: &super::plan::ShapePlan) -> String {
        let base = format!("{PREFIX}{}", shape.name(rig));
        let list = self.known.entry(base.clone()).or_default();
        if let Some((name, _)) = list.iter().find(|(_, known)| known == shape) {
            return name.clone();
        }
        let mut name = base.clone();
        let mut number = 2;
        while self.taken.contains(&Hash40::new(&name)) {
            name = format!("{base}{number}");
            number += 1;
        }
        self.taken.insert(Hash40::new(&name));
        list.push((name.clone(), shape.clone()));
        name
    }
}

/// How many shapes the chosen chains of a file use.
fn shapes_of(swing: &SwingPrc, chosen: impl Fn(&SwingBone) -> bool) -> usize {
    let used: HashSet<Hash40> = swing
        .swingbones
        .iter()
        .filter(|c| chosen(c))
        .flat_map(|c| c.params.iter().flat_map(|p| p.collisions.iter().copied()))
        .filter(|name| name.0 != 0)
        .collect();
    used.len()
}

/// Puts the values of `current` back: a plan holds the angle limits in a simpler form.
fn keep_values(swing: &mut SwingPrc, current: &SwingPrc) {
    for chain in &mut swing.swingbones {
        let same = |c: &&SwingBone| {
            (c.start_bonename, c.end_bonename) == (chain.start_bonename, chain.end_bonename)
        };
        if let Some(old) = current.swingbones.iter().find(same) {
            for (new, old) in chain.params.iter_mut().zip(&old.params) {
                let collisions = std::mem::take(&mut new.collisions);
                *new = old.clone();
                new.collisions = collisions;
            }
        }
    }
}

pub fn run(
    input: &Input,
    progress: &Progress,
    allowed: impl Fn(&Reference) -> bool,
) -> Result<Output, String> {
    progress.start(0.0, "Reading the model".into());
    let mut prepared = Prepared::new(input, progress)?;
    let mut names = Names {
        taken: input.taken.clone(),
        known: HashMap::new(),
    };
    let mut output = Output {
        animations: prepared.animations,
        ..Default::default()
    };
    // Bigger groups take longer.
    let size = |g: &Group| 4.0 + g.chains.iter().map(Vec::len).sum::<usize>() as f32;
    let all: f32 = prepared.groups[..prepared.own].iter().map(size).sum();
    let mut done = 0.0;
    let mut original = input.current.as_ref().and_then(|c| prepared.judge_file(c));
    progress.check()?;
    // Shapes in the file after the run: first the ones of chains that are not part of it.
    let mut shapes = input.current.as_ref().map_or(0, |current| {
        let others = &prepared.groups[prepared.own..];
        let first: HashSet<Hash40> = others
            .iter()
            .flat_map(|g| &g.chains)
            .map(|c| Hash40::new(&prepared.rig.names[c[0]]))
            .collect();
        shapes_of(current, |c| first.contains(&c.start_bonename))
    });
    let mut reports: Vec<(usize, GroupReport)> = Vec::new();
    for index in layers::inside_out(&prepared.stack, prepared.groups.len()) {
        if index >= prepared.own {
            if let Some(current) = &input.current {
                prepared.bake(index, current);
            }
            continue;
        }
        let rig = &prepared.rig;
        let group = &prepared.groups[index];
        let from = 0.05 + 0.95 * done / all;
        let share = 0.95 * size(group) / all;
        done += size(group);
        progress.start(from, format!("Testing {}", group.label));
        let mut report = GroupReport {
            label: group.label.clone(),
            kind: group.kind,
            chains: group.chains.len(),
            inputs: group.inputs.clone(),
            like: None,
            before: None,
            after: None,
            worst: Vec::new(),
            kept: false,
            skipped: None,
        };
        let bad = group
            .chains
            .iter()
            .flatten()
            .find(|&&b| rig.tail(b).is_none());
        if let Some(&bone) = bad {
            report.skipped = Some(match rig.children[bone].len() {
                0 => format!("{} has no end bone", rig.names[bone]),
                _ => format!("{} splits into several bones", rig.names[bone]),
            });
            reports.push((index, report));
            continue;
        }
        let cloth = &prepared.cloths[index];
        let mut plans: Vec<(Plan, Option<&Reference>)> =
            setup::first_plans(rig, group, &prepared.seams[index], &allowed)
                .into_iter()
                .map(|(plan, like)| (plan, Some(like)))
                .collect();
        if plans.is_empty() {
            report.skipped = Some("The bones have no length".into());
            reports.push((index, report));
            continue;
        }
        // The values it already has may be a good start too.
        let seams = &prepared.seams[index];
        let own = input.current.as_ref();
        let own = own.and_then(|swing| setup::current_plan(rig, group, seams, swing));
        if group.options.keep_physics {
            plans.clear();
        }
        plans.extend(own.map(|plan| (plan, None)));
        if plans.is_empty() {
            report.skipped = Some("The physics to keep are not complete".into());
            reports.push((index, report));
            continue;
        }
        if group.options.keep_links {
            let current = input.current.as_ref();
            let links = current.map_or(Vec::new(), |s| setup::current_links(rig, group, s));
            for (plan, _) in &mut plans {
                plan.links.clone_from(&links);
            }
        }
        let start = if cloth.is_empty() {
            0
        } else {
            let bases: Vec<Plan> = plans.iter().map(|p| p.0.clone()).collect();
            tune::choose(
                &prepared.trial(index),
                &prepared.clips,
                &bases,
                &progress.cancel,
            )?
        };
        let (plan, reference) = plans.swap_remove(start);
        report.like = reference.map(|r| (r.fighter.clone(), r.bone.clone()));
        let plan = if cloth.is_empty() {
            // Nothing to look at: the vanilla values are the best guess.
            plan
        } else {
            let step = |part: f32| progress.set(from + share * part);
            let mut tuner = Tuner::new(
                prepared.trial(index),
                &prepared.clips,
                plan,
                &progress.cancel,
                &step,
            );
            tuner.budget = MAX_SHAPES.saturating_sub(shapes);
            tuner.run()?
        };
        progress.check()?;
        let shape_names: Vec<String> = plan
            .used_shapes(rig, group)
            .into_iter()
            .map(|used| used.map(|shape| names.get(rig, shape)).unwrap_or_default())
            .collect();
        let mut swing = plan.to_swing(rig, group, |i| Hash40::new(&shape_names[i]));
        if group.options.keep_physics
            && let Some(current) = &input.current
        {
            keep_values(&mut swing, current);
        }
        if !cloth.is_empty() {
            if let Some(scores) = prepared.judge(index, &swing) {
                report.after = Some(prepared.mean(&scores));
                if prepared.animations > 0 {
                    report.worst = prepared.worst(index, &scores);
                }
            }
            report.before = original
                .as_mut()
                .map(|o| std::mem::take(&mut o[index]))
                .or_else(|| prepared.judge(index, input.current.as_ref()?))
                .map(|scores| prepared.mean(&scores));
        }
        // The old values, but with the new ones of the cloth under them. In the old file
        // they may have rested on another piece, so what they did there counts as well.
        if let (Some(after), Some(current)) = (&report.after, &input.current)
            && let Some(scores) = prepared.judge(index, current)
            && (is_good(&prepared.mean(&scores), after)
                || report.before.is_some_and(|before| is_good(&before, after)))
        {
            report.kept = true;
            report.like = None;
            report.worst = if prepared.animations > 0 {
                prepared.worst(index, &scores)
            } else {
                Vec::new()
            };
            let first: Vec<Hash40> = group
                .chains
                .iter()
                .map(|c| Hash40::new(&rig.names[c[0]]))
                .collect();
            shapes += shapes_of(current, |c| first.contains(&c.start_bonename));
            reports.push((index, report));
            prepared.bake(index, current);
            continue;
        }
        shapes += swing.capsules.len() + swing.ellipsoids.len();
        let finished = swing.clone();
        for (chain, &input) in swing.swingbones.into_iter().zip(&group.inputs) {
            output.chains.push(ChainOutput {
                input,
                is_skirt: chain.isskirt != 0,
                rotate_order: match chain.rotateorder {
                    crate::swing::prc::RotateOrder::I8(v) => v,
                    crate::swing::prc::RotateOrder::I32(v) => v as i8,
                },
                curve_rotate_x: chain.curverotatex,
                params: chain.params,
            });
        }
        for shape in swing.capsules {
            if output.capsules.iter().all(|s| s.name != shape.name) {
                output.capsules.push(shape);
            }
        }
        for shape in swing.ellipsoids {
            if output.ellipsoids.iter().all(|s| s.name != shape.name) {
                output.ellipsoids.push(shape);
            }
        }
        output
            .connections
            .extend(swing.connections.into_iter().flatten());
        for name in shape_names {
            if !name.is_empty() && !output.names.contains(&name) {
                output.names.push(name);
            }
        }
        reports.push((index, report));
        prepared.bake(index, &finished);
    }
    reports.sort_by_key(|r| r.0);
    output.groups = reports.into_iter().map(|r| r.1).collect();
    let place = |group: usize| {
        let first = Hash40::new(&prepared.rig.names[prepared.groups[group].chains[0][0]]);
        let chains = input.current.iter().flat_map(|swing| &swing.swingbones);
        chains
            .map(|c| c.start_bonename)
            .position(|name| name == first)
    };
    for &(inner, outer) in &prepared.stack {
        // The pieces in front of it change how connected cloth moves, because the game
        // solves all connections once for each piece. Old values were made for their place.
        let stays = output.groups.get(inner).is_none_or(|g| g.kept);
        if stays && place(inner) > place(outer) {
            continue;
        }
        let first = |group: usize| {
            let chains = prepared.groups[group].chains.iter();
            chains.map(|c| Hash40::new(&prepared.rig.names[c[0]]))
        };
        let pairs = first(inner).flat_map(|a| first(outer).map(move |b| (a, b)));
        output.order.extend(pairs);
    }
    output.chains.sort_by_key(|c| c.input);
    progress.start(1.0, String::new());
    Ok(output)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn old_values_stay_unless_new_ones_are_clearly_better() {
        let score = |clipping, sway, bare| ChainScore {
            clipping,
            sway,
            bare,
            ..Default::default()
        };
        let old = score(0.3, 0.2, 0.02);
        assert!(is_good(&old, &score(0.26, 0.2, 0.02)));
        assert!(!is_good(&old, &score(0.2, 0.2, 0.02)));
        // Moving more is no reason on its own.
        assert!(is_good(&old, &score(0.4, 0.6, 0.02)));
        // Cloth that does not move at all never clips.
        assert!(!is_good(&score(0.0, 0.01, 0.0), &score(0.1, 0.5, 0.0)));
        // Snug cloth moves little on purpose: these are Link's sleeves.
        assert!(is_good(&score(0.1, 0.073, 0.0), &score(0.19, 0.21, 0.0)));
        // Less clipping has to be worth it when more of the legs shows.
        let open = score(0.2, 0.2, 0.05);
        assert!(is_good(&old, &open));
        assert!(!is_good(&score(1.0, 0.2, 0.02), &open));
    }
}
