"""Measured rain totals: recent days, month, year, 12 months and long-term means.

Day totals come from the live station feed (`station`, `rain_daily`) and, for
days before it, from the imported station history (`station_daily_v2`). Live
values win. Means use only periods with good coverage, so gaps in the record do
not pull them down.
"""
from __future__ import annotations

import calendar as _cal
from datetime import date, timedelta
from statistics import mean

from forecast import fire_danger

HISTORY_DAYS = 6 * 366        # how far back to read the imported history
MIN_COVERAGE = 0.9            # share of days with a value for a period to count


def load_daily(site_id: str | None, today: date) -> dict[str, float]:
    """Day totals in mm keyed by ISO date, live feed over imported history."""
    out: dict[str, float] = {}
    for day, values in fire_danger.history_daily(site_id, HISTORY_DAYS).items():
        if values.get("rain") is not None:
            out[day] = float(values["rain"])
    for day, value in fire_danger.daily_rain(site_id, HISTORY_DAYS).items():
        if value is not None:
            out[day] = float(value)
    return {d: v for d, v in out.items() if d <= today.isoformat()}


def _span(daily: dict[str, float], start: date, end: date) -> dict:
    """Sum and coverage for start..end (inclusive)."""
    n = (end - start).days + 1
    values = [daily[(start + timedelta(days=i)).isoformat()]
              for i in range(n) if (start + timedelta(days=i)).isoformat() in daily]
    return {"mm": round(sum(values), 1) if values else None,
            "days": n, "days_with_data": len(values)}


def _good(span: dict) -> bool:
    return span["mm"] is not None and span["days_with_data"] >= MIN_COVERAGE * span["days"]


def _same_day(year: int, month: int, day: int) -> date:
    return date(year, month, min(day, _cal.monthrange(year, month)[1]))


def summarize(daily: dict[str, float], today: date) -> dict:
    if not daily:
        return {"available": False}
    first = date.fromisoformat(min(daily))
    month_start = today.replace(day=1)
    year_start = today.replace(month=1, day=1)
    last_month = today.month
    out = {
        "available": True,
        "today_date": today.isoformat(),
        "first_date": first.isoformat(),
        "today": _span(daily, today, today),
        "last_7d": _span(daily, today - timedelta(days=6), today),
        "month_to_date": _span(daily, month_start, today),
        "year_to_date": _span(daily, year_start, today),
        "last_12m": _span(daily, _same_day(today.year - 1, today.month, today.day) + timedelta(days=1), today),
    }

    # Full calendar months in earlier years -> mean per month.
    month_totals: dict[int, list[float]] = {m: [] for m in range(1, 13)}
    for year in range(first.year, today.year + 1):
        for m in range(1, 13):
            start = date(year, m, 1)
            end = date(year, m, _cal.monthrange(year, m)[1])
            if start < first or end >= month_start:
                continue
            s = _span(daily, start, end)
            if _good(s):
                month_totals[m].append(s["mm"])
    out["month_means"] = [
        {"month": m, "mean_mm": round(mean(v), 1) if v else None, "years": len(v)}
        for m, v in month_totals.items()
    ]
    cur = out["month_means"][last_month - 1]
    # Mean of the same part of the month (1st..today's day) in earlier years.
    same_part = []
    for year in range(first.year, today.year):
        start = date(year, today.month, 1)
        if start < first:
            continue
        s = _span(daily, start, _same_day(year, today.month, today.day))
        if _good(s):
            same_part.append(s["mm"])
    out["month_to_date"]["mean_full_month_mm"] = cur["mean_mm"]
    out["month_to_date"]["mean_same_period_mm"] = round(mean(same_part), 1) if same_part else None

    # Year to date compared with the same period of earlier years.
    ytd_prev = []
    years = []
    for year in range(first.year, today.year + 1):
        start = date(year, 1, 1)
        if year < today.year:
            full = _span(daily, start, date(year, 12, 31))
            years.append({"year": year, **full, "complete": _good(full) and start >= first})
            if start >= first:
                part = _span(daily, start, _same_day(year, today.month, today.day))
                if _good(part):
                    ytd_prev.append(part["mm"])
        else:
            years.append({"year": year, **out["year_to_date"], "complete": False, "to_date": True})
    out["year_to_date"]["mean_same_period_mm"] = round(mean(ytd_prev), 1) if ytd_prev else None
    complete = [y["mm"] for y in years if y.get("complete")]
    out["annual_mean_mm"] = round(mean(complete), 1) if complete else None
    out["annual_mean_years"] = len(complete)
    out["years"] = years
    return out
