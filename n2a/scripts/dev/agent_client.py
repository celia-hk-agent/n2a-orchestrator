"""HTTP client for a live MobileGym Agent Lab phone (Python standard library only)."""
from __future__ import annotations

import argparse
import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen


class MobileGymClient:
    def __init__(self, base_url: str = 'http://127.0.0.1:3000', session: str | None = None):
        self.base_url = base_url.rstrip('/')
        self.session = session

    def sessions(self) -> list[str]:
        with urlopen(f'{self.base_url}/api/agent/sessions', timeout=20) as response:
            return json.load(response)['data']

    def call(self, method: str, **params):
        if not self.session:
            sessions = self.sessions()
            if len(sessions) != 1:
                raise RuntimeError(f'Expected one online phone; select session explicitly. Online: {sessions}')
            self.session = sessions[0]
        payload = json.dumps({'session': self.session, 'method': method, 'params': params}).encode()
        request = Request(f'{self.base_url}/api/agent/call', data=payload, headers={'Content-Type': 'application/json'})
        try:
            with urlopen(request, timeout=20) as response:
                result = json.load(response)
        except HTTPError as error:
            result = json.load(error)
        if not result.get('ok'):
            detail = result.get('error', {})
            raise RuntimeError(f"{detail.get('code', 'HTTP_ERROR')}: {detail.get('message', result)}")
        return result.get('data')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('method', nargs='?', default='system.methods')
    parser.add_argument('--params', default='{}', help='JSON object')
    parser.add_argument('--url', default='http://127.0.0.1:3000')
    parser.add_argument('--session')
    args = parser.parse_args()
    try:
        params = json.loads(args.params)
        if not isinstance(params, dict):
            raise ValueError('--params must be a JSON object')
        print(json.dumps(MobileGymClient(args.url, args.session).call(args.method, **params), ensure_ascii=False, indent=2))
    except (RuntimeError, ValueError, OSError) as error:
        parser.exit(1, f'{error}\n')
