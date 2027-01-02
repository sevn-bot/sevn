//! UniFFI surface tests for sevn-link-ffi (plan 0068 W1.2, D2).

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{Arc, Mutex, OnceLock};
use std::thread::ThreadId;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use sevn_link_ffi::{
    Channel, HandshakeSigner, LinkClient, LinkConfig, LinkListener, LinkRelayCredentials,
    LinkState, Signaling, VideoListener,
};

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../..")
        .canonicalize()
        .expect("repo root")
}

fn target_dir() -> PathBuf {
    match std::env::var_os("CARGO_TARGET_DIR") {
        Some(value) => PathBuf::from(value),
        None => repo_root().join("link/target"),
    }
}

fn ffi_library() -> PathBuf {
    target_dir().join("debug").join("libsevn_link_ffi.a")
}

fn generated_swift() -> &'static str {
    static GENERATED: OnceLock<String> = OnceLock::new();
    GENERATED.get_or_init(|| {
        let root = repo_root();
        let status = Command::new("cargo")
            .args(["build", "--manifest-path"])
            .arg(root.join("link/Cargo.toml"))
            .args(["-p", "sevn-link-ffi", "--lib"])
            .status()
            .expect("run cargo build for sevn-link-ffi");
        assert!(
            status.success(),
            "cargo build -p sevn-link-ffi --lib failed"
        );
        let lib = ffi_library();
        assert!(
            lib.is_file(),
            "FFI library missing after build: {}",
            lib.display()
        );
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|value| value.as_nanos())
            .unwrap_or(0);
        let out = std::env::temp_dir().join(format!(
            "sevn-link-ffi-bindings-{}-{nanos}",
            std::process::id()
        ));
        fs::create_dir_all(&out).expect("create temp dir");
        let output = Command::new(env!("CARGO_BIN_EXE_uniffi-bindgen"))
            .current_dir(root.join("link"))
            .args([
                "generate",
                "--no-format",
                "--language",
                "swift",
                "--out-dir",
            ])
            .arg(&out)
            .arg(&lib)
            .output()
            .expect("run uniffi-bindgen");
        assert!(
            output.status.success(),
            "uniffi-bindgen failed:\n{}\n{}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
        let swift = out.join("SevnLink.swift");
        let text = fs::read_to_string(&swift).expect("read generated SevnLink.swift");
        let _ = fs::remove_dir_all(&out);
        text
    })
}

fn protocol_methods(swift: &str) -> BTreeMap<String, BTreeSet<String>> {
    let mut protocols: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    let mut current: Option<String> = None;
    for line in swift.lines() {
        let trimmed = line.trim();
        if let Some(rest) = trimmed.strip_prefix("public protocol ") {
            let name = rest
                .split([':', ' ', '{'])
                .next()
                .expect("protocol name")
                .to_owned();
            protocols.insert(name.clone(), BTreeSet::new());
            current = Some(name);
            continue;
        }
        if let Some(name) = current.clone() {
            if trimmed == "}" {
                current = None;
                continue;
            }
            if let Some(rest) = trimmed.strip_prefix("func ") {
                let method = rest.split('(').next().expect("method name").trim();
                protocols
                    .get_mut(&name)
                    .expect("current protocol")
                    .insert(method.to_owned());
            }
        }
    }
    protocols
}

fn normalize_signature(text: &str) -> String {
    let collapsed = text.split_whitespace().collect::<Vec<_>>().join(" ");
    collapsed
        .replace(")throws", ") throws")
        .replace(" )", ")")
        .trim()
        .to_owned()
}

fn class_methods(swift: &str) -> BTreeMap<String, String> {
    let mut methods = BTreeMap::new();
    for line in swift.lines() {
        let trimmed = line.trim();
        if let Some(rest) = trimmed.strip_prefix("open func ") {
            let head = rest.split('{').next().expect("method signature").trim();
            let name = head.split('(').next().expect("method name").trim();
            methods.insert(name.to_owned(), normalize_signature(head));
        } else if let Some(rest) = trimmed.strip_prefix("public convenience init(") {
            let head = rest.split('{').next().expect("init signature").trim();
            let normalized = normalize_signature(&format!("init({head}"));
            methods.insert("new".to_owned(), normalized);
        }
    }
    methods
}

