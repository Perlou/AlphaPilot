from datetime import UTC, date, datetime, timedelta

import pytest

from alphapilot.core.clock import CN_TZ, FrozenClock, SystemClock


def test_frozen_clock_does_not_move_by_itself(frozen_clock: FrozenClock) -> None:
    assert frozen_clock.now_utc() == frozen_clock.now_utc()
    assert frozen_clock.monotonic() == 0.0


def test_today_cn_uses_shanghai_calendar() -> None:
    clock = FrozenClock(datetime(2026, 11, 6, 16, 30, tzinfo=UTC))
    assert clock.now_utc().date() == date(2026, 11, 6)
    assert clock.today_cn() == date(2026, 11, 7)


def test_advance_moves_wall_clock_and_monotonic(frozen_clock: FrozenClock) -> None:
    start = frozen_clock.now_utc()
    frozen_clock.advance(timedelta(seconds=90))
    assert frozen_clock.now_utc() == start + timedelta(seconds=90)
    assert frozen_clock.monotonic() == 90.0


def test_set_moves_forward(frozen_clock: FrozenClock) -> None:
    target = frozen_clock.now_utc() + timedelta(hours=1)
    frozen_clock.set(target)
    assert frozen_clock.now_utc() == target
    assert frozen_clock.monotonic() == 3600.0


def test_frozen_clock_rejects_naive_datetime() -> None:
    # 故意传入不带时区的时间
    with pytest.raises(ValueError, match="带时区"):
        FrozenClock(datetime(2026, 1, 1))  # noqa: DTZ001


def test_frozen_clock_cannot_go_backwards() -> None:
    clock = FrozenClock(datetime(2026, 1, 2, tzinfo=CN_TZ))
    with pytest.raises(ValueError, match="倒退"):
        clock.set(datetime(2026, 1, 1, tzinfo=CN_TZ))
    with pytest.raises(ValueError, match="倒退"):
        clock.advance(timedelta(seconds=-1))


def test_system_clock_is_timezone_aware() -> None:
    clock = SystemClock()
    assert clock.now_utc().tzinfo is UTC
    assert isinstance(clock.today_cn(), date)
    assert clock.monotonic() <= clock.monotonic()
