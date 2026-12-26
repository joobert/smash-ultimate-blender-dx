//! Auto Swing: fills in a swing.prc for a model.
pub mod body;
pub mod job;
pub mod layers;
pub mod plan;
pub mod reference;
pub mod rig;
pub mod scene;
pub mod setup;
#[cfg(test)]
mod tests;
pub mod trial;
pub mod tune;

pub const CANCELLED: &str = "Cancelled";
