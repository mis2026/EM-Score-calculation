"""Configuration round-trip tests."""

from __future__ import annotations

from fms_scoring.config import AppConfig, ParseSettings, ScoreSettings, SheetConfig


def test_config_round_trips(tmp_path):
    path = tmp_path / "fms_config.json"
    config = AppConfig(
        sheets=[SheetConfig(sheet_id="abc123", fms_name="IT Support", tab_name="FMS")],
        parse=ParseSettings(grace_minutes=30, name_aliases={"a": "A"}),
        score=ScoreSettings(use_weightage=True, min_tasks=3),
    )
    config.save(path)

    loaded = AppConfig.load(path)
    assert loaded.sheets[0].sheet_id == "abc123"
    assert loaded.sheets[0].tab_name == "FMS"
    assert loaded.parse.grace_minutes == 30
    assert loaded.parse.name_aliases == {"a": "A"}
    assert loaded.score.min_tasks == 3
    assert loaded.score.use_weightage is True


def test_missing_config_returns_defaults(tmp_path):
    config = AppConfig.load(tmp_path / "nope.json")
    assert config.sheets == []
    assert config.score.min_tasks == 1


def test_corrupt_config_does_not_raise(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{ this is not json", encoding="utf-8")
    assert AppConfig.load(path).sheets == []
