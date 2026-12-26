//! Keep-out planes of `isskirt` chains.
//!
//! When a chain sets `isskirt`, the loader does not collide its bones with the
//! listed shapes. It looks at the rest pose once and turns the shapes into planes:
//!
//! 1. For every listed shape it takes the surface point closest to the bone's tail
//!    and the direction from the shape to the tail.
//! 2. It drops a plane that another plane already covers.
//! 3. It keeps the first two and attaches them to the shape's (start) bone.
//!
//! A bone can therefore never end up on the far side of a leg. The planes are
//! resolved after the connections, in the slots of
//! [collide_environment](super::contacts::collide_environment).
//! Found in the 13.0.5 loader at main+0x36bfc58..0x36c1484 and in the update at
//! main+0x3692978..0x3692a18.
use super::{binding, contacts::Shape, model::LocalShape};
use glam::{Mat4, Vec3};
use ssbh_data::skel_data::SkelData;

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Wall {
    pub bone: usize,
    /// A point on the plane and its unit normal, in the space of `bone`.
    pub point: Vec3,
    pub normal: Vec3,
}

#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Walls(pub [Option<Wall>; 2]);

impl Walls {
    pub fn is_empty(&self) -> bool {
        self.0.iter().all(Option::is_none)
    }

    pub fn world(&self, worlds: &[Mat4]) -> [Shape; 2] {
        self.0.map(|wall| match wall {
            None => Shape::Inactive,
            Some(wall) => {
                let world = worlds[wall.bone];
                Shape::Plane {
                    point: binding::point(world, wall.point),
                    normal: world.transform_vector3(wall.normal).normalize_or_zero(),
                }
            }
        })
    }
}

/// The rest pose of every bone in model space.
pub fn rest_worlds(skel: &SkelData) -> Vec<Mat4> {
    skel.bones
        .iter()
        .map(|bone| {
            let mut world = bone.transform;
            let mut parent = bone.parent_index;
            // Bounded, so a cyclic skeleton cannot hang the loader.
            for _ in 0..skel.bones.len() {
                let Some(next) = parent.and_then(|i| skel.bones.get(i)) else {
                    break;
                };
                world = next.transform * world;
                parent = next.parent_index;
            }
            world
        })
        .collect()
}

/// The surface point of `shape` that faces `tail`, the direction towards the tail,
/// and the bone the wall hangs on. Planes have no surface point of their own.
fn surface(shape: &LocalShape, rest: &[Mat4], tail: Vec3) -> Option<(usize, Vec3, Vec3)> {
    let round = |bone: usize, center: Vec3, radius: f32| {
        let normal = (tail - center).normalize_or_zero();
        (bone, center + normal * radius, normal)
    };
    match *shape {
        LocalShape::Sphere {
            bone,
            center,
            radius,
        } => Some(round(bone, binding::point(rest[bone], center), radius)),
        // The game treats an ellipsoid as a sphere with its X radius here.
        LocalShape::Ellipsoid {
            bone, center, axes, ..
        } => Some(round(bone, binding::point(rest[bone], center), axes.x)),
        // Only the start radius is used, even when the capsule is tapered.
        LocalShape::Capsule {
            start,
            end,
            start_offset,
            end_offset,
            start_radius,
            ..
        } => {
            let a = binding::point(rest[start], start_offset);
            let axis = binding::point(rest[end], end_offset) - a;
            let length2 = axis.length_squared();
            let t = if length2 > 0.0 {
                ((tail - a).dot(axis) / length2).clamp(0.0, 1.0)
            } else {
                0.0
            };
            Some(round(start, a + axis * t, start_radius))
        }
        LocalShape::Oval {
            start,
            end,
            start_offset,
            end_offset,
            radius,
        } => {
            let a = binding::point(rest[start], start_offset);
            let b = binding::point(rest[end], end_offset);
            let half = (b - a).length() * 0.5;
            let major = 2.0 * (radius * radius + half * half).sqrt();
            let (to_a, to_b) = (tail - a, tail - b);
            let sum = to_a.length() + to_b.length();
            if sum <= 0.0 {
                return None;
            }
            let normal = (to_a.normalize_or_zero() + to_b.normalize_or_zero()).normalize_or_zero();
            let foot = a + (b - a) * (to_a.length() / sum);
            Some((start, foot + (tail - foot) * (major / sum), normal))
        }
        LocalShape::Plane { .. } => None,
    }
}

