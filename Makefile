# W0 toolchain. Later waves append targets; they do not rename these.
# pytest exits 5 when it collects nothing. The empty skeleton treats that as success.

.PHONY: setup format lint typecheck test test-host test-web test-link test-link-ios test-edge test-apple test-ios-archive build-apple db-heads ci-fast ci contracts contracts-check e2e dev build-web build build-link build-xcframework

PYTEST_ARGS ?=
RUN_MARKED ?=
LIVE ?=
APPLE_MARKETING_VERSION ?= 0.1.0
APPLE_BUILD_NUMBER ?= 1

PYTEST_FLAGS :=
ifeq ($(RUN_MARKED),1)
PYTEST_FLAGS += --runxfail
endif
ifneq ($(LIVE),1)
PYTEST_FLAGS += -m "not live"
endif

setup:
	uv sync --all-packages --all-groups --python 3.13
	@if [ -f web/package.json ]; then pnpm --dir web install; else echo "skip: web not present"; fi
	@if [ -f edge/package.json ]; then pnpm --dir edge install; else echo "skip: edge not present"; fi
	@if [ -f link/Cargo.toml ]; then \
		cargo fetch --manifest-path link/Cargo.toml; \
		if [ "$$(uname -s)" = "Darwin" ] && command -v rustup >/dev/null 2>&1; then \
			rustup target add aarch64-apple-darwin x86_64-apple-darwin aarch64-apple-ios aarch64-apple-ios-sim; \
		fi; \
	else echo "skip: link not present"; fi
	uv run pre-commit install

format:
	uv run ruff format .
	uv run ruff check --fix .
	@if [ -f web/biome.json ]; then pnpm --dir web exec biome check --write .; else echo "skip: web not present"; fi

lint:
	uv run ruff check .
	uv run ruff format --check .
	@if [ -f web/biome.json ]; then pnpm --dir web exec biome check .; else echo "skip: web not present"; fi
	@if [ -f link/Cargo.toml ]; then cargo fmt --check --all --manifest-path link/Cargo.toml && cargo clippy --manifest-path link/Cargo.toml --all-targets -- -D warnings; else echo "skip: link not present"; fi
	@if [ -d edge ]; then pnpm --dir edge exec biome check .; else echo "skip: edge not present"; fi
	@if [ ! -d apps/apple ]; then echo "skip: apple not present"; elif [ "$$(uname -s)" != "Darwin" ]; then echo "skip: apple lint needs macOS"; else swiftlint lint --strict --quiet apps/apple; fi

typecheck:
	uv run pyright
	@if [ -f web/tsconfig.app.json ]; then pnpm --dir web exec tsc --noEmit -p tsconfig.app.json && pnpm --dir web exec tsc --noEmit -p tsconfig.node.json; else echo "skip: web not present"; fi
	@if [ -d edge ]; then pnpm --dir edge exec tsc --noEmit; else echo "skip: edge not present"; fi

test: test-host test-web test-link test-edge test-apple test-linux-app

# In parallel mode a worker stuck for faulthandler_timeout exits: xdist then fails its test by
# name. Without the restart limit it would run the stuck test again in every new worker.
test-host:
	@parallel=""; \
	if [ -n "$$SEVN_PYTEST_XDIST" ] && uv run python -c "import xdist" 2>/dev/null; then parallel="-n auto --dist loadfile -o faulthandler_exit_on_timeout=true --max-worker-restart=0"; fi; \
	status=0; \
	uv run pytest $$parallel $(PYTEST_FLAGS) $(PYTEST_ARGS) || status=$$?; \
	if [ $$status -eq 5 ]; then exit 0; fi; \
	exit $$status

test-web:
	@if [ ! -f web/package.json ]; then echo "skip: web not present"; exit 0; fi; \
	cd web && SEVN_RUN_MARKED="$(RUN_MARKED)" pnpm exec vitest run --passWithNoTests

test-link: build-xcframework
	@if [ ! -f link/Cargo.toml ]; then echo "skip: link not present"; exit 0; fi; \
	flags=""; \
	if [ "$(RUN_MARKED)" = "1" ]; then flags="-- --include-ignored --skip live"; fi; \
	cargo test --manifest-path link/Cargo.toml $$flags && \
	if [ "$$(uname -s)" = "Darwin" ]; then SEVN_RUN_MARKED="$(RUN_MARKED)" link/scripts/tests/test_xcframework.sh; fi

