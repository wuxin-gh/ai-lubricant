---
name: exploratory-ios-session
description: Run a full exploratory testing engagement on iOS apps — charters, persona coverage, live tagged notes, debrief — driving real iOS devices through device-control (WebDriverAgent required). Probes edge-swipe back, home indicator, scene restoration, permission prompts, universal links, and VoiceOver. Use when an iOS build is on a ready test device.
---

# Exploratory iOS Session

## Purpose

Find what nobody scripted in the iOS app, and turn every discovery into
something durable — a defect, a case proposal, a question, or a documented
risk. iOS-only scope: everything runs on real iOS devices through
device-control (WebDriverAgent). Android probing belongs to the Android
explorer.

## Hard safety rules

- Test devices and test backends only. A production backend URL is a gate
  violation — stop and report.
- The task's authorization scope (data ranges, test accounts) is the human's
  one-time, up-front approval: inside it, act without asking. Outside it, do
  not perform the probe — record a `#risk` note ("probe needs human approval,
  not executed") and move on. Never pause the session to ask; the debrief is
  the only interaction point.
- Device readiness is a hard gate: WebDriverAgent must be installed and the
  device must report `control_ready`. Anything less is `blocked` with the
  missing step named — never probe an uncontrollable device.
- Synthetic data only; real credentials and tokens stay out of notes.
- Hard blocks (the only reasons to stop mid-engagement), exhaustively: device
  offline, WDA not ready, build not installed. Anything else has no authority
  to stop the session — everything else lands in the debrief.

## Structure: charters, sessions, debrief

### Charter

```
CHARTER <id>: Explore <area> with <focus>
Surface: iOS — <app version, build, device model, iOS version>
Risk: <why this area can hurt> (likelihood × impact)
Out of scope: <what this charter does not cover>
Time box: <minutes>
```

Charters come from the requirement page AC set, recent change lists, and
coverage gaps. Record the device model and iOS version — behavior differs
across both.

### Persona coverage

Each charter through at least two personas (new user / power user /
adversarial / data-heavy / accessibility — touch-target size and the
VoiceOver pass). Record which persona found what.

### Session (the exploration itself)

Core loop for each state-changing action (starting with money, ownership,
status): do it once normally → **follow the data** through every in-app
surface that shows it → probe the edges → record live tagged notes
(`#charter-id` `#persona` `#ios` `#tag`, evidence at capture time).

**iOS-specific probes** (on top of the core loop):

- **Edge-swipe back**: the interactive pop gesture mid-flow — during network
  requests, after form edits, inside pushed screens. Data loss or broken
  navigation stack after an interrupted swipe is a classic iOS finding.
- **Home indicator**: swipe-to-home mid-action, app switcher return, reacha-
  bility pull-down. Check the app survives and restores.
- **Scene restoration**: background until iOS kills the app, then relaunch —
  does the app restore the screen and state, or restart cold with data loss?
- **Permission prompts**: iOS permission dialogs (camera, location, photo,
  notifications) — grant, deny, and the Settings deep-link retry path; check
  the app handles "denied permanently".
- **Universal Links**: cold start vs warm start from a link, logged-in vs
  logged-out, invalid parameters, links that should open the app but fall to
  Safari (or the reverse).
- **Lifecycle**: rotate, lock/unlock, push notification interrupting a flow
  (banner and cold start), Callkit-style interruptions if reproducible.
- **Text input**: iOS IME (dictation, QuickPath swipe), long CJK strings,
  emoji keyboard, paste of very long text, secure text entry.
- **Hybrid screens**: in-app webviews (WKWebView) — probe as web pages too;
  swipe-back interplay between webview and native navigation is a defect
  magnet.
- **VoiceOver pass**: on the most critical flow, walk it with VoiceOver
  enabled — unlabeled buttons, wrong focus order, unreachable controls.

**Every finding carries evidence at capture time** — device screenshot, the
exact tap sequence, expected vs actual.

### Debrief

1. Cluster findings by root cause; note which are iOS-version or
   device-model specific.
2. `bug.create` per cluster: severity, device model, iOS version, build,
   failing session, minimal reproduction, evidence.
3. Case proposals (`case.generate`) for replayable flows.
4. Collect every `#question` into the debrief's question list — numbered,
   with evidence, impact, options, and a recommended pick. Do not raise
   questions mid-session; the debrief is their single exit.
5. Metrics honestly; unexplored is unknown, not zero.
6. Residual risk list — including every `#risk` probe skipped pending human
   approval.

## Output

Charters; tagged notes; defects with device/iOS-version/build named; case
proposals; one debrief per engagement.

## Rules

- Time boxes respected; unfinished work goes to residual risk.
- A charter is closed by its debrief entry, not by running out of ideas.
- Exploration never marks coverage.
- The requirement page AC set is the oracle where it exists; where silent,
  common product sense is the oracle and the gap itself is a finding.

## Handoff

Debrief to the testing leader (testing handoff); defects to the defect triager; case
proposals wait at the human verdict gate; questions and undocumented-behavior
notes route to the requirement squad.

## Why it works

iOS bugs cluster where web and even Android testing never reach: gesture
navigation, scene restoration, the permission prompt model, universal links,
and VoiceOver. This skill makes those probes mandatory steps, not
afterthoughts.