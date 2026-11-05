import redis
from redis.backoff import NoBackoff
from redis.retry import Retry
import json
import os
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

def set_cache(key: str, data: Any, expire: int | None = CACHE_TTL) -> bool:
    """
    Redis에 데이터를 캐싱합니다.
    """
    if not REDIS_ENABLED:
        return False
    try:
        serialized_data = json.dumps(data)
        return redis_client.set(key, serialized_data, ex=expire)
    except Exception as e:
        print(f"Redis 캐싱 오류: {e}")
        return False

def get_cache(key: str) -> Optional[Any]:
    """
    Redis에서 캐시된 데이터를 가져옵니다.
    """
    if not REDIS_ENABLED:
        return None
    try:
        data = redis_client.get(key)
        if data:
            return json.loads(data)
        return None
    except Exception as e:
        print(f"Redis 캐시 조회 오류: {e}")
        return None

def delete_cache(key: str) -> bool:
    """
    Redis에서 캐시를 삭제합니다.
    """
    if not REDIS_ENABLED:
        return False
    try:
        return redis_client.delete(key) > 0
    except Exception as e:
        print(f"Redis 캐시 삭제 오류: {e}")
        return False

def delete_pattern(pattern: str) -> int:
    """
    패턴에 일치하는 모든 키를 삭제합니다.
    """
    if not REDIS_ENABLED:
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
        print(f"Redis 패턴 삭제 오류: {e}")
        return 0 
