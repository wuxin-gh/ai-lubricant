import requests

data = {
    "email": "wuxin@comic.xin",
    "password": "wuxin@123",
    "campaignId": "",
    "campaignName": "",
    "medium": "",
    "ref": "",
    "collect": "",
    "source": "accounts.google.com",
    "landingPage": "https://jiekou.ai/",
    "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36",
    "templateId": "",
    "sharer": "",
    "redirectUrl": "/user/login",
    "cloudflareToken": "1.2uUVci3DK4_pVlYuYlqaHgNr-e1LlChzPKHvYNZo0VDItPgTYc3fyd9PuSraZaG77lKfawLbUozaXHJ1Ssk_Xmxc-e61sQXKLNSvooLTyTMW5WxMp0ZB0zb4TtxpxDSpJkg3K22IbnsRJYFj-j0oIy4kvEqiQUG-WDN2r8ftm2-5sjH6Yoy6d6MLk9d8xnu1d_ihoAtN_0V5uGZ1DGKhdLAuQ769xBiDpO9_xjbE-wIXTKOMciiLhYFbkE_e7fmbMaGatxBSrKWqgV4_eL3934d5wsklrPY2U5oycmkKSRSraA88OcEbMCOe-Vu352JIa-y8syqPpkS301B89xlaLbjFkTi_Q47CNYqnaEPw9VxthBDYHYYSxzLcr4pgq4bACmonP01v1zQyFuz_4Gr3T2Dr1b2D7qLE5v1mixEQvgYtYDB0QS_T63G0lmZzk2uTaPaeCfz-m7qmbGh9YtqxakPHBIA2Z5dX9xWYDuz1qk07SY_6fMWcnTPcXWaRA9G7yOksxSMa7JaAyQoIxKlxA8gyaMp65j6XsZeD5nRV4lFafNAOmlCisSZ569nEsoi-_F4poxJmibyGzNnaCTlhJAd_AUld2EJFpgtLZmWGDpGWcPUjzDNdSHaSNmfSNvFr.vYbvYC3e8dAe_0_5_72dvQ.8fb679afa38e6a76570c5c310173d2419bef1948baa99dff96e7f5c356655a4d",
    "fromInviteCode": ""
}
headers = {
    'user-agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36',
    'referer': 'https://jiekou.ai/'
}
r = requests.post('https://api-server.jiekou.ai/v1/user/login', json=data, headers=headers)
print(r.text)
