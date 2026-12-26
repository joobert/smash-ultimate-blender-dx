//! What the game's own fighters use: every swing chain of the vanilla costumes with
//! its values, and the search for the chain that is most like a given one.
//!
//! The values of one chain belong together (a strong goal needs strong drag, for
//! example), so a new chain copies one real chain instead of an average of many.
//! `examples/swing_reference.rs` writes the table from a game dump.
use super::rig::Rig;
use crate::swing::prc::{Param, SwingBone};
use glam::Vec3;
use std::sync::LazyLock;

const TABLE: &str = include_str!("reference.tsv");

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub enum Kind {
    Skirt,
    Flap,
    Coat,
    Cape,
    Hair,
    Scarf,
    Sleeve,
    Collar,
    Hat,
    Belt,
    Tail,
    Wing,
    Ear,
    Jiggle,
    Other,
}

impl Kind {
    pub const ALL: [Self; 15] = [
        Self::Skirt,
        Self::Flap,
        Self::Coat,
        Self::Cape,
        Self::Hair,
        Self::Scarf,
        Self::Sleeve,
        Self::Collar,
        Self::Hat,
        Self::Belt,
        Self::Tail,
        Self::Wing,
        Self::Ear,
        Self::Jiggle,
        Self::Other,
    ];

    pub fn label(self) -> &'static str {
        match self {
            Self::Skirt => "Skirt",
            Self::Flap => "Shirt tail / apron",
            Self::Coat => "Coat / robe",
            Self::Cape => "Cape",
            Self::Hair => "Hair",
            Self::Scarf => "Scarf / ribbon",
            Self::Sleeve => "Sleeve",
            Self::Collar => "Collar / hood",
            Self::Hat => "Hat",
            Self::Belt => "Belt / strap",
            Self::Tail => "Tail",
            Self::Wing => "Wing / feather",
            Self::Ear => "Ear",
            Self::Jiggle => "Soft body",
            Self::Other => "Other",
        }
    }

    /// Words in bone names. The first kind with a match wins, so longer words that
    /// contain another kind's word come first (`shirttail` before `tail`).
    fn words(self) -> &'static [&'static str] {
        match self {
            Self::Flap => &["shirttail", "apron", "tunic", "flap", "obi", "shirt"],
            Self::Skirt => &["skirt", "dress", "kilt"],
            Self::Cape => &["mantle", "cape", "cloak", "mant"],
            Self::Coat => &["coat", "vest", "jacket", "robe"],
            Self::Hair => &["hair", "pias", "braid", "bang", "beard", "mustache"],
            Self::Scarf => &[
                "scarf", "muffler", "bandan", "headband", "ribbon", "necktie", "knot", "sash",
            ],
            Self::Sleeve => &["sleeve", "cuff"],
            Self::Collar => &["collar", "hood", "eri"],
            Self::Hat => &["hat"],
            Self::Belt => &["belt", "strap", "string", "himo", "chain", "bag"],
            Self::Wing => &["wing", "feather"],
            Self::Jiggle => &["bust", "breast", "hip", "belly"],
            Self::Tail => &["tail"],
            Self::Ear => &["ear"],
            Self::Other => &[],
        }
    }

    pub fn from_name(name: &str) -> Self {
        let name = name.to_lowercase();
        const ORDER: [Kind; 14] = [
            Kind::Flap,
            Kind::Skirt,
            Kind::Cape,
            Kind::Coat,
            Kind::Hair,
            Kind::Scarf,
            Kind::Sleeve,
            Kind::Collar,
            Kind::Belt,
            Kind::Wing,
            Kind::Jiggle,
            Kind::Hat,
            Kind::Tail,
            Kind::Ear,
        ];
        let tokens = tokens(&name);
        ORDER
            .into_iter()
            .find(|kind| {
                kind.words().iter().any(|word| {
                    // Short words would match inside others ("ear" in "beard").
                    if word.len() < 4 {
                        tokens.iter().any(|token| token == word)
                    } else {
                        name.contains(word)
                    }
                })
            })
            .unwrap_or(Self::Other)
    }

    /// Cloth that hangs around the legs or the back and is seen as one sheet.
    pub fn is_sheet(self) -> bool {
        matches!(self, Self::Skirt | Self::Flap | Self::Coat | Self::Cape)
    }
}

