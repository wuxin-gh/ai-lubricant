# Issue Template

> Copy the block into a new task's description. Choose ONE source mode: an
> external link only, or a fully self-contained requirement.

```markdown
## Source
[One of:]
- External link: [URL]
- Self-contained: G-/FR-/BR-/AC- sections below

## Requirement (self-contained mode only)
- G- Goal:
- FR- Functional requirement:
- BR- Business rule:
- AC- Acceptance criterion (numbered, testable):
- OP- Open question:
- RISK- Risk:

## Scope declaration
- Sides involved: [frontend / backend / both / neither]
- Design required: [yes / no]
- UI work: [yes / no]
- Target environment: [environment name]
- Deploy branch / release tag: [value]

## Acceptance owner
- Human approver: [name]
```

## Rules

- The requirement squad treats an external link as raw input to structure; it
  treats a self-contained section as ready scope and skips straight to the
  contract step.
- The scope declaration decides which squads are dispatched. A side not listed
  is not dispatched, and its artifacts are marked N/A with a reason — never
  silently skipped.
- Acceptance criteria carry numbers; "works correctly" is not one.