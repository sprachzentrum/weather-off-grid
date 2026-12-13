"""Fire danger: FFDI maths, categories, dry-spell logic (pure, no InfluxDB)."""
from datetime import date, timedelta

from forecast import fire_danger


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


DRY = {"kbdi": 150.0, "days_since_rain": 10, "event_mm": 5.0, "days_since_soaking": 4}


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
    forecast = fire_danger.hourly_outlook(raw, start, DRY)
    expected = fire_danger.compute_ffdi(32, 22, 40, fire_danger.drought_factor(150, 10, 5, 4))
    assert forecast[0]["ffdi"] == expected
    assert forecast[0]["peak_time"] < "2026-11-28T20"
    assert not forecast[0]["partial"]
    assert forecast[1]["category"] is None


def test_forecast_rain_becomes_new_event_next_day():
    from datetime import datetime

    raw = {"hourly": {
        "time": ["2026-11-28T23:00", "2026-11-29T00:00", "2026-11-29T01:00"],
        "temperature_2m": [10, 10, 32],
        "relativehumidity_2m": [98, 98, 22],
        "windspeed_10m": [0, 0, 40],
        "precipitation": [0, 3, 0],
    }}
    result = fire_danger.hourly_outlook(raw, datetime(2026, 11, 28, 23), DRY)
    # 3 mm fell in the hour before midnight -> event of 3 mm, one day ago.
    assert result[1]["ffdi"] == fire_danger.compute_ffdi(32, 22, 40, fire_danger.drought_factor(150, 1, 3, 5))
    assert result[1]["partial"]


def test_unknown_drought_gives_no_outlook():
    from datetime import datetime

    raw = {"hourly": {"time": ["2026-11-28T14:00"], "temperature_2m": [30],
                      "relativehumidity_2m": [20], "windspeed_10m": [30], "precipitation": [0]}}
    out = fire_danger.hourly_outlook(raw, datetime(2026, 11, 28, 13), None)
    assert out[0]["ffdi"] is None


# ── Griffiths drought factor ────────────────────────────────────────────────
def test_small_rain_after_drought_barely_lowers_df():
    """The bug this replaces: 3 mm after a long drought reset DF to 0."""
    long_dry = fire_danger.griffiths_df(180, None, 0.0)
    after_drizzle = fire_danger.griffiths_df(180, 0, 3.0)
    assert long_dry >= 9.5
    assert after_drizzle >= 8.0
    ffdi = fire_danger.compute_ffdi(30, 20, 30, after_drizzle)
    assert fire_danger.categorise(ffdi)["category"] in ("very_high", "extreme")


def test_heavy_rain_lowers_df_strongly_and_recovers():
    today = fire_danger.griffiths_df(150, 0, 40.0)
    week = fire_danger.griffiths_df(150, 7, 40.0)
    assert today < 2.0
    assert today < week < fire_danger.griffiths_df(150, None, 0.0)


def test_wet_soil_caps_df():
    assert fire_danger.griffiths_df(0, None, 0.0) < 6.0
    assert fire_danger.griffiths_df(5, 30, 10.0) < fire_danger.griffiths_df(150, 30, 10.0)


def test_df_bounds():
    for kbdi in (0, 20, 100, 203.2):
        for since, ev in ((None, 0), (0, 2.5), (0, 200), (60, 5)):
            df = fire_danger.griffiths_df(kbdi, since, ev)
            assert 0.0 <= df <= 10.0


# ── KBDI ────────────────────────────────────────────────────────────────────
def _days(n, start=date(2026, 1, 1)):
    return [(start + timedelta(days=i)).isoformat() for i in range(n)]


def test_kbdi_rises_in_heat_and_falls_with_rain():
    days = _days(60)
    hot = {d: {"rain": 0.0, "tmax": 32.0} for d in days}
    k = fire_danger.kbdi_series(days, hot, 800)
    assert 0 < k[days[10]] < k[days[-1]] <= fire_danger.KBDI_MAX_MM
    wet = dict(hot)
    wet[days[-1]] = {"rain": 60.0, "tmax": 20.0}
    k2 = fire_danger.kbdi_series(days, wet, 800)
    assert k2[days[-1]] < k[days[-2]] - 40


def test_kbdi_interception_per_spell():
    days = _days(3)
    k = fire_danger.kbdi_series(days, {d: {"rain": 2.0, "tmax": None} for d in days}, 800, start=100)
    # 6 mm in one spell, the first 5.08 mm are interception
    assert round(k[days[-1]], 1) == round(100 - (6 - 5.08), 1)


def test_missing_tmax_adds_no_drying():
    days = _days(5)
    k = fire_danger.kbdi_series(days, {}, 800, start=50)
    assert k[days[-1]] == 50


# ── rain events, merging ────────────────────────────────────────────────────
def test_last_rain_event_sums_spell_and_uses_wettest_day():
    days = _days(10)
    daily = {d: {"rain": 0.0} for d in days}
    daily[days[5]] = {"rain": 1.5}
    daily[days[6]] = {"rain": 6.0}
    daily[days[7]] = {"rain": 0.5}
    assert fire_danger.last_rain_event(days, daily) == (3, 8.0)


def test_drizzle_below_threshold_is_not_an_event():
    days = _days(10)
    daily = {d: {"rain": 0.0} for d in days}
    daily[days[-1]] = {"rain": 1.0}
    daily[days[2]] = {"rain": 12.0}
    assert fire_danger.last_rain_event(days, daily) == (7, 12.0)


