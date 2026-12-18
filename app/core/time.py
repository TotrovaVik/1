from collections.abc import Callable
from datetime import UTC, datetime, timedelta

type Clock = Callable[[], datetime]


def now() -> datetime:
    return datetime.now(UTC)


def duration(value: timedelta) -> str:
    if timedelta(0) < value < timedelta(seconds=1):
        return "Менее секунды"
    minutes, seconds = divmod(int(value.total_seconds()), 60)
    hours, minutes = divmod(minutes, 60)
    parts = [(hours, "ч"), (minutes, "мин"), (seconds, "с")]
    return " ".join(f"{n} {unit}" for n, unit in parts if n) or "0 с"


def local(value: datetime) -> datetime:
    from app.core.config import settings

    return value.astimezone(settings.timezone)


def deadline(value: datetime) -> datetime:
    """Браузер присылает местное время без смещения. Явное смещение сверяем."""
    from app.core.config import settings

    wall = value.replace(tzinfo=settings.timezone)
    if value.tzinfo and wall.utcoffset() != value.utcoffset():
        raise ValueError("Смещение не соответствует часовому поясу")
    try:
        utc = wall.astimezone(UTC)
        if local(utc) != wall:
            raise ValueError("Такого местного времени нет")
        return utc
    except OverflowError as exc:
        raise ValueError("Дата за пределами диапазона") from exc
