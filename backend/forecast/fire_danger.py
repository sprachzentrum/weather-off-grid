"""
Forest Fire Danger Index (McArthur Mk5 FFDI) from local sensor data.

Córdoba's Sierras burn regularly in the dry winter/spring; a local fire-danger
index built from the station's own live readings is genuinely safety relevant,
because the regional models miss the dry, gusty microclimate of a single valley.

    FFDI = 2 * exp(-0.45 + 0.987*ln(DF + 0.001)
                   - 0.0345*RH + 0.0338*T + 0.0234*V)

with T = temperature (°C), RH = relative humidity (%), V = wind speed (km/h)
and DF = drought factor (0..10).

Drought factor
--------------
DF follows Griffiths (1999), the formulation used operationally with the
McArthur index. It combines

  * the soil dryness, here the Keetch-Byram Drought Index (KBDI, 0..203 mm,
    metric form after Crane 1982) accumulated from daily maximum temperature
    and rain over the past year, and
  * the most recent rain event: its total P (mm) and the days N since it.

So a 3 mm drizzle after months of drought barely lowers DF (the fuel is still
bone dry), while 40 mm of rain lowers it strongly and the soil-dryness part
keeps it low for longer. The earlier "days since rain > 2 mm x 0.5" shortcut
reset DF to 0 after any 2 mm shower, which under-read the danger exactly in
the dry season.

Missing station days (power cut, sensor dropout) are filled from Open-Meteo
(archive API for older days, the forecast's past days for the last week), so
the index no longer disappears after a single gap.

The pure helpers (`compute_ffdi`, `categorise`, `kbdi_series`, `griffiths_df`,
`drought_state`) are shared by /api/fire-danger, the alert checker and the PDF
report.
"""
from __future__ import annotations

import logging
import math

import config
import db
import settings_store

log = logging.getLogger("fire_danger")

# Rain above this (mm, daily total) "resets" the drought clock.
SIGNIFICANT_RAIN_MM = 2.0
# How far back to look for the last significant rain event.
RAIN_LOOKBACK_DAYS = 90
# Rain at or below this (mm/day) does not count as part of a rain event.
TRACE_RAIN_MM = 0.2
# KBDI is accumulated over this many days (a full wet season resets it).
KBDI_LOOKBACK_DAYS = 365
KBDI_MAX_MM = 203.2
# KBDI: the first 5 mm (0.2 in) of each rain spell wet only the canopy/litter.
KBDI_INTERCEPT_MM = 5.08
# Without rain values (station or Open-Meteo) for more than this many of the
# last 21 days, or with fewer than MIN_TMAX_DAYS daily maxima in the KBDI
# window, the drought factor is reported as unknown instead of guessed.
MAX_RECENT_RAIN_GAPS = 3
# Safety floor (own rule, not from the literature): in the cool Córdoba winter
# the KBDI barely rises although the grass is fully cured, so Griffiths alone
# reads lower than "days without real rain" would. Only a soaking rain event of
# at least this total resets the floor 0.5 x days, capped at 10.
SOAKING_RAIN_MM = 10.0
MIN_TMAX_DAYS = 90

# Category bands keyed by FFDI. (lower_inclusive, upper_exclusive, key, color,
# emoji, {lang: label}). The top band is open-ended.
CATEGORIES = [
    (0.0, 5.0, "low", "green", "🟢",
     {"de": "Niedrig", "en": "Low", "es": "Bajo"}),
    (5.0, 12.0, "moderate", "yellow", "🟡",
     {"de": "Mäßig", "en": "Moderate", "es": "Moderado"}),
    (12.0, 24.0, "high", "orange", "🟠",
     {"de": "Hoch", "en": "High", "es": "Alto"}),
    (24.0, 50.0, "very_high", "red", "🔴",
     {"de": "Sehr hoch", "en": "Very high", "es": "Muy alto"}),
    (50.0, float("inf"), "extreme", "darkred", "⚫",
     {"de": "Extrem", "en": "Extreme", "es": "Extremo"}),
]


