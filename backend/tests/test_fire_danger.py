"""Fire danger: FFDI maths, categories, dry-spell logic (pure, no InfluxDB)."""
from datetime import date, timedelta

from forecast import fire_danger


def test_drought_factor_clamps():
    assert fire_danger.drought_factor(0) == 0.0
    assert fire_danger.drought_factor(4) == 2.0
    assert fire_danger.drought_factor(20) == 10.0
    assert fire_danger.drought_factor(1000) == 10.0


def test_compute_ffdi_monotonic():
    base = fire_danger.compute_ffdi(30.0, 30.0, 20.0, 5.0)
    hotter = fire_danger.compute_ffdi(40.0, 30.0, 20.0, 5.0)
    wetter = fire_danger.compute_ffdi(30.0, 80.0, 20.0, 5.0)
    windier = fire_danger.compute_ffdi(30.0, 30.0, 60.0, 5.0)
    assert hotter > base
    assert wetter < base
    assert windier > base
    assert fire_danger.compute_ffdi(0.0, 100.0, 0.0, 0.0) >= 0.0


def test_categorise_bands():
    assert fire_danger.categorise(0.0)["category"] == "low"
    assert fire_danger.categorise(5.0)["category"] == "moderate"
    assert fire_danger.categorise(12.0)["category"] == "high"
    assert fire_danger.categorise(24.0)["category"] == "very_high"
    assert fire_danger.categorise(50.0)["category"] == "extreme"
    assert fire_danger.categorise(999.0)["category"] == "extreme"
    assert fire_danger.categorise(7.0, "en")["label"] == "Moderate"


def test_days_since_rain(monkeypatch):
    today = date(2026, 7, 16)
    rain = {
        (today - timedelta(days=3)).isoformat(): 5.0,   # significant
        (today - timedelta(days=1)).isoformat(): 1.0,   # below threshold
    }
    monkeypatch.setattr(fire_danger, "daily_rain", lambda site_id, days=90: rain)
    assert fire_danger.days_since_rain("x", today.isoformat()) == 3


def test_days_since_rain_no_rain(monkeypatch):
    monkeypatch.setattr(fire_danger, "daily_rain", lambda site_id, days=90: {})
    assert fire_danger.days_since_rain("x", "2026-07-16") == fire_danger.RAIN_LOOKBACK_DAYS


def test_longest_dry_spell():
    assert fire_danger.longest_dry_spell({}) == 0
    rain = {
        "2026-07-01": 5.0,
        "2026-07-02": 0.0,
        # 03..05 missing -> treated as dry
        "2026-07-06": 0.5,
        "2026-07-07": 10.0,
        "2026-07-08": 0.0,
    }
    assert fire_danger.longest_dry_spell(rain) == 5  # 02..06


def test_missing_rain_is_unknown():
    from datetime import date

    today = date(2026, 11, 28)
    assert fire_danger.observed_dry_days({}, today) is None
    assert fire_danger.observed_dry_days({"2026-11-28": 0, "2026-11-26": 3}, today) is None
    assert fire_danger.observed_dry_days({"2026-11-28": 0, "2026-11-27": 3}, today) == 1


def test_evening_rain_does_not_erase_afternoon_peak():
    from datetime import datetime, timedelta

    start = datetime(2026, 11, 28, 13)
    hours = [start + timedelta(hours=i) for i in range(11)]
    raw = {"hourly": {
        "time": [x.isoformat() for x in hours],
        "temperature_2m": [32] * 11,
        "relativehumidity_2m": [22] * 11,
        "windspeed_10m": [40] * 11,
        "precipitation": [0] * 6 + [4] + [0] * 4,
    }}
    forecast = fire_danger.hourly_outlook(raw, start, {"2026-11-28": 0}, 10)
    assert forecast[0]["category"] == "high"
    assert forecast[0]["ffdi"] == 22
    assert forecast[0]["peak_time"] < "2026-11-28T20"
    assert not forecast[0]["partial"]
    assert forecast[1]["category"] is None


def test_observed_wet_before_midnight_applies_as_one_day_next_morning():
    from datetime import datetime

    raw = {"hourly": {
        "time": ["2026-11-28T23:00", "2026-11-29T00:00", "2026-11-29T01:00"],
        "temperature_2m": [10, 10, 32],
        "relativehumidity_2m": [98, 98, 22],
        "windspeed_10m": [0, 0, 40],
        "precipitation": [0, 3, 0],
    }}
    result = fire_danger.hourly_outlook(raw, datetime(2026, 11, 28, 23), {}, 10)
    assert result[1]["ffdi"] == fire_danger.compute_ffdi(32, 22, 40, 0.5)
    assert result[1]["partial"]
