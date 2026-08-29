# Scheduled task experience

- A scheduled prompt must be self-contained and safe to run without the original conversation context.
- Use standard five-field cron expressions and state the intended timezone to the user.
- Prefer explicit enable/disable over deleting history.
- Avoid exact fleet-wide :00/:30 times when an approximate time is acceptable.
- Record a concise result and next action after each run.
- Do not schedule code or script execution that would bypass normal approval policy.
