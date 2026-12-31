from concurrent.futures import ThreadPoolExecutor
from threading import Lock

import pytest

from backend.services.git_transit import consume_transit, issue_transit


class Cache:
    def __init__(self):
        self.values = {}
        self.lock = Lock()

    def add(self, *, key, value, ttl_seconds):
        key = key.fields["digest"]
        with self.lock:
            if key in self.values:
                return False
            self.values[key] = value
            return True

    def get(self, *, key):
        return self.values.get(key.fields["digest"])

    def delete(self, *, key):
        self.values.pop(key.fields["digest"], None)


def test_git_transit_is_single_use_and_bound_to_the_exact_operation():
    cache = Cache()
    uri = "/team/project.git/info/refs?service=git-upload-pack"
    token = issue_transit(cache, 42, "GET", uri)
    assert token not in repr(cache.values)
    for method, wrong in [("POST", uri), ("GET", uri.replace("team", "other")),
                          ("GET", uri.replace("upload", "receive"))]:
        with pytest.raises(PermissionError):
            consume_transit(cache, token, method, wrong)

    def redeem(_):
        try:
            return consume_transit(cache, token, "GET", uri)
        except PermissionError:
            return None

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(redeem, range(20)))
    assert results.count(42) == 1
    assert results.count(None) == 19


def test_git_transit_fails_closed_on_expiry_or_cache_loss(monkeypatch):
    cache = Cache()
    uri = "/team/project.git/git-receive-pack"
    monkeypatch.setattr("backend.services.git_transit.time.time", lambda: 1000)
    token = issue_transit(cache, 42, "POST", uri)
    monkeypatch.setattr("backend.services.git_transit.time.time", lambda: 1030)
    with pytest.raises(PermissionError):
        consume_transit(cache, token, "POST", uri)
    token = issue_transit(cache, 42, "POST", uri)
    cache.values.clear()
    with pytest.raises(PermissionError):
        consume_transit(cache, token, "POST", uri)
