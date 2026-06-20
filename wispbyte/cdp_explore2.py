import asyncio
from playwright.async_api import async_playwright

async def main():
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp("http://localhost:9222")
        context = browser.contexts[0] if browser.contexts else await browser.new_context()
        
        # Create a new page instead of reusing the stuck one
        page = await context.new_page()
        print("Created new page")
        
        await page.goto("https://wispbyte.com/client", timeout=60000)
        await asyncio.sleep(3)
        print(f"Title: {await page.title()}")
        
        if "Log In" in await page.title():
            await page.fill("#email", "wx@comic.xin")
            await page.fill("#password", "Aa123456")
            await asyncio.sleep(8)
            
            # Check turnstile
            try:
                resp = await page.eval_on_selector(
                    'input[name="cf-turnstile-response"]',
                    'el => el.value',
                    timeout=5000
                )
                print(f"Turnstile: {bool(resp)}")
            except Exception as e:
                print(f"Turnstile check error: {e}")
            
            await page.click("button[type=submit].login-btn")
            await asyncio.sleep(5)
            print(f"After login: {await page.title()}")
            
            # Save dashboard
            with open("wispbyte_dashboard.html", "w", encoding="utf-8") as f:
                f.write(await page.content())
            print("Saved dashboard")
            
            # Get links
            links = await page.eval_on_selector_all(
                "a",
                "els => els.map(el => ({href: el.href, text: el.innerText.trim()})).filter(l => l.href && l.href.includes('wispbyte.com'))"
            )
            print("Links:")
            for l in links:
                print(f"  {l['text']} -> {l['href']}")
        else:
            print("Already on dashboard or other page")
            with open("wispbyte_dashboard.html", "w", encoding="utf-8") as f:
                f.write(await page.content())
            
            links = await page.eval_on_selector_all(
                "a",
                "els => els.map(el => ({href: el.href, text: el.innerText.trim()})).filter(l => l.href && l.href.includes('wispbyte.com'))"
            )
            print("Links:")
            for l in links:
                print(f"  {l['text']} -> {l['href']}")
        
        await browser.close()

if __name__ == "__main__":
    asyncio.run(main())