/// The words of a bone name without the prefix, numbers and side letters.
pub fn tokens(name: &str) -> Vec<String> {
    let lower = name.to_lowercase();
    let lower = lower
        .strip_prefix("s_")
        .or_else(|| lower.strip_prefix("h_"))
        .unwrap_or(&lower);
    lower
        .split(|c: char| !c.is_ascii_alphabetic())
        .filter_map(|word| {
            let mut word = word;
            // Side letters: skirtfl, skirtbr, mantlec.
            for suffix in [
                "fl", "fr", "bl", "br", "lf", "rf", "lb", "rb", "l", "r", "f", "b", "c",
            ] {
                if let Some(stem) = word.strip_suffix(suffix)
                    && stem.len() >= 3
                {
                    word = stem;
                    break;
                }
            }
            (word.len() > 1).then(|| word.to_owned())
        })
        .collect()
}

/// The values of one bone with its angle limits turned to the body.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct BoneValues {
    pub air_resistance: f32,
    pub water_resistance: f32,
    pub tip_radius: f32,
    pub root_radius: f32,
    pub friction: f32,
    pub goal_strength: f32,
    pub mass: f32,
    pub local_gravity: f32,
    pub fall_speed_scale: f32,
    pub ground_hit: f32,
    pub wind_affect: f32,
    /// Degrees away from the body, towards it, and to either side.
    pub limit_out: f32,
    pub limit_in: f32,
    pub limit_side: f32,
}

const FIELDS: usize = 14;

impl BoneValues {
    fn array(&self) -> [f32; FIELDS] {
        [
            self.air_resistance,
            self.water_resistance,
            self.tip_radius,
            self.root_radius,
            self.friction,
            self.goal_strength,
            self.mass,
            self.local_gravity,
            self.fall_speed_scale,
            self.ground_hit,
            self.wind_affect,
            self.limit_out,
            self.limit_in,
            self.limit_side,
        ]
    }

    fn from_array(v: [f32; FIELDS]) -> Self {
        Self {
            air_resistance: v[0],
            water_resistance: v[1],
            tip_radius: v[2],
            root_radius: v[3],
            friction: v[4],
            goal_strength: v[5],
            mass: v[6],
            local_gravity: v[7],
            fall_speed_scale: v[8],
            ground_hit: v[9],
            wind_affect: v[10],
            limit_out: v[11],
            limit_in: v[12],
            limit_side: v[13],
        }
    }

    /// How different two bones feel. Rates count by their ratio.
    fn difference(&self, other: &Self) -> f32 {
        let ratio =
            |a: f32, b: f32, floor: f32| (a.max(floor).log10() - b.max(floor).log10()).abs();
        let angle = |a: f32, b: f32| ((a.min(120.0) - b.min(120.0)) / 60.0).abs();
        ratio(self.air_resistance, other.air_resistance, 0.3)
            + ratio(self.goal_strength, other.goal_strength, 0.3)
            + ratio(self.mass, other.mass, 0.1)
            + ratio(
                self.water_resistance + 0.05,
                other.water_resistance + 0.05,
                0.05,
            )
            + (self.friction - other.friction).abs() * 0.5
            + (self.local_gravity - other.local_gravity).abs()
            + (self.wind_affect - other.wind_affect).abs() * 0.5
            + angle(self.limit_out, other.limit_out)
            + angle(self.limit_in, other.limit_in)
            + angle(self.limit_side, other.limit_side)
    }

