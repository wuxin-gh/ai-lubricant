import secrets
import string

def generate_api_key(prefix="", length=32):
    alphabet = string.ascii_letters + string.digits  # 62 个字符
    key = ''.join(secrets.choice(alphabet) for _ in range(length))
    return f"{prefix}{key}" if prefix else key

# 生成一个不带前缀的 40 位 API Key
api_key = generate_api_key('sk-', length=40)
print(api_key)
