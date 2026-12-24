//! rcm 앱의 엔진. 실제 전송은 뒤에 켜 둔 rclone이 하고, 여기서는 무엇을 할지 정하고 진행을 지켜본다.

pub mod engine;
pub mod error;
pub mod paths;
pub mod plan;
pub mod rclone;
pub mod scan;
pub mod store;

pub use error::{Error, Res};
