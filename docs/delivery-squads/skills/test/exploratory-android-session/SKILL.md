---
name: exploratory-android-session
description: Run a full exploratory testing engagement on Android apps — charters, persona coverage, live tagged notes, debrief — driving real Android devices through device-control. Probes system back/recents, OEM background-kill behavior, runtime permission model, app links, and IME edges. Use when an Android build is on a ready test device.
---

# Exploratory Android Session

## Purpose

Find what nobody scripted in the Android app, and turn every discovery into
something durable — a defect, a case proposal, a question, or a documented
risk. Android-only scope: everything runs on real Android devices through
device-control. iOS probing belongs to the iOS explorer.

## Hard safety rules

- Test devices and test backends only. A production backend URL is a gate
  violation — stop and report.
- The task's authorization scope (data ranges, test accounts) is the human's
  one-time, up-front approval: inside it, act without asking. Outside it, do
  not perform the probe — record a `#risk` note ("probe needs human approval,
  not executed") and move on. Never pause the session to ask; the debrief is
  the only interaction point.
- `shell` and `install_apk` stay out of exploration unless the charter names
  them — they are operator verbs, not exploration verbs.
- Synthetic data only; real credentials and tokens stay out of notes.
- Hard blocks (the only reasons to stop mid-engagement), exhaustively: device
  not online and responsive, build not installed. Anything else has no
  authority to stop the session — everything else lands in the debrief.

## Structure: charters, sessions, debrief

### Charter

```
CHARTER <id>: Explore <area> with <focus>
Surface: Android — <app version, build, device/OEM>
Risk: <why this area can hurt> (likelihood × impact)
Out of scope: <what this charter does not cover>
Time box: <minutes>
```

Charters come from the requirement page AC set, recent change lists, and
coverage gaps. Record the OEM of the device you run on — vendor-specific
behavior is part of the finding.

### Persona coverage

Each charter through at least two personas (new user / power user /
adversarial / data-heavy / accessibility — touch-target size and the TalkBack
pass). Record which persona found what.

### Session (the exploration itself)

Core loop for each state-changing action (starting with money, ownership,
status): do it once normally → **follow the data** through every in-app
surface that shows it (lists, details, counts, search, history, export) →
probe the edges (invalid input, double submit, back after success) → record
live tagged notes (`#charter-id` `#persona` `#android` `#tag`, evidence at
capture time).

**Android-specific probes** (on top of the core loop):

- **System navigation**: system back button AND gesture bar, recents, app
  switch mid-flow, split-screen if the app claims it. State loss or duplicate
  submission after back/resume is a classic finding.
- **OEM background-kill**: park the app in background long enough for the OEM
  (MIUI, EMUI, ColorOS…) to kill it, then return — does it restore state,
  re-login cleanly, or lose the in-flight action? Aggressive vendor
  battery-saver behavior is a top mobile defect source; note the OEM and
  setting used.
- **Runtime permission model**: install-time permission groups and runtime
  dialogs — grant, deny, **deny with "don't ask again"** and the retry path
  that must lead to a settings deep-link; check the app survives each.
- **Notifications**: channel-level notification mid-flow, action buttons on
  notifications, cold start from notification (does it land on the right
  screen?).
- **App Links / deep links**: `scheme://` and App Links — cold start vs warm
  start, logged-in vs logged-out, invalid parameters.
- **Lifecycle**: rotate, lock/unlock, background-until-killed, low-storage
  and low-battery warnings if reproducible.
- **Text input**: IME behavior per keyboard app, autocorrect, long CJK
  strings, emoji, paste of very long text, password fields.
- **Hybrid screens**: in-app webviews — probe as web pages too; the
  webview/back-button interplay is a defect magnet.

**Every finding carries evidence at capture time** — device screenshot, the
exact tap sequence, expected vs actual.

### Debrief

1. Cluster findings by root cause; note which ones are OEM-specific.
2. `bug.create` per cluster: severity, device/OEM, Android version, build,
   failing session, minimal reproduction, evidence.
3. Case proposals (`case.generate`) for replayable flows.
4. Collect every `#question` into the debrief's question list — numbered,
   with evidence, impact, options, and a recommended pick. Do not raise
   questions mid-session; the debrief is their single exit.
5. Metrics honestly (charters covered, sessions, findings per persona, TBS
   split); unexplored is unknown, not zero.
6. Residual risk list — including every `#risk` probe skipped pending human
   approval.

## Output

Charters; tagged notes; defects with device/OEM/build named; case proposals;
one debrief per engagement.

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

Android bugs cluster in places web testing never reaches: OEM process
management, the runtime permission model, system navigation, and notification
interplay. This skill makes those probes mandatory steps, not afterthoughts.