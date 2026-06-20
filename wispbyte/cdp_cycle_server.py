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
        
        # More accurate status detection: look at the actual status text element
        # Try to find any element with data-status or visible status text
        status_info = await page.evaluate("""
            () => {
                // Look for status indicator
                const indicator = document.querySelector('.server-status-indicator');
                const statusText = document.querySelector('.server-status-text');
                const anyStatus = document.querySelector('[data-status]');
                
                let status = 'unknown';
                if (indicator) {
                    status = indicator.getAttribute('data-status');
                } else if (statusText) {
                    status = statusText.innerText;
                } else if (anyStatus) {
                    status = anyStatus.getAttribute('data-status');
                }
                
                // Also check page text for status
                const bodyText = document.body.innerText;
                if (bodyText.includes('Running')) status = 'running';
                else if (bodyText.includes('Offline')) status = 'offline';
                else if (bodyText.includes('Starting')) status = 'starting';
                else if (bodyText.includes('Stopping')) status = 'stopping';
                
                return {
                    status: status,
                    hasIndicator: !!indicator,
                    hasStatusText: !!statusText,
                    hasAnyStatus: !!anyStatus,
                    bodySnippet: bodyText.substring(0, 500)
                };
            }
        """)
        
        current_status = status_info['status'].strip().strip('"').lower()
        print(f"Detected status: {current_status}")
        print(f"Has indicator: {status_info['hasIndicator']}, Has status text: {status_info['hasStatusText']}")
        
        # Find buttons
        start_btn = await page.query_selector(".power-btn:has(.fa-play)")
        stop_btn = await page.query_selector(".power-btn:has(.fa-stop)")
        restart_btn = await page.query_selector(".power-btn:has(.fa-rotate-right)")
        
        # Action: stop then start
        if current_status == "running":
            print("\nServer is RUNNING. Executing: STOP -> START")
            
            if stop_btn:
                print("Clicking STOP...")
                await stop_btn.click()
                await asyncio.sleep(15)
                
                await page.reload()
                await asyncio.sleep(3)
                
                # Check status after stop
                after_stop = await page.evaluate("""
                    () => {
                        const bodyText = document.body.innerText;
                        if (bodyText.includes('Running')) return 'running';
                        if (bodyText.includes('Offline')) return 'offline';
                        if (bodyText.includes('Starting')) return 'starting';
                        if (bodyText.includes('Stopping')) return 'stopping';
                        return 'unknown';
                    }
                """)
                print(f"Status after stop: {after_stop}")
                
                if after_stop == "offline":
                    print("Server stopped. Now clicking START...")
                    start_btn = await page.query_selector(".power-btn:has(.fa-play)")
                    if start_btn:
                        await start_btn.click()
                        await asyncio.sleep(15)
                        
                        await page.reload()
                        await asyncio.sleep(3)
                        
                        final_status = await page.evaluate("""
                            () => {
                                const bodyText = document.body.innerText;
                                if (bodyText.includes('Running')) return 'running';
                                if (bodyText.includes('Offline')) return 'offline';
                                if (bodyText.includes('Starting')) return 'starting';
                                return 'unknown';
                            }
                        """)
                        print(f"Final status: {final_status}")
                        if final_status == "running":
                            print("SUCCESS: Server cycled (STOP -> START) and is now RUNNING.")
                        else:
                            print(f"WARNING: Server final status is {final_status}, expected running.")
                    else:
                        print("ERROR: Start button not found after reload!")
                else:
                    print(f"WARNING: Server did not stop. Status: {after_stop}")
            else:
                print("ERROR: Stop button not found!")
        elif current_status == "offline":
            print("\nServer is OFFLINE. Clicking START...")
            if start_btn:
                await start_btn.click()
                await asyncio.sleep(15)
                print("Start command sent. Please verify manually.")
            else:
                print("ERROR: Start button not found!")
        else:
            print(f"\nServer status is '{current_status}'. Taking no action.")
        
        await browser.close()

if __name__ == "__main__":
    asyncio.run(main())
