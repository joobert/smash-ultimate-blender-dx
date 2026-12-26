//! The search. It changes one thing at a time, plays the test animations and keeps a
//! change only if the cloth clips or trembles less. Both sides change together.
use super::{
    plan::{Group, Plan},
    rig::Rig,
    scene::Clip,
    trial::{ChainScore, Obstacles, Score, Trial},
};
use prc::hash40::Hash40;
use rayon::prelude::*;
use std::collections::{HashMap, HashSet};
use std::sync::atomic::{AtomicBool, Ordering};

/// How much an animation counts. Zero leaves it out.
pub fn importance(name: &str) -> f32 {
    let starts = |c: &str| name.starts_with(c);
    if ["swallowed", "eyelid", "itemhand"]
        .iter()
        .any(|w| name.contains(w))
    {
        // The model is squashed, or it is no movement of the whole body.
        0.0
    } else if starts("a0") {
        2.0
    } else if name.contains("item") || starts("h") || starts("i") || starts("k") || starts("l") {
        0.35
    } else if starts("f03") || starts("f04") || starts("f07") || name.contains("final") {
        0.5
    } else {
        1.0
    }
}

const TEST_CLIPS: usize = 14;
const ADDED_CLIPS: usize = 5;
const PASSES: usize = 16;
/// The game allows 128 shapes in use per file.
pub const MAX_SHAPES: usize = 128;
/// Cost of cloth that does not move at all, and of every radian it moves too much.
const STIFFNESS: f32 = 0.25;
const WILDNESS: f32 = 2.0;
/// Cost of cloth that stands off the body more than it would without anything in its way.
const FLOATING: f32 = 1.5;
const HANG_SLACK: f32 = 0.06;

/// Clips for the search: everyday movement and the ones with the most trouble.
fn pick(clips: &[Clip], scores: &[Score], count: usize, taken: &mut Vec<usize>) {
    let mut order: Vec<usize> = (0..clips.len()).collect();
    let value = |i: usize| scores[i].total().cost() * importance(&clips[i].name);
    order.sort_by(|&a, &b| value(b).total_cmp(&value(a)));
    let family = |i: usize| clips[i].name.chars().take(6).collect::<String>();
    let goal = taken.len() + count;
    for i in order {
        if taken.len() >= goal || value(i) <= 0.0 {
            break;
        }
        let same = taken.iter().filter(|&&t| family(t) == family(i)).count();
        if same < 2 && !taken.contains(&i) {
            taken.push(i);
        }
    }
}

fn islands(group: &Group, plan: &Plan) -> Vec<Vec<usize>> {
    let mut label: Vec<usize> = (0..group.chains.len()).collect();
    let links = plan.links.iter().map(|l| (l.ends[0].0, l.ends[1].0));
    let mirrors = group.mirror.iter().copied().enumerate();
    for (a, b) in links.chain(mirrors).collect::<Vec<_>>() {
        let (from, to) = (label[a].max(label[b]), label[a].min(label[b]));
        label
            .iter_mut()
            .filter(|l| **l == from)
            .for_each(|l| *l = to);
    }
    let mut result: Vec<Vec<usize>> = Vec::new();
    for i in 0..label.len() {
        if label[i] == i {
            result.push((0..label.len()).filter(|&c| label[c] == i).collect());
        }
    }
    result
}

pub struct Tuner<'a> {
    pub trial: Trial<'a>,
    pub clips: &'a [Clip],
    pub cancel: &'a AtomicBool,
    pub progress: &'a (dyn Fn(f32) + Sync),
    /// Mirror of every body part.
    parts: Vec<usize>,
    tests: Vec<usize>,
    /// The values the plan started with.
    base: Plan,
    /// How the cloth moves with the starting values and nothing in its way: sway and rise
    /// for every clip in use and every chain.
    free: HashMap<usize, Vec<(f32, f32)>>,
    /// What the cloth can hit in every clip in use.
    obstacles: HashMap<usize, Vec<Obstacles>>,
    /// Chains that touch each other through connections or share their values with
    /// their mirror. The rest of the group cannot influence an island, so all
    /// islands try a change of their own in the same run.
    islands: Vec<Vec<usize>>,
    /// Most shapes the plan may have.
    pub budget: usize,
    /// Which chain bone met which part. A strip of other cloth is only worth a try where
    /// it was met, as there are many of them.
    met: HashSet<(usize, usize, usize)>,
    /// Animations played so far.
    pub steps: usize,
}

