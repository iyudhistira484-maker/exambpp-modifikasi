"""Test konfigurasi: validasi Pydantic, enkripsi password, YAML."""
import os

import pytest
from pydantic import ValidationError

from app import config as cfgmod
from app.config import (
    AppConfig,
    decrypt_password,
    dump_simple_yaml,
    encrypt_password,
    load_config,
    parse_simple_yaml,
    save_config,
)


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    for key in list(os.environ):
        if key.startswith("CELLO_"):
            monkeypatch.delenv(key, raising=False)


def test_default_config_valid():
    cfg = AppConfig()
    assert cfg.mode == "mock"
    assert cfg.interval_seconds == 5
    assert cfg.base_stake > 0
    assert cfg.martingale_multiplier >= 1


def test_interval_must_be_multiple_of_5():
    with pytest.raises(ValidationError):
        AppConfig(interval_seconds=7)
    with pytest.raises(ValidationError):
        AppConfig(interval_seconds=0)
    assert AppConfig(interval_seconds=15).interval_seconds == 15
    assert AppConfig(interval_seconds=60).interval_seconds == 60


def test_stake_and_multiplier_validation():
    with pytest.raises(ValidationError):
        AppConfig(base_stake=0)
    with pytest.raises(ValidationError):
        AppConfig(base_stake=-5)
    with pytest.raises(ValidationError):
        AppConfig(martingale_multiplier=0.5)
    assert AppConfig(martingale_multiplier=1.0).martingale_multiplier == 1.0


def test_percentage_range_1_to_100():
    for field in ("daily_stop_loss_pct", "daily_target_profit_pct", "payout_pct"):
        with pytest.raises(ValidationError):
            AppConfig(**{field: 0.5})
        with pytest.raises(ValidationError):
            AppConfig(**{field: 101})
        assert AppConfig(**{field: 100}).model_dump()[field] == 100
    with pytest.raises(ValidationError):
        AppConfig(min_confidence=1.5)


def test_password_encrypt_decrypt_roundtrip():
    token = encrypt_password("rahasia-123")
    assert token != "rahasia-123"
    assert "rahasia" not in token
    assert decrypt_password(token) == "rahasia-123"
    assert encrypt_password("") == ""


def test_save_load_roundtrip_and_no_plaintext(tmp_path):
    cfg = AppConfig(email="trader@example.com", password="kunci-rahasia", base_stake=15000)
    save_config(cfg, tmp_path / "config.yaml")
    raw = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert "kunci-rahasia" not in raw  # plaintext tidak pernah tertulis
    assert "password_encrypted" in raw

    loaded = load_config(tmp_path / "config.yaml")
    assert loaded.email == "trader@example.com"
    assert loaded.password == "kunci-rahasia"
    assert loaded.base_stake == 15000
    assert loaded.interval_seconds == 5


def test_yaml_roundtrip_flat():
    data = {
        "mode": "mock",
        "base_stake": 14000,
        "payout_pct": 87.5,
        "autostart": True,
        "minimize_to_tray": False,
        "email": "a@b.id",
        "password_encrypted": "abc=",
        "kosong": None,
    }
    text = dump_simple_yaml(data, header="uji coba")
    parsed = parse_simple_yaml(text)
    assert parsed["mode"] == "mock"
    assert parsed["base_stake"] == 14000
    assert parsed["payout_pct"] == 87.5
    assert parsed["autostart"] is True
    assert parsed["minimize_to_tray"] is False
    assert parsed["email"] == "a@b.id"
    assert parsed["password_encrypted"] == "abc="
    assert parsed["kosong"] is None
