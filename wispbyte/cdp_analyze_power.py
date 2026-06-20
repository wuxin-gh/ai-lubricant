import asyncio
from playwright.async_api import async_playwright

async def main():
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp("http://localhost:9222")
        context = browser.contexts[0] if browser.contexts else await browser.new_context()
        pages = context.pages
        
        if not pages:
            print("No pages left! Creating new one...")
            page = await context.new_page()
        else:
            page = pages[0]
        
        await page.goto("https://wispbyte.com/client/servers/6cbd5918/console", timeout=60000)
        await asyncio.sleep(3)
        
        print(f"Console page: {await page.title()}")
        
        # Analyze power buttons
        power_btns = await page.query_selector_all(".power-btn")
        print(f"Found {len(power_btns)} power buttons:")
        for idx, btn in enumerate(power_btns):
            html = await btn.inner_html()
            text = await btn.text_content()
            class_attr = await btn.get_attribute("class")
            # Check for icon classes
            icons = await btn.query_selector_all("i, svg")
            icon_classes = []
            for icon in icons:
                cls = await icon.get_attribute("class")
                if cls:
                    icon_classes.append(cls)
            
            print(f"  [{idx}] text='{text.strip()}', class='{class_attr}', icons={icon_classes}")
            print(f"        html={html[:200]}")
        
        # Also get current server status from the page
        status_text = await page.eval_on_selector(".server-status-text", "el => el ? el.innerText : 'N/A'")
        status_indicator = await page.eval_on_selector(".server-status-indicator", "el => el ? el.getAttribute('data-status') : 'N/A'")
        print(f"\nCurrent server status: {status_text} ({status_indicator})")
        
        await browser.close()

if __name__ == "__main__":
    asyncio.run(main())
