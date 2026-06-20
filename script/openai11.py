from openai import OpenAI
client = OpenAI(
    base_url="https://lightning.ai/api/v1/",
    api_key="1f6148b2-86ce-4929-baca-86dc000ccb67",
)

completion = client.chat.completions.create(
    model="lightning-ai/deepseek-v4-pro",
    messages=[
      {
        "role": "user",
        "content": [{"type": "text", "text": "Hello, world!"}]
      },
    ],
)

print(completion.choices[0].message.content)
