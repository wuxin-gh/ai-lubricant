import asyncio
from playwright.async_api import async_playwright

async def main():
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp("http://localhost:9222")
        context = browser.contexts[0] if browser.contexts else await browser.new_context()
        
        page = await context.new_page()
        await page.goto("https://wispbyte.com/client/servers/6cbd5918/console", timeout=60000)
        await asyncio.sleep(5)
        
        print(f"Console page title: {await page.title()}")
        print(f"URL: {page.url}")
        
        # Save content
        content = await page.content()
        with open("wispbyte_console.html", "w", encoding="utf-8") as f:
            f.write(content)
        print("Saved console page to wispbyte_console.html")
        
        # Find all buttons
        buttons = await page.query_selector_all("button")
        print(f"\nFound {len(buttons)} buttons:")
        for idx, btn in enumerate(buttons):
            text = await btn.text_content()
            class_attr = await btn.get_attribute("class")
            onclick = await btn.get_attribute("onclick")
            print(f"  [{idx}] text='{text.strip()}', class='{class_attr}', onclick='{onclick}'")
        
        # Also look for start/stop/restart specific buttons
        for keyword in ["start", "stop", "restart", "power", "kill"]:
            els = await page.query_selector_all(f"button, a, [class*='{keyword}'], [id*='{keyword}']")
            if els:
                print(f"\nFound {len(els)} elements matching '{keyword}':")
                for el in els[:5]:
                    tag = await el.evaluate("el => el.tagName")
                    text = await el.text_content()
                    print(f"  {tag}: {text.strip()[:50]}")
        
        await browser.close()

if __name__ == "__main__":
    asyncio.run(main())
