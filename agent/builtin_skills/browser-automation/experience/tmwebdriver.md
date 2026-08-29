# TMWebDriver operating experience

- Use the CDP Bridge browser tools directly; the real browser keeps the user's login session.
- JavaScript executed through the bridge must explicitly `return` awaited values, otherwise the result may be `null`.
- Prefer DOM/vnode actions for framework components; coordinate clicks are a fallback for visible, stable controls.
- Browser scans do not navigate. Use the navigation capability explicitly.
- JavaScript-generated events are not trusted browser events; sensitive controls may require the CDP input path.
- Never expose cookies, credentials or protected autofill values in the response.
