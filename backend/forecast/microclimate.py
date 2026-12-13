"""
Microclimate correction model.

A lightweight statistical model (no ML framework) that learns how the local
station systematically deviates from the Open-Meteo regional forecast, by pairing
each day's 1-day-ahead archived forecast (bucket `forecasts`, lead_days=1) with
the actually measured weather (bucket `weather`).

It produces three correction families:
  1. Temperature bias per calendar month (measured - forecast, for tmax/tmin).
  2. Locally calibrated rain-probability bands, stabilised toward the raw model.
  3. Wind scaling per direction (measured_max / forecast_max).

Nothing is applied until >= MIN_DAYS of paired data exist; a confidence score
scales from there up to FULL_CONFIDENCE_DAYS. Results are cached in-process.
"""
from __future__ import annotations

import logging
import math
import time
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

import config
import db
import settings_store

log = logging.getLogger("microclimate")

MIN_DAYS = 30            # do not correct anything below this
FULL_CONFIDENCE_DAYS = 90
GROUP_PRIOR_SAMPLES = 8  # shrink sparse month/direction groups to overall data
RAIN_PRIOR_SAMPLES = 10  # stabilise probability bins with the raw forecast
LOOKBACK_DAYS = 1827     # retain up to five years of verified historical pairs
RAIN_THRESHOLD_MM = 1.0  # measured rain above this counts as "it rained"
MAX_TEMP_DIFF = 20.0     # °C; a larger forecast-vs-measured gap means a
                         # mispaired / unit-corrupt day -> drop it from the bias
FAHRENHEIT_SUSPECT = 45.0  # median daily max above this => data looks like °F
_CACHE_TTL = 3600        # rebuild model at most hourly

_cache: dict[str, tuple[float, dict]] = {}

SECTORS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]


def _sector(deg) -> str | None:
    if not isinstance(deg, (int, float)):
        return None
    return SECTORS[int((deg % 360) / 45.0 + 0.5) % 8]


# ── InfluxDB readers ───────────────────────────────────────────────────────
def _site_line(site_id: str | None) -> str:
    """Site restriction as an `and` clause. The default site also claims
    untagged (historically imported) points so they can be paired."""
    if not site_id:
        return ""
    try:
        is_default = site_id == settings_store.default_site_id()
    except Exception:  # noqa: BLE001
        is_default = False
    if is_default:
        return f' and (r.site_id == {db.flux_string(site_id)} or not exists r.site_id)'
    return f' and r.site_id == {db.flux_string(site_id)}'


def _daily_agg(field: str, fn: str, site_id: str | None) -> dict[str, float]:
    """Per-day aggregate of a measured weather field -> {date: value}.

    timeSrc:"_start" labels each daily window with its start day; the default
    "_stop" would label it with the next day's midnight and shift every measured
    day +1 relative to the forecast target_date, mispairing the data.
    """
    flux = f'''{db.site_location_option(site_id)}
    from(bucket: "{config.BUCKET_WEATHER}")
      |> range(start: -{LOOKBACK_DAYS}d)
      |> filter(fn: (r) => r._measurement == "station" and r._field == "{field}"{_site_line(site_id)})
      |> filter(fn: (r) => not exists r.source or r.source != "import")
      |> group(columns: ["_field"])
      |> aggregateWindow(every: 1d, fn: {fn}, timeSrc: "_start", createEmpty: false)
    '''
    out: dict[str, float] = {}
    try:
        for table in db.query(flux):
            for rec in table.records:
                value = rec.get_value()
                if value is not None:
                    out[db.local_day(rec.get_time(), site_id)] = float(value)
    except Exception as exc:  # noqa: BLE001
        log.debug("measured agg %s/%s failed: %s", field, fn, exc)
    return out


