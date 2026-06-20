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
        await asyncio.sleep(3)
        
        print(f"Console page: {await page.title()}")
        
        # Get current status by checking status indicator on console page
        # Try multiple selectors
        status_selectors = [
            ".server-status-indicator",
            "[data-status]",
            ".status-indicator",
            ".console-status"
        ]
        current_status = "unknown"
        for sel in status_selectors:
            try:
                status = await page.eval_on_selector(sel, "el => el.getAttribute('data-status') || el.innerText", timeout=3000)
                if status:
                    current_status = status.strip().strip('"')
                    print(f"Status from '{sel}': {current_status}")
                    break
            except Exception:
                continue
        
        if current_status == "unknown":
            # Fallback: try to infer from button state or page text
            content = await page.content()
            if '"running"' in content or '>Running<' in content:
                current_status = "running"
            elif '"offline"' in content or '>Offline<' in content or '>Stopped<' in content:
                current_status = "offline"
            print(f"Inferred status from content: {current_status}")
        
        # Find buttons by icon
        start_btn = await page.query_selector(".power-btn:has(.fa-play)")
        stop_btn = await page.query_selector(".power-btn:has(.fa-stop)")
        restart_btn = await page.query_selector(".power-btn:has(.fa-rotate-right)")
        
        print(f"\nStart btn: {start_btn is not None}")
        print(f"Stop btn: {stop_btn is not None}")
        print(f"Restart btn: {restart_btn is not None}")
        
        # Perform actions based on status
        if current_status == "running":
            print("\nServer is RUNNING. Stopping it first...")
            if stop_btn:
                await stop_btn.click()
                print("Clicked STOP. Waiting for server to stop...")
                await asyncio.sleep(10)
                
                # Refresh and check status
                await page.reload()
                await asyncio.sleep(3)
                
                # Check new status
                new_status = "unknown"
                for sel in status_selectors:
                    try:
                        status = await page.eval_on_selector(sel, "el => el.getAttribute('data-status') || el.innerText", timeout=3000)
                        if status:
                            new_status = status.strip().strip('"')
                            break
                    except Exception:
                        continue
                
                if new_status == "unknown":
                    content = await page.content()
                    if '"running"' in content or '>Running<' in content:
                        new_status = "running"
                    elif '"offline"' in content or '>Offline<' in content or '>Stopped<' in content:
                        new_status = "offline"
                
                print(f"Status after stop: {new_status}")
                
                if new_status == "offline":
                    print("Server stopped successfully. Now starting it...")
                    if start_btn:
                        await start_btn.click()
                        print("Clicked START. Waiting for server to start...")
                        await asyncio.sleep(10)
                        
                        await page.reload()
                        await asyncio.sleep(3)
                        
                        # Check final status
                        final_status = "unknown"
                        for sel in status_selectors:
                            try:
                                status = await page.eval_on_selector(sel, "el => el.getAttribute('data-status') || el.innerText", timeout=3000)
                                if status:
                                    final_status = status.strip().strip('"')
                                    break
                            except Exception:
                                continue
                        
                        if final_status == "unknown":
                            content = await page.content()
                            if '"running"' in content or '>Running<' in content:
                                final_status = "running"
                            elif '"offline"' in content or '>Offline<' in content or '>Stopped<' in content:
                                final_status = "offline"
                        
                        print(f"Final status: {final_status}")
                        if final_status == "running":
                            print("SUCCESS: Server restarted (stopped then started).")
                        else:
                            print("WARNING: Server may not have started yet. Check manually.")
                else:
                    print(f"WARNING: Server did not stop as expected. Status: {new_status}")
            else:
                print("ERROR: Stop button not found!")
        elif current_status == "offline":
            print("\nServer is OFFLINE. Starting it...")
            if start_btn:
                await start_btn.click()
                print("Clicked START. Waiting for server to start...")
                await asyncio.sleep(10)
                print("Start command sent.")
            else:
                print("ERROR: Start button not found!")
        else:
            print(f"\nUnknown status: {current_status}. Cannot determine action.")
        
        await browser.close()

if __name__ == "__main__":
    asyncio.run(main())
