import hashlib
import json
import base64
from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad


def decrypt_skcache(skcache_base64, client_key):
    key = client_key.encode('utf-8')
    ciphertext = base64.b64decode(skcache_base64)
    cipher = AES.new(key, AES.MODE_ECB)
    plaintext = unpad(cipher.decrypt(ciphertext), AES.block_size)
    return plaintext.decode('utf-8')


def generate_signature(sk, params=None, data=None,
                       given_random="PzHibUJB",
                       given_timestamp=1777345910867):
    # 1. 参数排序拼接
    param_str = ""
    if params:
        filtered = {k: v for k, v in params.items() if v is not None}
        sorted_params = sorted(filtered.items(), key=lambda x: x[0])
        param_str = "&".join(f"{k}={v}" for k, v in sorted_params)

    # 2. data 的 MD5
    data_md5 = ""
    if data:
        if isinstance(data, dict):
            data = json.dumps(data, separators=(',', ':'), ensure_ascii=False)
        elif not isinstance(data, str):
            data = str(data)
        data_md5 = hashlib.md5(data.encode('utf-8')).hexdigest()

    # 3. 拼接
    combined = param_str
    if data_md5:
        combined = f"{combined}&{data_md5}" if combined else data_md5

    # 4. 构建签名字符串
    if combined:
        sign_str = f"{combined}&{sk}&{given_timestamp}&{given_random}"
    else:
        sign_str = f"{sk}&{given_timestamp}&{given_random}"

    # 5. SHA256
    sign = hashlib.sha256(sign_str.encode('utf-8')).hexdigest()

    return sign


if __name__ == "__main__":
    SKCACHE = "HqvXq1qdIFoStTw0r0v39B6/Lz7HaQhKDjADU0Ou4nn2pwMaeU5xCWjHO9Si z5nw"
    CLIENT_KEY = r"8St~O?{;,sc}~+4v"

    real_sk = decrypt_skcache(SKCACHE, CLIENT_KEY)
    print(f"解密后的 sk: {real_sk}")