// Sorts of changes a user can switch off.
const VALUES: u8 = 1;
const SKIRT: u8 = 3;
const WHOLE: u8 = 4;
const LINK_RADIUS: u8 = 5;
const LINK_LENGTH: u8 = 6;

/// What a change is about, to remember how it went the last time.
type Key = (u8, usize, usize, i32);

struct Change {
    key: Key,
    apply: Box<dyn Fn(&mut Plan) + Send + Sync>,
}

impl<'a> Tuner<'a> {
    pub fn new(
        trial: Trial<'a>,
        clips: &'a [Clip],
        base: Plan,
        cancel: &'a AtomicBool,
        progress: &'a (dyn Fn(f32) + Sync),
    ) -> Self {
        let rig = trial.rig;
        let parts = (0..trial.part_count())
            .map(|part| {
                let bone = trial.part_bone(part);
                let mirror = if trial.is_cloth(part) {
                    rig.mirror(bone)
                } else {
                    rig.mirror_name(&rig.names[bone])
                };
                mirror
                    .and_then(|bone| {
                        (0..trial.part_count()).find(|&p| {
                            trial.part_bone(p) == bone && trial.is_cloth(p) == trial.is_cloth(part)
                        })
                    })
                    .unwrap_or(part)
            })
            .collect();
        let islands = islands(trial.group, &base);
        let mut tests = Vec::new();
        for name in ["wait1", "walkfast", "run", "jumpf", "fall", "attackdash"] {
            let found = clips
                .iter()
                .position(|c| c.name.ends_with(name) || c.name == name);
            tests.extend(found.filter(|i| !tests.contains(i)));
        }
        Self {
            trial,
            clips,
            cancel,
            progress,
            parts,
            tests,
            base,
            free: HashMap::new(),
            obstacles: HashMap::new(),
            islands,
            budget: MAX_SHAPES,
            met: HashSet::new(),
            steps: 0,
        }
    }

