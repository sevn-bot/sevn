//! Links the webview asks to open in a new window (`target=_blank`, `window.open`), plan 0072 F7.
//!
//! The app never opens a second webview window. An `https://` link, or `http://` to this
//! computer's loopback address, goes to the system browser through the OpenURI portal; every
//! other scheme (`file:`, `javascript:`, `sevn:`, plain `http://` elsewhere) is dropped.

use std::net::IpAddr;
use std::time::Duration;

use tauri::Url;

const PORTAL_TIMEOUT: Duration = Duration::from_secs(10);

/// Whether a link may leave the app for the system browser.
pub fn allowed(url: &Url) -> bool {
    match url.scheme() {
        "https" => url.host_str().is_some(),
        "http" => url.host_str().is_some_and(|host| {
            let host = host.trim_start_matches('[').trim_end_matches(']');
            host.eq_ignore_ascii_case("localhost")
                || host.parse::<IpAddr>().is_ok_and(|ip| ip.is_loopback())
        }),
        _ => false,
    }
}

/// Hands an allowed link to the OpenURI portal in the background; anything else is dropped.
pub fn open(url: Url) {
    if !allowed(&url) {
        tracing::info!(
            scheme = url.scheme(),
            "a link with this scheme stays closed"
        );
        return;
    }
    tauri::async_runtime::spawn(async move {
        let request = async {
            let uri = ashpd::Uri::parse(url.as_str()).map_err(|e| e.to_string())?;
            ashpd::desktop::open_uri::OpenFileRequest::default()
                .send_uri(&uri)
                .await
                .map(|_| ())
                .map_err(|e| e.to_string())
        };
        match tokio::time::timeout(PORTAL_TIMEOUT, request).await {
            Ok(Ok(())) => {}
            Ok(Err(error)) => tracing::warn!(%error, "the OpenURI portal refused a link"),
            // The portal answers once the browser was chosen; the link may still open later.
            Err(_) => tracing::debug!("no answer from the OpenURI portal yet"),
        }
    });
}
