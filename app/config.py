"""Konfigurasi aplikasi.

- Model Pydantic tervalidasi (stake > 0, multiplier >= 1, interval kelipatan 5,
  persentase 1..100).
- Disimpan sebagai config.yaml di %APPDATA%\\CelloTrading.
- Password dienkripsi Fernet; kunci di file terpisah (key/fernet.key).
- Parser YAML minimal (flat) supaya tidak butuh dependency tambahan.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
from typing import Any, Literal

from cryptography.fernet import Fernet, InvalidToken
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.paths import config_path, ensure_app_dirs, key_path


class ConfigError(Exception):
    """Konfigurasi tidak valid / tidak bisa dibaca."""


# ---------------------------------------------------------------------------
# YAML minimal (flat key: value) - menghindari dependency PyYAML.
# ---------------------------------------------------------------------------

def _parse_scalar(raw: str) -> Any:
    s = raw.strip()
    if s == "" or s.lower() in ("null", "none", "~"):
        return None
    if s.lower() == "true":
        return True
    if s.lower() == "false":
        return False
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        try:
            return ast.literal_eval(s) if s[0] == '"' else s[1:-1]
        except (ValueError, SyntaxError):
            return s[1:-1]
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        pass
    return s


def parse_simple_yaml(text: str) -> dict[str, Any]:
    """Parse subset flat YAML: '# comment', 'key: value' per baris."""
    out: dict[str, Any] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        key = key.strip()
        value = value.strip()
        # buang komentar inline di luar kutipan
        if value and not (value[0] in "\"'"):
            hash_idx = value.find(" #")
            if hash_idx >= 0:
                value = value[:hash_idx].strip()
        out[key] = _parse_scalar(value)
    return out


def _dump_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value) if isinstance(value, float) else str(value)
    s = str(value)
    escaped = s.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def dump_simple_yaml(data: dict[str, Any], header: str | None = None) -> str:
    lines: list[str] = []
    if header:
        for h in header.splitlines():
            lines.append(f"# {h}" if h else "#")
    for key, value in data.items():
        lines.append(f"{key}: {_dump_scalar(value)}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Kunci & enkripsi password
# ---------------------------------------------------------------------------

def _load_or_create_key() -> bytes:
    ensure_app_dirs()
    kp = key_path()
    if not kp.exists():
        key = Fernet.generate_key()
        kp.write_bytes(key)
        try:
            os.chmod(kp, 0o600)
        except OSError:
            pass
        return key
    return kp.read_bytes().strip()


def encrypt_password(plain: str) -> str:
    if not plain:
        return ""
    key = _load_or_create_key()
    return Fernet(key).encrypt(plain.encode("utf-8")).decode("ascii")


def decrypt_password(token: str) -> str:
    if not token:
        return ""
    try:
        return Fernet(_load_or_create_key()).decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError) as exc:
        raise ConfigError(f"password tidak bisa didekripsi: {exc}") from exc


# ---------------------------------------------------------------------------
# Model konfigurasi
# ---------------------------------------------------------------------------

class AppConfig(BaseSettings):
    """Konfigurasi Cello Trading. Env override dengan prefix CELLO_."""

    model_config = SettingsConfigDict(env_prefix="CELLO_", extra="ignore")

    mode: Literal["mock", "live"] = "mock"
    platform: str = "stockity.id"
    email: str = ""
    password: str = ""  # hanya di memori; di file disimpan terenkripsi
    wallet_type: Literal["demo", "live"] = "demo"
    asset_ric: str = "Z-CRY/IDX"
    interval_seconds: int = 5
    expiry_strategy: Literal["grid", "absolute"] = "grid"
    base_stake: int = 14000
    martingale_multiplier: float = 2.0
    max_martingale_steps: int = 3
    max_trades_per_session: int = 25
    daily_stop_loss_pct: float = 10.0
    daily_target_profit_pct: float = 20.0
    min_confidence: float = 0.6
    cooldown_seconds: int = 30
    max_consecutive_losses: int = 4
    entry_offset_ms: int = 5000
    payout_pct: float = 87.0
    autostart: bool = False
    minimize_to_tray: bool = True

    @field_validator("base_stake")
    @classmethod
    def _stake_positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("base_stake harus > 0")
        return v

    @field_validator("martingale_multiplier")
    @classmethod
    def _mult_ge_one(cls, v: float) -> float:
        if v < 1:
            raise ValueError("martingale_multiplier harus >= 1")
        return v

    @field_validator("interval_seconds")
    @classmethod
    def _interval_multiple_of_5(cls, v: int) -> int:
        if v <= 0 or v % 5 != 0:
            raise ValueError("interval_seconds harus kelipatan 5 dan > 0")
        return v

    @field_validator(
        "daily_stop_loss_pct", "daily_target_profit_pct", "payout_pct"
    )
    @classmethod
    def _pct_range(cls, v: float) -> float:
        if not (1 <= v <= 100):
            raise ValueError("persentase harus 1..100")
        return v

    @field_validator("min_confidence")
    @classmethod
    def _confidence_range(cls, v: float) -> float:
        if not (0 <= v <= 1):
            raise ValueError("min_confidence harus 0..1")
        return v

    @field_validator(
        "cooldown_seconds", "max_martingale_steps", "max_trades_per_session",
        "max_consecutive_losses", "entry_offset_ms",
    )
    @classmethod
    def _non_negative(cls, v: int) -> int:
        if v < 0:
            raise ValueError("nilai tidak boleh negatif")
        return v

    def is_complete(self) -> bool:
        """Config dianggap lengkap bila kredensial dan parameter inti terisi."""
        if self.mode == "live":
            return bool(self.email and self.password and self.asset_ric)
        return True

    def redacted_dict(self) -> dict[str, Any]:
        data = self.model_dump()
        if data.get("password"):
            data["password"] = "***"
        return data


# ---------------------------------------------------------------------------
# Simpan / muat
# ---------------------------------------------------------------------------

def load_config(path: Path | None = None) -> AppConfig:
    p = path or config_path()
    if not p.exists():
        return AppConfig()
    try:
        raw = parse_simple_yaml(p.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"config tidak bisa dibaca: {exc}") from exc
    enc = raw.pop("password_encrypted", "") or ""
    raw.pop("password", None)  # jangan pernah percaya plaintext di file
    if enc:
        raw["password"] = decrypt_password(str(enc))
    try:
        return AppConfig(**{k: v for k, v in raw.items() if v is not None})
    except Exception as exc:  # pydantic ValidationError
        raise ConfigError(f"config tidak valid: {exc}") from exc


def save_config(cfg: AppConfig, path: Path | None = None) -> None:
    ensure_app_dirs()
    p = path or config_path()
    data = cfg.model_dump()
    plain = data.pop("password", "") or ""
    if plain:
        data["password_encrypted"] = encrypt_password(plain)
    else:
        data["password_encrypted"] = ""
    header = "Cello Trading - konfigurasi (password terenkripsi Fernet)"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(dump_simple_yaml(data, header=header), encoding="utf-8")
    tmp.replace(p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
