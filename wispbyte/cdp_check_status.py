import asyncio
from playwright.async_api import async_playwright

async def main():
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp("http://localhost:9222")
        context = browser.contexts[0] if browser.contexts else await browser.new_context()
        pages = context.pages
        
        if not pages:
            page = await context.new_page()
        else:
            page = pages[0]
        
        await page.goto("https://wispbyte.com/client/servers/6cbd5918/console", timeout=60000)
        await asyncio.sleep(5)
        
        print(f"Console page: {await page.title()}")
        
        # Get status from multiple sources
        status = "unknown"
        
        # Try data-status selectors
        for sel in [".server-status-indicator", "[data-status]"]:
            try:
                val = await page.eval_on_selector(sel, "el => el.getAttribute('data-status')", timeout=5000)
                if val:
                    status = val.strip().strip('"')
                    print(f"Status from selector '{sel}': {status}")
                    break
            except Exception:
                pass
        
        if status == "unknown":
            content = await page.content()
            if '"running"' in content or '>Running<' in content or 'running' in content.lower():
                status = "running"
            elif '"offline"' in content or '>Offline<' in content or '>Stopped<' in content:
                status = "offline"
            elif '"starting"' in content or '>Starting<' in content:
                status = "starting"
            print(f"Inferred status from content: {status}")
        
        # Also try to get console text if available
        console_text = await page.eval_on_selector(".console-output, .xterm-screen, pre", "el => el ? el.innerText[:200] : 'N/A'", timeout=3000)
        print(f"Console preview: {console_text}")
        
        print(f"\n=== FINAL STATUS: {status} ===")
        
        await browser.close()

if __name__ == "__main__":
    asyncio.run(main())
