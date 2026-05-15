import asyncio
from gemini_webapi import GeminiClient

# Replace "COOKIE VALUE HERE" with your actual cookie values.
# Leave Secure_1PSIDTS empty if it's not available for your account.
Secure_1PSID = "g.a0009givo6TSniTq9hCDToQFpOOvwCdLp53Ug43g2voM79OVvjB2YpCkRlmnNNsKZLsKzbawUgACgYKAXASARcSFQHGX2Mi5M0M6QtReJixOTzQBbKwoxoVAUF8yKoqheeZBKqx2RIQuxmbvtbh0076"
Secure_1PSIDTS = "sidts-CjcBhkeRd1comPY8k8RuYyFUB7r3j6nUa4hcp6SgFRApHbU1cfkqguKSYguhyQAqyQwWkfZkFW6FEAA"


async def main():
    # If browser-cookie3 is installed, simply use `client = GeminiClient()`
    client = GeminiClient(Secure_1PSID, Secure_1PSIDTS, proxy='http://194.164.194.118:12986')
    await client.init(timeout=30, auto_close=False, close_delay=300, auto_refresh=True)
    response = await client.generate_content("请介绍下自己", temporary=True)
    print(response.text)

    print('-----------------------------')

    models = client.list_models()
    if models:
        for model in models:
            print(f"{model.display_name}: {model.model_name}")

asyncio.run(main())