def compute_ffdi(temperature: float, humidity: float, wind_speed: float,
                 df: float) -> float:
    """
    McArthur FFDI from temperature (°C), humidity (%), wind (km/h) and the
    drought factor `df` (0..10). Returns a non-negative index rounded to 1 dp.
    """
    exponent = (
        -0.45
        + 0.987 * math.log(df + 0.001)
        - 0.0345 * humidity
        + 0.0338 * temperature
        + 0.0234 * wind_speed
    )
    return round(max(0.0, 2.0 * math.exp(exponent)), 1)


def categorise(ffdi: float, lang: str = "de") -> dict:
    """Map an FFDI value to its category, colour, emoji and localised label."""
    for low, high, key, color, emoji, labels in CATEGORIES:
        if low <= ffdi < high:
            return {
                "category": key,
                "color": color,
                "emoji": emoji,
                "label": labels.get(lang, labels["de"]),
                "label_de": labels["de"],
                "label_en": labels["en"],
                "label_es": labels["es"],
            }
    # ffdi below 0 should be impossible (clamped), but be safe.
    low, high, key, color, emoji, labels = CATEGORIES[0]
    return {
        "category": key, "color": color, "emoji": emoji,
        "label": labels.get(lang, labels["de"]),
        "label_de": labels["de"], "label_en": labels["en"], "label_es": labels["es"],
    }


# ── InfluxDB: daily rain totals + days since significant rain ───────────────
def _site_line(site_id: str | None) -> str:
    """Site restriction; the default site also claims untagged historical points."""
    if not site_id:
        return ""
    try:
        is_default = site_id == settings_store.default_site_id()
    except Exception:  # noqa: BLE001
        is_default = False
    if is_default:
        return f' and (r.site_id == "{site_id}" or not exists r.site_id)'
    return f' and r.site_id == "{site_id}"'


def _daily_field(site_id: str | None, field: str, days: int) -> dict[str, float]:
    """Per-local-day MAX of a station field -> {date_iso: value}."""
    tz_name, tz = db.site_tz(site_id)
    flux = f'''{db.flux_location(tz_name)}
    from(bucket: "{config.BUCKET_WEATHER}")
      |> range(start: -{days}d)
      |> filter(fn: (r) => r._measurement == "station" and r._field == "{field}"{_site_line(site_id)})
      |> aggregateWindow(every: 1d, fn: max, timeSrc: "_start", createEmpty: false)
    '''
    out: dict[str, float] = {}
    try:
        for table in db.query(flux):
            for rec in table.records:
                v = rec.get_value()
                if v is not None:
                    out[rec.get_time().astimezone(tz).date().isoformat()] = float(v)
    except Exception as exc:  # noqa: BLE001
        log.debug("daily %s query failed: %s", field, exc)
    return out


def history_daily(site_id: str | None, days: int) -> dict[str, dict]:
    """Imported station day summaries (`station_daily_v2`) -> {date: {rain, tmax}}.

    These are the station's own measurements from before the live feed began
    (Ecowitt export, keyed by the `target_date` tag). Only rain and Tmax are used.
    """
    flux = f'''
    from(bucket: "{config.BUCKET_WEATHER}")
      |> range(start: -{days + 2}d)
      |> filter(fn: (r) => r._measurement == "station_daily_v2"{_site_line(site_id)})
      |> filter(fn: (r) => r._field == "rain" or r._field == "tmax")
    '''
    out: dict[str, dict] = {}
    try:
        for table in db.query(flux):
            for rec in table.records:
                day = rec.values.get("target_date")
                v = rec.get_value()
                if day and v is not None:
                    out.setdefault(day, {})[rec.get_field()] = float(v)
    except Exception as exc:  # noqa: BLE001
        log.debug("history query failed: %s", exc)
    return out


def daily_rain(site_id: str | None, days: int = RAIN_LOOKBACK_DAYS) -> dict[str, float]:
    """
    Per-day rain total (mm) -> {date_iso: mm}. `rain_daily` is a cumulative
    counter that resets at local midnight, so its daily MAX is the day's total
    (same approach the microclimate model uses). Days are the site's *local*
    calendar days (Flux `location` option), matching the counter's reset time.
    """
    tz_name, tz = db.site_tz(site_id)
    flux = f'''{db.flux_location(tz_name)}
    from(bucket: "{config.BUCKET_WEATHER}")
      |> range(start: -{days}d)
      |> filter(fn: (r) => r._measurement == "station" and r._field == "rain_daily"{_site_line(site_id)})
      |> aggregateWindow(every: 1d, fn: max, timeSrc: "_start", createEmpty: false)
    '''
    out: dict[str, float] = {}
    try:
        for table in db.query(flux):
            for rec in table.records:
                v = rec.get_value()
                if v is not None:
                    out[rec.get_time().astimezone(tz).date().isoformat()] = float(v)
    except Exception as exc:  # noqa: BLE001
        log.debug("daily_rain query failed: %s", exc)
    return out


