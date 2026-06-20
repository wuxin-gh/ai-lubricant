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
        
        # Step 1: Navigate to console
        await page.goto("https://wispbyte.com/client/servers/6cbd5918/console", timeout=60000)
        await asyncio.sleep(8)
        
        print(f"Console page: {await page.title()}")
        
        # Step 2: Check current status
        def get_status_from_page():
            return page.evaluate(r"""
                () => {
                    const bodyText = document.body.innerText;
                    if (bodyText.includes('Online') && bodyText.includes('running smoothly')) return 'running';
                    if (bodyText.includes('Running')) return 'running';
                    if (bodyText.includes('Offline')) return 'offline';
                    if (bodyText.includes('Starting')) return 'starting';
                    if (bodyText.includes('Stopping')) return 'stopping';
                    return 'unknown';
                }
            """)
        
        current_status = await get_status_from_page()
        print(f"Current status: {current_status}")
        
        # Step 3: Find buttons
        stop_btn = await page.query_selector(".power-btn:has(.fa-stop)")
        start_btn = await page.query_selector(".power-btn:has(.fa-play)")
        
        if current_status == "running":
            print("Server is RUNNING. Executing STOP -> START cycle...")
            
            if stop_btn:
                print("Clicking STOP...")
                await stop_btn.click()
                await asyncio.sleep(20)
                
                await page.reload()
                await asyncio.sleep(8)
                
                after_stop = await get_status_from_page()
                print(f"Status after stop: {after_stop}")
                
                if after_stop == "offline":
                    print("Server stopped successfully.")
                else:
                    print(f"Server may still be stopping or status unclear: {after_stop}")
                    await asyncio.sleep(10)
                
                # Now start it
                start_btn = await page.query_selector(".power-btn:has(.fa-play)")
                if start_btn:
                    print("Clicking START...")
                    await start_btn.click()
                    await asyncio.sleep(20)
                    
                    await page.reload()
                    await asyncio.sleep(8)
                    
                    final_status = await get_status_from_page()
                    print(f"Final status: {final_status}")
                    
                    if final_status == "running":
                        print("SUCCESS: Server has been cycled (STOP -> START) and is now RUNNING.")
                    else:
                        print(f"WARNING: Final status is '{final_status}'. Please check manually.")
                else:
                    print("ERROR: Start button not found after reload!")
            else:
                print("ERROR: Stop button not found!")
        elif current_status == "offline":
            print("Server is OFFLINE. Starting it...")
            if start_btn:
                await start_btn.click()
                await asyncio.sleep(20)
                print("Start command sent.")
            else:
                print("ERROR: Start button not found!")
        else:
            print(f"Status unclear: {current_status}. No action taken.")
        
        await browser.close()

if __name__ == "__main__":
    asyncio.run(main())
