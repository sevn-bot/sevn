//! Shared helpers for the plan 0072 integration tests. Every test binary compiles the whole
//! module, so items one binary does not use are allowed to be dead there.

#[allow(dead_code)] // Shared by several integration test binaries; not every one uses each helper.
pub mod ids;
#[allow(dead_code)]
pub mod portal;
#[allow(dead_code)]
pub mod secret_service;
#[allow(dead_code)]
pub mod vectors;
#[allow(dead_code)]
pub mod watcher;

use sevn_app::error::{AppError, ErrorCode};

/// Asserts `result` failed with `code`, and returns the error for further checks.
#[allow(dead_code)]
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
#[allow(dead_code)]
#[track_caller]
pub fn ok<T>(result: Result<T, AppError>, what: &str) -> T {
    match result {
        Ok(value) => value,
        Err(error) => panic!("{what} failed: {error:?}"),
    }
}
