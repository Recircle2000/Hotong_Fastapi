from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))


def get_now_kst_naive() -> datetime:
    return datetime.now(KST).replace(tzinfo=None)


def to_kst_naive(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(KST).replace(tzinfo=None)