test-edge:
	@if [ ! -d edge ]; then echo "skip: edge not present"; exit 0; fi; \
	pnpm --dir edge exec vitest run --passWithNoTests && \
	if [ -f edge/selfhost/tests/test_edge.py ]; then uv run pytest $(PYTEST_FLAGS) edge/selfhost/tests -q; fi

test-link-ios: build-xcframework
	@if [ ! -f apps/apple/Sevn.xcodeproj/project.pbxproj ]; then echo "skip: apple not present"; exit 0; fi; \
	if [ "$$(uname -s)" != "Darwin" ]; then echo "skip: apple needs macOS"; exit 0; fi; \
	SEVN_RUN_MARKED="$(RUN_MARKED)" apps/apple/scripts/tests/test_link_ios.sh

test-apple: build-xcframework
	@if [ ! -f apps/apple/Sevn.xcodeproj/project.pbxproj ]; then echo "skip: apple not present"; exit 0; fi; \
	if [ "$$(uname -s)" != "Darwin" ]; then echo "skip: apple needs macOS"; exit 0; fi; \
	apps/apple/scripts/tests/test_testflight.sh && \
	cargo build --manifest-path link/Cargo.toml --bin sevn-link && \
	SEVN_RUN_MARKED="$(RUN_MARKED)" TEST_RUNNER_SEVN_RUN_MARKED="$(RUN_MARKED)" TEST_RUNNER_SEVN_LIVE="$(LIVE)" xcodebuild test -project apps/apple/Sevn.xcodeproj -scheme Sevn-macOS -destination 'platform=macOS' -skipPackagePluginValidation -skipMacroValidation CODE_SIGN_IDENTITY=- CODE_SIGN_STYLE=Manual DEVELOPMENT_TEAM= && \
	$(MAKE) --no-print-directory build-apple && \
	apps/apple/scripts/tests/test_bundle.sh apps/apple/build/Build/Products/Release/Sevn.app && \
	$(MAKE) --no-print-directory test-link-ios

test-ios-archive:
	apps/apple/scripts/tests/test_ios_archive.sh

build-apple: build-xcframework
	@if [ ! -d apps/apple ]; then echo "skip: apple not present"; exit 0; fi; \
	if [ "$$(uname -s)" != "Darwin" ]; then echo "skip: apple needs macOS"; exit 0; fi; \
	xcodebuild -project apps/apple/Sevn.xcodeproj -scheme Sevn-macOS -configuration Release -destination 'platform=macOS' -derivedDataPath apps/apple/build -skipPackagePluginValidation -skipMacroValidation CODE_SIGN_IDENTITY=- CODE_SIGN_STYLE=Manual DEVELOPMENT_TEAM= MARKETING_VERSION="$(APPLE_MARKETING_VERSION)" CURRENT_PROJECT_VERSION="$(APPLE_BUILD_NUMBER)" SEVN_UPDATE_PUBLIC_KEY="$(APPLE_UPDATE_PUBLIC_KEY)" build
	@if [ ! -d apps/apple ]; then echo "skip: apple not present"; elif [ "$$(uname -s)" != "Darwin" ]; then echo "skip: apple bundle needs macOS"; else apps/apple/scripts/bundle_host.sh apps/apple/build/Build/Products/Release/Sevn.app; fi

db-heads:
	@heads=$$(uv run alembic -c host/alembic.ini heads); \
	status=$$?; \
	printf '%s\n' "$$heads"; \
	if [ $$status -ne 0 ]; then exit $$status; fi; \
	count=$$(printf '%s\n' "$$heads" | grep -cve '^[[:space:]]*$$'); \
	if [ "$$count" -ne 1 ]; then \
		printf 'expected exactly one alembic head, found %s\n' "$$count" >&2; \
		exit 1; \
	fi

ci-fast: lint typecheck db-heads contracts-check

contracts:
	uv run python scripts/gen_a2ui_catalog.py
	uv run sevn contracts export
	uv run python scripts/gen_frame_vectors.py
	uv run python scripts/gen_vectors.py
	uv run python scripts/check_contracts.py --write-ts