def _measured_daily(site_id: str | None) -> dict[str, dict]:
    # Daily Ecowitt exports include explicit Low/High columns. Prefer those
    # when present; raw station streams still derive min/max from the ordinary
    # temperature field.
    tmax = _daily_agg("temperature_outdoor", "max", site_id)
    tmax.update(_daily_agg("temperature_outdoor_max", "max", site_id))
    tmin = _daily_agg("temperature_outdoor", "min", site_id)
    tmin.update(_daily_agg("temperature_outdoor_min", "min", site_id))
    rain = _daily_agg("rain_daily", "max", site_id)  # cumulative counter -> day total
    wind = _daily_agg("wind_speed", "max", site_id)
    wind_count = _daily_agg("wind_speed", "count", site_id)
    wind = {day: value for day, value in wind.items() if wind_count.get(day, 0) > 1}
    gust = _daily_agg("wind_gust", "max", site_id)
    days = set(tmax) | set(tmin) | set(rain) | set(wind) | set(gust)
    measured = {
        d: {
            "tmax": tmax.get(d),
            "tmin": tmin.get(d),
            "rain": rain.get(d),
            "wind_max": wind.get(d),
            "gust_max": gust.get(d),
        }
        for d in days
    }
    flux = f'''from(bucket: {db.flux_string(config.BUCKET_WEATHER)})
      |> range(start: -{LOOKBACK_DAYS}d)
      |> filter(fn: (r) => r._measurement == "station_daily_v2"{_site_line(site_id)})
      |> filter(fn: (r) => r._field == "tmax" or r._field == "tmin" or r._field == "rain" or r._field == "gust_max")
      |> group(columns: ["site_id", "source"])
      |> pivot(rowKey: ["_time", "target_date"], columnKey: ["_field"], valueColumn: "_value")
    '''
    for table in db.query(flux):
        for record in table.records:
            day = record.values.get("target_date") or db.local_day(record.get_time(), site_id)
            historic = {key: record.values.get(key) for key in ("tmax", "tmin", "rain", "gust_max")}
            # Recorded intraday values take priority where they exist. Historical
            # daily wind means are deliberately not presented as daily maxima.
            measured[day] = {**historic, **{k: v for k, v in measured.get(day, {}).items() if v is not None}}
    return measured


def _forecast_daily(site_id: str | None) -> dict[str, dict]:
    """1-day-ahead archived forecasts keyed by their target date."""
    flux = f'''
    from(bucket: "{config.BUCKET_FORECASTS}")
      |> range(start: -{LOOKBACK_DAYS}d)
      |> filter(fn: (r) => (r._measurement == "forecast_daily_v2" or (r._measurement == "forecast_daily" and (not exists r.source or r.source != "previous_runs_24h"))) and r.lead_days == "1"{_site_line(site_id)})
      |> filter(fn: (r) => not exists r.source or r.source != "import")
      |> group(columns: ["_measurement", "source", "_field"])
      |> pivot(rowKey: ["_time", "target_date"], columnKey: ["_field"], valueColumn: "_value")
    '''
    out: dict[str, dict] = {}
    priorities = {}
    try:
        for table in db.query(flux):
            for rec in table.records:
                target = rec.values.get("target_date") or rec.get_time().date().isoformat()
                priority = 2 if rec.values.get("source") == "previous_runs_24h" else 1
                incoming = {
                    "tmax": rec.values.get("temp_max"),
                    "tmin": rec.values.get("temp_min"),
                    "precip_prob": rec.values.get("precip_prob"),
                    "precip_sum": rec.values.get("precip_sum"),
                    "wind_max": rec.values.get("wind_max"),
                    "gust_max": rec.values.get("gust_max"),
                    "wind_dir": rec.values.get("wind_dir"),
                }
                row = out.setdefault(target, {})
                for key, value in incoming.items():
                    if value is not None and priority >= priorities.get((target, key), 0):
                        row[key] = value
                        priorities[(target, key)] = priority
    except Exception as exc:  # noqa: BLE001
        log.debug("forecast read failed: %s", exc)
    return out


# ── Model building ─────────────────────────────────────────────────────────
def _build(site_id: str | None) -> dict:
    measured = _measured_daily(site_id)
    forecast = _forecast_daily(site_id)
    return build_model(measured, forecast, site_id)


