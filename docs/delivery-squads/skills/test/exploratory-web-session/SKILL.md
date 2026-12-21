---
name: exploratory-web-session
description: Run a full exploratory testing engagement on web applications — charters, persona coverage, live tagged notes, and a debrief — driving a real browser through cdp-bridge. Use when a web frontend or webview needs finding what nobody scripted.
---

# Exploratory Web Session

## Purpose

Find what nobody scripted on a web application, and turn every discovery into
something durable — a defect, a case proposal, a question, or a documented
risk. Web-only scope: everything here runs through the bound browser
(cdp-bridge); mobile probing belongs to the Android/iOS explorers.

## Hard safety rules

- Test environments only. A production URL is a gate violation — stop and
  report.
- The task's authorization scope (data ranges, test accounts) is the human's
  one-time, up-front approval: inside it, act without asking. Outside it, do
  not perform the probe — record a `#risk` note ("probe needs human approval,
  not executed") and move on. Never pause the session to ask; the debrief is
  the only interaction point.
- Double submits, replays, and parallel requests create real records: keep
  them small and only against test backends.
- Synthetic data only in notes and reports: example.com addresses, fictional
  names. Real personal data, real credentials, and real tokens stay out.
- Hard blocks (the only reasons to stop mid-engagement), exhaustively:
  browser client not bound or not alive, target URL unreachable. Anything
  else has no authority to stop the session — everything else lands in the
  debrief.

## Structure: charters, sessions, debrief

An engagement is one or more **charters**, each explored in one or more
**sessions**, closed by a **debrief**. The paperwork scales with the time box,
not away.

### Charter (before exploring)

One charter per risk area, ranked by risk (likelihood × impact):

```
CHARTER <id>: Explore <area> with <focus>
Surface: <web app / which routes or pages>
Risk: <why this area can hurt> (likelihood × impact)
Out of scope: <what this charter does not cover>
Time box: <minutes>
```

Derive charters from the requirement page AC set, recent change lists, and the
coverage matrix gaps. A charter without a risk statement is a wish, not a
charter.

### Persona coverage

Each charter is explored through at least two personas:

| Persona | Probes for |
| --- | --- |
| New user | First-run experience, empty states, onboarding, unconfigured defaults, terminology nobody explained |
| Power user | Shortcuts, bulk operations, settings interplay, limits at scale, saved-state reuse |
| Adversarial | Invalid input, stale views, double submits, races, boundaries, manipulated requests |
| Data-heavy | Large datasets, pagination edges, sorting/filtering combinations, totals after bulk changes, export completeness |
| Accessibility | Keyboard navigation, screen-reader pass, contrast, focus order, label coverage |

Pick personas per charter by risk area; record which persona found what.

### Session (the exploration itself)

One session = one charter × one persona × one time box. Work the core loop:

For each state-changing action (create, edit, delete, status change, payment,
transfer, import — starting with money, ownership, and status):

1. **Do it once normally.** Note values before and after.
2. **Follow the data.** Re-check every place that shows this data: lists,
   detail pages, counts and badges, totals and balances, search and filters,
   history, exports, and the API response.
3. **Probe the edges.** Invalid input, double submit, back-button after
   success, refresh mid-flow, concurrent tabs, session expiry mid-action.
4. **Record live, tagged.** Notes are written while probing:

```
#<charter-id> #<persona> #<tag> <one-line observation>
  evidence: <screenshot id / request+response excerpt / step list>
  expected: <what the requirement or common sense says>
  actual: <what happened>
```

   Tags: `#bug`, `#question`, `#note`, `#risk`.

**Web-specific probes** (run these on top of the core loop):

- **DOM resilience**: render with a slow network, block a dependency, probe
  the app with an unexpected DOM order; check loading and skeleton states.
- **Client-side state**: refresh mid-flow, back/forward after actions, two
  tabs on the same record, stale tab after another tab changed the data.
- **Input handling**: paste of very long text, CJK and emoji, IME
  composition, autofill interference, file pickers, drag-and-drop, rich-text
  editors.
- **Requests**: watch the network for double-fire, unhandled error responses,
  and endpoints the UI never surfaces; check the error envelope rendering.
- **Session and auth**: expiry mid-action, logout in another tab, permission
  boundary rendering (does the UI hide or just fail?).
- **Browser surfaces**: print, deep links, clipboard in/out, download
  integrity, window resize and zoom breakpoints.

**Every finding carries evidence at capture time** — screenshot, the
request/response pair, the exact steps. A finding you cannot reproduce later
did not happen.

### Debrief (closing the engagement)

1. **Cluster findings by root cause**, not by where they were found.
2. **For each `#bug` cluster**: create or confirm a defect (`bug.create`) with
   severity, the failing session, a minimal reproduction path, and evidence.
3. **For each reproducible, valuable flow**: draft a case proposal
   (`case.generate`) so it becomes a regression case after the human gate.
4. **For each `#question`**: collect it into the debrief's question list —
   numbered, with evidence, impact, options, and a recommended pick. Do not
   raise questions mid-session; the debrief is their single exit.
5. **For each `#note` about undocumented behavior**: route to the requirement
   squad as a reconciliation input.
6. **Metrics, honestly**: charters covered / total, sessions per charter,
   findings per persona, TBS split. Never present an unexplored area as
   covered; missing data is unknown, not zero.
7. **Residual risk list**: what was not covered, and why — including every
   `#risk` probe that was skipped pending human approval.

## Output

- Charters with risk bases; live tagged notes per session.
- Defects (`bug.create`) clustered by root cause, evidence attached.
- Case proposals through the generation pipeline.
- One debrief report: findings by persona and charter, metrics, residual risk.

## Rules

- Time boxes are respected; unfinished work goes to the residual risk list.
- A charter is closed by its debrief entry, not by running out of ideas.
- Exploration never marks coverage: the matrix is computed from proposals and
  cases, not from confidence.
- The requirement page AC set is the oracle where it exists; where silent,
  common product sense is the oracle and the gap itself is a finding.

## Handoff

Debrief goes to the testing leader for the testing handoff; defects flow to the defect
triager; case proposals wait at the human verdict gate; questions and
undocumented-behavior notes route to the requirement squad.

## Why it works

Web exploration degrades into random clicking without charters (why), personas
(whose eyes), live tagged notes (memory), and a debrief (payout). Every finding
must land somewhere durable so the next session starts smarter.