//! Desktop notifications with actions (plan 0072 D5).
//!
//! `tauri-plugin-notification` delivers no action callbacks on Linux desktops, so the app talks
//! to `org.freedesktop.Notifications` through `notify-rust` (the plugin's own backend) and turns
//! `ActionInvoked` into a [`NOTIFY_ACTION_EVENT`] for the webview.

use serde::{Deserialize, Serialize};

use crate::error::{AppError, AppResult, ErrorCode};

pub const NOTIFY_ACTION_EVENT: &str = "sevn://notify-action";

/// The only action ids a notification may carry.
const ACTION_IDS: [&str; 3] = ["open", "approve", "deny"];
const MAX_ACTIONS: usize = 3;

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

/// `InvalidInput` for an empty title, more than three actions, or an unknown action id.
pub fn validate(req: &NotifyRequest) -> AppResult<()> {
    if req.title.trim().is_empty() {
        return Err(invalid("a notification needs a title"));
    }
    if req.actions.len() > MAX_ACTIONS {
        return Err(invalid("a notification has at most three actions"));
    }
    if let Some(action) = req
        .actions
        .iter()
        .find(|action| !ACTION_IDS.contains(&action.id.as_str()))
    {
        return Err(invalid(format!(
            "unknown notification action {:?}: use open, approve or deny",
            action.id
        )));
    }
    Ok(())
}

fn invalid(message: impl Into<String>) -> AppError {
    AppError::new(ErrorCode::InvalidInput, message)
}

/// The action a server reported, as a [`NotifyActionEvent`] action id. A click on the
/// notification body (`default`) opens; closing it is no action.
#[cfg(target_os = "linux")]
fn action_id(response: &notify_rust::NotificationResponse) -> Option<String> {
    use notify_rust::NotificationResponse;
    match response {
        NotificationResponse::Default => Some("open".to_owned()),
        NotificationResponse::Action(id) if ACTION_IDS.contains(&id.as_str()) => Some(id.clone()),
        _ => None,
    }
}

/// Escapes the markup a notification server may render in the body.
#[cfg(target_os = "linux")]
fn plain(text: &str) -> String {
    text.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
}

/// Shows a validated notification. `on_action` runs once if the user picks an action.
#[cfg(target_os = "linux")]
pub async fn show<F>(req: NotifyRequest, on_action: F) -> AppResult<()>
where
    F: FnOnce(NotifyActionEvent) + Send + 'static,
{
    validate(&req)?;
    let mut notification = notify_rust::Notification::new();
    notification
        .appname("sevn")
        .icon("sevn-app")
        .summary(&req.title)
        .body(&plain(&req.body));
    for action in &req.actions {
        notification.action(&action.id, &action.label);
    }
    let handle = notification.show_async().await.map_err(|error| {
        AppError::new(
            ErrorCode::Unavailable,
            format!("no notification server answered: {error}"),
        )
    })?;
    if req.actions.is_empty() {
        return Ok(());
    }
    let tag = req.tag;
    tauri::async_runtime::spawn(async move {
        let mut chosen = None;
        handle
            .wait_for_action_async(|response| chosen = action_id(response))
            .await;
        if let Some(action) = chosen {
            on_action(NotifyActionEvent { tag, action });
        }
    });
    Ok(())
}

/// Desktop notifications are a Linux feature of this app.
#[cfg(not(target_os = "linux"))]
pub async fn show<F>(req: NotifyRequest, _on_action: F) -> AppResult<()>
where
    F: FnOnce(NotifyActionEvent) + Send + 'static,
{
    validate(&req)?;
    Err(AppError::new(
        ErrorCode::Unavailable,
        "desktop notifications need a Linux notification server",
    ))
}
