"""Measured rain totals and means."""
from datetime import date, timedelta

from forecast import fire_danger, rain_summary as rs


def _days(start, end, mm):
    d, out = start, {}
    while d <= end:
        out[d.isoformat()] = mm
        d += timedelta(days=1)
    return out


def test_totals_and_means():
    daily = _days(date(2023, 1, 1), date(2025, 12, 31), 1.0)
    daily.update(_days(date(2026, 1, 1), date(2026, 3, 10), 2.0))
    o = rs.summarize(daily, date(2026, 3, 10))
    assert o["month_to_date"]["mm"] == 20.0
    assert o["month_to_date"]["mean_same_period_mm"] == 10.0
    assert o["month_to_date"]["mean_full_month_mm"] == 31.0
    assert o["year_to_date"]["mm"] == 69 * 2.0
    assert o["year_to_date"]["mean_same_period_mm"] == 69.3  # 2024: leap year, 70 days
    assert o["annual_mean_mm"] == round((365 + 366 + 365) / 3, 1)
    assert o["last_7d"]["mm"] == 14.0


def test_poorly_covered_year_not_in_mean():
    daily = _days(date(2024, 1, 1), date(2024, 12, 31), 1.0)
    daily.update(_days(date(2025, 1, 1), date(2025, 6, 30), 1.0))  # half a year only
    o = rs.summarize(daily, date(2026, 1, 5))
    assert o["annual_mean_years"] == 1
    assert [y["complete"] for y in o["years"] if y["year"] == 2025] == [False]


def test_live_feed_wins_over_history(monkeypatch):
    monkeypatch.setattr(fire_danger, "history_daily",
                        lambda sid, n: {"2026-06-18": {"rain": 3.0}, "2026-06-19": {"rain": 9.0}})
    monkeypatch.setattr(fire_danger, "daily_rain", lambda sid, n: {"2026-06-19": 4.0})
    assert rs.load_daily("x", date(2026, 6, 20)) == {"2026-06-18": 3.0, "2026-06-19": 4.0}


def test_empty():
    assert rs.summarize({}, date(2026, 1, 1)) == {"available": False}
