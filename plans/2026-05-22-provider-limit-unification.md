# Provider Limit and Scheduling Redesign Plan

## Goal

Unify provider/account/model limits and scheduling into an explicit policy layer instead of scattering runtime behavior across provider JSON, provider classes, and account-pool state.

Target capabilities:

1. independent provider limit policy table for account RPM/TPM, model TPM, concurrency, and balance restrictions;
2. reusable balance-check module with built-in and custom check methods;
3. admin UI for balance methods and per-provider policy editing;
4. configurable status-code/exception cooldown policy;
5. routing decisions that consistently honor policy state in runtime and UI.

## Current State Confirmed

Most infrastructure already exists in the working tree:

- `provider_limit_policies` and `balance_methods` are created in `db.py`.
- Legacy provider config is migrated into limit policies.
- `limit_policy_store.py` provides policy normalization, fallback, and cooldown matching.
- `BalanceService` handles cached balance checks, built-in methods, custom methods, and min-balance validation.
- `LimitManager`, `ProviderLimitState`, and `AccountClient` centralize account RPM/TPM/concurrency and model TPM enforcement.
- `admin.py` exposes provider policy, balance-method CRUD, balance testing, and account balance refresh endpoints.
- `static/admin.html` already renders a policy card and balance-method page.

## Remaining Implementation Plan

### 1. Make policy enable/disable semantics real

Problem: `enabled` exists in `provider_limit_policies` and the UI, but runtime paths still apply policy values even when `enabled=false`.

Change:

- In `limit_policy_store.get_effective_provider_policy()`, preserve disabled policy state but expose effective zero limits when policy is disabled, or make callers check `enabled` consistently.
- In `admin._apply_policy_to_runtime()`, set account RPM/TPM/concurrency to `0` when policy is disabled.
- In `ModelClientPool._model_tpm_available()`, treat disabled policy as unlimited.
- In balance checking, skip policy-based balance disabling when policy is disabled or `balance_enabled=false`.

### 2. Keep model TPM fully policy-driven

Problem: admin detail still reads `cfg.rate_limit.tpm_per_model` for displayed model TPM usage while runtime may read `provider_limit_policies.model_tpm`.

Change:

- Update provider detail/admin snapshot to read effective policy `model_tpm` first.
- Keep legacy `rate_limit.tpm_per_model` only as fallback through migration/fallback helpers.
- Ensure saving policy immediately updates any runtime model TPM view without requiring process restart.

### 3. Allow multiple balance method types in custom UI/API

Problem: DB and service support `json_path`, `usage`, `subscription`, and `headers`, but admin create/update currently forces custom methods to `headers`, and the form disables type selection.

Change:

- Let custom balance methods choose supported types: `json_path`, `headers`, `usage`, `subscription`.
- Keep built-in methods read-only.
- Validate payload by type at the admin API boundary.
- Keep templating variables limited to known safe values: `username`, `password`, `api_key`, `base_url`.

### 4. Improve cooldown policy editing without changing backend format

Problem: backend supports grouped status-code keys like `429,503`, `error`, and `-1` for until end of day, but UI exposes raw JSON only.

Change:

- Preserve raw JSON textarea as an advanced editor.
- Add a small structured editor for common rows: status codes, seconds, delete row.
- Keep `error` non-deletable and validate before save with existing `validate_cooldown_policy()`.

### 5. Tighten balance check runtime behavior

Problem: manual balance refresh updates `last_balance`, but forced check failure does not consistently mark the account disabled in admin endpoints; periodic scheduler does.

Change:

- In `/check-balance`, mirror scheduler semantics: set `balance_disabled=True` when result is not ok, clear it when ok.
- Ensure cached balance reads remain display-only and do not mutate account state.
- Keep actual routing exclusion based on `AccountClient.balance_disabled`.

### 6. Add focused verification

Run syntax checks and, if possible, exercise backend routes:

- Python compile for touched modules.
- Admin route smoke checks using existing app startup if local services are available.
- UI manual check of channel detail policy card and balance-method page if the dev server can run.

## Files Expected To Change

- `limit_policy_store.py`
- `rate_limiter.py`
- `admin.py`
- `db.py` only if validation/storage needs a small adjustment
- `static/admin.html`

## Non-goals

- Do not redesign Redis counter primitives; current `LimitManager`/`RedisLimitBackend` are sufficient.
- Do not move API-key limits into provider policies; API-key limits are already separate and should stay separate.
- Do not remove legacy provider `rate_limit` fields yet; keep them as migration/fallback input only.
