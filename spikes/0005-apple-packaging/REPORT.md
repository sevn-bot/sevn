# S4 Apple packaging spike

**Verdict: blocked.** The offline macOS workflow builds, signs, archives, and launches the
spike. Developer ID, notarization, a clean-account Gatekeeper assessment, and TCC attribution
on both launch paths still need operator verification. Plan 0070 remains gated on a pass.

## Offline result

On Apple silicon with Xcode 16.4, the assembled SevnSpike app contained CPython 3.13.16,
the Python server, a native launcher and the Rust helper. The local ad-hoc signing run signed
the nested Mach-O files first, followed by the helper, launcher, and app. The command enabled
hardened runtime without a timestamp request in ad-hoc mode. Strict recursive verification
accepted the signed app before and after archiving and extraction.

The archive was **26.91 MB** (decimal MB). The extracted app's native launcher returned
HTTP 200 from its embedded Python server in **0.771 s** on one cold loopback run. That run
launched the binary directly on a disposable port without registering a service. W2
separately exercised SMAppService registration, health and unregister. The direct-launch
measurement excludes service registration and first-run approval.

The checked binaries used no added entitlements. In particular, the offline run did not
require `allow-unsigned-executable-memory` or `disable-library-validation`.
Ad-hoc signatures cannot establish that the Developer ID, hardened library-validation,
notarization, and Gatekeeper path works on another machine.

## Operator workflow

From the repository root, build the bundle with
`spikes/0005-apple-packaging/scripts/assemble.sh`. Use the reported app path with
`sign.sh --adhoc APP` and `notarize.sh --prepare APP OUTPUT.zip` for offline checks.
Verify the extracted app with `codesign --verify --deep --strict APP`.

For the live gate, the operator supplies `SEVN_SIGN_IDENTITY` as a Developer ID Application
identity and `SEVN_NOTARY_PROFILE` as an existing notarytool keychain profile. Run
`sign.sh APP`, then explicitly run `notarize.sh --submit APP OUTPUT.zip`. Submission uses
the existing profile and waits for acceptance before stapling and validating the app.
The script assesses the stapled app and builds the distribution ZIP from it. Supply the ZIP
to a clean account and verify Gatekeeper, Start → health → Stop, and TCC prompt attribution
from both the app child and launch-agent paths. Record results for each gate independently.

The Python tree includes Mach-O extension modules and dylibs outside the ordinary Xcode code
locations. Sign each one explicitly before sealing the outer bundle. Use a quarantined
download on the clean account to exercise first launch as a recipient. Preserve its quarantine
attributes through that check. [Apple distribution signing guide](https://developer.apple.com/documentation/xcode/creating-distribution-signed-code-for-the-mac).
[Apple notarization workflow](https://developer.apple.com/documentation/security/customizing-the-notarization-workflow).

## Proposed 0070 decisions

- Use an explicit inside-out signing inventory for the bundled interpreter and helpers.
  Keep hardened runtime and library validation enabled unless live evidence calls for a
  reviewed entitlement.
- Publish a ZIP built after stapling, with a reproducible clean-account acceptance check.
- Require both TCC observations before treating the bundle as the responsible identity.
  Keep Screen Recording and Accessibility observations distinct.
- Evaluate Sparkle after the release gate passes. It provides an established signed update
  flow. A custom updater would also need signature verification, rollback, and recovery work.
