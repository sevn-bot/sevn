# Spike S1 local tasks. From the repo root:
#   make -C spikes/0002-link-webrtc test
# RUN_MARKED=1 runs ignored Rust tests (still skips ignore = "live")
# and sets SEVN_RUN_MARKED=1 for the harness.

.PHONY: build test measure spike-build spike-test spike-measure apple-build

build: spike-build
test: spike-test
measure: spike-measure

# Compile the candidate peers against both Apple SDKs without requiring a phone.
apple-build:
	cargo build --locked --target aarch64-apple-ios -p common -p peer-webrtcrs -p peer-str0m
	cargo build --locked --target aarch64-apple-ios-sim -p common -p peer-webrtcrs -p peer-str0m

spike-build:
	cargo build --workspace

ifeq ($(RUN_MARKED),1)
spike-test:
	cargo test --workspace -- --include-ignored --skip live
	cd harness && SEVN_RUN_MARKED=1 pnpm test
else
spike-test:
	cargo test --workspace
	cd harness && pnpm test
endif

spike-measure:
	cd harness && node measure.ts --scenario s-lan
	cd harness && node measure.ts --scenario s-turn
	cd harness && node measure.ts --scenario s-ios
