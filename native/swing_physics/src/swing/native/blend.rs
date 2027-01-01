//! Animation blend settings loaded by main+0x36b58b0. The raw PRC document
//! remains the authoring source; this is a borrowed numerical view.
use super::output::PoseWeight;
use prc::{
    ParamKind, ParamList, ParamStruct,
    hash40::{Hash40, hash40},
};

fn field(data: &ParamStruct, hash: Hash40) -> Option<&ParamKind> {
    data.0.iter().find(|(h, _)| *h == hash).map(|(_, v)| v)
}
fn number(data: &ParamStruct, hash: u64) -> f32 {
    match field(data, Hash40(hash)) {
        Some(ParamKind::Float(v)) => *v,
        _ => 0.0,
    }
}
fn enabled(data: &ParamStruct, hash: u64) -> bool {
    match field(data, Hash40(hash)) {
        Some(ParamKind::Bool(v)) => *v,
        Some(ParamKind::I8(v)) => *v != 0,
        Some(ParamKind::U8(v)) => *v != 0,
        Some(ParamKind::I16(v)) => *v != 0,
        Some(ParamKind::U16(v)) => *v != 0,
        Some(ParamKind::I32(v)) => *v != 0,
        Some(ParamKind::U32(v)) => *v != 0,
        _ => false,
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum SelectionError {
    MissingDefault,
    InvalidMotion,
    InvalidBones,
}

pub struct Selection<'a> {
    pub source: Hash40,
    pub bones: &'a ParamList,
}

/// A missing motion falls back to `default`; a present malformed motion does
/// not silently select another motion. Both stored list and wrapped `bones`
/// representations are accepted as numerical views, without rewriting either.
pub fn select(data: &ParamStruct, motion: Hash40) -> Result<Selection<'_>, SelectionError> {
    let (source, entry) = if let Some(value) = field(data, motion) {
        (motion, value)
    } else {
        let key = hash40("default");
        (key, field(data, key).ok_or(SelectionError::MissingDefault)?)
    };
    let bones = match entry {
        ParamKind::List(list) => list,
        ParamKind::Struct(s) => match field(s, hash40("bones")) {
            Some(ParamKind::List(list)) => list,
            _ => return Err(SelectionError::InvalidBones),
        },
        _ => return Err(SelectionError::InvalidMotion),
    };
    Ok(Selection { source, bones })
}

impl Selection<'_> {
    /// Native selection leaves unmatched bones' settings unchanged. The caller
    /// resolves a PRC bone Hash40 to one unambiguous model bone before applying.
    pub fn bone(&self, name: Hash40) -> Option<&ParamStruct> {
        self.bones
            .0
            .iter()
            .filter_map(|b| {
                if let ParamKind::Struct(s) = b {
                    Some(s)
                } else {
                    None
                }
            })
            .find(|b| matches!(field(b,hash40("name")),Some(ParamKind::Hash(h)) if *h==name))
    }
}

