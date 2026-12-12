"""Settings and the minimal .env reader."""

from __future__ import annotations

import os

from seatops.config import get_settings, load_dotenv


def test_dotenv_fills_in_what_the_environment_does_not_already_have(tmp_path, monkeypatch):
    for name in ("SEATOPS_T_PLAIN", "SEATOPS_T_QUOTED", "SEATOPS_T_COMMENTED", "SEATOPS_T_BLANK",
                 "SEATOPS_T_HASH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SEATOPS_T_ALREADY", "from-the-shell")
    env = tmp_path / ".env"
    env.write_text("\n".join([
        "# a comment",
        "SEATOPS_T_PLAIN=deepseek-flash",
        'SEATOPS_T_QUOTED="two words"   # trailing comment',
        "SEATOPS_T_COMMENTED=low   # or medium",
        "SEATOPS_T_HASH=abc#def",
        "SEATOPS_T_BLANK=",
        "SEATOPS_T_ALREADY=from-the-file",
        "not a setting",
    ]))

    load_dotenv(env)
    try:
        assert os.environ["SEATOPS_T_PLAIN"] == "deepseek-flash"
        assert os.environ["SEATOPS_T_QUOTED"] == "two words"
        assert os.environ["SEATOPS_T_COMMENTED"] == "low"
        assert os.environ["SEATOPS_T_HASH"] == "abc#def"  # only " #" starts a comment
        assert "SEATOPS_T_BLANK" not in os.environ  # an unfilled example never masks a real key
        assert os.environ["SEATOPS_T_ALREADY"] == "from-the-shell"
    finally:
        for name in ("SEATOPS_T_PLAIN", "SEATOPS_T_QUOTED", "SEATOPS_T_COMMENTED", "SEATOPS_T_HASH"):
            os.environ.pop(name, None)


def test_settings_come_from_the_environment_and_create_the_data_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.setenv("SEATOPS_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("SEATOPS_MODEL", "deepseek")

    settings = get_settings()

    assert settings.data_dir == (tmp_path / "state").resolve() and settings.data_dir.is_dir()
    assert settings.default_model == "deepseek"
    assert (settings.vendor_db.name, settings.app_db.name) == ("spacecloud.db", "seatops.db")
    assert get_settings(tmp_path / "other").data_dir.name == "other"
