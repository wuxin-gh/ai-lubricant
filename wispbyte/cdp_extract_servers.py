import asyncio
from playwright.async_api import async_playwright

async def main():
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp("http://localhost:9222")
        context = browser.contexts[0] if browser.contexts else await browser.new_context()
        
        page = await context.new_page()
        await page.goto("https://wispbyte.com/client/servers", timeout=60000)
        await asyncio.sleep(3)
        
        print(f"Page title: {await page.title()}")
        
        # Extract all server info
        servers = await page.eval_on_selector_all(".server-card", """
            cards => cards.map(card => {
                const titleEl = card.querySelector('.server-card-title');
                const idEl = card.querySelector('.server-card-id');
                const statusTextEl = card.querySelector('.server-status-text');
                const statusIndicator = card.querySelector('.server-status-indicator');
                const manageBtn = card.querySelector('.server-action-btn');
                
                return {
                    title: titleEl ? titleEl.innerText.trim() : '',
                    id: idEl ? idEl.innerText.trim() : '',
                    statusText: statusTextEl ? statusTextEl.innerText.trim() : '',
                    statusData: statusIndicator ? statusIndicator.getAttribute('data-status') : '',
                    manageHref: manageBtn ? manageBtn.getAttribute('onclick') : ''
                };
            })
        """)
        
        print(f"Found {len(servers)} server(s):")
        for s in servers:
            print(f"  - {s['title']} ({s['id']}): status={s['statusText']} / data-status={s['statusData']}")
            print(f"    Manage: {s['manageHref']}")
        
        # Save for reference
        with open("wispbyte_servers_data.json", "w", encoding="utf-8") as f:
            import json
            json.dump(servers, f, ensure_ascii=False, indent=2)
        
        await browser.close()

if __name__ == "__main__":
    asyncio.run(main())
