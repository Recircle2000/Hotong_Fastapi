import unittest
from unittest.mock import patch

import redis

import utils.redis_client as rc


class _DownRedis:
    """연결할 때마다 실패하는 Redis. 몇 번 불렸는지 센다."""

    def __init__(self):
        self.calls = 0

    def _fail(self, *args, **kwargs):
        self.calls += 1
        raise redis.exceptions.ConnectionError("Error -2 connecting to redis:6379. Name does not resolve.")

    get = set = delete = scan_iter = _fail


class _UpRedis:
    def __init__(self):
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, ex=None):
        self.store[key] = value
        return True


class _BrokenValueRedis:
    """연결은 되지만 깨진 값을 돌려준다. 연결 실패가 아니므로 Redis를 끊지 않아야 한다."""

    def get(self, key):
        return "{not json"


class RedisCircuitBreakerTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        patchers = [
            patch.object(rc, "REDIS_ENABLED", True),
            patch.object(rc, "_redis_down_until", 0.0),
            patch.object(rc.time, "monotonic", side_effect=lambda: self.now),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_skips_redis_for_a_while_after_connection_failure(self):
        down = _DownRedis()
        with patch.object(rc, "redis_client", down):
            self.assertIsNone(rc.get_cache("a"))
            self.assertEqual(down.calls, 1)

            # 차단 시간 안에서는 Redis를 다시 부르지 않고 바로 캐시 없음으로 돌려준다.
            self.assertIsNone(rc.get_cache("b"))
            self.assertFalse(rc.set_cache("c", {"x": 1}))
            self.assertFalse(rc.delete_cache("d"))
            self.assertEqual(rc.delete_pattern("e*"), 0)
            self.assertEqual(down.calls, 1)
            self.assertFalse(rc.redis_available())

            # 차단 시간이 지나면 다시 연결을 시도한다.
            self.now += rc.REDIS_RETRY_AFTER_SECONDS
            self.assertIsNone(rc.get_cache("f"))
            self.assertEqual(down.calls, 2)

    def test_recovers_when_redis_comes_back(self):
        with patch.object(rc, "redis_client", _DownRedis()):
            rc.get_cache("a")
        self.now += rc.REDIS_RETRY_AFTER_SECONDS
        with patch.object(rc, "redis_client", _UpRedis()):
            self.assertTrue(rc.redis_available())
            self.assertTrue(rc.set_cache("k", {"v": 1}))
            self.assertEqual(rc.get_cache("k"), {"v": 1})

    def test_non_connection_errors_do_not_trip_breaker(self):
        with patch.object(rc, "redis_client", _BrokenValueRedis()):
            self.assertIsNone(rc.get_cache("k"))
        self.assertTrue(rc.redis_available())

    def test_disabled_redis_is_never_available(self):
        with patch.object(rc, "REDIS_ENABLED", False):
            self.assertFalse(rc.redis_available())
            self.assertIsNone(rc.get_cache("k"))


if __name__ == "__main__":
    unittest.main()