contracts-check:
	uv run python scripts/gen_a2ui_catalog.py --check
	uv run python scripts/check_contracts.py
	link/scripts/tests/test_swift_bindings.sh

dev:
	@pid=; \
	SEVN_DEV=1 uv run sevn serve & pid=$$!; \
	trap 'kill $$pid 2>/dev/null || true' EXIT INT TERM; \
	pnpm --dir web dev

build-link:
	@if [ ! -f link/Cargo.toml ]; then echo "skip: link not present"; exit 0; fi
	cargo build --manifest-path link/Cargo.toml --bin sevn-link
	@dest=$$(uv run python -c 'from sevn.paths import Paths; print(Paths.from_env().home)' 2>/dev/null)/runtimes/sevn-link; \
	if [ -z "$$dest" ] || [ "$$dest" = "/runtimes/sevn-link" ]; then echo "could not resolve SEVN_HOME" >&2; exit 1; fi; \
	mkdir -p "$$dest" && cp link/target/debug/sevn-link "$$dest/sevn-link" && ls -l "$$dest/sevn-link"

build-xcframework:
	@if [ "$$(uname -s)" != "Darwin" ]; then echo "skip: xcframework needs macOS"; exit 0; fi; \
	xcframework="apps/apple/Packages/SevnLink/SevnLinkFFI.xcframework"; \
	if [ "$${SEVN_FORCE_XCFRAMEWORK:-}" != "1" ] && [ "$${SEVN_XCFRAMEWORK_READY:-}" = "1" ] && [ -d "$$xcframework" ]; then \
		echo "skip: xcframework artifact ready ($$xcframework)"; exit 0; \
	fi; \
	link/scripts/build_xcframework.sh

build-web:
	pnpm --dir web run build
	rm -rf host/src/sevn/_web
	mkdir -p host/src/sevn/_web
	cp -R web/dist/. host/src/sevn/_web/

e2e:
	@if [ -f link/Cargo.toml ]; then cargo build --manifest-path link/Cargo.toml --bin sevn-link; fi
	pnpm --dir web run build
	cd web && SEVN_RUN_MARKED="$(RUN_MARKED)" pnpm exec playwright test --config e2e/playwright.config.ts

build: build-web

# Full pre-merge gate: ci-fast, unit tests, e2e, and the web build.
ci: ci-fast test e2e build

# Container images (plan 0025 D8, D9). IMAGE_VERSION defaults to the host package version.
IMAGE_VERSION ?= $(shell sed -n 's/^version = "\(.*\)"/\1/p' host/pyproject.toml | head -n 1)

.PHONY: image image-ubuntu

image:
	docker build -f deploy/Dockerfile -t sevn:$(IMAGE_VERSION) .

image-ubuntu:
	docker build -f deploy/Dockerfile.ubuntu -t sevn:$(IMAGE_VERSION)-ubuntu .

# Release wheel (plan 0025 D3): the SPA goes into host/src/sevn/_web, then
# dist/sevn-<version>-py3-none-any.whl and dist/SHA256SUMS. release.yml runs
# the same steps on a v* tag.
.PHONY: wheel

wheel: build-web
	rm -f dist/sevn-*.whl dist/SHA256SUMS
	uv build --package sevn --wheel --out-dir dist
	uv run --no-project python -c "import glob, sys, zipfile; whl = glob.glob('dist/sevn-*-py3-none-any.whl'); sys.exit(None if len(whl) == 1 and 'sevn/_web/index.html' in zipfile.ZipFile(whl[0]).namelist() else 'the wheel has no sevn/_web/index.html')"
	cd dist && if command -v sha256sum >/dev/null 2>&1; then sha256sum sevn-*-py3-none-any.whl; else shasum -a 256 sevn-*-py3-none-any.whl; fi > SHA256SUMS
	cat dist/SHA256SUMS

