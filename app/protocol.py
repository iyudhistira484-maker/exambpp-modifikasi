"""Protokol Stockity (Phoenix Channels) - murni fungsi, tanpa jaringan.

Sumber: library komunitas yang sudah terbukti jalan. Perbaikan atas bug
library asli:
- origin/referer memakai satu "https://{platform}" (tidak dobel).
- ref order memakai RefCounter internal sendiri (bukan ws.ref).
- expiry 5 detik dihitung sendiri dengan strategi grid (lihat calc_expire_at).
"""
from __future__ import annotations

import math
import time
from typing import Any

DEFAULT_PLATFORM = "stockity.id"
MIN_REMAINING_MS = 1500  # sisa waktu minimum agar order tidak nyaris expired
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
USER_TIMEZONE = "Asia/Bangkok"

# Urutan join saat WebSocket terbuka: (topic, join_ref)
JOIN_SEQUENCE: list[tuple[str, str]] = [
    ("connection", "6"),
    ("bo", "9"),
    ("account", "9"),
    ("asset", "26"),
]


# ---------------------------------------------------------------------------
# URL & header
# ---------------------------------------------------------------------------

def login_url(platform: str = DEFAULT_PLATFORM) -> str:
    return f"https://api.{platform}/passport/v2/sign_in?locale=id"


def ws_url(platform: str = DEFAULT_PLATFORM) -> str:
    return f"wss://ws.{platform}/?v=2&vsn=2.0.0"


def base_origin(platform: str = DEFAULT_PLATFORM) -> str:
    # BUG FIX: jangan sampai "https://https://{platform}" (dobel).
    return f"https://{platform}"


def auth_cookie(device_id: str, token: str = "") -> str:
    return f"authtoken={token}; device_type=web; device_id={device_id};"


def login_headers(device_id: str, platform: str = DEFAULT_PLATFORM) -> dict[str, str]:
    origin = base_origin(platform)
    return {
        "cookie": f"authtoken=; device_type=web; device_id={device_id}",
        "device-id": device_id,
        "device-type": "web",
        "origin": origin,
        "referer": f"{origin}/",
        "user-agent": USER_AGENT,
        "user-timezone": USER_TIMEZONE,
        "content-type": "application/json",
        "accept": "application/json",
    }


def auth_headers(device_id: str, token: str, platform: str = DEFAULT_PLATFORM) -> dict[str, str]:
    origin = base_origin(platform)
    return {
        "cookie": auth_cookie(device_id, token),
        "device-id": device_id,
        "device-type": "web",
        "origin": origin,
        "referer": f"{origin}/",
        "user-agent": USER_AGENT,
        "user-timezone": USER_TIMEZONE,
        "authorization-token": token,
        "content-type": "application/json",
        "accept": "application/json",
    }


def ws_headers(device_id: str, token: str, platform: str = DEFAULT_PLATFORM) -> dict[str, str]:
    return auth_headers(device_id, token, platform)


def login_payload(email: str, password: str) -> dict[str, str]:
    return {"email": email, "password": password}


def extract_login_token(response_json: dict[str, Any]) -> str:
    try:
        return str(response_json["data"]["authtoken"])
    except (KeyError, TypeError) as exc:
        raise ValueError(f"token tidak ada di response login: {exc}") from exc


# ---------------------------------------------------------------------------
# Phoenix Channels
# ---------------------------------------------------------------------------

class RefCounter:
    """Counter ref order internal (increment, tidak pernah kosong)."""

    def __init__(self, start: int = 0) -> None:
        self._n = start

    def next(self) -> str:
        self._n += 1
        return str(self._n)

    @property
    def value(self) -> int:
        return self._n


def build_join(topic: str, join_ref: str) -> dict[str, Any]:
    return {
        "topic": topic,
        "event": "phx_join",
        "payload": {},
        "ref": "",
        "join_ref": join_ref,
    }


def join_messages() -> list[dict[str, Any]]:
    """Empat join berurutan saat koneksi terbuka."""
    return [build_join(topic, join_ref) for topic, join_ref in JOIN_SEQUENCE]


def heartbeat_messages(ref_counter: RefCounter | None = None) -> list[dict[str, Any]]:
    """Heartbeat tiap 15 detik: heartbeat ke phoenix, ping ke connection."""
    rc = ref_counter or RefCounter()
    return [
        {"topic": "phoenix", "event": "heartbeat", "payload": {}, "ref": rc.next()},
        {"topic": "connection", "event": "ping", "payload": {}, "ref": rc.next()},
    ]


def build_order(
    ref: str,
    ric: str,
    deal_type: str,
    amount_rupiah: float,
    expire_at: int,
    trend: str,
    created_at_ms: int | None = None,
    option_type: str = "turbo",
) -> dict[str, Any]:
    """Pesan order ke topic 'bo'. Nominal dikirim dalam sen."""
    trend_norm = trend.lower()
    if trend_norm not in ("put", "call"):
        raise ValueError(f"trend harus put/call, dapat: {trend}")
    return {
        "topic": "bo",
        "event": "create",
        "join_ref": "9",
        "ref": str(ref),
        "payload": {
            "created_at": int(created_at_ms if created_at_ms is not None else time.time() * 1000),
            "ric": ric,
            "deal_type": deal_type,
            "expire_at": int(expire_at),
            "option_type": option_type,
            "trend": trend_norm,
            "tournament_id": None,
            "is_state": False,
            "amount": int(round(amount_rupiah * 100)),  # rupiah -> sen
        },
    }


