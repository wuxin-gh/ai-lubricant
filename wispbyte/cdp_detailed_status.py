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
        await asyncio.sleep(10)
        
        print(f"Console page: {await page.title()}")
        
        # Evaluate status from page text
        status_info = await page.evaluate(r"""
            () => {
                const bodyText = document.body.innerText;
                let extractedStatus = null;
                
                if (bodyText.includes('Running')) extractedStatus = 'running';
                else if (bodyText.includes('Offline')) extractedStatus = 'offline';
                else if (bodyText.includes('Starting')) extractedStatus = 'starting';
                else if (bodyText.includes('Stopping')) extractedStatus = 'stopping';
                
                return {
                    extractedStatus,
                    bodyText: bodyText.substring(0, 1000)
                };
            }
        """)
        
        current_status = status_info['extractedStatus'] or 'unknown'
        print(f"Detected status: {current_status}")
        print(f"Page text snippet:\n{status_info['bodyText']}\n")
        
        # Try API
        try:
            api_response = await page.evaluate("""
                async () => {
                    try {
                        const res = await fetch('/client/api/servers/6cbd5918/status', {
                            method: 'GET',
                            credentials: 'include'
                        });
                        if (res.ok) return await res.json();
                        return { error: res.status };
                    } catch (e) {
                        return { error: e.message };
                    }
                }
            """)
            print(f"API response: {api_response}")
        except Exception as e:
            print(f"API call failed: {e}")
        
        await browser.close()

if __name__ == "__main__":
    asyncio.run(main())
