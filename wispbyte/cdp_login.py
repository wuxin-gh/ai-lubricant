import asyncio
from playwright.async_api import async_playwright

async def main():
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp("http://localhost:9222")
        context = browser.contexts[0] if browser.contexts else await browser.new_context()
        pages = context.pages
        
        print(f"Connected. Pages: {len(pages)}")
        for idx, page in enumerate(pages):
            print(f"Page {idx}: {page.url} - {await page.title()}")
        
        # Find or create wispbyte page
        wispbyte_page = None
        for page in pages:
            if "wispbyte.com" in page.url:
                wispbyte_page = page
                break
        
        if not wispbyte_page:
            wispbyte_page = pages[0] if pages else await context.new_page()
            await wispbyte_page.goto("https://wispbyte.com/client")
        else:
            print(f"Using existing wispbyte page: {wispbyte_page.url}")
            await wispbyte_page.bring_to_front()
        
        # Wait for page to be ready
        await wispbyte_page.wait_for_load_state("networkidle")
        
        title = await wispbyte_page.title()
        print(f"Current title: {title}")
        
        # If already logged in, navigate to services
        if "Log In" not in title and "Login" not in title:
            print("Already logged in.")
            await handle_services(wispbyte_page)
            await browser.close()
            return
        
        # Fill login form
        print("Filling login form...")
        await wispbyte_page.fill("#email", "wx@comic.xin")
        await wispbyte_page.fill("#password", "Aa123456")
        
        # Wait a bit for turnstile to auto-solve (plugin should handle it)
        print("Waiting for Cloudflare Turnstile (plugin auto-solve)...")
        await asyncio.sleep(8)
        
        # Check if turnstile response is present
        turnstile_response = await wispbyte_page.eval_on_selector(
            'input[name="cf-turnstile-response"]',
            'el => el.value'
        )
        print(f"Turnstile response present: {bool(turnstile_response)}")
        
        # Click login
        print("Clicking login...")
        await wispbyte_page.click("button[type=submit].login-btn")
        
        # Wait for navigation or 2FA
        await asyncio.sleep(5)
        
        title = await wispbyte_page.title()
        print(f"After login title: {title}")
        
        # Check if 2FA is required
        twofa_visible = await wispbyte_page.is_visible("#twofacode")
        if twofa_visible:
            print("2FA required! Waiting for manual input or auto-fill...")
            # Wait longer for 2FA
            await asyncio.sleep(10)
            # Check if still on 2FA page
            if await wispbyte_page.is_visible("#twofacode"):
                print("Still on 2FA page. Please provide 2FA code if needed.")
                # Try clicking Continue if code is filled
                await wispbyte_page.click("button[type=submit].login-btn")
                await asyncio.sleep(5)
        
        # Check login success
        title = await wispbyte_page.title()
        url = wispbyte_page.url
        print(f"Final state - URL: {url}, Title: {title}")
        
        if "Log In" in title or "Login" in title:
            print("Login might have failed. Saving snapshot...")
            content = await wispbyte_page.content()
            with open("wispbyte_after_login.html", "w", encoding="utf-8") as f:
                f.write(content)
        else:
            print("Login successful!")
            await handle_services(wispbyte_page)
        
        await browser.close()

async def handle_services(page):
    print("Navigating to services...")
    # Try to find services link or navigate directly
    await page.goto("https://wispbyte.com/client/services")
    await asyncio.sleep(3)
    
    print(f"Services page - URL: {page.url}, Title: {await page.title()}")
    
    # Save snapshot for analysis
    content = await page.content()
    with open("wispbyte_services.html", "w", encoding="utf-8") as f:
        f.write(content)
    
    # Look for service status indicators (running/stopped)
    # This is a placeholder - actual selectors depend on the page structure
    status_elements = await page.query_selector_all(".service-status, .status-indicator, [data-status]")
    print(f"Found {len(status_elements)} status elements")
    
    for idx, el in enumerate(status_elements[:5]):
        text = await el.text_content()
        class_name = await el.get_attribute("class")
        print(f"Status {idx}: text='{text}', class='{class_name}'")

if __name__ == "__main__":
    asyncio.run(main())
