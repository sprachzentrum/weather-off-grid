from forecast import planting


def test_every_crop_has_valid_months_and_unique_key():
    keys = [c["key"] for c in planting.CROPS]
    assert len(keys) == len(set(keys))
    for c in planting.CROPS:
        for field in ("sow", "transplant", "harvest"):
            assert all(1 <= m <= 12 for m in c[field]), (c["key"], field)
        assert c["sow"] or c["transplant"], c["key"]
        assert c["harvest"], c["key"]


def test_vegetables_have_days_to_harvest_trees_not():
    for c in planting.CROPS:
        if c["category"] == "vegetable":
            assert isinstance(c["days"], int) and 20 <= c["days"] <= 250, c["key"]
        else:
            assert c["days"] is None, c["key"]


def test_days_from_follows_transplant():
    cal = {c["key"]: c for c in planting.calendar("south")}
    assert cal["carrot"]["days_from"] == "sow"
    assert cal["tomato"]["days_from"] == "transplant"


def test_winter_radish_present():
    cal = {c["key"]: c for c in planting.calendar("south")}
    r = cal["winter_radish"]
    assert r["de"] == "Rettich" and r["days"] == 60


def test_north_shift_keeps_days():
    south = {c["key"]: c for c in planting.calendar("south")}
    north = {c["key"]: c for c in planting.calendar("north")}
    assert north["carrot"]["days"] == south["carrot"]["days"]
    assert north["tomato"]["sow"] == [2, 3]