    fn rig(&self) -> &'a Rig {
        self.trial.rig
    }

    fn group(&self) -> &'a Group {
        self.trial.group
    }

    fn swing(&self, plan: &Plan) -> crate::swing::prc::SwingPrc {
        // Any names will do as long as they differ.
        plan.to_swing(self.rig(), self.group(), |i| Hash40(i as u64 + 1))
    }

    /// Every clip, for choosing the tests and for the report.
    pub fn all(&self, plan: Option<&Plan>, contacts: bool) -> Result<Vec<Score>, String> {
        let swing = plan.map(|p| self.swing(p));
        self.clips
            .par_iter()
            .map(|clip| {
                if self.cancel.load(Ordering::Relaxed) {
                    return Err(super::CANCELLED.to_owned());
                }
                self.trial.run(swing.as_ref(), clip, contacts, false, None)
            })
            .collect()
    }

    /// Small costs for being unlike the vanilla values or needlessly complex, so that
    /// the search only pays them for a visible gain. One value per chain.
    fn prices(&self, plan: &Plan) -> Vec<f32> {
        let mut shared = 0.0;
        let mut cloth = 0.0f32;
        for shape in &plan.shapes {
            let price = 0.004 * shape.scale.ln().abs();
            if self.trial.is_cloth(shape.part) {
                cloth = cloth.max(price);
            } else {
                shared += price;
            }
        }
        shared += cloth;
        for (link, base) in plan.links.iter().zip(&self.base.links) {
            shared += (0.01 * (link.slack - base.slack).abs()
                + 0.004 * (link.radius - base.radius).abs())
                / plan.links.len() as f32;
        }
        let ratio = |a: f32, b: f32, floor: f32| (a.max(floor) / b.max(floor)).ln().abs();
        let angle = |a: f32, b: f32| (a - b).abs() / 90.0;
        plan.chains
            .iter()
            .zip(&self.base.chains)
            .map(|(chain, base)| {
                let mut price = 0.0;
                for (bone, base) in chain.bones.iter().zip(&base.bones) {
                    let (v, b) = (&bone.values, &base.values);
                    price += 0.012
                        * (angle(v.limit_in, b.limit_in)
                            + angle(v.limit_side, b.limit_side)
                            + angle(v.limit_out, b.limit_out));
                    price += 0.02 * ratio(v.tip_radius, b.tip_radius, 0.02);
                    price += 0.03 * ratio(v.goal_strength, b.goal_strength, 0.1);
                    price += 0.03 * ratio(v.air_resistance, b.air_resistance, 0.1);
                    price += 0.0025 * bone.shapes.count_ones() as f32;
                    // A limit without any range freezes the bone.
                    let narrow = |range: f32| (1.0 - range.max(0.0) / 20.0).max(0.0);
                    price +=
                        0.05 * narrow(v.limit_in + v.limit_out) + 0.03 * narrow(v.limit_side * 2.0);
                }
                price / chain.bones.len().max(1) as f32 + shared
            })
            .collect()
    }

    /// Plays the test animations `clips` with several plans at once.
    fn play(&mut self, plans: &[Plan], clips: &[usize]) -> Vec<Vec<Vec<ChainScore>>> {
        self.steps += plans.len() * clips.len();
        let swings: Vec<_> = plans.par_iter().map(|p| self.swing(p)).collect();
        let jobs: Vec<(usize, usize)> = (0..plans.len())
            .flat_map(|p| clips.iter().map(move |&c| (p, c)))
            .collect();
        let results: Vec<Vec<ChainScore>> = jobs
            .par_iter()
            .map(|&(plan, clip)| {
                if self.cancel.load(Ordering::Relaxed) {
                    return Vec::new();
                }
                self.trial
                    .run(
                        Some(&swings[plan]),
                        &self.clips[clip],
                        false,
                        true,
                        self.obstacles.get(&clip).map(Vec::as_slice),
                    )
                    .map_or(Vec::new(), |s| s.chains)
            })
            .collect();
        let mut results = results.into_iter();
        plans
            .iter()
            .map(|_| results.by_ref().take(clips.len()).collect())
            .collect()
    }

    /// Cost of every chain from the runs of one plan.
    fn cost(&self, plan: &Plan, clips: &[usize], runs: &[Vec<ChainScore>]) -> Vec<f32> {
        let weight = |clip: usize| importance(&self.clips[clip].name).max(0.1);
        let total: f32 = clips.iter().map(|&c| weight(c)).sum();
        let mean = |chain: usize, f: fn(&ChainScore) -> f32| {
            runs.iter()
                .zip(clips)
                // A run that failed must never win.
                .map(|(run, &clip)| run.get(chain).map_or(1e6, f) * weight(clip))
                .sum::<f32>()
                / total
        };
        let free = |chain: usize| {
            let sum = |f: fn(&(f32, f32)) -> f32| {
                let clips = clips.iter().map(|c| f(&self.free[c][chain]) * weight(*c));
                clips.sum::<f32>() / total
            };
            (sum(|f| f.0).max(1e-3), sum(|f| f.1))
        };
        self.prices(plan)
            .into_iter()
            .enumerate()
            .map(|(c, price)| {
                // Cloth that is pinned down does not clip, but it is not cloth either.
                // Neither is cloth that flies around.
                let (sway, (free, hang)) = (mean(c, |s| s.sway), free(c));
                let stiff = (1.0 - sway / free).max(0.0);
                let wild = (sway - (free * 1.2).max(free + 0.1)).max(0.0);
                let floating = (mean(c, |s| s.rise) - hang - HANG_SLACK).max(0.0);
                mean(c, ChainScore::cost)
                    + STIFFNESS * stiff * stiff
                    + WILDNESS * wild
                    + FLOATING * floating
                    + price
            })
            .collect()
    }

    /// Cost of every chain in several plans at once.
    fn costs(&mut self, plans: &[Plan]) -> Vec<Vec<f32>> {
        let clips = self.tests.clone();
        let runs = self.play(plans, &clips);
        plans
            .iter()
            .zip(&runs)
            .map(|(plan, runs)| self.cost(plan, &clips, runs))
            .collect()
    }

    /// Like [Self::costs] for many changes of `now`. Every third clip decides which of
    /// them deserve the rest; the others keep the cost they had there, relative to `now`.
    /// `parts` are the chains that are compared on their own.
    fn screen(
        &mut self,
        now: &Plan,
        cost: &[f32],
        plans: &[Plan],
        parts: &[Vec<usize>],
    ) -> Vec<Vec<f32>> {
        let first: Vec<usize> = self.tests.iter().copied().step_by(3).collect();
        let rest: Vec<usize> = self
            .tests
            .iter()
            .copied()
            .filter(|c| !first.contains(c))
            .collect();
        let base = self.play(std::slice::from_ref(now), &first).remove(0);
        let base = self.cost(now, &first, &base);
        let mut runs = self.play(plans, &first);
        let short: Vec<Vec<f32>> = plans
            .iter()
            .zip(&runs)
            .map(|(plan, runs)| self.cost(plan, &first, runs))
            .collect();
        let hopeful: Vec<usize> = (0..plans.len())
            .filter(|&i| {
                parts
                    .iter()
                    .any(|p| part_cost(&short[i], p) < part_cost(&base, p) * 1.004)
            })
            .collect();
        let chosen: Vec<Plan> = hopeful.iter().map(|&i| plans[i].clone()).collect();
        let more = self.play(&chosen, &rest);
        let clips: Vec<usize> = first.iter().chain(&rest).copied().collect();
        let mut result: Vec<Vec<f32>> = short
            .iter()
            .map(|short| {
                (0..short.len())
                    .map(|c| cost[c] * (short[c] / base[c].max(1e-6)).max(1.01))
                    .collect()
            })
            .collect();
        for (i, more) in hopeful.into_iter().zip(more) {
            runs[i].extend(more);
            result[i] = self.cost(&plans[i], &clips, &runs[i]);
        }
        result
    }

    /// Chains that change together: a chain and its mirror.
    fn units(&self) -> Vec<Vec<usize>> {
        let mirror = &self.group().mirror;
        (0..mirror.len())
            .filter(|&i| mirror[i] >= i)
            .map(|i| {
                if mirror[i] == i {
                    vec![i]
                } else {
                    vec![i, mirror[i]]
                }
            })
            .collect()
    }

    /// Turns a collision on or off for a bone, mirrored for the chain on the other side.
    fn set_contact(&self, plan: &mut Plan, (chain, bone, part): (usize, usize, usize), on: bool) {
        let mirror = self.group().mirror[chain];
        let mut pairs = vec![(chain, part), (mirror, self.parts[part])];
        if mirror == chain {
            // A centre chain meets both sides.
            pairs.push((chain, part));
        }
        for (chain, part) in pairs {
            let known = plan.shapes.iter().any(|s| s.part == part);
            if !known && plan.shapes.len() >= self.budget.min(MAX_SHAPES) {
                continue;
            }
            let shape = plan.shape_for(part, || self.trial.fit(part));
            let bone = &mut plan.chains[chain].bones[bone];
            if on {
                bone.shapes |= 1 << shape;
            } else {
                bone.shapes &= !(1 << shape);
            }
        }
    }

    /// Whether the user lets the search make this sort of change.
    fn allowed(&self, sort: u8) -> bool {
        let options = self.group().options;
        match sort {
            VALUES | SKIRT | WHOLE => !options.keep_physics,
            LINK_RADIUS | LINK_LENGTH => !options.keep_links,
            _ => true,
        }
    }

    /// Changes of one island.
    fn island_changes(&self, plan: &Plan, island: &[usize]) -> Vec<Change> {
        let mut changes: Vec<Change> = Vec::new();
        let mut push = |key: Key, apply: Box<dyn Fn(&mut Plan) + Send + Sync>| {
            changes.push(Change { key, apply });
        };
        let units: Vec<Vec<usize>> = self
            .units()
            .into_iter()
            .filter(|u| island.contains(&u[0]))
            .collect();
        for (u, unit) in units.iter().enumerate() {
            let count = plan.chains[unit[0]].bones.len();
            for bone in 0..count {
                // A change of the bones from `bone` on, for the whole unit.
                let mut variant = 0;
                let mut values = |edit: fn(&mut super::reference::BoneValues, f32), amount: f32| {
                    let unit = unit.clone();
                    variant += 1;
                    push(
                        (VALUES, u, bone, variant),
                        Box::new(move |p| {
                            for &chain in &unit {
                                edit(&mut p.chains[chain].bones[bone].values, amount);
                            }
                        }),
                    );
                };
                for factor in [0.0, 0.5] {
                    values(|v, f| v.limit_in = (v.limit_in * f).round(), factor);
                }
                for add in [10.0, 30.0] {
                    values(
                        |v, a| v.limit_in = (v.limit_in.max(0.0) + a).min(180.0),
                        add,
                    );
                }
                for factor in [0.6, 1.6] {
                    values(
                        |v, f| v.limit_side = (v.limit_side.max(5.0) * f).clamp(3.0, 180.0).round(),
                        factor,
                    );
                    values(
                        |v, f| v.limit_out = (v.limit_out.max(8.0) * f).clamp(10.0, 180.0).round(),
                        factor,
                    );
                }
                for factor in [0.6, 1.5] {
                    values(
                        |v, f| {
                            v.tip_radius = (v.tip_radius.max(0.05) * f).clamp(0.02, 2.0);
                            v.root_radius = (v.root_radius.max(0.05) * f).clamp(0.02, 2.0);
                        },
                        factor,
                    );
                }
                for i in 0..plan.shapes.len() {
                    let part = plan.shapes[i].part;
                    let chain = unit[0];
                    if self.trial.is_cloth(part) {
                        continue;
                    }
                    let on = plan.chains[chain].bones[bone].shapes & (1 << i) == 0;
                    let mut next = plan.clone();
                    self.set_contact(&mut next, (chain, bone, part), on);
                    let shapes: Vec<(usize, u128)> = unit
                        .iter()
                        .map(|&c| (c, next.chains[c].bones[bone].shapes))
                        .collect();
                    let before: Vec<u128> = unit
                        .iter()
                        .map(|&c| plan.chains[c].bones[bone].shapes)
                        .collect();
                    push(
                        (2, u, bone, part as i32),
                        Box::new(move |p| {
                            for (&(chain, after), before) in shapes.iter().zip(&before) {
                                // Only the shapes this change is about.
                                p.chains[chain].bones[bone].shapes ^= after ^ before;
                            }
                        }),
                    );
                }
                // The strips of the cloth below are one surface: all that this bone or its
                // neighbours met, or none.
                for (variant, reach) in [(-1, None), (-2, Some(0)), (-3, Some(1))] {
                    let mut next = plan.clone();
                    for i in 0..plan.shapes.len() {
                        let part = plan.shapes[i].part;
                        if !self.trial.is_cloth(part) {
                            continue;
                        }
                        let on = reach.is_some_and(|reach: usize| {
                            (bone.saturating_sub(reach)..=bone + reach)
                                .any(|b| self.met.contains(&(unit[0], b, part)))
                        });
                        self.set_contact(&mut next, (unit[0], bone, part), on);
                    }
                    let edits: Vec<(usize, u128)> = unit
                        .iter()
                        .map(|&c| {
                            let shapes = |p: &Plan| p.chains[c].bones[bone].shapes;
                            (c, shapes(&next) ^ shapes(plan))
                        })
                        .collect();
                    if edits.iter().all(|e| e.1 == 0) {
                        continue;
                    }
                    push(
                        (2, u, bone, variant),
                        Box::new(move |p| {
                            for &(chain, edit) in &edits {
                                p.chains[chain].bones[bone].shapes ^= edit;
                            }
                        }),
                    );
                }
            }
            if self.group().kind.is_sheet() {
                let unit = unit.clone();
                let on = !plan.chains[unit[0]].is_skirt;
                push(
                    (SKIRT, u, 0, 0),
                    Box::new(move |p| {
                        for &chain in &unit {
                            p.chains[chain].is_skirt = on;
                        }
                    }),
                );
            }
        }
        changes
    }

    /// Changes that every chain feels.
    fn shared_changes(&self, plan: &Plan) -> Vec<Change> {
        let mut changes: Vec<Change> = Vec::new();
        let mut push = |key: Key, apply: Box<dyn Fn(&mut Plan) + Send + Sync>| {
            changes.push(Change { key, apply });
        };
        // Shapes, both sides at once.
        let cloth: Vec<usize> = (0..plan.shapes.len())
            .filter(|&i| self.trial.is_cloth(plan.shapes[i].part))
            .collect();
        for (i, shape) in plan.shapes.iter().enumerate() {
            if cloth.contains(&i) {
                continue;
            }
            let twin = plan
                .shapes
                .iter()
                .position(|s| s.part == self.parts[shape.part])
                .unwrap_or(i);
            let used = plan
                .chains
                .iter()
                .flat_map(|c| &c.bones)
                .any(|b| b.shapes & (1 << i | 1 << twin) != 0);
            if twin < i || !used {
                continue;
            }
            for (v, factor) in [0.8, 0.9, 1.1, 1.25].into_iter().enumerate() {
                push(
                    (0, i, 0, v as i32),
                    Box::new(move |p| {
                        let scale = (p.shapes[i].scale * factor).clamp(0.5, 1.6);
                        p.shapes[i].scale = scale;
                        p.shapes[twin].scale = scale;
                    }),
                );
            }
        }
        // The strips of the cloth below are one surface.
        if !cloth.is_empty() {
            for (v, factor) in [0.8, 0.9, 1.1, 1.25].into_iter().enumerate() {
                let cloth = cloth.clone();
                push(
                    (7, 0, 0, v as i32),
                    Box::new(move |p| {
                        for &i in &cloth {
                            p.shapes[i].scale = (p.shapes[i].scale * factor).clamp(0.5, 1.6);
                        }
                    }),
                );
            }
        }
        // The whole piece.
        let mut variant = 0;
        let mut whole = |edit: fn(&mut super::reference::BoneValues, f32), amount: f32| {
            variant += 1;
            push(
                (WHOLE, 0, 0, variant),
                Box::new(move |p| {
                    for bone in p.chains.iter_mut().flat_map(|c| &mut c.bones) {
                        edit(&mut bone.values, amount);
                    }
                }),
            );
        };
        for factor in [0.5, 2.0] {
            whole(
                |v, f| v.goal_strength = (v.goal_strength * f).clamp(0.05, 5000.0),
                factor,
            );
            whole(
                |v, f| v.air_resistance = (v.air_resistance * f).clamp(0.0, 100.0),
                factor,
            );
        }
        whole(|v, a| v.limit_in += a, 10.0);
        whole(|v, a| v.limit_in = (v.limit_in - a).max(0.0), 10.0);
        if !plan.links.is_empty() {
            for (v, radius) in [0.0, 0.15, 0.3, 0.6].into_iter().enumerate() {
                push(
                    (LINK_RADIUS, 0, 0, v as i32),
                    Box::new(move |p| {
                        p.links.iter_mut().for_each(|l| l.radius = radius);
                    }),
                );
            }
            for (v, slack) in [1.0, 1.08, 1.2].into_iter().enumerate() {
                push(
                    (LINK_LENGTH, 0, 0, v as i32),
                    Box::new(move |p| {
                        p.links.iter_mut().for_each(|l| l.slack = slack);
                    }),
                );
            }
        }
        changes
    }

    /// Adds a shape for every place where the cloth goes into the body.
    fn assign(&self, plan: &Plan, scores: &[Score], share: f32) -> Plan {
        let mut met = std::collections::BTreeMap::<(usize, usize, usize), f32>::new();
        for (clip, score) in self.clips.iter().zip(scores) {
            for &(place, depth) in &score.contacts {
                *met.entry(place).or_default() += depth * importance(&clip.name);
            }
        }
        let most = met.values().copied().fold(0.0f32, f32::max);
        let mut next = plan.clone();
        for (place, depth) in met {
            if depth > most * share {
                self.set_contact(&mut next, place, true);
            }
        }
        next
    }

    /// Notes which strips of the cloth below were met where, on both sides.
    fn learn_contacts(&mut self, scores: &[Score]) {
        for &((chain, bone, part), _) in scores.iter().flat_map(|s| &s.contacts) {
            let mirror = self.group().mirror[chain];
            self.met.insert((chain, bone, part));
            self.met.insert((mirror, bone, self.parts[part]));
        }
    }

    /// Notes how the cloth moves in new test clips when nothing holds it back.
    fn learn_sway(&mut self) {
        let new: Vec<usize> = self
            .tests
            .iter()
            .copied()
            .filter(|c| !self.free.contains_key(c))
            .collect();
        let placed: Vec<_> = new
            .par_iter()
            .map(|&clip| (clip, self.trial.obstacles(&self.clips[clip])))
            .collect();
        self.obstacles.extend(placed);
        let base = self.base.clone();
        let runs = self.play(std::slice::from_ref(&base), &new).remove(0);
        for (clip, run) in new.into_iter().zip(runs) {
            let mut free: Vec<(f32, f32)> = run.iter().map(|c| (c.sway, c.rise)).collect();
            free.resize(base.chains.len(), (0.0, 0.0));
            self.free.insert(clip, free);
        }
    }

    /// The best of the plans for every island, put together. All plans must be alike
    /// apart from the islands.
    fn merge(&self, plans: &[Plan], costs: &[Vec<f32>]) -> Plan {
        let mut merged = plans[0].clone();
        for island in &self.islands {
            let best = lowest(costs.iter().map(|c| part_cost(c, island)));
            for &chain in island {
                merged.chains[chain] = plans[best].chains[chain].clone();
            }
        }
        merged
    }

    /// One round of changes. Islands take their own best changes, then the whole group
    /// tries the shared ones.
    fn pass(
        &mut self,
        plan: &mut Plan,
        cost: &mut Vec<f32>,
        memory: &mut HashMap<(usize, Key), f32>,
        full: bool,
    ) {
        let hopeful = |memory: &HashMap<(usize, Key), f32>, key: &(usize, Key)| {
            full || memory.get(key).is_none_or(|&m| m < 1.01)
        };
        let mut lists: Vec<Vec<Change>> = self
            .islands
            .iter()
            .map(|island| self.island_changes(plan, island))
            .collect();
        let allowed = |change: &Change| self.allowed(change.key.0);
        for (i, list) in lists.iter_mut().enumerate() {
            list.retain(|c| allowed(c) && hopeful(memory, &(i, c.key)));
        }
        // Run `k` tries the k-th change of every island.
        let count = lists.iter().map(Vec::len).max().unwrap_or(0);
        let plans: Vec<Plan> = (0..count)
            .map(|k| {
                let mut next = plan.clone();
                for change in lists.iter().filter_map(|l| l.get(k)) {
                    (change.apply)(&mut next);
                }
                next
            })
            .collect();
        let costs = self.screen(plan, cost, &plans, &self.islands.clone());
        let mut orders = Vec::new();
        for (i, (list, island)) in lists.iter().zip(&self.islands).enumerate() {
            let now = part_cost(cost, island);
            let results: Vec<f32> = costs[..list.len()]
                .iter()
                .map(|c| part_cost(c, island))
                .collect();
            for (change, result) in list.iter().zip(&results) {
                memory.insert((i, change.key), result / now);
            }
            orders.push(best_first(&results, now));
        }
        // Good changes often work together. Try the best one, two, three...
        let depth = orders.iter().map(Vec::len).max().unwrap_or(0);
        let mut sum = plan.clone();
        let mut sums = vec![sum.clone()];
        for k in 0..depth {
            for (list, order) in lists.iter().zip(&orders) {
                if let Some(&i) = order.get(k) {
                    (list[i].apply)(&mut sum);
                }
            }
            sums.push(sum.clone());
        }
        if depth > 0 {
            let costs = self.costs(&sums);
            *plan = self.merge(&sums, &costs);
            *cost = self
                .islands
                .iter()
                .flat_map(|island| {
                    let best = lowest(costs.iter().map(|c| part_cost(c, island)));
                    island.iter().map(move |&c| (c, best))
                })
                .collect::<std::collections::BTreeMap<_, _>>()
                .into_iter()
                .map(|(chain, best)| costs[best][chain])
                .collect();
        }

        let shared = usize::MAX;
        let mut list = self.shared_changes(plan);
        list.retain(|c| self.allowed(c.key.0) && hopeful(memory, &(shared, c.key)));
        let apply = |plan: &Plan, change: &Change| {
            let mut next = plan.clone();
            (change.apply)(&mut next);
            next
        };
        let plans: Vec<Plan> = list.iter().map(|c| apply(plan, c)).collect();
        let now: f32 = cost.iter().sum();
        let everyone = vec![(0..cost.len()).collect::<Vec<_>>()];
        let results: Vec<f32> = self
            .screen(plan, cost, &plans, &everyone)
            .iter()
            .map(|c| c.iter().sum())
            .collect();
        for (change, result) in list.iter().zip(&results) {
            memory.insert((shared, change.key), result / now);
        }
        let order = best_first(&results, now);
        let mut sum = plan.clone();
        let sums: Vec<Plan> = order
            .iter()
            .map(|&i| {
                (list[i].apply)(&mut sum);
                sum.clone()
            })
            .collect();
        if !sums.is_empty() {
            let mut costs = self.costs(&sums);
            let best = lowest(costs.iter().map(|c| c.iter().sum()));
            if costs[best].iter().sum::<f32>() < now {
                *plan = sums[best].clone();
                *cost = costs.swap_remove(best);
            }
        }
    }

    pub fn run(&mut self) -> Result<Plan, String> {
        let cancel = self.cancel;
        let check = || {
            if cancel.load(Ordering::Relaxed) {
                Err(super::CANCELLED.to_owned())
            } else {
                Ok(())
            }
        };
        let mut plan = self.base.clone();
        let scores = self.all(Some(&plan), true)?;
        // Large groups take longer per run and have more chains to learn from.
        let large = self.group().chains.len() > 12;
        let count = if large { TEST_CLIPS / 2 } else { TEST_CLIPS };
        pick(self.clips, &scores, count, &mut self.tests);
        self.learn_sway();
        for round in 0..2 {
            let shares: &[f32] = if round == 0 {
                &[0.3, 0.1, 0.03, 0.01]
            } else {
                &[0.15]
            };
            let scores = if round == 0 {
                scores.clone()
            } else {
                // Look at every animation again and add the ones that are still bad.
                let scores = self.all(Some(&plan), true)?;
                pick(self.clips, &scores, ADDED_CLIPS, &mut self.tests);
                self.learn_sway();
                scores
            };
            self.learn_contacts(&scores);
            let full = shares.iter().fold(plan.clone(), |plan, &share| {
                self.assign(&plan, &scores, share)
            });
            // The same shapes in every start, so that islands can choose freely.
            plan.shapes = full.shapes.clone();
            let mut starts = vec![plan.clone()];
            for &share in shares {
                let mut next = self.assign(&plan, &scores, share);
                next.shapes = full.shapes.clone();
                let mut skirt = next.clone();
                starts.push(next);
                if round == 0 && self.group().kind.is_sheet() && self.allowed(SKIRT) {
                    skirt.chains.iter_mut().for_each(|c| c.is_skirt = true);
                    starts.push(skirt);
                }
            }
            let costs = self.costs(&starts);
            check()?;
            plan = self.merge(&starts, &costs);
            let mut cost = self.costs(std::slice::from_ref(&plan)).remove(0);
            let mut memory = HashMap::new();
            let mut full = true;
            for pass in 0..PASSES {
                (self.progress)((round as f32 + pass as f32 / PASSES as f32) / 2.0);
                let before: f32 = cost.iter().sum();
                self.pass(&mut plan, &mut cost, &mut memory, full);
                check()?;
                let after: f32 = cost.iter().sum();
                if before - after < before * 0.015 {
                    if full {
                        break;
                    }
                    // Nothing left among the promising changes: look at all once more.
                    full = true;
                } else {
                    full = false;
                }
            }
        }
        Ok(plan)
    }
}