def test_merge_prefers_station_and_counts_sources():
    days = _days(3)
    station = {days[0]: {"rain": 0.0, "tmax": 20.0}, days[1]: {"rain": None, "tmax": 22.0}}
    fallback = {days[1]: {"rain": 4.0, "tmax": 25.0}, days[2]: {"rain": 0.0, "tmax": 30.0}}
    merged, counts = fire_danger.merge_daily(station, fallback, days)
    assert merged[days[1]] == {"rain": 4.0, "tmax": 22.0}
    assert merged[days[2]] == {"rain": 0.0, "tmax": 30.0}
    assert counts == {"station": 1, "openmeteo": 2, "missing": 0}


def test_site_drought_fills_gap_from_openmeteo(monkeypatch):
    today = date(2026, 9, 1)
    station_rain = {}
    station_tmax = {}
    for back in range(366):
        iso = (today - timedelta(days=back)).isoformat()
        if back != 3:  # one station day missing
            station_rain[iso] = 0.0
            station_tmax[iso] = 28.0
    monkeypatch.setattr(fire_danger, "daily_rain", lambda sid, days=90: station_rain)
    monkeypatch.setattr(fire_danger, "_daily_field", lambda sid, field, days: station_tmax)
    gap = (today - timedelta(days=3)).isoformat()
    raw = {"daily": {"time": [gap], "precipitation_sum": [15.0], "temperature_2m_max": [18.0]}}
    monkeypatch.setattr(fire_danger, "openmeteo_archive_daily",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("not needed")))
    state = fire_danger.site_drought({"site_id": "x", "latitude": -32, "longitude": -64},
                                     today, raw)
    assert state["days_since_rain"] == 3
    assert state["event_mm"] == 15.0
    assert state["sources"]["openmeteo"] == 1
    assert state["gaps_21d"] == 0
    assert state["df"] is not None


def test_site_drought_uses_imported_history_before_openmeteo(monkeypatch):
    """Days before the live feed come from station_daily_v2, not the model."""
    today = date(2026, 9, 1)
    live_start = today - timedelta(days=60)
    live, history = {}, {}
    for back in range(366):
        d = today - timedelta(days=back)
        if d >= live_start:
            live[d.isoformat()] = 0.0
        else:
            history[d.isoformat()] = {"rain": 0.0, "tmax": 25.0}
    soaked = (live_start - timedelta(days=5)).isoformat()
    history[soaked]["rain"] = 40.0
    monkeypatch.setattr(fire_danger, "daily_rain", lambda sid, days=90: dict(live))
    monkeypatch.setattr(fire_danger, "_daily_field", lambda sid, field, days: {k: 28.0 for k in live})
    monkeypatch.setattr(fire_danger, "history_daily", lambda sid, days: history)
    monkeypatch.setattr(fire_danger, "openmeteo_archive_daily",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("not needed")))
    state = fire_danger.site_drought({"site_id": "x", "latitude": -32, "longitude": -64}, today)
    assert state["sources"]["history"] == len(history)
    assert state["sources"]["openmeteo"] == 0
    assert state["days_since_rain"] == 65 and state["event_mm"] == 40.0
    assert state["df"] is not None


def test_live_station_value_wins_over_history(monkeypatch):
    today = date(2026, 9, 1)
    days = [(today - timedelta(days=b)).isoformat() for b in range(366)]
    monkeypatch.setattr(fire_danger, "daily_rain",
                        lambda sid, days_=90, **k: {d: 0.0 for d in days[1:]})
    monkeypatch.setattr(fire_danger, "_daily_field", lambda sid, field, n: {d: 28.0 for d in days})
    monkeypatch.setattr(fire_danger, "history_daily",
                        lambda sid, n: {d: {"rain": 99.0, "tmax": 10.0} for d in days})
    state = fire_danger.site_drought({"site_id": "x"}, today)
    assert state["sources"]["history"] == 1            # only the day the live feed lacks
    assert state["daily"][days[5]] == {"rain": 0.0, "tmax": 28.0}


def test_site_drought_unknown_when_recent_rain_missing(monkeypatch):
    monkeypatch.setattr(fire_danger, "daily_rain", lambda sid, days=90: {})
    monkeypatch.setattr(fire_danger, "_daily_field", lambda sid, field, days: {})
    monkeypatch.setattr(fire_danger, "openmeteo_archive_daily", lambda *a, **k: {})
    state = fire_danger.site_drought({"site_id": "x", "latitude": -32, "longitude": -64},
                                     date(2026, 9, 1))
    assert state["df"] is None and state["gaps_21d"] == 21


def test_floor_keeps_cool_dry_spell_high():
    """Cool winter: KBDI stays low, but 40 days without soaking rain stay dangerous."""
    assert fire_danger.griffiths_df(15, 40, 3.0) < 7
    assert fire_danger.drought_factor(15, 40, 3.0, 40) == 10.0


def test_floor_not_reset_by_drizzle_but_by_soaking_rain():
    days = _days(40)
    daily = {d: {"rain": 0.0, "tmax": 15.0} for d in days}
    daily[days[-1]] = {"rain": 3.0, "tmax": 15.0}  # drizzle today
    state = fire_danger.drought_state(daily, days, 800)
    assert state["days_since_rain"] == 0
    assert state["days_since_soaking"] is None
    assert state["df"] == 10.0
    daily[days[-1]] = {"rain": 25.0, "tmax": 15.0}
    assert fire_danger.drought_state(daily, days, 800)["df"] < 2.0
