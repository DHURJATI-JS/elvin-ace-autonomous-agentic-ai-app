"""Rate limits of the external API: per key (minute, day, in progress), per address, wrong keys; the 429 format, the
X-RateLimit headers, the reset, shared counters in Redis and the fallback while Redis is down."""

from __future__ import annotations

import asyncio
import time

import pytest

from app.services import api_limits
from tests.conftest import drain_jobs
from tests.ext_api_support import BASE, fresh_limits, make_key, rows, set_policy  # noqa: F401 - fixtures

pytestmark = pytest.mark.usefixtures("fresh_limits")


def limited(response, name: str) -> dict:
    assert response.status_code == 429, response.text
    problem = response.json()["error"]
    assert problem["code"] == "rate_limited" and problem["details"]["limit"] == name, problem
    assert int(response.headers["retry-after"]) == problem["details"]["retry_after_s"] >= 1
    return problem["details"]


def test_per_minute_headers_and_reset(client, monkeypatch):
    auth, key_id, _ = make_key(per_minute=3)
    now = time.time()
    monkeypatch.setattr(api_limits.time, "time", lambda: now)
    left = []
    for _ in range(3):
        ok = client.get(f"{BASE}/me", headers=auth)
        assert ok.status_code == 200 and ok.headers["x-ratelimit-limit"] == "3"
        left.append(int(ok.headers["x-ratelimit-remaining"]))
        assert int(ok.headers["x-ratelimit-reset"]) == int(now // 60 * 60 + 60)
    assert left == [2, 1, 0]
    details = limited(client.get(f"{BASE}/me", headers=auth), "per_minute")
    assert details["max"] == 3 and details["resets_at"] and details["retry_after_s"] <= 60
    from app.models.api_models import ApiLog

    refused = rows(ApiLog)[-1]  # refused calls are in the log as well
    assert (refused.status, refused.error_code, refused.key_id) == (429, "rate_limited", key_id)
    now += 60  # the next minute: counted from zero again
    assert client.get(f"{BASE}/me", headers=auth).headers["x-ratelimit-remaining"] == "2"


def test_per_day_and_other_keys_are_not_affected(client, monkeypatch):
    auth, key_id, _ = make_key(per_day=2)
    other, _, _ = make_key("Other app")
    now = 1_900_000_000.0 - 1_900_000_000 % 86_400 + 5  # just after midnight UTC
    monkeypatch.setattr(api_limits.time, "time", lambda: now)
    assert [client.get(f"{BASE}/me", headers=auth).status_code for _ in range(2)] == [200, 200]
    now += 120  # another minute, the same day
    details = limited(client.get(f"{BASE}/me", headers=auth), "per_day")
    assert details["retry_after_s"] > 80_000
    assert client.get(f"{BASE}/me", headers=other).status_code == 200
    set_policy(key_id, per_day=50)
    now += 86_400
    assert client.get(f"{BASE}/me", headers=auth).status_code == 200


def test_requests_in_progress_count_replies_still_being_written(client, fake_llm):
    auth, _, chat_id = make_key(max_concurrent=2)
    for n in range(2):
        assert client.post(f"{BASE}/messages", json={"text": f"question {n}"}, headers=auth).status_code == 202
    details = limited(client.post(f"{BASE}/messages", json={"text": "one more"}, headers=auth), "concurrent")
    assert details["max"] == 2 and details["resets_at"] is None
    limited(client.get(f"{BASE}/chats/{chat_id}/messages", headers=auth), "concurrent")  # nothing gets in meanwhile
    drain_jobs()
    assert client.post(f"{BASE}/messages", json={"text": "now"}, headers=auth).status_code == 202


def test_leases_never_stay_behind(client):
    auth, key_id, _ = make_key(max_concurrent=1)
    for path in ("/me", "/chats", "/nothing", "/files/99999"):  # also after errors
        client.get(BASE + path, headers=auth)
    assert api_limits._LEASES.get(key_id, {}) == {}

    async def crowd() -> list:
        got = await asyncio.gather(*(api_limits.acquire(key_id, 3) for _ in range(6)))
        return [lease for lease, _ in got if lease]

    assert len(asyncio.run(crowd())) <= 3
    leases = api_limits._LEASES[key_id]
    for lease in list(leases):
        leases[lease] = time.time() - 1  # a crashed request: its lease expires by itself
    assert asyncio.run(api_limits.acquire(key_id, 1))[0] is not None


def test_per_address_over_all_keys(client, monkeypatch):
    from app.core.limits import LIMITS

    monkeypatch.setitem(LIMITS, "api_ip_per_minute", 4)
    keys = [make_key(f"App {n}")[0] for n in range(3)]
    assert [client.get(f"{BASE}/me", headers=k).status_code for k in (*keys, keys[0])] == [200] * 4
    limited(client.get(f"{BASE}/me", headers=keys[1]), "ip_per_minute")


def test_wrong_keys_block_the_address(client, monkeypatch):
    from app.core.limits import LIMITS

    monkeypatch.setitem(LIMITS, "api_ip_failed_keys", 3)
    working, _, _ = make_key("Works here already")
    fresh, _, _ = make_key("Never used")
    assert client.get(f"{BASE}/me", headers=working).status_code == 200
    for n in range(3):
        bad = client.get(f"{BASE}/me", headers={"Authorization": f"Bearer elv_{n}" + "x" * 42})
        assert bad.status_code == 401
    limited(client.get(f"{BASE}/me", headers=fresh), "failed_keys")  # not even a right key is looked at any more ...
    limited(client.get(f"{BASE}/me", headers={"Authorization": "Bearer elv_" + "w" * 43}), "failed_keys")
    assert client.get(f"{BASE}/me", headers=working).status_code == 200  # ... but one that worked from here goes on
    now = api_limits.time.time()
    monkeypatch.setattr(api_limits.time, "time", lambda: now + 901)
    assert client.get(f"{BASE}/me", headers=fresh).status_code == 200  # the window is over


class FakeRedis:
    """Just enough of redis.asyncio for the counters: shared between "processes", with expiry times."""

    def __init__(self) -> None:
        self.data: dict[str, int] = {}
        self.ttl: dict[str, int] = {}
        self.sets: dict[str, dict[str, float]] = {}
        self.down = False

    def pipeline(self):
        return FakePipe(self)

    async def get(self, key):
        if self.down:
            raise ConnectionError("redis is down")
        return self.data.get(key)

    async def zrem(self, key, member):
        if self.down:
            raise ConnectionError("redis is down")
        return self.sets.get(key, {}).pop(member, None)


class FakePipe:
    def __init__(self, redis: FakeRedis) -> None:
        self.redis, self.calls = redis, []

    def __getattr__(self, name):
        return lambda *args, **kwargs: self.calls.append((name, args))

    async def execute(self):
        r = self.redis
        if r.down:
            raise ConnectionError("redis is down")
        out = []
        for name, args in self.calls:
            if name == "incrby":
                r.data[args[0]] = r.data.get(args[0], 0) + args[1]
                out.append(r.data[args[0]])
            elif name == "expire":
                r.ttl[args[0]] = args[1]
                out.append(True)
            elif name == "zremrangebyscore":
                r.sets[args[0]] = {k: v for k, v in r.sets.get(args[0], {}).items() if v > args[2]}
                out.append(0)
            elif name == "zadd":
                r.sets.setdefault(args[0], {}).update(args[1])
                out.append(1)
            elif name == "zcard":
                out.append(len(r.sets.get(args[0], {})))
        return out


def test_counters_live_in_redis_and_survive_a_restart(client, monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(api_limits, "redis_usable", lambda: redis)
    auth, key_id, _ = make_key(per_minute=2)
    assert client.get(f"{BASE}/me", headers=auth).status_code == 200
    counters = [k for k in redis.data if f":per_minute:{key_id}:" in k]
    assert len(counters) == 1 and redis.ttl[counters[0]] == 120 and redis.sets[f"elvin-ace:extapi:open:{key_id}"] == {}
    api_limits._LOCAL.clear()  # a restart, or another app process: the same counters
    assert client.get(f"{BASE}/me", headers=auth).status_code == 200
    limited(client.get(f"{BASE}/me", headers=auth), "per_minute")
    assert not api_limits._LOCAL


def test_limits_hold_while_redis_is_down(client, monkeypatch):
    redis = FakeRedis()
    redis.down = True
    failures = []
    monkeypatch.setattr(api_limits, "redis_usable", lambda: redis)
    monkeypatch.setattr(api_limits, "mark_redis_failure", failures.append)
    auth, _, _ = make_key(per_minute=2)
    assert [client.get(f"{BASE}/me", headers=auth).status_code for _ in range(3)] == [200, 200, 429]
    assert failures and api_limits._LOCAL


def test_use_is_shown_to_the_client(client):
    auth, _, _ = make_key(per_minute=10, per_day=100, max_concurrent=5)
    client.get(f"{BASE}/me", headers=auth)
    usage = client.get(f"{BASE}/me", headers=auth).json()["usage"]
    assert usage["minute"] == {"used": 2, "max": 10} and usage["day"] == {"used": 2, "max": 100}
    assert usage["running"] == {"used": 1, "max": 5}  # this request itself