    /// Reads a bone's values. `y` and `z` are how much the bone's own Y and Z axes
    /// point away from the body.
    pub fn read(param: &Param, y: f32, z: f32) -> Self {
        let mut faces = [
            (y, param.maxanglez),
            (-y, -param.minanglez),
            (z, param.maxangley),
            (-z, -param.minangley),
        ];
        faces.sort_by(|a, b| b.0.total_cmp(&a.0));
        Self {
            air_resistance: param.airresistance,
            water_resistance: param.waterresistance,
            tip_radius: param.collisionsizetip,
            root_radius: param.collisionsizeroot,
            friction: param.frictionrate,
            goal_strength: param.goalstrength,
            mass: param.unk,
            local_gravity: param.localgravity,
            fall_speed_scale: param.fallspeedscale,
            ground_hit: f32::from(param.groundhit),
            wind_affect: param.windaffect,
            limit_out: faces[0].1,
            limit_in: faces[3].1,
            limit_side: (faces[1].1 + faces[2].1) * 0.5,
        }
    }

    /// The limit towards a direction that points `outward` (-1..1) from the body.
    fn limit(&self, outward: f32) -> f32 {
        let weight = outward * outward;
        let edge = if outward > 0.0 {
            self.limit_out
        } else {
            self.limit_in
        };
        edge * weight + self.limit_side * (1.0 - weight)
    }

    pub fn write(&self, y: f32, z: f32) -> Param {
        let round = |v: f32| v.round().clamp(-180.0, 180.0);
        let fine = |v: f32| (v * 1000.0).round() / 1000.0;
        Param {
            airresistance: fine(self.air_resistance),
            waterresistance: self.water_resistance,
            minanglez: round(-self.limit(-y)),
            maxanglez: round(self.limit(y)),
            minangley: round(-self.limit(-z)),
            maxangley: round(self.limit(z)),
            collisionsizetip: fine(self.tip_radius),
            collisionsizeroot: fine(self.root_radius),
            frictionrate: self.friction,
            goalstrength: fine(self.goal_strength),
            unk: self.mass,
            localgravity: self.local_gravity,
            fallspeedscale: self.fall_speed_scale,
            groundhit: i8::from(self.ground_hit != 0.0),
            windaffect: self.wind_affect,
            collisions: Vec::new(),
        }
    }
}

/// How much a bone's Y and Z axes point away from the body.
pub fn facing(rig: &Rig, bone: usize) -> (f32, f32) {
    let Some(outward) = rig.outward(bone) else {
        return (0.0, 0.0);
    };
    let axis = |v: glam::Vec4| v.truncate().normalize_or_zero().dot(outward);
    (axis(rig.rest[bone].y_axis), axis(rig.rest[bone].z_axis))
}

/// The shape of a chain on its body, used to compare chains of different fighters.
#[derive(Clone, Debug, PartialEq)]
pub struct Shape {
    pub kind: Kind,
    pub tokens: Vec<String>,
    /// The body bone that carries the chain, without its side letter.
    pub body: String,
    pub bones: usize,
    /// Length in head heights.
    pub length: f32,
    /// How much it hangs down (1) or stands up (-1).
    pub down: f32,
    pub connected: bool,
}

pub fn shape(rig: &Rig, bones: &[usize], connected: bool) -> Option<Shape> {
    let first = *bones.first()?;
    let mut length = 0.0;
    for &bone in bones {
        length += rig.tail(bone)?.distance(rig.position(bone));
    }
    if length < 1e-4 {
        return None;
    }
    let hang: Vec3 = (rig.tail(*bones.last()?)? - rig.position(first)).normalize_or_zero();
    let body = &rig.names[rig.body[first]];
    let body = body
        .strip_suffix(['l', 'r'])
        .filter(|stem| {
            rig.find(&format!("{stem}l")).is_some() && rig.find(&format!("{stem}r")).is_some()
        })
        .unwrap_or(body);
    Some(Shape {
        kind: Kind::from_name(&rig.names[first]),
        tokens: tokens(&rig.names[first]),
        body: body.to_owned(),
        bones: bones.len(),
        length: length / rig.height,
        down: -hang.y,
        connected,
    })
}