# ---------------------------------------------------------------------------
# Expiry - bagian paling kritis
# ---------------------------------------------------------------------------

def calc_expire_at(now: float, interval: int, strategy: str = "grid") -> int:
    """Hitung expire_at (epoch detik).

    grid    : floor(now / interval) * interval + interval
              (expiry jatuh tepat di batas interval berikutnya; sisa 0..interval)
    absolute: now + interval (fallback bila server menolak expire_at grid)
    """
    if interval <= 0:
        raise ValueError("interval harus > 0")
    if strategy == "absolute":
        return int(math.floor(now)) + int(interval)
    if strategy != "grid":
        raise ValueError(f"strategy tidak dikenal: {strategy}")
    now_i = int(math.floor(now))
    return (now_i // interval) * interval + interval


def remaining_ms(now: float, expire_at: float) -> float:
    return (float(expire_at) - now) * 1000.0


def can_enter(
    now: float,
    expire_at: float,
    entry_offset_ms: int,
    min_remaining_ms: int = MIN_REMAINING_MS,
    floor_window_ms: int = 0,
) -> bool:
    """Entry hanya dalam jendela entry_offset_ms sebelum expire_at
    DAN sisa waktu >= 1500 ms.

    floor_window_ms: jendela minimum efektif. Sinyal hanya dievaluasi saat
    candle close (sisa = interval), jadi bila entry_offset_ms < interval*1000
    tidak akan pernah ada entry. Floor ke interval*1000 mencegah trading
    mati diam-diam pada interval > 5 detik.
    """
    rem = remaining_ms(now, expire_at)
    if rem < min_remaining_ms:
        return False
    window = max(int(entry_offset_ms), int(floor_window_ms))
    if rem > window:
        return False
    return True


# ---------------------------------------------------------------------------
# Parser event masuk
# ---------------------------------------------------------------------------

def parse_balance(payload: dict[str, Any]) -> tuple[str, float]:
    """balance_changed -> (account_type, balance rupiah).

    payload.balance adalah string sen; buang 2 digit terakhir jadi rupiah.
    """
    account_type = str(payload.get("account_type", "demo"))
    raw = payload.get("balance", "0")
    cents = int(float(str(raw)))
    return account_type, cents / 100.0


def parse_payout(payload: dict[str, Any]) -> tuple[str, float]:
    """asset_trading_settings_changed_v2 -> (ric, payout persen)."""
    ric = str(payload.get("ric", ""))
    try:
        rate = float(payload["trading_tools_settings"]["ftt"]["base_payment_rate_standard"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"payload payout tidak valid: {exc}") from exc
    return ric, rate


def parse_opened(payload: dict[str, Any]) -> str:
    """opened -> uuid bid."""
    uuid = payload.get("uuid")
    if not uuid:
        raise ValueError("payload opened tanpa uuid")
    return str(uuid)


def parse_close_deal_batch(payload: dict[str, Any]) -> dict[str, Any]:
    """close_deal_batch -> ric, finished_at, end_rate, open_rate."""
    try:
        return {
            "ric": str(payload["ric"]),
            "finished_at": float(payload["finished_at"]),
            "end_rate": float(payload["end_rate"]),
            "open_rate": float(payload["open_rate"]),
        }
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"payload close_deal_batch tidak valid: {exc}") from exc


def settle_result(open_rate: float, end_rate: float, trend: str) -> str:
    """naik = call, turun = put, sama = draw. Menang bila arah == trend."""
    trend_norm = trend.lower()
    if end_rate > open_rate:
        direction = "call"
    elif end_rate < open_rate:
        direction = "put"
    else:
        return "draw"
    return "win" if direction == trend_norm else "loss"


def parse_reply(payload: dict[str, Any]) -> dict[str, Any]:
    """phx_reply -> {accepted, uuid, reasons}."""
    response = payload.get("response") or {}
    if isinstance(response, dict) and response.get("uuid"):
        return {"accepted": True, "uuid": str(response["uuid"]), "reasons": []}
    reasons_raw = response.get("reasons") if isinstance(response, dict) else None
    if reasons_raw is None and isinstance(response, dict):
        reasons_raw = response.get("reason")
    if isinstance(reasons_raw, (list, tuple)):
        reasons = [str(r) for r in reasons_raw]
    elif reasons_raw is not None:
        reasons = [str(reasons_raw)]
    else:
        reasons = ["order ditolak tanpa alasan"]
    return {"accepted": False, "uuid": None, "reasons": reasons}


def is_expiry_complaint(reasons: list[str]) -> bool:
    """True bila alasan penolakan berkaitan dengan expire_at."""
    joined = " ".join(reasons).lower()
    return any(k in joined for k in ("expire", "expiry", "expir", "kadaluarsa", "waktu"))
