//! `sevn-link` binary entry point.

use sevn_link::config::Config;
use sevn_link::{bridge, selftest};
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
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.first().map(String::as_str) == Some("selftest") {
        if let Err(err) = selftest::run(&args[1..]) {
            eprintln!("sevn-link selftest: {err}");
            std::process::exit(2);
        }
        return;
    }
    let config = match Config::parse(args) {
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
