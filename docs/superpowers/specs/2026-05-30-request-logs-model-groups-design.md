# Request Logs and Model Group Admin Design

## Scope

Update the admin request logs and model group UI to match the current operational model:

- A request has one unique request ID, including retries.
- Request IDs are detail-only metadata, not table columns.
- Request log token wording should say "缓存读" for cached-token reads.
- Model-group requests should show both the requested group and the actual model in log tables.
- Model group names are immutable; users can copy a group into a new group name instead.
- Time range popovers close when the user clicks elsewhere.

## Request logs

The frontend should stop presenting parent request IDs. The table should not include request ID columns. The request detail view should show only the current request's `request_id` as the unique ID for that request. Retry attempts should use the same request ID returned to the frontend, so the ID represents the whole user-visible request rather than a parent-child hierarchy.

The request log model column should show grouped requests as `group(actual_model)`, for example `test(gpt-5.5)`. Non-group requests continue to show the model normally. The detail view should keep enough fields to distinguish the requested model/group from the actual routed model.

The first-token-time collection path should be checked for streaming and custom-channel responses. It should record a value only after the first real response chunk is received. If no first-token event exists, the value should be empty rather than reported as `0`.

Cached-token labels in the request log UI should use "缓存读". This is a display wording change only; token accounting fields keep their existing meaning.

## Model groups

Model group names are not editable. The detail modal should render the group name as read-only to avoid implying rename support.

Users can copy a model group. The copy entry opens a copy modal that shows the source group name and asks for a new group name. The new group copies members, channel filters, ranges, cache settings, and other group configuration from the source. The modal should prefill an editable candidate such as `<source>-copy`.

The frontend checks for duplicate group names while the user types. A duplicate disables the confirm action and shows an inline message. The backend create-model-group endpoint remains the final duplicate-name guard.

On successful copy, the UI refreshes model groups and makes the new group easy to find, either by opening it or otherwise highlighting it.

## Admin UI polish

The "可使用 API key" action in the model group detail modal should sit in the same visual operation area as the related group controls, not detached from the surrounding form.

The time range panel should close on outside clicks. Clicks on the trigger, panel contents, and date/time picker widgets should not close it. Clicking elsewhere in the page should close the panel.

## Testing

Add or update tests for:

- Request log table hiding request IDs and showing request IDs only in details.
- Retry/request ID handling if the existing test harness covers it.
- First-token-time behavior for streaming/custom-channel logs.
- Cached-token wording using "缓存读".
- Grouped model display as `group(actual_model)`.
- Model group name immutability and copy modal duplicate-name validation.
- Time range outside-click closing behavior.

Manual verification should cover the admin request-log table/detail, model group detail/copy flow, and time range popover behavior in the browser when practical.
