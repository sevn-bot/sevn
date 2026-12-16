# Device capabilities

A bot can use a capability of a paired device, such as its camera or location, through the
`device.*` tools. The device must be online. The host sends the call to the newest open session
of that device.

Bots on the built-in Pydantic AI runtime can use every capability below. Bots on the Claude,
Codex and ACP runtimes currently get only `device.list`, which names the online devices and what
they offer.

## What each platform offers

| Platform | Capabilities | Status |
| --- | --- | --- |
| Web browser | Camera (photo, clip of at most 10 s), Location, Notifications, Files (pick) | Available |
| Linux app | Camera, Location, Screen, Files, Notifications, Shell | Planned; waits for the Linux app (plan 0072) |
| macOS app | Camera, Location, Screen, Files, Notifications, Shell, Contacts, Calendar | Planned; waits for the Apple apps (plans 0070 and 0090) |
| iOS app | Camera, Location, Files, Notifications, Contacts, Calendar | Planned; waits for the Apple apps (plans 0070 and 0090) |

A browser offers its capabilities only while a sevn tab is open. Camera and file picking also
need that tab on screen; a hidden tab refuses with `not_visible`.

A notification is a system notification where the browser allows it. It is a banner inside the
sevn page, with one button per action, when the bot asks for action buttons or when the browser
cannot show a system notification. iOS Safari outside an installed web app and Chrome on Android
cannot.

## Two gates

A call needs both gates open:

1. **The device.** The person at the device turns the capability on under **Settings → This
   device** and accepts the operating system's prompt the first time. The device advertises only
   capabilities that are on and still allowed, and it checks again on every call. If the
   operating system blocks a call, it fails with `device_refused: os_permission_denied`.
2. **The owner.** The first time a bot asks for a capability of a device, the chat and the Fleet
   dashboard show a card, for example "Let Nimbus use Phone's camera?", with the tool, its
   arguments, and the buttons **Allow once**, **Always allow for this bot** and **Deny**.
   **Always allow for this bot** records a grant, so later calls by that bot do not ask.

Shell commands and file reads ask the owner on every call, even with a grant, unless the host
allows all approvals.

While a camera, location or file call runs, the browser shows a banner naming the capability. If
the owner stops the turn or the call times out, the device closes the camera and removes the
banner and any prompt of that call.

## Granting from the bot's Details

To allow a capability before the bot asks, open the bot's **Details** tab. Under **Device
access**, choose the device and the capability, then select **Allow access**.

Location is coarse (about 1 km) by default. Select **Precise location** before **Allow access** to
let the bot read the exact position. Precise location can only be granted here, not from the card.

## When a device goes away

What the bot sees depends on when the device changes:

- **Before a turn starts.** A bot sees a `device.*` tool only while an online device offers that
  capability. When the last such device closes its tab or turns the capability off, the tool is
  gone from the bot's next turn, so there is no call and no error.
- **During a turn.** A call that is waiting for the owner's approval still runs once it is
  approved. It fails with `device_offline` if the device has no open session or was revoked. It
  fails with `device_refused: capability_off` if the device is online but the capability is off. A
  call the bot makes after the device changed, but before its turn pauses or ends, fails with the
  same codes, except that a revoked device is `not_found`.

## Audit log

Every call that gets past the approval is recorded with its capability and outcome, without its
arguments or results. The outcome is `ok`, `device_offline`, `device_refused`, `device_timeout`, or
`cancelled` when the owner stopped the turn. Granting and revoking a capability are recorded too.

## Revoking

- Open the bot's **Details** tab and select **Revoke** next to a device grant under **Device
  access**. The next call asks again.
- Turn the capability off under **Settings → This device** on the device. The device stops
  advertising it at once.
- Revoke the device under **Settings → Devices**. All of its grants are revoked with it.

## Uploads

Photos, clips and picked files are uploaded to the host before the device answers the call. One
`device.upload` request carries at most 512 KiB; a larger file is sent in chunks under one
`upload_id`, up to 10 MiB in total. A larger file fails with `file_too_large`. Unfinished chunks
are discarded when the call is answered or the device disconnects.

A finished upload is stored in the bot's workspace under `device-uploads/<attachment id>/`. The
tool result lists each attachment's id, name, type, size and workspace path, so the bot can open
the file.
