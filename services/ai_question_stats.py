"""호통 AI 질문을 종류별로 몇 번 받았는지와 모델별 토큰 사용량만 센다.

질문 원문·검색어·역 이름·기기 정보는 남기지 않는다. 아래에 정해 둔 종류 이름과 횟수만 Redis에 월별로 쌓는다.
첫 질문과 이어진 질문을 나눠 세므로, 간단한 첫 질문을 더 싼 모델로 넘길 만한지 판단할 수 있다.

이번 달 횟수 보기: python -m services.ai_question_stats [YYYY-MM]
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from services.ai_gemini import TAXI_PARTY_TOOL, TOOL_DECLARATIONS
from services.weather_kma import KST
from utils.redis_client import add_to_counters, increment_counter, read_counters

_KEY_PREFIX = "ai:question-kinds:"
_KEEP_SECONDS = 400 * 24 * 60 * 60  # 지난달·작년 같은 달과 견줄 수 있게 13개월 보관

# 질문을 처리한 방식
SENTENCE = "sentence"  # Decision 2가 이해하고 서버가 문장을 썼다.
LIGHT = "light"  # Decision 2가 이해하고 GEMINI_MODEL이 문장만 썼다.
APP = "app"  # Decision 2가 이해하고 앱이 답했다.
PASSED = "passed"  # GEMINI_MODEL이 처음부터 맡았다.
HANDLINGS = (SENTENCE, LIGHT, APP, PASSED)

CACHED = "cached"
NO_TOOL = "no_tool"
MULTIPLE = "multiple"

_GUIDE_TOPICS = tuple(TOOL_DECLARATIONS["get_campus_guide"]["parameters"]["properties"]["topic"]["enum"])
_PLAIN_TOOLS = ("get_shuttle", "get_city_bus", "get_subway", "get_train", TAXI_PARTY_TOOL, "ask_user")


def question_kind(calls: Sequence[tuple[str, dict[str, Any]]], now: datetime) -> str:
    """모델이 부른 도구로 질문 종류를 정한다. 모델이 쓴 값은 그대로 쓰지 않고 정해 둔 이름만 돌려준다."""
    if not calls:
        return NO_TOOL
    if len(calls) > 1:
        return MULTIPLE
    name, args = calls[0]
    if name == "get_weather":
        is_today = str(args.get("date") or now.date().isoformat()) == now.date().isoformat()
        return "weather_now" if is_today and not args.get("time") else "weather_other"
    if name == "get_notices":
        return "notices_search" if args.get("keyword") else "notices_latest"
    if name == "get_campus_guide":
        topic = args.get("topic")
        return f"guide:{topic if topic in _GUIDE_TOPICS else 'other'}"
    return name if name in _PLAIN_TOOLS else "unknown"


def record_question_kind(kind: str, *, is_first: bool, now: datetime) -> None:
    turn = "first" if is_first else "follow_up"
    month = now.astimezone(KST).strftime("%Y-%m")
    increment_counter(f"{_KEY_PREFIX}{month}", f"{turn}|{kind}", expire=_KEEP_SECONDS)


def record_reader(*, handling: str, is_follow_up: bool, now: datetime) -> None:
    """Decision 2가 읽은 질문을 결국 어떻게 처리했는지 센다."""
    month = now.astimezone(KST).strftime("%Y-%m")
    turn = "reader_follow_up" if is_follow_up else "reader"
    increment_counter(f"{_KEY_PREFIX}{month}", f"{turn}|{handling}", expire=_KEEP_SECONDS)


def record_model_usage(
    model: str, *, input_tokens: int, cached_input_tokens: int = 0, output_tokens: int = 0, now: datetime
) -> None:
    """질문 하나에서 그 모델이 쓴 토큰을 더한다."""
    month = now.astimezone(KST).strftime("%Y-%m")
    amounts = {"questions": 1, "input": input_tokens, "cached": cached_input_tokens, "output": output_tokens}
    add_to_counters(
        f"{_KEY_PREFIX}{month}", {f"model|{model}|{name}": n for name, n in amounts.items() if n}, expire=_KEEP_SECONDS
    )


def read_monthly_details(year_month: str) -> tuple[dict[str, dict[str, int]], dict[str, int]] | None:
    """(모델별 사용량, 처리 방식별 질문 수). Redis를 쓸 수 없으면 None."""
    counters = read_counters(f"{_KEY_PREFIX}{year_month}")
    if counters is None:
        return None
    models: dict[str, dict[str, int]] = {}
    for field, amount in counters.items():
        if field.startswith("model|"):
            _, model, name = field.split("|")
            models.setdefault(model, {})[name] = amount
    handling = {
        name: counters.get(f"reader|{name}", 0) + counters.get(f"reader_follow_up|{name}", 0) for name in HANDLINGS
    }
    return models, handling


def format_question_kinds(counts: dict[str, int]) -> str:
    lines = []
    for turn, label in (
        ("first", "첫 질문"),
        ("follow_up", "이어진 질문"),
        ("reader", "Decision 2가 읽은 첫 질문"),
        ("reader_follow_up", "Decision 2가 읽은 이어진 질문"),
    ):
        rows = {field.split("|", 1)[1]: n for field, n in counts.items() if field.startswith(f"{turn}|")}
        total = sum(rows.values())
        lines.append(f"{label} {total}건")
        lines.extend(
            f"  {kind}: {n}건 ({n / total:.0%})" for kind, n in sorted(rows.items(), key=lambda r: (-r[1], r[0]))
        )
    return "\n".join(lines)


if __name__ == "__main__":
    target_month = sys.argv[1] if len(sys.argv) > 1 else datetime.now(KST).strftime("%Y-%m")
    counters = read_counters(f"{_KEY_PREFIX}{target_month}")
    print(
        "Redis에 연결할 수 없어 횟수를 읽지 못했습니다."
        if counters is None
        else f"{target_month}\n{format_question_kinds(counters)}"
    )
