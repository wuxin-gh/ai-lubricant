import json

with open('model_metadata.json', 'r') as f:
    data = {i['id']: i for i in json.load(f)['models']['data']}
    print(json.dumps(data, indent=4, ensure_ascii=False))
