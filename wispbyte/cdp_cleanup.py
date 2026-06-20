import asyncio
from playwright.async_api import async_playwright

async def main():
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp("http://localhost:9222")
        context = browser.contexts[0] if browser.contexts else await browser.new_context()
        pages = context.pages
        
        print(f"Total pages: {len(pages)}")
        for idx, page in enumerate(pages):
            print(f"  [{idx}] {page.url} - {await page.title()}")
        
        # Keep only one wispbyte page, close others
        kept = False
        for page in pages:
            if "wispbyte.com" in page.url:
                if not kept:
                    kept = True
                    print(f"Keeping: {page.url}")
                else:
                    print(f"Closing: {page.url}")
                    await page.close()
            elif page.url == "about:blank":
                print(f"Closing blank page")
                await page.close()
        
        # Close any extra new pages that are not wispbyte
        for page in context.pages:
            if "wispbyte.com" not in page.url and page.url != "about:blank":
                print(f"Closing non-wispbyte: {page.url}")
                await page.close()
        
        print(f"Remaining pages: {len(context.pages)}")
        await browser.close()

if __name__ == "__main__":
    asyncio.run(main())