#[derive(Clone, Debug, PartialEq)]
pub struct Reference {
    /// Folder name of the fighter, such as `palutena`.
    pub fighter: String,
    /// Name of the first bone, such as `s_skirtfl1`.
    pub bone: String,
    pub shape: Shape,
    pub is_skirt: bool,
    pub rotate_order: i8,
    pub curve_rotate_x: i8,
    /// Length over the rest distance and radius of the first connection.
    pub connection: Option<(f32, f32)>,
    pub values: Vec<BoneValues>,
}

impl Reference {
    pub fn new(
        fighter: &str,
        rig: &Rig,
        bones: &[usize],
        chain: &SwingBone,
        connection: Option<(f32, f32)>,
    ) -> Option<Self> {
        use crate::swing::prc::RotateOrder;
        Some(Self {
            fighter: fighter.to_owned(),
            bone: rig.names[*bones.first()?].clone(),
            shape: shape(rig, bones, connection.is_some())?,
            is_skirt: chain.isskirt != 0,
            rotate_order: match chain.rotateorder {
                RotateOrder::I8(v) => v,
                RotateOrder::I32(v) => v as i8,
            },
            curve_rotate_x: chain.curverotatex,
            connection,
            values: bones
                .iter()
                .zip(&chain.params)
                .map(|(&bone, param)| {
                    let (y, z) = facing(rig, bone);
                    BoneValues::read(param, y, z)
                })
                .collect(),
        })
    }

    pub fn line(&self) -> String {
        let number = |v: f32| {
            let text = format!("{:.3}", v);
            let text = text.trim_end_matches('0').trim_end_matches('.');
            if text == "-0" { "0" } else { text }.to_owned()
        };
        let mut line = format!(
            "{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}",
            self.fighter,
            self.bone,
            self.shape.body,
            number(self.shape.length),
            number(self.shape.down),
            i8::from(self.is_skirt),
            self.rotate_order,
            self.curve_rotate_x,
        );
        line += &match self.connection {
            Some((slack, radius)) => format!("\t{} {}", number(slack), number(radius)),
            None => "\t-".into(),
        };
        for bone in &self.values {
            line += "\t";
            line += &bone.array().map(number).join(" ");
        }
        line
    }

    fn parse(line: &str) -> Option<Self> {
        let mut parts = line.split('\t');
        let fighter = parts.next()?.to_owned();
        let bone = parts.next()?.to_owned();
        let body = parts.next()?.to_owned();
        let mut number = || parts.next()?.parse::<f32>().ok();
        let (length, down) = (number()?, number()?);
        let (is_skirt, rotate_order, curve_rotate_x) =
            (number()? != 0.0, number()? as i8, number()? as i8);
        let connection = parts
            .next()?
            .split_once(' ')
            .and_then(|(a, b)| Some((a.parse().ok()?, b.parse().ok()?)));
        let values = parts
            .map(|bone| {
                let values: Vec<f32> = bone.split(' ').filter_map(|v| v.parse().ok()).collect();
                Some(BoneValues::from_array(values.try_into().ok()?))
            })
            .collect::<Option<Vec<_>>>()?;
        Some(Self {
            shape: Shape {
                kind: Kind::from_name(&bone),
                tokens: tokens(&bone),
                body,
                bones: values.len(),
                length,
                down,
                connected: connection.is_some(),
            },
            fighter,
            bone,
            is_skirt,
            rotate_order,
            curve_rotate_x,
            connection,
            values,
        })
    }