def longest_dry_spell(rain: dict[str, float]) -> int:
    """
    Longest run of consecutive days with rain <= SIGNIFICANT_RAIN_MM in a daily
    rain map. Used by the PDF report's fire-risk summary. Days with no data are
    treated as dry (no measured rain).
    """
    if not rain:
        return 0
    from datetime import date

    days = sorted(rain)
    start = date.fromisoformat(days[0])
    end = date.fromisoformat(days[-1])
    longest = run = 0
    d = start
    while d <= end:
        wet = rain.get(d.isoformat(), 0.0) > SIGNIFICANT_RAIN_MM
        run = 0 if wet else run + 1
        longest = max(longest, run)
        d = date.fromordinal(d.toordinal() + 1)
    return longest




# ── Drought factor: KBDI + Griffiths ────────────────────────────────────────
def kbdi_step(kbdi: float, tmax: float | None, net_rain: float, annual_rain_mm: float) -> float:
    """
    One day of the Keetch-Byram Drought Index in mm (Crane 1982 metric form).

    `net_rain` is the day's rain after the spell interception was taken off.
    Without a maximum temperature the day adds no drying (unknown is not dry).
    """
    k = max(0.0, kbdi - net_rain)
    if tmax is not None:
        drying = ((KBDI_MAX_MM - k)
                  * (0.968 * math.exp(0.0875 * tmax + 1.5552) - 8.30)
                  / (1.0 + 10.88 * math.exp(-0.001736 * annual_rain_mm))) * 1e-3
        k += max(0.0, drying)
    return max(0.0, min(KBDI_MAX_MM, k))


def kbdi_series(days: list[str], daily: dict[str, dict], annual_rain_mm: float,
                start: float = 0.0) -> dict[str, float]:
    """
    KBDI at the end of each day in `days` (ascending ISO dates).

    `daily[iso]` holds "rain" (mm) and "tmax" (°C), either may be None. Within a
    rain spell (consecutive days with rain) the first KBDI_INTERCEPT_MM count
    as interception, as in the original index.
    """
    out: dict[str, float] = {}
    k = start
    spell = 0.0
    for iso in days:
        d = daily.get(iso) or {}
        rain = d.get("rain") or 0.0
        if rain > TRACE_RAIN_MM:
            before = spell
            spell += rain
            net = max(0.0, spell - KBDI_INTERCEPT_MM) - max(0.0, before - KBDI_INTERCEPT_MM)
        else:
            spell = 0.0
            net = 0.0
        k = kbdi_step(k, d.get("tmax"), net, annual_rain_mm)
        out[iso] = k
    return out


def last_rain_event(days: list[str], daily: dict[str, dict],
                    min_total: float = SIGNIFICANT_RAIN_MM) -> tuple[int | None, float]:
    """
    The most recent rain event with more than `min_total` mm in total.

    An event is a run of consecutive days with rain; its "day" is the wettest
    day of the run. Returns (days since that day, event total mm) counted from
    the last entry of `days`, or (None, 0.0) if there was none in the window.
    """
    window = days[-(RAIN_LOOKBACK_DAYS + 1):]
    i = len(window) - 1
    while i >= 0:
        rain = (daily.get(window[i]) or {}).get("rain") or 0.0
        if rain <= TRACE_RAIN_MM:
            i -= 1
            continue
        j = i
        total, wettest, wettest_idx = 0.0, -1.0, i
        while j >= 0:
            r = (daily.get(window[j]) or {}).get("rain") or 0.0
            if r <= TRACE_RAIN_MM:
                break
            total += r
            if r > wettest:
                wettest, wettest_idx = r, j
            j -= 1
        if total > min_total:
            return len(window) - 1 - wettest_idx, total
        i = j
    return None, 0.0


