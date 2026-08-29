# Vue component operating experience

When automating Vue-based selects, dropdowns and dialogs:

1. Inspect the rendered component and vnode before relying on generated class names.
2. Prefer invoking the component's stable model/update interface when available.
3. Re-scan after every state transition; virtualized options may not exist until scrolled.
4. Use coordinate clicks only when the target is visible and the layout is stable.
5. Verify the resulting model or visible value instead of assuming a click succeeded.
