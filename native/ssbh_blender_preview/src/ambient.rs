//! SHAN/TPCB ambient probes (`chara.shpcanim`, `stage.shpcanim`), as Ultimate Studio reads them.
//! Format research: https://github.com/ultimate-research/shpc (MIT).

const BASIS_MIN: [f32; 4] = [0.1481, -0.2962, -0.08551, 0.35544];
const BASIS_SCALE: [f32; 4] = [0.32573469, 0.32573469, 0.32573469, 0.28209451];
const MAX_COUNT: usize = 100_000;

#[derive(Clone, Debug)]
struct ProbeFrame {
    frame: u32,
    dimensions: [u32; 3],
    min: [f32; 3],
    spacing: [f32; 3],
    /// Position and three coefficient rows per probe, as the shader reads them.
    data: Vec<[f32; 4]>,
    has_positions: bool,
}

#[derive(Clone, Debug)]
pub struct AmbientAnimation {
    frames: Vec<ProbeFrame>,
}

/// The arguments of `RenderModel::set_ambient_probes`. The default is no probes.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct PackedAmbient {
    pub data: Vec<[f32; 4]>,
    pub min: [f32; 4],
    pub spacing: [f32; 4],
    pub dimensions: [u32; 4],
}

fn u32_at(bytes: &[u8], pos: usize) -> Result<u32, String> {
    let value = pos.checked_add(4).and_then(|end| bytes.get(pos..end));
    let value = value.ok_or("Truncated ambient file")?;
    Ok(u32::from_le_bytes(value.try_into().unwrap()))
}

fn f32_at(bytes: &[u8], pos: usize) -> Result<f32, String> {
    let value = f32::from_bits(u32_at(bytes, pos)?);
    if value.is_finite() {
        Ok(value)
    } else {
        Err("Non-finite ambient data".into())
    }
}

fn xyz(bytes: &[u8], pos: usize) -> Result<[f32; 3], String> {
    Ok([f32_at(bytes, pos)?, f32_at(bytes, pos + 4)?, f32_at(bytes, pos + 8)?])
}

impl AmbientAnimation {
    pub fn parse(bytes: &[u8]) -> Result<Self, String> {
        let blocks: Vec<(u32, usize)> = match bytes.get(..4) {
            Some(b"SHAN") => {
                let count = u32_at(bytes, 8)? as usize;
                if count == 0 || count > MAX_COUNT || 128 + count * 8 > bytes.len() {
                    return Err("Invalid ambient frame table".into());
                }
                (0..count)
                    .map(|i| {
                        Ok((
                            u32_at(bytes, 128 + i * 4)?,
                            u32_at(bytes, 128 + count * 4 + i * 4)? as usize,
                        ))
                    })
                    .collect::<Result<_, String>>()?
            }
            Some(b"TPCB") => vec![(0, 0)],
            _ => return Err("Expected SHAN or TPCB ambient data".into()),
        };
        let frames = blocks
            .into_iter()
            .map(|(frame, base)| parse_block(bytes, frame, base))
            .collect::<Result<Vec<_>, _>>()?;
        if frames.windows(2).any(|w| w[1].frame < w[0].frame) {
            return Err("Ambient frames are out of order".into());
        }
        Ok(Self { frames })
    }

    pub fn is_animated(&self) -> bool {
        self.frames.len() > 1
    }

    /// The probes at `frame`. Grids that match are blended in time, others are stepped.
    pub fn sample(&self, frame: f32) -> PackedAmbient {
        let i = self
            .frames
            .partition_point(|f| f.frame as f32 <= frame)
            .saturating_sub(1);
        let mut result = self.frames[i].clone();
        if let Some(next) = self.frames.get(i + 1) {
            let same_positions = result.has_positions == next.has_positions
                && (!result.has_positions
                    || result
                        .data
                        .iter()
                        .step_by(4)
                        .eq(next.data.iter().step_by(4)));
            if result.dimensions == next.dimensions
                && result.data.len() == next.data.len()
                && same_positions
            {
                let span = (next.frame - result.frame).max(1) as f32;
                let t = ((frame - result.frame as f32) / span).clamp(0.0, 1.0);
                for axis in 0..3 {
                    result.min[axis] += (next.min[axis] - result.min[axis]) * t;
                    result.spacing[axis] += (next.spacing[axis] - result.spacing[axis]) * t;
                }
                for (a, b) in result.data.iter_mut().zip(&next.data) {
                    for (a, b) in a.iter_mut().zip(b) {
                        *a += (b - *a) * t;
                    }
                }
            }
        }
        result.pack()
    }
}

