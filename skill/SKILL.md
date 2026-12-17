---
name: wizard-noop
description: Use when the owner asks about NOOP, its push to the box, or setup. Health questions go to Health.
version: 0.3.0
author: Humanity Labs
license: MIT
metadata:
  hermes:
    tags: [noop, whoop, health-data, connector]
    related_skills: [wizard-health]
---
# NOOP (connector)

Receives the free NOOP phone app's self-hosted push (WHOOP strap data computed on the phone) and offers it to Health as its own source (`health-data` spot, contract `wizard.health-data/1`). It is separate from the WHOOP connector (`wizard-whoop`) and never routes through it. Tools: `mcp__wizard__wizard_noop__<tool>`.

- Questions about Charge/recovery, sleep, HRV, strain or workouts: use the Health app's tools, not these.
- "Is NOOP sending / when did it last push": `health_data_status`. `connected` = at least one push arrived; `push.last_push`, `push.rows` per stream and `push.last_error.code` (e.g. `unauthorized` = the token in NOOP is old) tell the rest. `not_configured` = nothing pushed yet.
- Setup or a new token: send the owner the app link `[NOOP](/wizard-noop/)`; its screen has the Endpoint URL and token with Copy buttons and the steps. In NOOP on Android: Settings › Advanced › Self-hosted push, paste both, Save destination, Test connection, Enable automatic export, Export now. The phone needs Tailscale on. Never put the token in chat and never ask the owner to paste it here.
- `health_data_sync` cannot pull anything: NOOP pushes after each strap sync, or when the owner taps Export now.
- Streams: the receiver advertises all 12 NOOP v1 streams. Day metrics, sleep sessions, workouts and journal answers are 14-day window replacements; heart-rate, beat-to-beat (RR), SpO2, skin-temperature, breathing and motion (gravity) samples, strap battery and strap events are append streams. Raw samples are kept 30 days (`NOOP_RAW_RETENTION_DAYS`), battery/events/journal 365 days (`NOOP_LOG_RETENTION_DAYS`). `push.rows` and `push.last_received` show counts and last arrival per stream.
- Strap battery: `health_data_status` → `push.battery` (`soc_pct`, `charging`, `mv`, `at`) is the latest reading NOOP sent. WHOOP's own API has no battery; this is the only source of it.
- Mapping: NOOP's Charge = readiness (label "Charge"). The day's load is **Active minutes** (`method` `mvpa-hrr-who/1`), computed here from raw heart rate, not NOOP's Effort: minutes at 40-59 % heart-rate reserve (moderate) plus twice the minutes at 60 %+ (vigorous), WHO's moderate-equivalent; goal 150 a week = 22 a day; `extras.noop.active` has the split and the bpm cut-offs. Resting HR = that night's (else the 14-night median); max HR = `POST /api/profile {"max_hr": n}` or `{"age": n}` (Tanaka 208 - 0.7 x age); without either the load is null. NOOP's Effort stays in `extras.noop.effort`; `extras.noop.vo2max_est` is the Uth 2004 estimate (15.3 x max HR / resting HR), a rough screen. NOOP has no sleep score or sleep need.
- Skin temperature: NOOP's `skinTempDevC` holds either an absolute wrist °C (value >= 20, NOOP's own rule) or a deviation from baseline. Absolute → `skin_temp_c`, with `skin_temp_delta_c` = value minus the median of the owner's previous 14 nights (needs 7 readings, else null). Deviation → `skin_temp_delta_c`. `extras.noop.skin_temp_delta_method` says which.
- Day heart rate: `avg_hr_bpm`/`max_hr_bpm` come from heart-rate samples when NOOP sends them (`extras.noop.hr_samples` = count).
- `health_data_days` is the raw contract read; use it only to check what the connector holds.
- Scripts on the box read `http://127.0.0.1:8850/api/status` and `/api/days`.
