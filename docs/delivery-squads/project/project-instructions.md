# Project Instructions Template

> This is the project-level context. In our platform it is the **project
> instructions** (the editor-bound project prompt), not the agent prompt and not
> the squad prompt. Copy the block below, fill in the bracketed values, and set
> it as the project's instruction text.

```markdown
# Project Context

## Identity
- Project: [project name]
- Repositories: [frontend repo / backend repo / monorepo]
- Default branch: [main / master]
- Branch convention: feature/<issue-key>-<side>-<slug>, release/<issue-key>-<slug>

## Build and verification commands
- install: [command]
- lint: [command or "none configured"]
- unit_test: [command — the implementation leader re-runs this before delivering]
- build: [command or "not applicable"]
- e2e: [command or "not applicable"]

## Test asset locations
- API contracts: the platform API catalog (not files in the repo)
- Requirement pages: the project wiki
- Test cases and scenarios: the testing platform
- UI/API automation: maintained in the testing platform, not in the repo

## Deployment path to a testable environment
- Target environment: [name]
- How a service is started: [command / node operation / space deploy]
- How a public URL is obtained: [tunnel binding / managed domain / none]
- Version marker: [where the running version can be read]

## Conventions and constraints
- [framework and style rules the developer must follow]
- [migration tool for data changes]
- [anything that must never be hardcoded in contracts]

## Credentials policy
Credentials are never written into prompts, contract entries, or code.
They live in the environment configuration and are injected at run time.
Name the variables here, never their values.
- [VARIABLE_NAME] — [purpose]
```

## Why these fields

Every squad reads this file before starting work: the developer needs the test
command and branch convention, the tester needs the environment path, the
release operator needs the start and exposure commands. Keeping them here
instead of in each agent prompt means changing the environment does not require
rewriting six squads.