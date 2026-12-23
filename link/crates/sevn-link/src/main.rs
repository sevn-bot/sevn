//! `sevn-link` binary entry point.

use sevn_link::bridge;
use sevn_link::config::Config;
use tracing_subscriber::EnvFilter;

fn init_logging(json: bool) {
    let filter = EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info"));
    if json {
        let _ = tracing_subscriber::fmt()
            .json()
            .with_env_filter(filter)
            .with_writer(std::io::stderr)
            .try_init();
    } else {
        let _ = tracing_subscriber::fmt()
            .with_env_filter(filter)
            .with_writer(std::io::stderr)
            .try_init();
    }
}

#[tokio::main]
async fn main() {
    let config = match Config::parse(std::env::args().skip(1)) {
        Ok(config) => config,
        Err(err) => {
            eprintln!("sevn-link: {err}");
            std::process::exit(2);
        }
    };
    init_logging(config.log_json);
    if let Err(err) = bridge::run(config).await {
        tracing::error!(error = %err, "sevn-link stopped");
        std::process::exit(1);
    }
}
