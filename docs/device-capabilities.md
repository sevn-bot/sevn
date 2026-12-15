# Device capabilities

A bot can use a capability of a paired device, such as its camera or location, through the
`device.*` tools. The device must be online. The host sends the call to the newest open session
of that device. When no session is open, the tool fails at once with `device_offline`.

## What each platform offers

| Platform | Capabilities | Status |
| --- | --- | --- |
| Web browser | Camera (photo, clip of at most 10 s), Location, Notifications, Files (pick) | Available |
| Linux app | Camera, Location, Screen, Files, Notifications, Shell | Planned; waits for the Linux app (plan 0072) |
| macOS app | Camera, Location, Screen, Files, Notifications, Shell, Contacts, Calendar | Planned; waits for the Apple apps (plans 0070 and 0090) |
| iOS app | Camera, Location, Files, Notifications, Contacts, Calendar | Planned; waits for the Apple apps (plans 0070 and 0090) |

A browser offers its capabilities only while a sevn tab is open. Camera and file picking also
need that tab on screen; a hidden tab refuses with `not_visible`.

iOS Safari has no Notifications API outside an installed web app. On a phone, a notification is
shown as a banner inside the sevn page, with one button per action.

## Two gates

A call needs both gates open:

1. **The device.** The person at the device turns the capability on under **Settings → This
   device** and accepts the operating system's prompt the first time. If the toggle is off, the
   call fails with `device_refused: capability_off`. If the operating system blocks it, the call
   fails with `device_refused: os_permission_denied`. The device advertises only capabilities
   that are on and still allowed, and it checks again on every call.
2. **The owner.** The first time a bot asks for a capability of a device, the chat shows a card,
   for example "Let Nimbus use Phone's camera?", with **Allow once**, **Always allow for this
   bot** and **Deny**. **Always allow for this bot** records a grant, so later calls by that bot
   do not ask. Location is coarse (about 1 km) unless the grant says precise.

Shell commands and file reads ask the owner on every call, even with a grant, unless the host
allows all approvals. Every call is recorded in the audit log with its capability and outcome,
without its arguments or results.

While a camera, location or file call runs, the browser shows a banner naming the capability.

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