/// The best of several starting plans. The first one is the most typical, so another one
/// has to be clearly better, and has to move about as much.
pub fn choose(
    trial: &Trial,
    clips: &[Clip],
    bases: &[Plan],
    cancel: &AtomicBool,
) -> Result<usize, String> {
    if bases.len() < 2 {
        return Ok(0);
    }
    let mut best = (0, f32::MAX);
    let mut usual = 0.0;
    for (i, base) in bases.iter().enumerate() {
        let quiet = |_: f32| {};
        let mut tuner = Tuner::new(*trial, clips, base.clone(), cancel, &quiet);
        // Everyday movement and a few from everywhere else.
        for clip in (0..clips.len()).step_by((clips.len() / 10).max(1)) {
            if !tuner.tests.contains(&clip) {
                tuner.tests.push(clip);
            }
        }
        tuner.learn_sway();
        let swing = tuner.swing(base);
        let mut scores = vec![Score::default(); clips.len()];
        let met: Vec<(usize, Result<Score, String>)> = tuner
            .tests
            .par_iter()
            .map(|&clip| {
                (
                    clip,
                    trial.run(Some(&swing), &clips[clip], true, true, None),
                )
            })
            .collect();
        for (clip, score) in met {
            scores[clip] = score?;
        }
        let mut starts = vec![base.clone()];
        starts.extend([0.3, 0.1, 0.03].map(|share| tuner.assign(base, &scores, share)));
        let costs = tuner.costs(&starts);
        if cancel.load(Ordering::Relaxed) {
            return Err(super::CANCELLED.to_owned());
        }
        let cost = costs
            .iter()
            .map(|c| c.iter().sum::<f32>())
            .fold(f32::MAX, f32::min);
        let sway: f32 = tuner
            .tests
            .iter()
            .flat_map(|c| &tuner.free[c])
            .map(|f| f.0)
            .sum();
        if i == 0 {
            usual = sway;
            best = (0, cost * 0.9);
        } else if cost < best.1 && (0.6..1.6).contains(&(sway / usual.max(1e-3))) {
            best = (i, cost);
        }
    }
    Ok(best.0)
}

fn part_cost(cost: &[f32], island: &[usize]) -> f32 {
    island.iter().map(|&c| cost[c]).sum()
}

fn lowest(costs: impl Iterator<Item = f32>) -> usize {
    costs
        .enumerate()
        .min_by(|a, b| a.1.total_cmp(&b.1))
        .map_or(0, |(i, _)| i)
}

/// The changes that beat `now` by a visible amount, best first.
fn best_first(costs: &[f32], now: f32) -> Vec<usize> {
    let mut order: Vec<usize> = (0..costs.len())
        .filter(|&i| costs[i] < now * 0.998)
        .collect();
    order.sort_by(|&a, &b| costs[a].total_cmp(&costs[b]));
    order.truncate(12);
    order
}
