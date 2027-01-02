//! Shared helpers for the plan 0072 integration tests. Every test binary compiles the whole
//! module, and no single binary uses every helper.

// dead_code is checked per test binary, so a helper only `portals` uses counts as dead in `keys`.
// The cost: an unused helper is not reported either. Take this line out to look for one; a real
// leftover is then reported for every binary that declares `mod support`.
#![allow(dead_code)]

pub mod ids;
pub mod portal;
pub mod secret_service;
pub mod vectors;
pub mod watcher;

use sevn_app::error::{AppError, ErrorCode};

/// Asserts `result` failed with `code`, and returns the error for further checks.
#[track_caller]
pub fn expect_code<T: std::fmt::Debug>(result: Result<T, AppError>, code: ErrorCode) -> AppError {
    match result {
        Ok(value) => panic!("expected {code:?}, got Ok({value:?})"),
        Err(error) => {
            assert_eq!(error.code, code, "wrong error code: {error:?}");
            assert!(
                !error.message.trim().is_empty(),
                "the error message must say what went wrong: {error:?}"
            );
            error
        }
    }
}

/// Unwraps an `AppResult` with the error in the panic message.
#[track_caller]
pub fn ok<T>(result: Result<T, AppError>, what: &str) -> T {
    match result {
        Ok(value) => value,
        Err(error) => panic!("{what} failed: {error:?}"),
    }
}
