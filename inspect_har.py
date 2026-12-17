import json
from pathlib import Path

har_path = Path(r'D:\canopy\app.canopynetwork.org.har')
with open(har_path, 'r', encoding='utf-8') as f:
    har = json.load(f)

endpoints = [
    '/api/v1/auth/siwe/nonce/',
    '/api/v1/auth/siwe/verify/',
    '/api/v1/addresses/',
    '/api/v1/auth/sessions',
    '/api/v1/airdrop/claim',
    '/api/v1/wallet/import',
    '/api/v1/wallet/portfolio/snapshot',
]

for i, entry in enumerate(har['log']['entries']):
    req = entry['request']
    url = req['url']
    for ep in endpoints:
        if ep in url:
            method = req['method']
            body = (req.get('postData') or {}).get('text')
            resp = entry.get('response') or {}
            resp_text = resp.get('content', {}).get('text', '')
            print(f'--- entry {i} {method} {url}')
            if body:
                print('BODY:', body[:1200])
            else:
                print('BODY: None')
            headers = {h['name'].lower(): h['value'] for h in resp.get('headers', []) if h['name'].lower() in ['authorization','retry-after','content-type']}
            print('RESPONSE status', resp.get('status'), 'headers', headers)
            if resp_text:
                print('RESPONSE TEXT:', resp_text[:1200])
            print()
