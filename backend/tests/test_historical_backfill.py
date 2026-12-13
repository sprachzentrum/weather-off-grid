"""Day assignment and rain totals of the Ecowitt history backfill."""
from datetime import datetime, timedelta, timezone

import historical_backfill as hb

ART = timezone(timedelta(hours=-3))


def _row(day, hour, yearly):
    return {"ts": datetime(2025, 1, day, hour, tzinfo=ART).astimezone(timezone.utc),
            "fields": {"rain_yearly": yearly}}


def test_row_stamped_21h_local_describes_next_day():
    assert hb.export_day(datetime(2025, 1, 24, 21, tzinfo=ART)) == "2025-01-25"


def test_rain_counted_once_from_yearly_counter():
    # Export "Daily" showed 77.5 on both the 24th and the 25th; the yearly
    # counter rises only once.
    rows = [_row(22, 21, 100.0), _row(23, 21, 100.2), _row(24, 21, 177.7), _row(25, 21, 177.7)]
    assert hb.rain_from_yearly(rows) == {"2025-01-24": 0.2, "2025-01-25": 77.5, "2025-01-26": 0.0}


def test_rain_skips_gap_and_handles_yearly_reset():
    rows = [_row(1, 21, 500.0), _row(3, 21, 510.0), _row(4, 21, 4.0)]
    assert hb.rain_from_yearly(rows) == {"2025-01-05": 4.0}