fn parse_block(bytes: &[u8], frame: u32, base: usize) -> Result<ProbeFrame, String> {
    if bytes.get(base..).and_then(|b| b.get(..4)) != Some(b"TPCB") {
        return Err("Invalid ambient probe block".into());
    }
    let count = u32_at(bytes, base + 92)? as usize;
    if count == 0 || count > MAX_COUNT {
        return Err("Invalid ambient probe count".into());
    }
    let indices = u32_at(bytes, base + 4)? as usize;
    let coefficients = u32_at(bytes, base + 8)? as usize;
    let positions = u32_at(bytes, base + 12)? as usize;
    if coefficients == 0 {
        return Err("Missing ambient coefficients".into());
    }
    let offset = f32_at(bytes, base + 84)?;
    let scale = f32_at(bytes, base + 88)?;
    let min = xyz(bytes, base + 56)?;
    let mut data = Vec::with_capacity(count * 4);
    for cell in 0..count {
        let index = if indices == 0 {
            cell
        } else {
            let start = base + indices + cell * 2;
            let raw = bytes.get(start..start + 2).ok_or("Truncated ambient index table")?;
            u16::from_le_bytes(raw.try_into().unwrap()) as usize
        };
        if index >= count {
            return Err("Ambient probe index out of range".into());
        }
        let start = base + coefficients + index * 12;
        let raw = bytes.get(start..start + 12).ok_or("Truncated ambient coefficients")?;
        let position = if positions == 0 {
            min
        } else {
            xyz(bytes, base + positions + cell * 12)?
        };
        data.push([position[0], position[1], position[2], 0.0]);
        for c in 0..3 {
            data.push(std::array::from_fn(|k| {
                BASIS_MIN[k] + BASIS_SCALE[k] * (offset + scale * raw[c * 4 + 3 - k] as f32)
            }));
        }
    }
    Ok(ProbeFrame {
        frame,
        dimensions: [
            u32_at(bytes, base + 20)?,
            u32_at(bytes, base + 24)?,
            u32_at(bytes, base + 28)?,
        ],
        min,
        spacing: xyz(bytes, base + 32)?,
        data,
        has_positions: positions != 0,
    })
}

impl ProbeFrame {
    fn pack(self) -> PackedAmbient {
        let count = self.data.len() as u64 / 4;
        let cells = self
            .dimensions
            .iter()
            .try_fold(1u64, |total, n| total.checked_mul(u64::from(*n)));
        // Anything else is looked up by the nearest stored position.
        let regular = cells == Some(count);
        let dims = if regular { self.dimensions } else { [1; 3] };
        let spacing = self.spacing.map(|v| v.abs().max(1e-6));
        PackedAmbient {
            data: self.data,
            min: [self.min[0], self.min[1], self.min[2], 0.0],
            spacing: [spacing[0], spacing[1], spacing[2], regular as u32 as f32],
            dimensions: [dims[0], dims[1], dims[2], count as u32],
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Two probes along X, with every coefficient byte set to `value`.
    fn block(value: u8, positions: bool) -> Vec<u8> {
        let mut b = vec![0u8; 96];
        b[..4].copy_from_slice(b"TPCB");
        let mut put = |at: usize, v: u32| b[at..at + 4].copy_from_slice(&v.to_le_bytes());
        put(8, 96);
        put(12, if positions { 120 } else { 0 });
        (put(20, 2), put(24, 1), put(28, 1));
        for (i, v) in [10.0f32, 1.0, 1.0].iter().enumerate() {
            put(32 + i * 4, v.to_bits());
        }
        put(56, (-5.0f32).to_bits());
        put(88, (1.0f32 / 255.0).to_bits());
        put(92, 2);
        b.extend([value; 24]);
        if positions {
            for v in [-5.0f32, 0.0, 0.0, 5.0, 0.0, 0.0] {
                b.extend(v.to_le_bytes());
            }
        }
        b
    }

    fn animation(first: u8, last: u8) -> Vec<u8> {
        let (a, b) = (block(first, false), block(last, false));
        let mut out = vec![0u8; 128];
        out[..4].copy_from_slice(b"SHAN");
        out[8..12].copy_from_slice(&2u32.to_le_bytes());
        for v in [0u32, 10, 144, 144 + a.len() as u32] {
            out.extend(v.to_le_bytes());
        }
        out.extend(a);
        out.extend(b);
        out
    }

    #[test]
    fn reads_a_regular_grid() {
        let packed = AmbientAnimation::parse(&block(255, true)).unwrap().sample(0.0);
        assert_eq!(packed.dimensions, [2, 1, 1, 2]);
        assert_eq!(packed.spacing, [10.0, 1.0, 1.0, 1.0]);
        assert_eq!(packed.data.len(), 8);
        assert_eq!(packed.data[4], [5.0, 0.0, 0.0, 0.0]);
        for k in 0..4 {
            assert!((packed.data[1][k] - (BASIS_MIN[k] + BASIS_SCALE[k])).abs() < 1e-5);
        }
    }

    #[test]
    fn blends_between_frames_and_holds_the_ends() {
        let anim = AmbientAnimation::parse(&animation(0, 255)).unwrap();
        assert!(anim.is_animated());
        let at = |frame| anim.sample(frame).data[1][3];
        assert!((at(-3.0) - BASIS_MIN[3]).abs() < 1e-5);
        assert!((at(5.0) - (BASIS_MIN[3] + BASIS_SCALE[3] * 0.5)).abs() < 1e-5);
        assert!((at(99.0) - (BASIS_MIN[3] + BASIS_SCALE[3])).abs() < 1e-5);
    }

    #[test]
    fn rejects_damaged_files() {
        assert!(AmbientAnimation::parse(b"").is_err());
        assert!(AmbientAnimation::parse(b"NOPE").is_err());
        let good = animation(1, 2);
        for end in [4, 100, 130, 150, good.len() - 1] {
            assert!(AmbientAnimation::parse(&good[..end]).is_err(), "{end}");
        }
    }
}
