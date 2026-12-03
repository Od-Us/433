"""Radio activity counters."""

import importlib

from conftest import PKG

activity = importlib.import_module(f"{PKG}.activity")


def test_rates_and_categories():
    act = activity.RFActivity()
    act.started = 0.0
    now = 3600.0
    for i in range(120):  # 2 decoded signals per minute over the hour
        act.record(activity.DECODED, i * 30.0)
    for i in range(30):
        act.record(activity.KNOWN, i * 120.0)
    for i in range(10):
        act.record(activity.RAW, 1000.0 + i)  # a burst
    summary = act.summary(now)
    assert summary["decoded"] == 120
    assert summary["known"] == 30
    assert summary["other"] == 90
    assert summary["raw"] == 10
    assert summary["total"] == 130
    assert summary["peak_per_minute"] == 12  # 10 raw + 2 decoded in one minute
    assert 0 < summary["collision"] < summary["peak_collision"]
    assert summary["airtime_measured"] is False


def test_old_events_leave_the_window():
    act = activity.RFActivity()
    act.started = 0.0
    act.record(activity.DECODED, 10.0)
    assert act.summary(3000.0)["decoded"] == 1
    assert act.summary(7300.0)["decoded"] == 0


def test_rate_extrapolated_before_a_full_hour():
    act = activity.RFActivity()
    act.started = 0.0
    for i in range(10):
        act.record(activity.DECODED, i * 60.0)
    summary = act.summary(600.0)  # 10 signals in 10 minutes
    assert summary["decoded"] == 60 and summary["window_minutes"] == 10


def test_measured_airtime_and_levels():
    act = activity.RFActivity()
    act.record_airtime([300, 900] * 20 + [300, 9000])  # 24.3 ms + final gap
    airtime, measured = act.airtime()
    assert measured and 0.024 < airtime < 0.025
    quiet = {"collision": 0.2, "peak_collision": 0.5}
    busy = {"collision": 8.0, "peak_collision": 12.0}
    assert activity.saturation_level(quiet) == "low"
    assert activity.saturation_level(busy) == "high"
    assert activity.saturation_level({"collision": 30, "peak_collision": 60}) == (
        "saturated"
    )


def test_collision_model():
    # 360 signals/h of 150 ms: P = 1 - exp(-2 * 0.1 * 0.15) = 2.96 %
    act = activity.RFActivity()
    act.started = 0.0
    for i in range(360):
        act.record(activity.DECODED, i * 10.0)
    assert act.summary(3600.0)["collision"] == 2.96


def test_talkers_most_active_first_with_level():
    act = activity.RFActivity()
    act.started = 0.0
    now = 3600.0
    for i in range(1200):  # one frame every 3 s: excessive
        act.record(activity.DECODED, i * 3.0)
        act.record_unknown("Chatty_01", "Chatty", "sensor", i * 3.0)
    for i in range(100):  # weather sensor, every 36 s
        act.record(activity.DECODED, i * 36.0)
        act.record_unknown("Oregon_0A4C", "Oregon TempHygro", "sensor", i * 36.0)
    act.record(activity.DECODED, 100.0)
    act.record_unknown("Kaku_99", "Kaku", "switch", 100.0)
    count, rows = act.talkers(now, limit=2)
    assert count == 3
    assert [r["id"] for r in rows] == ["Chatty_01", "Oregon_0A4C"]
    assert rows[0]["per_hour"] == 1200 and rows[0]["level"] == "excessive"
    assert rows[1]["level"] == "moderate"
    assert rows[0]["protocol"] == "Chatty"
    assert 90 < rows[0]["share"] < 93


def test_talkers_forget_silent_emitters():
    act = activity.RFActivity()
    act.started = 0.0
    act.record_unknown("Old_1", "Old", None, 10.0)
    assert act.talkers(100.0)[0] == 1
    assert act.talkers(7300.0)[0] == 0


def test_talker_level_thresholds():
    assert activity.talker_level(10) == "low"
    assert activity.talker_level(120) == "moderate"
    assert activity.talker_level(600) == "high"
    assert activity.talker_level(5000) == "excessive"


def test_talkers_memory_bound():
    act = activity.RFActivity()
    act.started = 0.0
    for i in range(activity.MAX_SOURCES + 20):
        act.record_unknown(f"Id_{i}", "P", None, float(i))
    assert act.talkers(1000.0, limit=1)[0] == activity.MAX_SOURCES


def test_device_stats():
    act = activity.RFActivity()
    act.started = 0.0
    for i in range(60):  # every minute
        act.record(activity.DECODED, i * 60.0)
        act.record_device("Oregon_0A4C", i * 60.0)
    stats = act.device_stats("Oregon_0A4C", 3600.0)
    assert stats["per_hour"] == 60 and stats["count"] == 60
    assert stats["level"] == "moderate"
    assert stats["share"] == 100.0
    assert stats["last_seen"] == 3540.0
    silent = act.device_stats("Oregon_0A4C", 9000.0)
    assert silent["per_hour"] == 0 and silent["level"] == "silent"
    assert silent["last_seen"] == 3540.0  # kept after the window
    assert act.device_stats("Never_1", 100.0)["last_seen"] is None
