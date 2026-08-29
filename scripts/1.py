import requests


true, false, null = True, False, None

data = {
    "name": "3123",
    "group_id": 5,
    "ip_whitelist": [],
    "ip_blacklist": [],
    "quota": 0,
    "expires_at": "",
    "rate_limit_5h": 0,
    "rate_limit_1d": 0,
    "rate_limit_7d": 0,
    "routing_mode": "always_paid",
    "failover_on_unavailable": true,
    "failover_on_error_rate": true,
    "error_window_size": 100,
    "error_rate_threshold": 0.5,
    "failover_cooldown_seconds": 60,
    "thinking_unavailable_policy": "wait",
    "paid_group_id": 5,
    "status": "active"
}

token = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJ1c2VyX2lkIjoxMjI1MCwiZW1haWwiOiI4MTAzNDQwNThAcXEuY29tIiwicm9sZSI6InVzZXIiLCJ0b2tlbl92ZXJzaW9uIjo4MzgxNzY5MjQzMzQ4NDQ5Miwic2lkIjoiNzI0NjU4ZGZlOGNhODBhYzc1MDVmN2E1OTI2ODk5YWYiLCJibmQiOiI1NDczYWQ4MDBmYmRhZGM1MDE4MjJjZjc0MDkyMWZlNSIsImV4cCI6MTc4NzUzNjI0NiwibmJmIjoxNzg3NDQ5ODQ2LCJpYXQiOjE3ODc0NDk4NDZ9.M5AJzPs7lJ4NI2IiDUV3TzVvCo4OPYThAjtMoQZX2Ow'
r = requests.put('https://k40.shengqainbang.cn/api/v1/keys/14424', headers={'Authorization': 'Bearer ' + token}, json=data)
print(r.text)