    /// The values for bone `index` of a chain with `count` bones.
    pub fn bone(&self, index: usize, count: usize) -> BoneValues {
        let last = self.values.len() - 1;
        let at = if count > 1 {
            (index * last + (count - 1) / 2) / (count - 1)
        } else {
            0
        };
        self.values[at.min(last)]
    }

    fn difference(&self, other: &Self, count: usize) -> f32 {
        (0..count)
            .map(|i| self.bone(i, count).difference(&other.bone(i, count)))
            .sum::<f32>()
            / count as f32
    }
}

static REFERENCES: LazyLock<Vec<Reference>> = LazyLock::new(|| {
    TABLE
        .lines()
        .filter(|line| !line.starts_with('#'))
        .filter_map(Reference::parse)
        .collect()
});

pub fn all() -> &'static [Reference] {
    &REFERENCES
}

fn distance(kind: Kind, a: &Shape, b: &Shape) -> f32 {
    let shared = a.tokens.iter().filter(|t| b.tokens.contains(t)).count() as f32;
    let union = (a.tokens.len() + b.tokens.len()) as f32 - shared;
    let ratio = |a: f32, b: f32| (a.max(1e-3) / b.max(1e-3)).ln().abs();
    2.0 * (1.0 - shared / union.max(1.0))
        + if kind == b.kind { 0.0 } else { 3.0 }
        + 0.6 * ratio(a.bones as f32, b.bones as f32)
        + 0.5 * ratio(a.length, b.length)
        + 0.6 * (a.down - b.down).abs()
        + if a.body == b.body { 0.0 } else { 0.7 }
        + if a.connected == b.connected { 0.0 } else { 0.5 }
}

/// Chains to copy for `shape`, the best guess first. The closest ones of the same kind
/// lead, ordered by how typical they are. When the game has few of this kind, the closest
/// ones of other kinds follow.
pub fn candidates(
    kind: Kind,
    shape: &Shape,
    allowed: impl Fn(&Reference) -> bool,
) -> Vec<&'static Reference> {
    let related = |r: &Reference| {
        r.shape.kind == kind
            && (kind != Kind::Other || r.shape.tokens.iter().any(|t| shape.tokens.contains(t)))
    };
    let mut result = typical(
        &closest(kind, shape, 7, |r| allowed(r) && related(r)),
        shape.bones,
    );
    let missing = 5usize.saturating_sub(result.len());
    let others = closest(kind, shape, missing, |r| allowed(r) && !related(r));
    result.extend(typical(&others, shape.bones));
    result
}

/// The vanilla chains most like `shape`, best first, one per fighter.
fn closest(
    kind: Kind,
    shape: &Shape,
    count: usize,
    allowed: impl Fn(&Reference) -> bool,
) -> Vec<&'static Reference> {
    let mut ranked: Vec<_> = all()
        .iter()
        .filter(|r| allowed(r))
        .map(|r| (distance(kind, shape, &r.shape), r))
        .collect();
    ranked.sort_by(|a, b| a.0.total_cmp(&b.0));
    let mut result: Vec<&Reference> = Vec::new();
    for (_, reference) in ranked {
        if result.len() == count {
            break;
        }
        if result.iter().all(|r| r.fighter != reference.fighter) {
            result.push(reference);
        }
    }
    result
}

/// The closest chains, the most typical one first: a real chain, but not an odd one out.
fn typical(candidates: &[&'static Reference], bones: usize) -> Vec<&'static Reference> {
    let mut order: Vec<(f32, &Reference)> = candidates
        .iter()
        .enumerate()
        .map(|(rank, a)| {
            let apart: f32 = candidates.iter().map(|b| a.difference(b, bones)).sum();
            // Prefer the closer chain when two are about as typical.
            (apart / candidates.len() as f32 + rank as f32 * 0.15, *a)
        })
        .collect();
    order.sort_by(|a, b| a.0.total_cmp(&b.0));
    order.into_iter().map(|(_, r)| r).collect()
}
