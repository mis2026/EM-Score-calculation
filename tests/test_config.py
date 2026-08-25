"""Configuration round-trip tests."""

from __future__ import annotations

from fms_scoring.config import (
    DEFAULT_INDEX_SHEET_ID,
    DEFAULT_MASTER_SHEET_ID,
    AppConfig,
    ParseSettings,
    ScoreSettings,
    SheetConfig,
)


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


# -- the registry the app opens on ------------------------------------------
#
# A deployment has no fms_config.json - it is gitignored and never shipped - so
# without a default every hosted session would open with the index and master
# fields blank and nothing to fetch.


def test_a_fresh_config_points_at_the_registry():
    config = AppConfig()
    assert config.index_sheet_id == DEFAULT_INDEX_SHEET_ID
    assert config.output.master_sheet_id == DEFAULT_MASTER_SHEET_ID
    assert config.output.master_tab == "Master"
    # Empty means "first tab", which is where the FMS list lives.
    assert config.index_tab == ""


def test_a_saved_config_still_wins():
    config = AppConfig.from_dict({"index_sheet_id": "some-other-sheet"})
    assert config.index_sheet_id == "some-other-sheet"


def test_a_deliberately_cleared_sheet_stays_cleared():
    """Blanking the field is a choice, not a gap to fill back in."""
    assert AppConfig.from_dict({"index_sheet_id": ""}).index_sheet_id == ""


def test_a_config_missing_the_key_gets_the_default():
    assert AppConfig.from_dict({}).index_sheet_id == DEFAULT_INDEX_SHEET_ID