def griffiths_df(kbdi: float, days_since: int | None, event_mm: float) -> float:
    """
    Drought factor 0..10 after Griffiths (1999).

    `kbdi` is the soil dryness (mm), `days_since` the days since the last rain
    event and `event_mm` that event's total. No event in the window means the
    rain term does not limit the drought factor at all.
    """
    if days_since is None or event_mm <= SIGNIFICANT_RAIN_MM:
        x = 1.0
    else:
        n = 0.8 if days_since < 1 else float(days_since)
        x = n ** 1.3 / (n ** 1.3 + event_mm - 2.0)
    if kbdi < 20:
        xlim = 1.0 / (1.0 + 0.1135 * kbdi)
    else:
        xlim = 75.0 / (270.525 - 1.267 * kbdi)
    x = max(0.0, min(x, xlim, 1.0))
    df = 10.5 * (1.0 - math.exp(-(kbdi + 30.0) / 40.0)) * (41 * x * x + x) / (40 * x * x + x + 1)
    return round(max(0.0, min(10.0, df)), 2)


def drought_factor(kbdi: float, days_since: int | None, event_mm: float,
                   days_since_soaking: int | None) -> float:
    """
    Drought factor used for the index: Griffiths, but never below the
    dry-spell floor of 0.5 x days since the last soaking rain (see
    SOAKING_RAIN_MM). No soaking rain in the window counts as the full window.
    """
    soak = RAIN_LOOKBACK_DAYS if days_since_soaking is None else days_since_soaking
    return round(max(griffiths_df(kbdi, days_since, event_mm), min(10.0, 0.5 * soak)), 2)


# ── Open-Meteo fallback for missing station days ───────────────────────────
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
_ARCHIVE_TTL = 6 * 3600
_archive_cache: dict[tuple, tuple[float, dict]] = {}


def openmeteo_archive_daily(lat: float, lon: float, tz_name: str,
                            start_iso: str, end_iso: str) -> dict[str, dict]:
    """Daily rain + max temperature from the Open-Meteo archive (cached)."""
    import time

    import httpx

    key = (round(lat, 3), round(lon, 3), tz_name, start_iso, end_iso)
    hit = _archive_cache.get(key)
    if hit and time.monotonic() - hit[0] < _ARCHIVE_TTL:
        return hit[1]
    out: dict[str, dict] = {}
    try:
        resp = httpx.get(ARCHIVE_URL, timeout=30, params={
            "latitude": lat, "longitude": lon, "timezone": tz_name,
            "start_date": start_iso, "end_date": end_iso,
            "daily": "precipitation_sum,temperature_2m_max",
        })
        resp.raise_for_status()
        out = forecast_daily_inputs(resp.json())
    except Exception as exc:  # noqa: BLE001
        log.warning("open-meteo archive fetch failed: %s", exc)
        return {}
    _archive_cache[key] = (time.monotonic(), out)
    return out


def forecast_daily_inputs(raw: dict) -> dict[str, dict]:
    """{date: {"rain", "tmax"}} from an Open-Meteo `daily` block."""
    daily = (raw or {}).get("daily") or {}
    times = daily.get("time") or []
    rains = daily.get("precipitation_sum") or []
    tmaxs = daily.get("temperature_2m_max") or []
    out: dict[str, dict] = {}
    for i, iso in enumerate(times):
        rain = rains[i] if i < len(rains) else None
        tmax = tmaxs[i] if i < len(tmaxs) else None
        if rain is not None or tmax is not None:
            out[iso] = {"rain": rain, "tmax": tmax}
    return out


def merge_daily(station: dict[str, dict], fallback: dict[str, dict],
                days: list[str]) -> tuple[dict[str, dict], dict]:
    """
    Station values first, Open-Meteo per missing field. Returns the merged map
    and counts {"station", "openmeteo", "missing"} of rain values per source.
    """
    merged: dict[str, dict] = {}
    counts = {"station": 0, "openmeteo": 0, "missing": 0}
    for iso in days:
        s = station.get(iso) or {}
        f = fallback.get(iso) or {}
        rain, tmax = s.get("rain"), s.get("tmax")
        if rain is not None:
            counts["station"] += 1
        elif f.get("rain") is not None:
            rain = f["rain"]
            counts["openmeteo"] += 1
        else:
            counts["missing"] += 1
        if tmax is None:
            tmax = f.get("tmax")
        merged[iso] = {"rain": rain, "tmax": tmax}
    return merged, counts


