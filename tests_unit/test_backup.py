"""Tests for configuration backup / restore."""

import pytest
from conftest import backup as b

CURRENT = {
    "switches": {"Kaku_41_1": "Lamp"},
    "sensors": {"Oregon_0A4C": {"name": "Garden", "aliases": ["Oregon_0B12"]}},
    "buttons": {"abc": {"name": "Fan", "transport": "esphome", "code": "1,-2,1"}},
    "settings": {"repeats": 2},
}


def test_roundtrip():
    text = b.dumps(b.build_backup(CURRENT, "RF433Link (COM1)", "COM1", "2026-11-30"))
    parsed = b.parse_backup(text)
    assert parsed["options"]["sensors"] == CURRENT["sensors"]
    assert parsed["options"]["lights"] == {}
    assert parsed["gateway"]["port"] == "COM1"
    assert b.summary(parsed["options"]) == {"switches": 1, "sensors": 1, "buttons": 1}


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        '{"format": "other"}',
        '{"format": "rf433link-backup", "version": 99, "options": {}}',
        '{"format": "rf433link-backup", "version": 1}',
        '{"format": "rf433link-backup", "version": 1, "options": {"switches": []}}',
        '{"format": "rf433link-backup", "version": 1, "options": {"switches": {"a": 3}}}',
    ],
)
def test_invalid_backups(text):
    with pytest.raises(b.BackupError):
        b.parse_backup(text)


def test_merge_adds_skips_conflicts_and_keeps_existing():
    imported = {
        "switches": {"Kaku_41_1": "Renamed", "Kaku_42_1": "Fan"},
        # alias collides with the additional id of the current Garden sensor
        "sensors": {"Oregon_0B12": "Other"},
        "events": {"Kaku_50": {"name": "Remote"}},
        "buttons": {
            "abc": {"name": "X"},
            "def": {"name": "Y", "command": "10;A;1;1;ON;"},
        },
        "settings": {"repeats": 5},
    }
    merged, report = b.merge_options(CURRENT, imported, replace=False)
    assert merged["switches"] == {"Kaku_41_1": "Lamp", "Kaku_42_1": "Fan"}
    assert "Oregon_0B12" not in merged["sensors"]
    assert merged["events"] == {"Kaku_50": {"name": "Remote"}}
    assert set(merged["buttons"]) == {"abc", "def"}
    assert merged["buttons"]["abc"]["name"] == "Fan"
    assert merged["settings"] == {"repeats": 5}
    assert sorted(report["added"]) == ["Kaku_42_1", "Kaku_50", "def"]
    assert sorted(report["skipped"]) == ["Kaku_41_1", "Oregon_0B12", "abc"]
    # The current options are not modified in place
    assert CURRENT["switches"] == {"Kaku_41_1": "Lamp"}


def test_merge_overwrite_and_replace():
    imported = {"switches": {"Kaku_41_1": "Renamed"}, "settings": {"repeats": 5}}
    merged, report = b.merge_options(
        CURRENT, imported, replace=False, overwrite=True, include_settings=False
    )
    assert merged["switches"]["Kaku_41_1"] == "Renamed"
    assert report["updated"] == ["Kaku_41_1"]
    assert merged["settings"] == {"repeats": 2}

    replaced, report = b.merge_options(CURRENT, imported, replace=True)
    assert replaced["switches"] == {"Kaku_41_1": "Renamed"}
    assert replaced["sensors"] == {} and replaced["buttons"] == {}
    assert replaced["settings"] == {"repeats": 5}
