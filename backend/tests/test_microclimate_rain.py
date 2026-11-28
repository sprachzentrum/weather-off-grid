from datetime import date, timedelta

from forecast import microclimate


def test_rain_training_excludes_missing_not_explicit_zero(monkeypatch):
    days = [(date(2026, 6, 1) + timedelta(days=i)).isoformat() for i in range(30)]
    observed = [2] * 9 + [0] + [None] * 20
    monkeypatch.setattr(microclimate, "_forecast_daily",
                        lambda _: {d: {"precip_prob": 80} for d in days})
    monkeypatch.setattr(microclimate, "_measured_daily",
                        lambda _: {d: {"rain": mm} for d, mm in zip(days, observed)})
    result = microclimate._build("test")
    assert result["rain"]["p_rain_given_forecast"] == 0.9
    assert result["statistics"]["rain_days_evaluated"] == 10
    assert result["statistics"]["rain_forecast_accuracy"] == 0.9