# Linux desktop app (plan 0072). Linux only: Tauri needs WebKitGTK, and the tests need a
# Secret Service, so they run on a private D-Bus with an unlocked gnome-keyring. Its keyrings
# live in a test-only XDG_DATA_HOME under the crate's (ignored) target directory, so the login
# collection (the `default` alias) exists, is unlocked with a fixed test password, and the
# developer's own keyrings are never touched. Live tests carry `live` in their name and stay
# excluded under RUN_MARKED=1.
.PHONY: test-linux-app

LINUX_APP_MANIFEST := apps/linux/src-tauri/Cargo.toml
LINUX_APP_KEYRINGS := $(CURDIR)/apps/linux/src-tauri/target/test-keyrings
LINUX_APP_TEST_FLAGS :=
ifeq ($(RUN_MARKED),1)
LINUX_APP_TEST_FLAGS := -- --include-ignored --skip live
endif

test-linux-app:
	@if [ ! -d apps/linux/src-tauri ]; then echo "skip: linux-app not present"; exit 0; fi; \
	if [ "$$(uname -s)" != "Linux" ]; then echo "skip: linux-app needs Linux"; exit 0; fi; \
	if [ "$${SEVN_SKIP_LINUX_APP:-}" = "1" ]; then echo "skip: SEVN_SKIP_LINUX_APP=1 (the linux-app CI jobs run it)"; exit 0; fi; \
	if [ ! -f web/dist/index.html ]; then pnpm --dir web build || exit $$?; fi; \
	mkdir -p "$(LINUX_APP_KEYRINGS)" && \
	XDG_DATA_HOME="$(LINUX_APP_KEYRINGS)" dbus-run-session -- sh -c 'printf "sevn-test-keyring" | gnome-keyring-daemon --unlock --components=secrets >/dev/null && cargo test --no-fail-fast --manifest-path $(LINUX_APP_MANIFEST) $(LINUX_APP_TEST_FLAGS)'

# Plan 0072 D7: the AppImage through the Tauri bundler (the web build runs as its
# beforeBuildCommand). Lists the AppImage it wrote.
.PHONY: build-linux-app test-linux-app-e2e

LINUX_APP_TARGET = $(if $(CARGO_TARGET_DIR),$(CARGO_TARGET_DIR),$(CURDIR)/apps/linux/src-tauri/target)

build-linux-app:
	@if [ "$$(uname -s)" != "Linux" ]; then echo "build-linux-app needs Linux" >&2; exit 1; fi
	pnpm --dir web install --frozen-lockfile
	pnpm --dir apps/linux install --frozen-lockfile
	pnpm --dir apps/linux tauri build --bundles appimage
	@ls -l "$(LINUX_APP_TARGET)"/release/bundle/appimage/*.AppImage

# Plan 0072 D8: the WebdriverIO smoke (apps/linux/e2e) against the debug app through
# tauri-driver, on a private session bus with an unlocked test keyring and a virtual X server.
# Needs `cargo install tauri-driver --version 2.2.0 --locked`, WebKitWebDriver
# (webkit2gtk-driver), xvfb and the host's Python environment (`make setup`).
test-linux-app-e2e:
	@if [ "$$(uname -s)" != "Linux" ]; then echo "skip: linux-app needs Linux"; exit 0; fi; \
	driver="$${TAURI_DRIVER:-$$(command -v tauri-driver || echo "$$HOME/.cargo/bin/tauri-driver")}"; \
	if [ ! -x "$$driver" ]; then echo "tauri-driver not found: cargo install tauri-driver --version 2.2.0 --locked" >&2; exit 1; fi; \
	pnpm --dir web install --frozen-lockfile && pnpm --dir web build && \
	pnpm --dir apps/linux install --frozen-lockfile && \
	pnpm --dir apps/linux tauri build --debug --no-bundle && \
	mkdir -p "$(LINUX_APP_KEYRINGS)-e2e" && \
	SEVN_RUN_MARKED="$(RUN_MARKED)" TAURI_DRIVER="$$driver" CARGO_TARGET_DIR="$(LINUX_APP_TARGET)" \
	XDG_DATA_HOME="$(LINUX_APP_KEYRINGS)-e2e" dbus-run-session -- sh -c 'printf "sevn-test-keyring" | gnome-keyring-daemon --unlock --components=secrets >/dev/null && xvfb-run -a pnpm --dir apps/linux exec wdio run e2e/wdio.conf.ts'
