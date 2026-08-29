import requests

token = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJ1c2VyX2lkIjoxMzUxMCwiZW1haWwiOiI3NTk1NzQyMjlAcXEuY29tIiwicm9sZSI6InVzZXIiLCJ0b2tlbl92ZXJzaW9uIjo4NDg0ODg2NTYwODQ3ODk5NSwic2lkIjoiYWYzMGYwZTcwYmJiODI5ZmYzODhjNDRhZDRhZGMyOTMiLCJibmQiOiJhZmRkN2ZjNDJkMmY3MzI1YzdiYjdjN2ZhZWMzY2U3MiIsImV4cCI6MTc4NzcxMzg3MCwibmJmIjoxNzg3NjI3NDcwLCJpYXQiOjE3ODc2Mjc0NzB9.b7NJABNnDZyyQzZ5Knu503Bz95bbKc934MRV4DDODl8'
r = requests.post('https://k40.shengqainbang.cn/api/v1/check-in', data={
    "turnstile_token": ""
}, headers={
    'authorization': f'Bearer {token}'
})

print(r.text)