/// Apply once when motion settings change. Initial blend uses the previous
/// configured final weight (+174), independently of the current evaluated +184.
pub fn apply(data: &ParamStruct, curve: &mut PoseWeight, flags: &mut u32, flags_enabled: bool) {
    curve.initial = curve.final_weight;
    curve.steady = number(data, 0xa18c3a29f);
    curve.final_weight = number(data, 0xa1ccea978);
    curve.fade_in = number(data, 0xe3247b29b);
    curve.fade_out = number(data, 0xfb54bdfa5);
    if !flags_enabled {
        *flags &= 0xfffffc40;
        return;
    }
    for (hash, bits) in [
        (0x1335dd2474, 1),
        (0xe00c77a55, 6),
        (0x108693b63e, 8),
        (0x11c492aed3, 0x30),
        (0x12acb1718d, 0x80),
        (0xbf2dfe6f4, 0x100),
        (0xea6f03616, 0x200),
    ] {
        if enabled(data, hash) {
            *flags &= !bits;
        } else {
            *flags |= bits;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn motion_fallback_does_not_hide_a_malformed_present_entry() {
        let data = ParamStruct(vec![
            (hash40("default"), ParamKind::List(ParamList(vec![]))),
            (hash40("run"), ParamKind::I8(0)),
        ]);
        assert_eq!(
            hash40("default"),
            select(&data, hash40("wait1")).unwrap().source
        );
        assert!(matches!(
            select(&data, hash40("run")),
            Err(SelectionError::InvalidMotion)
        ));
    }
    #[test]
    fn motion_transition_copies_configured_final_and_preserves_unrelated_flags() {
        let data = ParamStruct(vec![
            (Hash40(0xa18c3a29f), ParamKind::Float(0.75)),
            (Hash40(0xa1ccea978), ParamKind::Float(0.5)),
            (Hash40(0xe00c77a55), ParamKind::I16(1)),
        ]);
        let mut curve = PoseWeight {
            steady: 1.0,
            final_weight: 0.25,
            fade_in: 3.0,
            fade_out: 4.0,
            initial: 1.0,
        };
        let mut flags = 0x400;
        apply(&data, &mut curve, &mut flags, true);
        assert_eq!(0.25, curve.initial);
        assert_eq!(0.75, curve.steady);
        assert_eq!(0.5, curve.final_weight);
        assert_eq!(0x400, flags & 0x400);
        assert_eq!(0, flags & 6);
    }
    #[test]
    #[ignore = "set SSBU_SWING_FIXTURE and SSBU_SWING_NATIVE_TRACE"]
    fn local_native_blend_fields() {
        let swing = std::path::PathBuf::from(std::env::var("SSBU_SWING_FIXTURE").unwrap());
        let doc = prc::open(swing.with_file_name("swingblend.prc")).unwrap();
        let trace: serde_json::Value = serde_json::from_slice(
            &std::fs::read(std::env::var("SSBU_SWING_NATIVE_TRACE").unwrap()).unwrap(),
        )
        .unwrap();
        let sample = trace["samples"]
            .as_object()
            .unwrap()
            .values()
            .next()
            .unwrap();

        let mut native = Vec::new();
        for chain in 0..9 {
            let hex = sample["before"][format!("bones{chain}")]["hex"]
                .as_str()
                .unwrap();
            let data: Vec<_> = hex
                .as_bytes()
                .chunks_exact(2)
                .map(|b| u8::from_str_radix(std::str::from_utf8(b).unwrap(), 16).unwrap())
                .collect();
            for b in data.chunks_exact(0xe40) {
                let name = std::str::from_utf8(&b[9..9 + (b[8] >> 1) as usize])
                    .unwrap()
                    .to_lowercase();
                let values = std::array::from_fn::<_, 4, _>(|i| {
                    f32::from_le_bytes(b[0x170 + i * 4..0x174 + i * 4].try_into().unwrap())
                });
                let flags = u32::from_le_bytes(b[0x168..0x16c].try_into().unwrap());
                native.push((hash40(&name), values, flags));
            }
        }
        assert_eq!(35, native.len());
        if trace["metadata"]
            .as_str()
            .unwrap()
            .contains("motion_source=blend-controller")
        {
            let hex = sample["before"]["active_motion"]["hex"].as_str().unwrap();
            let raw: Vec<u8> = hex
                .as_bytes()
                .chunks_exact(2)
                .map(|b| u8::from_str_radix(std::str::from_utf8(b).unwrap(), 16).unwrap())
                .collect();
            let motion = Hash40(u64::from_le_bytes(raw.try_into().unwrap()) & 0xffffffffff);
            let selected = select(&doc, motion).unwrap();
            for (name, values, expected_flags) in &native {
                let entry = selected.bone(*name).expect("active native motion bone");
                let mut curve = PoseWeight {
                    steady: 0.,
                    final_weight: 0.,
                    fade_in: 0.,
                    fade_out: 0.,
                    initial: 0.,
                };
                let mut flags = 0;
                apply(entry, &mut curve, &mut flags, true);
                assert_eq!(
                    *values,
                    [
                        curve.steady,
                        curve.final_weight,
                        curve.fade_in,
                        curve.fade_out
                    ],
                    "active motion {motion} bone {name}"
                );
                assert_eq!(
                    expected_flags & 0x3bf,
                    flags & 0x3bf,
                    "active motion flags {name}"
                );
            }
            println!(
                "Verified active motion {motion} -> {} and all 35 native curves/flags",
                selected.source
            );
            return;
        }

        // The capture lacks the active motion hash. Verify field/flag loading
        // against complete matching configurations, without inventing which
        // animation was selected or claiming a selection/fallback comparison.
        let matches = doc
            .0
            .iter()
            .filter(|(motion, _)| {
                let Ok(selected) = select(&doc, *motion) else {
                    return false;
                };
                native.iter().all(|(name, values, expected_flags)| {
                    let Some(entry) = selected.bone(*name) else {
                        return false;
                    };
                    let mut curve = PoseWeight {
                        steady: 0.,
                        final_weight: 0.,
                        fade_in: 0.,
                        fade_out: 0.,
                        initial: 0.,
                    };
                    let mut flags = 0;
                    apply(entry, &mut curve, &mut flags, true);
                    [
                        curve.steady,
                        curve.final_weight,
                        curve.fade_in,
                        curve.fade_out,
                    ] == *values
                        && flags & 0x3bf == expected_flags & 0x3bf
                })
            })
            .count();
        assert!(
            matches > 0,
            "No companion PRC configuration reproduces the captured blend fields"
        );
        println!(
            "Verified all 35 blend curves/flags against {matches} matching PRC configurations; active motion selection is not captured"
        );
    }
}