def drought_state(daily: dict[str, dict], days: list[str], annual_rain_mm: float,
                  recent_gaps: int = 0) -> dict:
    """
    Drought inputs as of the last day in `days` (normally today, with today's
    rain so far). KBDI is taken at the end of the day before, so today's heat
    is not counted twice; today's rain still counts as an event.
    """
    if not days:
        return {"kbdi": None, "days_since_rain": None, "event_mm": 0.0, "df": None}
    k = kbdi_series(days[:-1], daily, annual_rain_mm)
    kbdi = k[days[-2]] if len(days) > 1 else 0.0
    rain_today = (daily.get(days[-1]) or {}).get("rain") or 0.0
    kbdi = max(0.0, kbdi - max(0.0, rain_today - KBDI_INTERCEPT_MM))
    since, event = last_rain_event(days, daily)
    soak, _ = last_rain_event(days, daily, SOAKING_RAIN_MM - 1e-9)
    return {
        "kbdi": round(kbdi, 1),
        "days_since_rain": since,
        "event_mm": round(event, 1),
        "days_since_soaking": soak,
        "df": drought_factor(kbdi, since, event, soak),
        "gaps_21d": recent_gaps,
    }


def site_drought(site: dict, today, forecast_raw: dict | None = None,
                 live_rain: float | None = None) -> dict:
    """
    Drought state for a site from station data: the live feed first, then the
    imported day summaries (`station_daily_v2`), remaining gaps from Open-Meteo.

    `forecast_raw` (optional) is the site's Open-Meteo forecast with past days;
    it covers the last week, which the archive API publishes with a delay.
    `live_rain` is today's rain so far from the latest station reading.
    """
    from datetime import timedelta

    sid = site.get("site_id")
    span = [(today - timedelta(days=back)).isoformat()
            for back in range(KBDI_LOOKBACK_DAYS, -1, -1)]
    rain = daily_rain(sid, KBDI_LOOKBACK_DAYS + 1)
    tmax = _daily_field(sid, "temperature_outdoor", KBDI_LOOKBACK_DAYS + 1)
    station = {iso: {"rain": rain.get(iso), "tmax": tmax.get(iso)} for iso in span}
    history_days = 0
    if any(v["rain"] is None or v["tmax"] is None for v in station.values()):
        history = history_daily(sid, KBDI_LOOKBACK_DAYS + 1)
        for iso, values in station.items():
            h = history.get(iso) or {}
            if values["rain"] is None and h.get("rain") is not None:
                values["rain"] = h["rain"]
                history_days += 1
            if values["tmax"] is None and h.get("tmax") is not None:
                values["tmax"] = h["tmax"]
    if live_rain is not None:
        today_iso = span[-1]
        prev = station[today_iso].get("rain")
        station[today_iso]["rain"] = live_rain if prev is None else max(prev, live_rain)

    gaps = [iso for iso in span if station[iso]["rain"] is None or station[iso]["tmax"] is None]
    fallback: dict[str, dict] = {}
    if gaps:
        if forecast_raw:
            fallback.update(forecast_daily_inputs(forecast_raw))
        older = [iso for iso in gaps if iso not in fallback]
        lat, lon = site.get("latitude"), site.get("longitude")
        if older and lat is not None and lon is not None:
            tz_name = site.get("timezone") or config.TIMEZONE
            archive = openmeteo_archive_daily(lat, lon, tz_name, older[0], older[-1])
            for iso, v in archive.items():
                fallback.setdefault(iso, v)
    merged, counts = merge_daily(station, fallback, span)
    # Of the station rain days, how many came from the imported history.
    counts["history"] = history_days
    recent = span[-21:]
    recent_gaps = sum(1 for iso in recent if merged[iso]["rain"] is None)
    state = drought_state(merged, span, annual_rain_mm(site), recent_gaps)
    tmax_known = sum(1 for iso in span if merged[iso]["tmax"] is not None)
    if recent_gaps > MAX_RECENT_RAIN_GAPS or tmax_known < MIN_TMAX_DAYS:
        # Unknown is not dry: without the recent rain or enough temperature
        # history the drought factor (and so the index) is not shown.
        state["df"] = None
        state["kbdi"] = None
    state["sources"] = counts
    state["daily"] = merged
    state["days"] = span
    return state


