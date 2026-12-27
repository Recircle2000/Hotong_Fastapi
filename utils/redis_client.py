import redis
from redis.backoff import NoBackoff
from redis.retry import Retry
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional
from dotenv import load_dotenv

load_dotenv()
REDIS_ENABLED = os.getenv("REDIS_ENABLED", "true").strip().lower() not in ("false", "0", "no", "off")


def redis_retry() -> Retry:
    """Redis가 죽었을 때 요청이 오래 멈추지 않도록 5.x처럼 재시도하지 않는다.

    redis-py 8.0부터 기본값이 지수 백오프 10회 재시도로 바뀌어, Redis가 내려가면
    캐시 호출 하나가 실패하기까지 약 30초가 걸린다(5.x에서는 약 2초).
    """
    return Retry(NoBackoff(), retries=0)


# OFF에서는 클라이언트와 연결 풀을 생성하지 않습니다.
redis_client = redis.Redis(
    host='redis',
    #host=os.getenv('REDIS_HOST'),
    password=os.getenv('REDIS_PASSWORD'),
    port=6379,
    db=0,
    decode_responses=True,
    retry=redis_retry(),
) if REDIS_ENABLED else None

# 캐시 만료 시간 (초)
CACHE_TTL = 60 * 60 * 24 # 24시간

# Redis 연결이 한 번 실패하면 이 시간 동안은 Redis를 부르지 않고 바로 캐시 없음으로 처리한다.
# Redis 컨테이너가 꺼지면 연결 시도 한 번이 Docker DNS 조회 때문에 3~4초씩 걸리고,
# 이 호출들은 동기라 이벤트 루프까지 멈춘다. /buses처럼 캐시를 여러 번 읽는 요청은
# 25초 넘게 걸리고 그동안 다른 요청과 웹소켓도 같이 멈췄다.
REDIS_RETRY_AFTER_SECONDS = 10

_redis_down_until = 0.0
_redis_state_lock = threading.Lock()


def redis_available() -> bool:
    """캐시를 써도 되는지. 꺼져 있거나 최근에 연결이 실패했으면 False."""
    return REDIS_ENABLED and time.monotonic() >= _redis_down_until


def _mark_redis_down(error: Exception) -> None:
    global _redis_down_until
    with _redis_state_lock:
        was_up = time.monotonic() >= _redis_down_until
        _redis_down_until = time.monotonic() + REDIS_RETRY_AFTER_SECONDS
    if was_up:
        print(f"Redis 연결 실패, {REDIS_RETRY_AFTER_SECONDS}초 동안 캐시를 건너뜁니다: {error}")


def _is_connection_error(error: Exception) -> bool:
    return isinstance(error, (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError, OSError))


def set_cache(key: str, data: Any, expire: int | None = CACHE_TTL) -> bool:
    """
    Redis에 데이터를 캐싱합니다.
    """
    if not redis_available():
        return False
    try:
        serialized_data = json.dumps(data)
        return redis_client.set(key, serialized_data, ex=expire)
    except Exception as e:
        if _is_connection_error(e):
            _mark_redis_down(e)
        else:
            print(f"Redis 캐싱 오류: {e}")
        return False

def get_cache(key: str) -> Optional[Any]:
    """
    Redis에서 캐시된 데이터를 가져옵니다.
    """
    if not redis_available():
        return None
    try:
        data = redis_client.get(key)
        if data:
            return json.loads(data)
        return None
    except Exception as e:
        if _is_connection_error(e):
            _mark_redis_down(e)
        else:
            print(f"Redis 캐시 조회 오류: {e}")
        return None

def delete_cache(key: str) -> bool:
    """
    Redis에서 캐시를 삭제합니다.
    """
    if not redis_available():
        return False
    try:
        return redis_client.delete(key) > 0
    except Exception as e:
        if _is_connection_error(e):
            _mark_redis_down(e)
        else:
            print(f"Redis 캐시 삭제 오류: {e}")
        return False

def delete_pattern(pattern: str) -> int:
    """
    패턴에 일치하는 모든 키를 삭제합니다.
    """
    if not redis_available():
        return 0
    try:
        deleted_count = 0
        batch = []
        batch_size = 500

        for key in redis_client.scan_iter(match=pattern, count=1000):
            batch.append(key)
            if len(batch) >= batch_size:
                deleted_count += redis_client.delete(*batch)
                batch.clear()

        if batch:
            deleted_count += redis_client.delete(*batch)

        return deleted_count
    except Exception as e:
        if _is_connection_error(e):
            _mark_redis_down(e)
        else:
            print(f"Redis 패턴 삭제 오류: {e}")
        return 0


def increment_counter(key: str, field: str, expire: int) -> None:
    """
    한 키 안에서 항목별 횟수를 1 늘립니다. Redis를 쓸 수 없으면 세지 않고 넘어갑니다.
    """
    add_to_counters(key, {field: 1}, expire)


def add_to_counters(key: str, amounts: dict[str, int], expire: int) -> None:
    """
    한 키 안에서 여러 항목을 각각의 양만큼 한 번에 늘립니다. Redis를 쓸 수 없으면 세지 않고 넘어갑니다.
    """
    if not redis_available():
        return
    try:
        pipe = redis_client.pipeline()
        for field, amount in amounts.items():
            pipe.hincrby(key, field, amount)
        pipe.expire(key, expire)
        pipe.execute()
    except Exception as e:
        if _is_connection_error(e):
            _mark_redis_down(e)
        else:
            print(f"Redis 횟수 기록 오류: {e}")


def read_counters(key: str) -> dict[str, int] | None:
    """
    increment_counter로 센 항목별 횟수를 읽습니다. Redis를 쓸 수 없으면 None입니다.
    """
    if not redis_available():
        return None
    try:
        return {field: int(count) for field, count in redis_client.hgetall(key).items()}
    except Exception as e:
        if _is_connection_error(e):
            _mark_redis_down(e)
        else:
            print(f"Redis 횟수 조회 오류: {e}")
        return None


def acquire_lock(key: str, token: str, ttl_seconds: int) -> bool | None:
    """
    여러 프로세스 중 하나만 작업하도록 잠금을 잡습니다.
    잡으면 True, 다른 프로세스가 잡고 있으면 False, Redis를 쓸 수 없으면 None입니다.
    """
    if not redis_available():
        return None
    try:
        return bool(redis_client.set(key, token, nx=True, ex=ttl_seconds))
    except Exception as e:
        if _is_connection_error(e):
            _mark_redis_down(e)
        else:
            print(f"Redis 잠금 오류: {e}")
        return None


def release_lock(key: str, token: str) -> None:
    """
    내가 잡은 잠금만 풉니다. 만료된 뒤 다른 프로세스가 잡은 잠금은 건드리지 않습니다.
    """
    if not redis_available():
        return
    try:
        redis_client.eval(
            "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0",
            1, key, token,
        )
    except Exception as e:
        if _is_connection_error(e):
            _mark_redis_down(e)
        else:
            print(f"Redis 잠금 해제 오류: {e}")