#[test]
fn exported_api_matches_d2() {
    let swift = generated_swift();

    let protocols = protocol_methods(swift);
    let expected_protocols: BTreeMap<String, BTreeSet<String>> = BTreeMap::from([
        (
            "LinkClientProtocol".to_owned(),
            [
                "close",
                "connect",
                "onAnswer",
                "onCandidate",
                "openStream",
                "sendBinary",
                "sendText",
                "setListener",
                "startVideo",
            ]
            .into_iter()
            .map(str::to_owned)
            .collect(),
        ),
        (
            "Signaling".to_owned(),
            ["sendCandidate", "sendOffer"]
                .into_iter()
                .map(str::to_owned)
                .collect(),
        ),
        (
            "HandshakeSigner".to_owned(),
            ["sign", "verifyHost"]
                .into_iter()
                .map(str::to_owned)
                .collect(),
        ),
        (
            "LinkListener".to_owned(),
            ["onBinary", "onClose", "onOpen", "onState", "onText"]
                .into_iter()
                .map(str::to_owned)
                .collect(),
        ),
        (
            "VideoListener".to_owned(),
            ["onFrame"].into_iter().map(str::to_owned).collect(),
        ),
    ]);
    assert_eq!(protocols, expected_protocols);

    let methods = class_methods(swift);
    let expected_methods: BTreeMap<String, String> = BTreeMap::from([
        ("close".to_owned(), "close()".to_owned()),
        (
            "connect".to_owned(),
            "connect(signaling: Signaling, signer: HandshakeSigner) throws".to_owned(),
        ),
        ("new".to_owned(), "init(config: LinkConfig)".to_owned()),
        (
            "onAnswer".to_owned(),
            "onAnswer(sdp: String, candidates: [String])".to_owned(),
        ),
        (
            "onCandidate".to_owned(),
            "onCandidate(candidate: String)".to_owned(),
        ),
        (
            "openStream".to_owned(),
            "openStream(id: String) -> StreamHandle".to_owned(),
        ),
        (
            "sendBinary".to_owned(),
            "sendBinary(channel: Channel, bytes: Data)".to_owned(),
        ),
        (
            "sendText".to_owned(),
            "sendText(channel: Channel, text: String)".to_owned(),
        ),
        (
            "setListener".to_owned(),
            "setListener(listener: LinkListener)".to_owned(),
        ),
        (
            "startVideo".to_owned(),
            "startVideo(listener: VideoListener)".to_owned(),
        ),
    ]);
    assert_eq!(methods, expected_methods);

    let lowered = swift.to_lowercase();
    for forbidden in [
        "fingerprint",
        "signing_key",
        "private_key",
        "client_secret",
        "host_secret",
    ] {
        assert!(
            !lowered.contains(forbidden),
            "exported Swift API mentions {forbidden}"
        );
    }
}

#[test]
fn test_generated_swift_bindings_in_sync() {
    let generated = generated_swift();
    let committed_path =
        repo_root().join("apps/apple/Packages/SevnLink/Sources/SevnLink/SevnLink.swift");
    let committed = fs::read_to_string(&committed_path)
        .unwrap_or_else(|err| panic!("read {}: {err}", committed_path.display()));
    if committed != generated {
        let mut detail = String::new();
        for (index, (left, right)) in committed.lines().zip(generated.lines()).enumerate() {
            if left != right {
                detail = format!(
                    "first difference at line {}:\n committed: {left}\n generated: {right}",
                    index + 1
                );
                break;
            }
        }
        if detail.is_empty() {
            detail = format!(
                "line counts differ: committed {}, generated {}",
                committed.lines().count(),
                generated.lines().count()
            );
        }
        panic!(
            "{} is out of sync with sevn-link-ffi; regenerate it with `make build-xcframework` or the bindings script\n{detail}",
            committed_path.display()
        );
    }
}

#[derive(Clone, Default)]
struct ThreadLog {
    entries: Arc<Mutex<Vec<(&'static str, ThreadId)>>>,
}

impl ThreadLog {
    fn record(&self, name: &'static str) {
        self.entries
            .lock()
            .expect("thread log")
            .push((name, std::thread::current().id()));
    }

