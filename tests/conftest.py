import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class FakeResponse:
    def __init__(self, status=200, json_body=None, headers=None):
        self.status_code = status
        self._json = json_body
        self.headers = headers or {}

    def json(self):
        if self._json is None:
            raise ValueError("no JSON")
        return self._json


class FakeHttp:
    """requests-like fake. ``routes`` maps a URL substring to a response, a list of
    responses (consumed in order) or a callable(method, url, kwargs) -> response."""

    def __init__(self, routes=None):
        self.routes = routes or {}
        self.calls = []

    def _handle(self, method, url, **kw):
        self.calls.append((method, url, kw))
        for frag, resp in self.routes.items():
            if frag in url:
                if callable(resp):
                    r = resp(method, url, kw)
                elif isinstance(resp, list):
                    r = resp.pop(0) if len(resp) > 1 else resp[0]
                else:
                    r = resp
                if isinstance(r, Exception):
                    raise r
                return r
        return FakeResponse(404, {"error": "no route"})

    def get(self, url, **kw):
        return self._handle("GET", url, **kw)

    def post(self, url, **kw):
        return self._handle("POST", url, **kw)


@pytest.fixture
def fake_http():
    return FakeHttp