def annual_rain_mm(site: dict) -> float:
    """Mean annual rainfall for the KBDI drying rate (site setting or config)."""
    value = site.get("annual_rain_mm") if isinstance(site, dict) else None
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    return float(getattr(config, "FIRE_ANNUAL_RAIN_MM", 800.0))


def hourly_outlook(raw: dict, now, state: dict | None, lang: str = "de") -> list[dict]:
    """Daily maxima of simultaneous hourly conditions, from local time now.

    `state` is the drought state from `drought_state`/`site_drought`. KBDI is
    held at today's value; each new day adds a day since rain, and forecast rain
    over SIGNIFICANT_RAIN_MM within a day becomes the new rain event (and wets
    the soil by its amount beyond the interception).

    Forecast precipitation is for the preceding hour. Use each hour's FFDI
    before crediting rain from that interval, so a later downpour can't erase
    earlier dangerous conditions. Do not double count the interval straddling now.
    """
    from datetime import timedelta

    hourly = raw.get("hourly") or {}
    out = {}
    today = now.date()
    day = today
    known = bool(state) and state.get("kbdi") is not None
    kbdi = state.get("kbdi") if known else None
    since = state.get("days_since_rain") if known else None
    event = state.get("event_mm", 0.0) if known else 0.0
    soak = state.get("days_since_soaking") if known else None
    accum = 0.0
    precip_day = today
    now_local = now.replace(tzinfo=None)
    expected_start = now_local.replace(minute=0, second=0, microsecond=0)
    if expected_start < now_local:
        expected_start += timedelta(hours=1)
    rain_contiguous = True
    previous = None

    def field(key, idx):
        values = hourly.get(key) or []
        return values[idx] if idx < len(values) else None

    from datetime import datetime

    for i, stamp in enumerate(hourly.get("time") or []):
        try:
            clock = datetime.fromisoformat(stamp)
        except (ValueError, TypeError):
            continue
        if clock < expected_start or not 0 <= (clock.date() - today).days < 7:
            continue
        next_day = clock.date()
        if next_day != day:
            if since is not None:
                since += (next_day - day).days
            if soak is not None:
                soak += (next_day - day).days
            day = next_day
        if clock != (expected_start if previous is None else previous + timedelta(hours=1)):
            rain_contiguous = False
        previous = clock
        entry = out.setdefault(day, [])
        temp = field("temperature_2m", i)
        humidity = field("relativehumidity_2m", i)
        if humidity is None:
            humidity = field("relative_humidity_2m", i)
        wind = field("windspeed_10m", i)
        if wind is None:
            wind = field("wind_speed_10m", i)
        value = None
        if known and None not in (temp, humidity, wind):
            value = compute_ffdi(temp, humidity, wind, drought_factor(kbdi, since, event, soak))
        entry.append((value, clock))
        if clock - timedelta(hours=1) < now_local:
            continue
        amount = field("precipitation", i)
        if amount is None:
            rain_contiguous = False
        elif rain_contiguous and known:
            interval_day = (clock - timedelta(hours=1)).date()
            if interval_day != precip_day:
                precip_day, accum = interval_day, 0.0
            before = accum
            accum += amount
            if accum > SIGNIFICANT_RAIN_MM:
                since = (day - interval_day).days
                event = accum
                if accum >= SOAKING_RAIN_MM:
                    soak = since
                kbdi = max(0.0, kbdi - (max(0.0, accum - KBDI_INTERCEPT_MM)
                                        - max(0.0, before - KBDI_INTERCEPT_MM)))
    result = []
    for offset in range(7):
        target = today + timedelta(days=offset)
        rows = out.get(target, [])
        available = [(v, c) for v, c in rows if v is not None]
        peak, when = max(available, default=(None, None))
        hours = max(0, 24 - int((expected_start - now_local.replace(hour=0, minute=0, second=0, microsecond=0)).total_seconds() // 3600)) if offset == 0 else 24
        result.append({
            "date": target.isoformat(), "ffdi": peak,
            "peak_time": when.isoformat() if when is not None else None,
            "category": categorise(peak, lang)["category"] if peak is not None else None,
            "partial": len(available) < hours,
        })
    return result
