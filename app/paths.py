"""Lokasi penyimpanan aplikasi.

Semua data user berada di %APPDATA%\\CelloTrading (Windows).
Jangan pernah menulis ke folder tempat .exe berada.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

APP_DIR_NAME = "CelloTrading"
CONFIG_FILE = "config.yaml"
DB_FILE = "cello.db"
LOG_DIR_NAME = "logs"
KEY_DIR_NAME = "key"
KEY_FILE = "fernet.key"


def app_data_dir() -> Path:
    """Folder data aplikasi: %APPDATA%\\CelloTrading di Windows."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA")
        if not base:
            base = str(Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_DIR_NAME
    # Non-Windows (dev/test): pakai XDG data home.
    base = os.environ.get("XDG_DATA_HOME")
    if not base:
        base = str(Path.home() / ".local" / "share")
    return Path(base) / APP_DIR_NAME


def config_path() -> Path:
    return app_data_dir() / CONFIG_FILE


def db_path() -> Path:
    return app_data_dir() / DB_FILE


def log_dir() -> Path:
    return app_data_dir() / LOG_DIR_NAME


def key_dir() -> Path:
    return app_data_dir() / KEY_DIR_NAME


def key_path() -> Path:
    return key_dir() / KEY_FILE


def ensure_app_dirs() -> Path:
    """Buat seluruh folder data saat pertama kali jalan."""
    for d in (app_data_dir(), log_dir(), key_dir()):
        d.mkdir(parents=True, exist_ok=True)
    return app_data_dir()
