# S4 Apple packaging spike

**Verdict: pass.** A SwiftUI app that embeds Python 3.13 and a Rust helper can be signed with
Developer ID, notarized and stapled with no entitlements. Gatekeeper opened it on a second Mac
where it had never run, the bundled launch agent started and stopped the Python server, and the
Screen Recording and Accessibility prompts name SevnSpike from both launch paths. Plan 0070 can
start from this recipe.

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

### Distribution ZIP and Archive Utility

The first stapled ZIP failed on a second Mac: Finder reported "SevnSpike is damaged and can't
be opened". `ditto -c -k` had stored extended attributes (`com.apple.provenance`) as AppleDouble
entries, including for the nine symlinks inside the embedded Python. Archive Utility restores
attributes on regular files but writes the symlink ones as `._` files into the bundle, so
`codesign` reported "a sealed resource is missing or invalid". macOS keeps re-adding the
provenance attribute to those symlinks, so stripping it before signing is not reliable.
`notarize.sh` now builds both ZIPs with `--norsrc --noextattr`. Re-zipped that way, the same
stapled app unpacked by Archive Utility on the second Mac kept its seal, and `spctl` reported
`accepted, source=Notarized Developer ID`. 0070 should ship a DMG or a ZIP built this way.

## TCC prompt run (W3.2)

The helper's `--request-tcc` calls `CGRequestScreenCaptureAccess` and
`AXIsProcessTrustedWithOptions` with the prompt option, then holds for 45 s so the request is
not dropped with its process. The app asks from both launch paths:

- **App child:** the window's "Ask permissions (app)" button, or `--ask-app`, runs the
  helper as a child of the app.
- **Launch agent:** "Ask permissions (agent)", or `--ask-agent`, registers the bundled
  `com.sevn.spike.probe` agent with SMAppService, which starts the helper under launchd, and
  unregisters it afterwards.

`scripts/tcc_run.sh APP` resets only `bot.sevn.spike` for both services before each path,
opens the app through Launch Services (so Terminal is not the responsible process), asks the
operator which app each prompt named, and keeps the matching `com.apple.TCC` log lines. It
writes `results/tcc.json`.

### Result (operator run, 2026-12-22, notarized build)

| Path | Prompt named | TCC subject | Responsible process | Prompts seen |
|------|--------------|-------------|---------------------|--------------|
| App child | SevnSpike | `bot.sevn.spike` | the app (`bot.sevn.spike`) | one of two |
| Launch agent | SevnSpike | `bot.sevn.spike` | the helper (`sevn-helper`) | both |

On both paths tccd filed the Screen Recording and Accessibility requests under
`bot.sevn.spike`, so a grant lands on the app, not on Python or the helper. Two details for
0070. On the app child path macOS showed only one of the two prompts, although both requests
were logged; the app should ask for one permission at a time. On the launch agent path the
responsible process was the helper itself, so the helper should be signed with an identifier
under the app's (for example `bot.sevn.app.helper`) rather than its file name. The live
`test_helper_prompt_names_app` passes against `results/tcc.json`.

A launch agent that was registered by a Developer ID build would not start from a later
ad-hoc build of the same bundle: launchd refused it with `OS_REASON_CODESIGNING` until the
bundle was signed with the same identity again. Keep one signing identity per bundle id.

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
