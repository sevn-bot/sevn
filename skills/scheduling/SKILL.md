---
name: scheduling
description: Set up reminders or recurring work using the host's routine controls.
version: "1.0.0"
---

# Scheduling

Use the host's routine controls when available. Resolve the requested time zone,
start date, recurrence, and expected output before saving. For a cron schedule,
spell out its next occurrence in local time and check daylight-saving effects
when relevant.

Inspect existing schedules before creating a duplicate. Apply changes to the
existing routine when the user asks to reschedule it. If scheduling is not
available to this bot, provide the proposed time and recurrence and say that
nothing was saved.
