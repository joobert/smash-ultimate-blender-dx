//! Native swing physics solver and preview, independent of any renderer.
use ::prc::hash40::Hash40;
use glam::Mat4;
use serde::Deserialize;
use ssbh_data::skel_data::{BillboardType, BoneData, SkelData};
use std::collections::HashSet;

pub const MAX_BONE_COUNT: usize = 512;

pub mod animation;
pub mod auto;
pub(crate) mod native;
pub mod prc;
pub mod preview;

#[derive(Deserialize)]
pub struct SkeletonInput {
    bones: Vec<BoneInput>,
}

#[derive(Deserialize)]
struct BoneInput {
    name: String,
    parent_index: Option<usize>,
    transform: [f32; 16],
}

impl SkeletonInput {
    pub fn from_json(metadata: &[u8]) -> Result<SkelData, String> {
        let input: Self = serde_json::from_slice(metadata)
            .map_err(|error| format!("Invalid swing skeleton metadata: {error}"))?;
        input.build()
    }

    pub fn build(self) -> Result<SkelData, String> {
        let count = self.bones.len();
        if !(1..=MAX_BONE_COUNT).contains(&count) {
            return Err(format!(
                "Swing preview requires between 1 and {MAX_BONE_COUNT} bones"
            ));
        }
        let mut bones = Vec::with_capacity(count);
        for bone in self.bones {
            let transform = Mat4::from_cols_array(&bone.transform);
            if bone.name.is_empty()
                || bone.parent_index.is_some_and(|parent| parent >= count)
                || !is_valid_transform(transform)
            {
                return Err(format!(
                    "Invalid rest transform or parent for bone {:?}",
                    bone.name
                ));
            }
            bones.push(BoneData {
                name: bone.name,
                parent_index: bone.parent_index,
                transform,
                billboard_type: BillboardType::Disabled,
            });
        }
        for index in 0..count {
            let mut current = Some(index);
            for _ in 0..count {
                current = current.and_then(|i| bones[i].parent_index);
            }
            if current.is_some() {
                return Err("Cyclic skeleton hierarchy".into());
            }
        }
        Ok(SkelData {
            major_version: 1,
            minor_version: 0,
            bones,
        })
    }
}

pub fn is_valid_transform(matrix: Mat4) -> bool {
    let determinant = matrix.determinant();
    matrix.is_finite() && determinant.is_finite() && determinant.abs() >= f32::MIN_POSITIVE
}

// Chain endpoints are resolved by lowercase Hash40, rejecting ambiguous
// skeletons and requiring a single parent path from the tail to the root.
pub fn resolve_chain(skel: &SkelData, start: Hash40, end: Hash40) -> Result<Vec<usize>, String> {
    let resolve = |hash| {
        let indices: Vec<_> = skel
            .bones
            .iter()
            .enumerate()
            .filter(|(_, b)| Hash40::new(&b.name.to_lowercase()) == hash)
            .map(|(i, _)| i)
            .collect();
        match indices.as_slice() {
            [i] => Ok(*i),
            [] => Err(format!("Unresolved bone {hash}")),
            _ => Err(format!("Ambiguous bone {hash}")),
        }
    };
    let start = resolve(start)?;
    let mut current = resolve(end)?;
    let mut chain = Vec::new();
    let mut seen = HashSet::new();
    loop {
        if !seen.insert(current) {
            return Err("Cycle in skeleton hierarchy".into());
        }
        let bone = skel
            .bones
            .get(current)
            .ok_or("Invalid parent index in skeleton")?;
        chain.push(current);
        if current == start {
            chain.reverse();
            return Ok(chain);
        }
        current = bone
            .parent_index
            .ok_or("End bone is not a descendant of start bone")?;
    }
}
