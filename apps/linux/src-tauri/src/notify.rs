//! Desktop notifications with actions (plan 0072 D5).

use serde::{Deserialize, Serialize};

use crate::error::{AppError, AppResult};

pub const NOTIFY_ACTION_EVENT: &str = "sevn://notify-action";

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct NotifyAction {
    pub id: String,
    pub label: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct NotifyRequest {
    pub title: String,
    pub body: String,
    pub actions: Vec<NotifyAction>,
    pub tag: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct NotifyActionEvent {
    pub tag: String,
    pub action: String,
}

pub fn validate(_req: &NotifyRequest) -> AppResult<()> {
    Err(AppError::not_implemented())
}
