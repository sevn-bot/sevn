# S4 Apple packaging spike

**Verdict: blocked.** Developer ID signing and notarization now pass: Apple accepted the
spike app and Gatekeeper on this Mac assesses it as `Notarized Developer ID`. A
clean-account Gatekeeper install and TCC attribution on both launch paths still need an
operator session. Plan 0070 remains gated on a pass.

## Live signing and notarization (2026-12-22)

On Apple silicon with Xcode 16.4, `assemble.sh` built the app from `test` at `fe645ad`.
`sign.sh` signed it with a Developer ID Application identity (team `DXG5WVYKBW`): every
Mach-O in the embedded Python and site packages first, then the helper, the launcher and the
app, all with the hardened runtime and a secure timestamp. No entitlements were needed.

`notarize.sh --submit` sent the archive with a `notarytool` keychain profile. Apple accepted
it with no issues ("Ready for distribution") about 21 minutes after upload; a new team's
first submission can be slow. The script stapled the ticket, `stapler validate` passed, and
`spctl --assess --type execute` reported `accepted, source=Notarized Developer ID`. The
stapled distribution ZIP is 26.98 MB.

With the identity and profile set, the spike suite passed with its W3 markers lifted
(`--runxfail`): 17 passed, and only the live TCC test was skipped. That includes
`test_codesign_deep_verify`, `test_every_macho_signed_with_team` and
`test_notarized_and_stapled`.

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