pub fn build<'a>(rest: &[Mat4], tail: Vec3, shapes: impl Iterator<Item = &'a LocalShape>) -> Walls {
    let faces: Vec<_> = shapes
        .filter_map(|shape| surface(shape, rest, tail))
        .collect();
    let mut kept = vec![true; faces.len()];
    for i in 0..faces.len() {
        if !kept[i] {
            continue;
        }
        let (_, point, normal) = faces[i];
        for j in i + 1..faces.len() {
            if !kept[j] {
                continue;
            }
            let (_, other_point, other_normal) = faces[j];
            if (other_point - point).dot(normal) <= 0.0 {
                kept[j] = false;
            }
            if (point - other_point).dot(other_normal) < 0.0 {
                kept[i] = false;
            }
        }
    }
    let mut walls =
        faces
            .iter()
            .zip(kept)
            .filter(|(_, kept)| *kept)
            .map(|(&(bone, point, normal), _)| {
                let inverse = rest[bone].inverse();
                Wall {
                    bone,
                    point: inverse.transform_point3(point),
                    normal: inverse.transform_vector3(normal),
                }
            });
    Walls([walls.next(), walls.next()])
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sphere(center: Vec3, radius: f32) -> LocalShape {
        LocalShape::Sphere {
            bone: 0,
            center,
            radius,
        }
    }

    #[test]
    fn walls_face_the_tail_and_follow_their_bone() {
        let rest = [Mat4::from_translation(Vec3::Y)];
        let walls = build(
            &rest,
            Vec3::new(5.0, 1.0, 0.0),
            [sphere(Vec3::ZERO, 2.0)].iter(),
        );
        let wall = walls.0[0].unwrap();
        assert_eq!((Vec3::X * 2.0, Vec3::X), (wall.point, wall.normal));
        assert!(walls.0[1].is_none());

        let turned = [Mat4::from_rotation_z(std::f32::consts::FRAC_PI_2)];
        let [Shape::Plane { point, normal }, Shape::Inactive] = walls.world(&turned) else {
            panic!("expected one plane");
        };
        assert!((point - Vec3::Y * 2.0).length() < 1e-5);
        assert!((normal - Vec3::Y).length() < 1e-5);
    }

    #[test]
    fn covered_shapes_are_dropped_and_two_walls_remain() {
        let rest = [Mat4::IDENTITY];
        let tail = Vec3::new(5.0, 0.0, 0.0);
        // The second sphere lies behind the wall of the first one.
        let walls = build(
            &rest,
            tail,
            [sphere(Vec3::ZERO, 2.0), sphere(Vec3::X * -1.0, 1.0)].iter(),
        );
        assert_eq!(1, walls.0.iter().flatten().count());
        let corners = [
            sphere(Vec3::new(5.0, 4.0, 0.0), 1.0),
            sphere(Vec3::new(5.0, -4.0, 0.0), 1.0),
            sphere(Vec3::new(5.0, 0.0, 4.0), 1.0),
        ];
        let walls = build(&rest, tail, corners.iter());
        assert_eq!(-Vec3::Y, walls.0[0].unwrap().normal);
        assert_eq!(Vec3::Y, walls.0[1].unwrap().normal);
    }

    #[test]
    fn tapered_capsules_use_their_start_radius() {
        let rest = [Mat4::IDENTITY, Mat4::from_translation(Vec3::Y * -4.0)];
        let capsule = LocalShape::Capsule {
            start: 0,
            end: 1,
            start_offset: Vec3::ZERO,
            end_offset: Vec3::ZERO,
            start_radius: 1.5,
            end_radius: 0.5,
        };
        let walls = build(&rest, Vec3::new(3.0, -2.0, 0.0), [capsule].iter());
        let wall = walls.0[0].unwrap();
        assert!((wall.point - Vec3::new(1.5, -2.0, 0.0)).length() < 1e-5);
    }
}
