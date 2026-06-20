import asyncio
from playwright.async_api import async_playwright

async def main():
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp("http://localhost:9222")
        context = browser.contexts[0] if browser.contexts else await browser.new_context()
        
        # Create a new page
        page = await context.new_page()
        print("Created new page")
        
        # Navigate to servers page
        await page.goto("https://wispbyte.com/client/servers", timeout=60000)
        await asyncio.sleep(3)
        print(f"Servers page title: {await page.title()}")
        
        # Save content for inspection
        content = await page.content()
        with open("wispbyte_servers.html", "w", encoding="utf-8") as f:
            f.write(content)
        print("Saved servers page to wispbyte_servers.html")
        
        # Look for server status indicators
        # Try different selectors
        selectors_to_try = [
            ".server-card", ".server", "[class*='server']", ".card",
            ".status", "[class*='status']", "[class*='running']", "[class*='stopped']"
        ]
        
        for sel in selectors_to_try:
            elements = await page.query_selector_all(sel)
            if elements:
                print(f"Found {len(elements)} elements with selector '{sel}'")
                for idx, el in enumerate(elements[:3]):
                    text = await el.text_content()
                    print(f"  [{idx}] text={text[:100].replace(chr(10), ' ')}")
        
        # Look for buttons like start/stop/restart
        buttons = await page.query_selector_all("button")
        print(f"\nFound {len(buttons)} buttons:")
        for idx, btn in enumerate(buttons):
            text = await btn.text_content()
            class_attr = await btn.get_attribute("class")
            print(f"  [{idx}] text='{text.strip()}', class='{class_attr}'")
        
        await browser.close()

if __name__ == "__main__":
    asyncio.run(main())
