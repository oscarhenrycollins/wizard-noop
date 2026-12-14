---
wizard: 0.2
id: wizard-noop
name: NOOP
type: external
category: system
version: 0.2.0
summary: Receives your WHOOP data from the free NOOP phone app (self-hosted push) so Health gets Charge, sleep, effort and workouts.
tags: [data]
license: MIT
source: https://github.com/oscarhenrycollins/wizard-noop
runtime:
  kind: runtipi
  config: runtipi/config.json
  compose: runtipi/docker-compose.yml
api:
  port: 8850
  path: /api
  spec: openapi.json
mcp:
  path: /mcp
  port: 8850
  transport: streamable-http
skill: skill/SKILL.md
view:
  path: /
  port: 8850
  source:
    path: web
    build: python3 app/build_view.py
    dist: web
provides: [health-data, noop-health-data]
system: true
uses: []
needs: []
health: /healthz
switches:
  contract: wizard.app-switches/1
  path: /api/switches
---

# NOOP

[NOOP](https://github.com/ryanbr/noop) is a free, offline companion app for WHOOP straps: it talks to the strap over
Bluetooth and computes Charge (recovery), Effort (strain), sleep and workouts on the phone. Its Experimental
**Self-hosted push** (Android) sends that data one-way to an endpoint you own. This app is that endpoint.

The screen shows the Endpoint URL and a bearer token, each with a Copy button. In NOOP: Settings › Advanced ›
Self-hosted push, paste both, Save destination, Test connection, Enable automatic export, Export now. Your phone
reaches the box over Tailscale (HTTPS through the private-access address); the token is the only credential.

The app accepts all 12 data types NOOP can send (protocol 1.0, gzip NDJSON, exact acknowledgements, idempotent
retries): day metrics, sleep sessions, workouts and journal answers as atomic 14-day window replacements, and heart-rate,
beat-to-beat, blood-oxygen, skin-temperature, breathing and motion samples, strap battery and strap events as appended
records. Raw samples are kept 30 days (battery, events and journal a year) so storage stays bounded. The screen shows
the strap's latest battery level. It offers the copy, read-only and box-only, to other apps through the `health-data` spot (contract
`wizard.health-data/1`, see `docs/health-data-contract.md`); Health shows it as its own source next to WHOOP.
Charge maps to readiness; NOOP's 0-100 Effort is converted back to WHOOP's 0-21 strain scale (x 21/100, NOOP's
own conversion).

Settings › Delete received data wipes the copy and starts a new receiver state, so NOOP resends the last 14 days.