    fn snapshot(&self) -> Vec<(&'static str, ThreadId)> {
        self.entries.lock().expect("thread log").clone()
    }
}

#[derive(Clone)]
struct RecordingSignaling {
    log: ThreadLog,
}

impl Signaling for RecordingSignaling {
    fn send_offer(&self, _sdp: String) {
        self.log.record("send_offer");
    }

    fn send_candidate(&self, _candidate: String) {
        self.log.record("send_candidate");
    }
}

#[derive(Clone)]
struct NoopSigner {
    calls: Arc<Mutex<usize>>,
}

impl HandshakeSigner for NoopSigner {
    fn sign(&self, payload: Vec<u8>) -> Vec<u8> {
        *self.calls.lock().expect("signer calls") += 1;
        payload
    }

    fn verify_host(&self, _payload: Vec<u8>, _sig: Vec<u8>) -> bool {
        *self.calls.lock().expect("signer calls") += 1;
        false
    }
}

#[derive(Clone)]
struct RecordingListener {
    log: ThreadLog,
}

impl LinkListener for RecordingListener {
    fn on_open(&self, _channel: Channel) {
        self.log.record("on_open");
    }

    fn on_text(&self, _channel: Channel, _text: String) {
        self.log.record("on_text");
    }

    fn on_binary(&self, _channel: Channel, _bytes: Vec<u8>) {
        self.log.record("on_binary");
    }

    fn on_close(&self, _code: u16, _reason: String) {
        self.log.record("on_close");
    }

    fn on_state(&self, _state: LinkState) {
        self.log.record("on_state");
    }
}

struct NoopVideo;

impl VideoListener for NoopVideo {
    fn on_frame(&self, _nal_units: Vec<u8>, _timestamp_us: u64, _keyframe: bool) {}
}

#[test]
fn callbacks_invoked_off_caller_thread() {
    let caller = std::thread::current().id();
    let log = ThreadLog::default();
    let signer_calls = Arc::new(Mutex::new(0_usize));
    let client = LinkClient::new(LinkConfig {
        client_name: "ffi-thread-test".to_owned(),
        relay: None,
        connect_timeout_ms: None,
    });
    client.set_listener(Box::new(RecordingListener { log: log.clone() }));
    client.start_video(Box::new(NoopVideo));
    client
        .connect(
            Box::new(RecordingSignaling { log: log.clone() }),
            Box::new(NoopSigner {
                calls: Arc::clone(&signer_calls),
            }),
        )
        .expect("connect starts client");

    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        let entries = log.snapshot();
        let saw_offer = entries.iter().any(|(name, _)| *name == "send_offer");
        let saw_state = entries.iter().any(|(name, _)| *name == "on_state");
        if saw_offer && saw_state {
            break;
        }
        assert!(
            Instant::now() < deadline,
            "callbacks did not arrive: {entries:?}"
        );
        std::thread::sleep(Duration::from_millis(5));
    }
    let entries = log.snapshot();
    for (name, thread) in &entries {
        assert_ne!(*thread, caller, "callback {name} ran on the caller thread");
    }
    assert!(
        entries.iter().any(|(name, _)| *name == "send_offer"),
        "signaling.send_offer was not called"
    );
    assert!(
        entries.iter().any(|(name, _)| *name == "on_state"),
        "listener.on_state was not called"
    );
    assert_eq!(*signer_calls.lock().expect("signer calls"), 0);
    client.close();
}

#[test]
fn ffi_relay_credentials_debug_redacts_secrets() {
    let relay = LinkRelayCredentials {
        host_id: "host_ffi".to_owned(),
        device_id: "dev_ffi".to_owned(),
        urls: vec!["turn:relay.example:3478?transport=udp".to_owned()],
        username: "hidden-username".to_owned(),
        credential: "hidden-credential".to_owned(),
        ttl: 3600,
    };
    let debug = format!("{relay:?}");
    assert!(!debug.contains("hidden-username"), "{debug}");
    assert!(!debug.contains("hidden-credential"), "{debug}");
    let config = LinkConfig {
        client_name: "ffi-debug".to_owned(),
        relay: Some(relay),
        connect_timeout_ms: None,
    };
    let debug = format!("{config:?}");
    assert!(!debug.contains("hidden-username"), "{debug}");
    assert!(!debug.contains("hidden-credential"), "{debug}");
}