def build_model(measured: dict, forecast: dict, site_id: str | None = None) -> dict:
    """Pure model fitting apart from site timezone; usable for held-out validation."""
    site = settings_store.get_site(site_id) or {}
    today = datetime.now(ZoneInfo(site.get("timezone") or config.TIMEZONE)).date().isoformat()
    pairs = []
    for day, m in sorted(measured.items()):
        f = forecast.get(day)
        if f and day < today and any(
            _num(m.get(key)) is not None and _num(f.get(key)) is not None
            for key in ("tmax", "tmin", "gust_max", "wind_max")
        ):
            pairs.append((day, f, m))

    n = len(pairs)
    if n < MIN_DAYS:
        return {"days_of_data": n, "active": False, "confidence": 0.0}

    # At MIN_DAYS the model starts very gently and reaches full strength only
    # at FULL_CONFIDENCE_DAYS. Applying one third strength immediately at day
    # 30 caused visible jumps and overstated weak early evidence.
    confidence = min(
        1.0,
        max(0.0, (n - MIN_DAYS + 1) / (FULL_CONFIDENCE_DAYS - MIN_DAYS + 1)),
    )

    # 1) Temperature bias per month -------------------------------------------
    # Use the MEDIAN of (measured - forecast) and drop implausible gaps. A few
    # mispaired or unit-corrupt days would otherwise drag the mean to absurd
    # values like -11°C; the median is robust to those outliers.
    month_tmax: dict[int, list[float]] = defaultdict(list)
    month_tmin: dict[int, list[float]] = defaultdict(list)
    all_tmax_diff: list[float] = []
    all_tmin_diff: list[float] = []
    m_tmax_samples: list[float] = []
    f_tmax_samples: list[float] = []
    sample_pairs: list[dict] = []
    dropped_outliers = 0
    for day, f, m in pairs:
        month = int(day[5:7])
        mtx, ftx = _num(m.get("tmax")), _num(f.get("tmax"))
        mtn, ftn = _num(m.get("tmin")), _num(f.get("tmin"))
        if mtx is not None and ftx is not None:
            m_tmax_samples.append(mtx)
            f_tmax_samples.append(ftx)
            d = mtx - ftx
            if abs(d) <= MAX_TEMP_DIFF:
                month_tmax[month].append(d)
                all_tmax_diff.append(d)
            else:
                dropped_outliers += 1
            if len(sample_pairs) < 8:
                sample_pairs.append({
                    "date": day, "forecast_tmax": round(ftx, 1),
                    "measured_tmax": round(mtx, 1), "diff": round(d, 1),
                })
        if mtn is not None and ftn is not None:
            d = mtn - ftn
            if abs(d) <= MAX_TEMP_DIFF:
                month_tmin[month].append(d)
                all_tmin_diff.append(d)

    temp_bias_overall = {
        "tmax": round(_median(all_tmax_diff), 2),
        "tmin": round(_median(all_tmin_diff), 2),
    }
    temp_bias = {}
    temp_bias_samples = {}
    for mo in range(1, 13):
        xs, ns = month_tmax.get(mo, []), month_tmin.get(mo, [])
        if not xs and not ns:
            continue
        temp_bias[str(mo)] = {
            "tmax": round(_shrink(_median(xs), temp_bias_overall["tmax"], len(xs)), 2)
            if xs else temp_bias_overall["tmax"],
            "tmin": round(_shrink(_median(ns), temp_bias_overall["tmin"], len(ns)), 2)
            if ns else temp_bias_overall["tmin"],
        }
        temp_bias_samples[str(mo)] = {"tmax": len(xs), "tmin": len(ns)}

    # Unit sanity: a median daily max above ~45°C is almost certainly °F that was
    # imported as if it were °C. Surfaced in the debug block so it is visible.
    median_measured_tmax = _median(m_tmax_samples)
    unit_warning = bool(m_tmax_samples) and median_measured_tmax > FAHRENHEIT_SUSPECT

    # 2) Conditional rain probability -----------------------------------------
    fc_rain = fc_rain_hit = no_fc = no_fc_rain = 0
    dir_hits: dict[str, list[int]] = defaultdict(list)
    probability_bins: dict[int, list[tuple[float, int]]] = defaultdict(list)
    rain_samples = 0
    for day, f, m in pairs:
        prob = _num(f.get("precip_prob"))
        measured_amount = _num(m.get("rain"))
        if prob is None or measured_amount is None:
            continue
        prob = max(0.0, min(100.0, prob))
        measured_rain = measured_amount >= RAIN_THRESHOLD_MM
        rain_samples += 1
        probability_bins[min(4, int(prob // 20))].append((prob, int(measured_rain)))
        forecast_rain = prob >= 50
        if forecast_rain:
            fc_rain += 1
            fc_rain_hit += int(measured_rain)
            # Key by the FORECAST wind direction: that is what we know at apply
            # time (the measured direction is unknown when correcting a forecast).
            sec = _sector(f.get("wind_dir"))
            if sec:
                dir_hits[sec].append(int(measured_rain))
        else:
            no_fc += 1
            no_fc_rain += int(measured_rain)

    calibrated_bins = {}
    for idx, samples in probability_bins.items():
        raw_mean = sum(p for p, _ in samples) / len(samples)
        hits = sum(hit for _, hit in samples)
        calibrated = 100.0 * (
            hits + RAIN_PRIOR_SAMPLES * raw_mean / 100.0
        ) / (len(samples) + RAIN_PRIOR_SAMPLES)
        calibrated_bins[str(idx)] = {
            "calibrated_probability": round(calibrated, 1),
            "raw_probability_mean": round(raw_mean, 1),
            "samples": len(samples),
        }

    rain = {
        "p_rain_given_forecast": round(fc_rain_hit / fc_rain, 3) if fc_rain else None,
        "p_rain_given_no_forecast": round(no_fc_rain / no_fc, 3) if no_fc else None,
        "by_dir": {
            sec: round(sum(hits) / len(hits), 3) for sec, hits in dir_hits.items() if hits
        },
        "probability_bins": calibrated_bins,
        "samples": rain_samples,
    }

    # 3) Wind scaling per direction -------------------------------------------
    # Median of plausible ratios only. A sheltered valley station legitimately
    # reads well below an open-terrain forecast, but ratios outside 0.05..5 are
    # almost certainly bad pairs (sensor dropout, calm-day division), so drop them.
    dir_ratios: dict[str, list[float]] = defaultdict(list)
    all_ratios: list[float] = []
    for day, f, m in pairs:
        fw, mw = _num(f.get("wind_max")), _num(m.get("wind_max"))
        if fw and fw > 1 and mw is not None:
            ratio = mw / fw
            if 0.05 <= ratio <= 5.0:
                all_ratios.append(ratio)
                sec = _sector(f.get("wind_dir"))
                if sec:
                    dir_ratios[sec].append(ratio)
    overall_wind_scale = _median(all_ratios) if all_ratios else 1.0
    wind_scale = {
        sec: round(_shrink(_median(r), overall_wind_scale, len(r)), 3)
        for sec, r in dir_ratios.items() if r
    }
    wind_scale["overall"] = round(overall_wind_scale, 3)
    wind_scale_samples = {sec: len(r) for sec, r in dir_ratios.items()}
    wind_scale_samples["overall"] = len(all_ratios)
    gust_ratios = defaultdict(list)
    all_gust_ratios = []
    for _, f, m in pairs:
        fg, mg = _num(f.get("gust_max")), _num(m.get("gust_max"))
        if fg is not None and fg > 1 and mg is not None and 0.05 <= mg / fg <= 5:
            all_gust_ratios.append(mg / fg)
            sector = _sector(f.get("wind_dir"))
            if sector:
                gust_ratios[sector].append(mg / fg)
    gust_overall = _median(all_gust_ratios) if all_gust_ratios else 1.0
    gust_scale = {s: round(_shrink(_median(v), gust_overall, len(v)), 3)
                  for s, v in gust_ratios.items()}
    gust_scale["overall"] = round(gust_overall, 3)

    # Statistics (rain forecast accuracy + temp MAE on filtered pairs) ---------
    correct = 0
    total = 0
    abs_tmax = []
    for day, f, m in pairs:
        prob = _num(f.get("precip_prob"))
        measured_amount = _num(m.get("rain"))
        if prob is not None and measured_amount is not None:
            total += 1
            predicted = prob >= 50
            actual = measured_amount >= RAIN_THRESHOLD_MM
            correct += int(predicted == actual)
    for d in all_tmax_diff:
        abs_tmax.append(abs(d))

    debug = {
        "pairs": n,
        "pairs_used_temp": len(all_tmax_diff),
        "dropped_temp_outliers": dropped_outliers,
        "measured_tmax_median": round(median_measured_tmax, 1) if m_tmax_samples else None,
        "forecast_tmax_median": round(_median(f_tmax_samples), 1) if f_tmax_samples else None,
        "unit_warning": unit_warning,
        "sample_pairs": sample_pairs,
        "temp_bias_samples": temp_bias_samples,
        "wind_scale_samples": wind_scale_samples,
        "rain_samples": rain_samples,
    }
    strengths = {
        "tmax": _sample_strength(len(all_tmax_diff)),
        "tmin": _sample_strength(len(all_tmin_diff)),
        "rain": _sample_strength(rain_samples),
        "wind": _sample_strength(len(all_ratios)),
        "gust": _sample_strength(len(all_gust_ratios)),
    }

    statistics = {
        "strengths": strengths,
        "active": True,
        "days_of_data": n,
        "confidence": round(confidence, 2),
        "rain_forecast_accuracy": round(correct / total, 3) if total else None,
        "rain_days_evaluated": total,
        "avg_temp_deviation": round(_avg(abs_tmax), 2) if abs_tmax else None,
        "temperature_samples": len(all_tmax_diff),
        "rain_samples": rain_samples,
        "first_date": pairs[0][0],
        "last_date": pairs[-1][0],
        "temperature_metric": "MAE",
        "gust_scale": gust_scale,
        "gust_samples": len(all_gust_ratios),
        "typical_wind_correction": wind_scale.get("overall", 1.0),
        # Exposed for debugging the correction values directly from /api/microclimate.
        "temp_bias": temp_bias,
        "temp_bias_overall": temp_bias_overall,
        "wind_scale": wind_scale,
        "rain": rain,
        "debug": debug,
    }

    return {
        "days_of_data": n,
        "active": True,
        "strengths": strengths,
        "gust_scale": gust_scale,
        "confidence": round(confidence, 2),
        "temp_bias": temp_bias,
        "temp_bias_overall": temp_bias_overall,
        "rain": rain,
        "wind_scale": wind_scale,
        "statistics": statistics,
    }


def _build_cached(site_id: str | None) -> dict:
    key = site_id or "default"
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and now - hit[0] < _CACHE_TTL:
        return hit[1]
    try:
        model = _build(site_id)
    except Exception as exc:  # noqa: BLE001
        log.warning("model build failed: %s", exc)
        model = {"days_of_data": 0, "active": False, "confidence": 0.0}
    _cache[key] = (now, model)
    return model


# ── Public API used by api.py ──────────────────────────────────────────────
def get_corrections(site_id: str | None = None) -> dict:
    """Return the correction model for a site, or {} if not enough data."""
    model = _build_cached(site_id)
    return model if model.get("active") else {}


def apply(day: dict, corrections: dict) -> tuple[dict, list]:
    """
    Apply corrections to one forecast day. Returns (corrected_values, badges).
    `badges` is a list of {type, text} for the UI; empty when no correction is
    meaningful. Safe to call with corrections={} (returns the day unchanged).
    """
    if not corrections:
        return {}, []

    month = str(int(day["date"][5:7]))
    bias = (corrections.get("temp_bias") or {}).get(month) or corrections.get(
        "temp_bias_overall", {}
    )
    corrected: dict = {}
    badges: list = []

    confidence = max(0.0, min(1.0, float(corrections.get("confidence", 0.0))))
    strengths = corrections.get("strengths") or {}
    max_strength = strengths.get("tmax", confidence)
    min_strength = strengths.get("tmin", confidence)

    # Temperature: blend the learned additive bias according to confidence.
    tmax = day.get("temp_max")
    tmin = day.get("temp_min")
    if isinstance(tmax, (int, float)) and bias.get("tmax") is not None:
        corrected["temp_max"] = round(tmax + bias["tmax"] * max_strength, 1)
    if isinstance(tmin, (int, float)) and bias.get("tmin") is not None:
        corrected["temp_min"] = round(tmin + bias["tmin"] * min_strength, 1)
    applied_tmax_bias = (bias.get("tmax") or 0.0) * max_strength
    if abs(applied_tmax_bias) >= 1.0:
        sign = "+" if applied_tmax_bias > 0 else ""
        badges.append({"type": "temp", "text": f"lokal {sign}{applied_tmax_bias:.0f}°C"})

    # Dominant wind direction of the forecast day - drives both the rain factor
    # and the wind scaling (topography channels both differently per direction).
    sector = _sector(day.get("wind_dir"))

    # Rain: calibrate within broad probability bins and blend by confidence.
    # This also corrects systematic misses below 50%; multiplying only forecasts
    # above 50% incorrectly treated a conditional hit rate as a scale factor.
    prob = day.get("precip_prob")
    rain = corrections.get("rain") or {}
    if isinstance(prob, (int, float)):
        bin_idx = str(min(4, int(max(0.0, min(100.0, prob)) // 20)))
        bin_info = (rain.get("probability_bins") or {}).get(bin_idx) or {}
        target = bin_info.get("calibrated_probability")
        if target is not None:
            local = max(0, min(100, round(prob + strengths.get("rain", confidence) * (target - prob))))
        else:
            local = round(prob)
        corrected["precip_prob"] = local
        if abs(local - prob) >= 15:
            badges.append({"type": "rain", "text": f"Regen {local}% statt {int(prob)}%"})

    # Wind: multiplicative scaling by dominant direction (e.g. 15 x 1.4 = 21 km/h).
    wind_scale = corrections.get("wind_scale") or {}
    scale = wind_scale.get(sector) if sector else None
    if scale is None:
        scale = wind_scale.get("overall")
    if scale is not None:
        scale = 1.0 + strengths.get("wind", confidence) * (scale - 1.0)
        wmax = day.get("wind_max")
        if isinstance(wmax, (int, float)):
            corrected["wind_max"] = round(wmax * scale, 1)
        if abs(scale - 1.0) >= 0.15:
            label = f"{round(scale, 2):g}".replace(".", ",")
            badges.append({"type": "wind", "text": f"Wind ×{label}"})

    gust_scales = corrections.get("gust_scale") or {}
    gust_scale = gust_scales.get(sector, gust_scales.get("overall"))
    if gust_scale is not None and _num(day.get("gust_max")) is not None:
        corrected["gust_max"] = round(day["gust_max"] * (1 + strengths.get("gust", confidence) * (gust_scale - 1)), 1)

    return corrected, badges


def invalidate(site_id: str | None = None) -> None:
    """Drop cached model(s) so the next request rebuilds from fresh data."""
    if site_id:
        _cache.pop(site_id, None)
    else:
        _cache.clear()


def get_statistics(site_id: str | None = None) -> dict:
    """Stats for the microclimate dashboard section."""
    model = _build_cached(site_id)
    if not model.get("active"):
        return {
            "active": False,
            "days_of_data": model.get("days_of_data", 0),
            "days_needed": MIN_DAYS,
            "message": "learning",
        }
    return model.get("statistics", {})


# ── small numeric helpers ──────────────────────────────────────────────────
def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _avg(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    n = len(s)
    mid = n // 2
    return s[mid] if n % 2 else (s[mid - 1] + s[mid]) / 2.0


def _shrink(value: float, overall: float, samples: int) -> float:
    """Shrink a sparse subgroup estimate toward the better-supported overall value."""
    weight = samples / (samples + GROUP_PRIOR_SAMPLES)
    return overall + weight * (value - overall)


def _sample_strength(samples: int) -> float:
    if samples < MIN_DAYS:
        return 0.0
    return min(1.0, (samples - MIN_DAYS + 1) / (FULL_CONFIDENCE_DAYS - MIN_DAYS + 1))
