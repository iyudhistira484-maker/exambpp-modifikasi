"""Koneksi ke platform: MockConnection (tanpa jaringan) dan LiveConnection.

- Mock: tick sintetis random-walk, pipeline penuh, settlement acak sesuai
  payout. Nol jaringan, nol kredensial.
- Live: login POST + WebSocket Phoenix Channels, heartbeat 15 detik,
  reconnect backoff + jitter maksimal 10 kali.
- Bug fix library asli: header origin/referer tunggal, ref order dari
  RefCounter sendiri, heartbeat eksplisit (bukan busy-loop).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import threading
import time
import urllib.parse
import uuid
from typing import Any, Callable

import requests
import websocket  # websocket-client

from app.config import AppConfig
from app.market import Tick, parse_tick_event
from app.protocol import (
    RefCounter,
    extract_login_token,
    heartbeat_messages,
    join_messages,
    login_headers,
    login_payload,
    login_url,
    parse_balance,
    parse_close_deal_batch,
    parse_opened,
    parse_payout,
    parse_reply,
    ws_headers,
    ws_url,
)

log = logging.getLogger("cello.connection")

RECONNECT_MAX = 10
RECONNECT_BASE = 5.0
HEARTBEAT_INTERVAL = 15.0
RECONCILE_TIMEOUT = 15.0

_TIMEOUT_HINT = (
    "Timeout terhubung ke host platform - koneksi tidak sampai ke server "
    "(bukan masalah kredensial). Kemungkinan besar diblokir ISP/firewall. "
    "Coba: (1) buka https://{platform} di browser; (2) pakai VPN atau ganti "
    "jaringan (mis. hotspot HP); (3) set proxy: set HTTPS_PROXY=http://host:port "
    "(login memakai env ini otomatis); (4) bila memakai domain mirror resmi, "
    "ubah field 'platform' di Konfigurasi."
)


def _proxy_from_env() -> dict[str, Any]:
    """Ambil konfigurasi proxy dari env (WSS_PROXY / HTTPS_PROXY / https_proxy).

    Dipakai untuk WebSocket (requests sudah otomatis membaca env proxy).
    Format: [http://][user:pass@]host:port
    """
    raw = (
        os.environ.get("WSS_PROXY")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
        or ""
    ).strip()
    if not raw:
        return {}
    if "://" not in raw:
        raw = "http://" + raw
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return {}
    if not parsed.hostname:
        return {}
    out: dict[str, Any] = {
        "proxy_type": "http",
        "http_proxy_host": parsed.hostname,
        "http_proxy_port": parsed.port or (443 if parsed.scheme == "https" else 80),
    }
    if parsed.username:
        out["http_proxy_auth"] = (parsed.username, parsed.password or "")
    return out


class ConnectionError_(Exception):
    """Dasar error koneksi."""


class FatalConnectionError(ConnectionError_):
    """Tidak bisa dipulihkan: STOPPED + notifikasi."""


class RetryableConnectionError(ConnectionError_):
    """Bisa dicoba lagi (maksimal 3 kali, jeda 2 detik)."""


class ConnectionBase:
    """Dispatch event + penanganan handler thread-safe."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.device_id = uuid.uuid4().hex  # uuid4 hex baru per instance
        self.token = ""
        self.ref_counter = RefCounter()
        self.joins_sent = False
        self.balance_received = False
        self.status = "disconnected"
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread_id: int | None = None
        self._unknown_seen: set[str] = set()

        # handler (diisi engine/executor)
        self.on_balance: Callable[[str, float], None] | None = None
        self.on_payout: Callable[[str, float], None] | None = None
        self.on_opened: Callable[[str, dict], None] | None = None
        self.on_close: Callable[[dict], None] | None = None
        self.on_reply: Callable[[dict], None] | None = None
        self.on_tick: Callable[[Tick], None] | None = None
        self.on_status: Callable[[str, str], None] | None = None
        self.on_fatal: Callable[[str], None] | None = None

    # -- loop binding -------------------------------------------------------
    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._loop_thread_id = threading.get_ident()

    def _call(self, fn: Callable | None, *args: Any) -> None:
        if fn is None:
            return
        if (
            self._loop is not None
            and self._loop_thread_id is not None
            and threading.get_ident() != self._loop_thread_id
        ):
            self._loop.call_soon_threadsafe(self._call, fn, *args)
            return
        try:
            fn(*args)
        except Exception:  # jangan crash pipeline karena handler
            log.exception("handler event gagal")

    def _set_status(self, status: str, detail: str = "") -> None:
        self.status = status
        self._call(self.on_status, status, detail)

    # -- dispatch -----------------------------------------------------------
    def dispatch(self, raw: dict) -> None:
        """Peta event masuk ke handler. Event tak dikenal: log DEBUG sekali."""
        try:
            event = str(raw.get("event", ""))
            payload = raw.get("payload") if isinstance(raw.get("payload"), dict) else {}

            if event == "balance_changed":
                account_type, balance = parse_balance(payload)
                # Flag di-set di thread loop yang sama dengan handler (hindari
                # race: engine bisa melihat flag sebelum saldo sempat ditulis).
                self._call(self._handle_balance, account_type, balance)
            elif event == "asset_trading_settings_changed_v2":
                ric, pct = parse_payout(payload)
                self._call(self.on_payout, ric, pct)
            elif event == "opened":
                bid_uuid = parse_opened(payload)
                self._call(self.on_opened, bid_uuid, payload)
            elif event == "close_deal_batch":
                parsed = parse_close_deal_batch(payload)
                self._call(self.on_close, parsed)
            elif event == "phx_reply":
                parsed = parse_reply(payload)
                reasons_l = " ".join(parsed.get("reasons", [])).lower()
                # Deteksi sesi kedaluwarsa (TODO: terbukti saat run live).
                # TODO(live): event "aset tutup" & "saldo tak terbaca" juga
                # harus dipetakan ke on_fatal setelah identifikasi nama event
                # aktual pada run pertama mode live.
                if not parsed.get("accepted") and any(
                    k in reasons_l for k in ("session", "unauthorized", "unauthorised", "token expired")
                ):
                    self._call(self.on_fatal, "sesi kedaluwarsa")
                self._call(self.on_reply, parsed)
            else:
                tick = parse_tick_event(raw)
                if tick is not None:
                    self._call(self.on_tick, tick)
                if event not in self._unknown_seen:
                    self._unknown_seen.add(event)
                    log.debug(
                        "event mentah belum dikenal (untuk pemetaan)",
                        extra={"event": event, "keys": sorted(raw.keys())},
                    )
        except Exception:
            log.exception("gagal memproses event masuk")

    def _handle_balance(self, account_type: str, balance: float) -> None:
        self.balance_received = True
        if self.on_balance is not None:
            try:
                self.on_balance(account_type, balance)
            except Exception:
                log.exception("handler balance gagal")

    # -- API yang diimplementasi subclass -----------------------------------
    async def login(self) -> str:
        raise NotImplementedError

    async def connect(self) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        raise NotImplementedError

    async def send_order(self, message: dict) -> None:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Mock: nol jaringan, nol kredensial
# ---------------------------------------------------------------------------

class MockConnection(ConnectionBase):
    """Pipeline penuh dengan tick sintetis & settlement acak sesuai payout."""

    MOCK_BALANCE_RUPIAH = 10_000_000.0

    def __init__(self, cfg: AppConfig, seed: int | None = None) -> None:
        super().__init__(cfg)
        self._rng = random.Random(seed)
        self._price = 1000.0
        self._balance = self.MOCK_BALANCE_RUPIAH
        self._tasks: list[asyncio.Task] = []
        self._closing = False

    async def login(self) -> str:
        self.token = f"mock-{uuid.uuid4().hex}"
        return self.token

    async def connect(self) -> None:
        loop = asyncio.get_running_loop()
        self.bind_loop(loop)
        self._closing = False
        self._set_status("connecting")
        # Empat join "terkirim" (tidak ada jaringan di mock).
        for _msg in join_messages():
            pass
        self.joins_sent = True
        # Event balance + payout seperti di live.
        self.dispatch({
            "event": "balance_changed",
            "payload": {
                "account_type": self.cfg.wallet_type,
                "balance": str(int(self._balance * 100)),  # sen
            },
        })
        self.dispatch({
            "event": "asset_trading_settings_changed_v2",
            "payload": {
                "ric": self.cfg.asset_ric,
                "trading_tools_settings": {
                    "ftt": {"base_payment_rate_standard": self.cfg.payout_pct}
                },
            },
        })
        self._prefill_history()
        self._set_status("connected", "mode mock")
        self._tasks.append(loop.create_task(self._tick_loop()))

    def _prefill_history(self) -> None:
        """Riwayat candle sintetis (60 candle) supaya demo langsung punya konteks."""
        from app.market import synthetic_tick

        interval = max(5, int(self.cfg.interval_seconds))
        n_ticks = interval * 60
        start_ts = time.time() - n_ticks
        price = self._price
        for i in range(n_ticks):
            price = synthetic_tick(price, self._rng)
            self._call(self.on_tick, Tick(ts=start_ts + i + 1, price=price))
        self._price = price

    async def _tick_loop(self) -> None:
        from app.market import synthetic_tick

        while not self._closing:
            await asyncio.sleep(0.25)
            self._price = synthetic_tick(self._price, self._rng)
            self._call(self.on_tick, Tick(ts=time.time(), price=self._price))

    async def send_order(self, message: dict) -> None:
        loop = asyncio.get_running_loop()
        self._tasks.append(loop.create_task(self._order_lifecycle(message)))

    async def _order_lifecycle(self, message: dict) -> None:
        payload = message["payload"]
        ref = str(message.get("ref", ""))
        # 1. reply diterima + opened
        await asyncio.sleep(0.15)
        if self._closing:
            return
        bid_uuid = uuid.uuid4().hex
        self.dispatch({
            "event": "phx_reply",
            "payload": {"response": {"uuid": bid_uuid}, "ref": ref},
        })
        self.dispatch({
            "event": "opened",
            "payload": {"uuid": bid_uuid, "ric": payload["ric"], "amount": payload["amount"]},
        })
        # 2. tunggu expire_at lalu settlement acak sesuai payout
        expire_at = float(payload["expire_at"])
        await asyncio.sleep(max(0.0, expire_at - time.time()))
        if self._closing:
            return
        payout = float(self.cfg.payout_pct)
        # EV-netral terhadap payout: p(win) = 100 / (100 + payout); draw 2%.
        r = self._rng.random()
        if r < 0.02:
            result = "draw"
        elif r < 0.02 + 0.98 * (100.0 / (100.0 + payout)):
            result = "win"
        else:
            result = "loss"
        open_rate = self._price
        trend = str(payload["trend"])
        if result == "draw":
            end_rate = open_rate
        elif result == "win":
            end_rate = open_rate + 1.0 if trend == "call" else open_rate - 1.0
        else:
            end_rate = open_rate - 1.0 if trend == "call" else open_rate + 1.0
        self.dispatch({
            "event": "close_deal_batch",
            "payload": {
                "ric": payload["ric"],
                "finished_at": time.time(),
                "end_rate": end_rate,
                "open_rate": open_rate,
            },
        })
        # 3. perubahan saldo sesuai hasil
        stake = float(payload["amount"]) / 100.0
        if result == "win":
            self._balance += stake * payout / 100.0
        elif result == "loss":
            self._balance -= stake
        self.dispatch({
            "event": "balance_changed",
            "payload": {
                "account_type": str(payload["deal_type"]),
                "balance": str(int(self._balance * 100)),
            },
        })

    async def close(self) -> None:
        self._closing = True
        for t in self._tasks:
            t.cancel()
        self._tasks.clear()
        self._set_status("disconnected")


# ---------------------------------------------------------------------------
# Live: WebSocket Phoenix Channels
# ---------------------------------------------------------------------------

class LiveConnection(ConnectionBase):
    """Koneksi live ke Stockity (login + WS + heartbeat + reconnect)."""

    def __init__(self, cfg: AppConfig) -> None:
        super().__init__(cfg)
        self._ws: websocket.WebSocketApp | None = None
        self._ws_thread: threading.Thread | None = None
        self._heartbeat_thread: threading.Thread | None = None
        self._send_lock = threading.Lock()  # ws.send tidak thread-safe
        self._closing = False
        self._reconnect_attempts = 0
        self._raw_logged = 0  # sampel pesan mentah untuk pemetaan run live

    def _ws_send(self, data: str) -> None:
        ws = self._ws
        if ws is None:
            return
        with self._send_lock:
            ws.send(data)

    async def login(self) -> str:
        def _do_login() -> str:
            resp = requests.post(
                login_url(self.cfg.platform),
                headers=login_headers(self.device_id, self.cfg.platform),
                json=login_payload(self.cfg.email, self.cfg.password),
                timeout=15,
            )
            resp.raise_for_status()
            return extract_login_token(resp.json())

        try:
            self.token = await asyncio.to_thread(_do_login)
        except (requests.Timeout, requests.ConnectionError) as exc:
            raise RetryableConnectionError(
                f"login timeout/jaringan: {exc}\n\n"
                + _TIMEOUT_HINT.format(platform=self.cfg.platform)
            ) from exc
        except FatalConnectionError:
            raise
        except Exception as exc:
            raise FatalConnectionError(f"login gagal: {exc}") from exc
        return self.token

    async def connect(self) -> None:
        self.bind_loop(asyncio.get_running_loop())
        self._closing = False
        self._reconnect_attempts = 0
        self._set_status("connecting")
        self._ws_thread = threading.Thread(target=self._ws_supervisor, daemon=True)
        self._ws_thread.start()

    def _ws_supervisor(self) -> None:
        """Loop koneksi + reconnect backoff + jitter, maksimal 10 kali."""
        while not self._closing:
            self._ws = websocket.WebSocketApp(
                ws_url(self.cfg.platform),
                header=[
                    f"{k}: {v}"
                    for k, v in ws_headers(self.device_id, self.token, self.cfg.platform).items()
                ],
                on_open=self._on_ws_open,
                on_message=self._on_ws_message,
                on_error=self._on_ws_error,
                on_close=self._on_ws_close,
                **_proxy_from_env(),  # dukungan proxy (VPN/ISP block workaround)
            )
            self._ws.run_forever()
            if self._closing:
                break
            self.joins_sent = False
            self.balance_received = False
            self._reconnect_attempts += 1
            if self._reconnect_attempts > RECONNECT_MAX:
                self._call(self.on_fatal, "koneksi gagal setelah 10 percobaan reconnect")
                break
            delay = min(60.0, RECONNECT_BASE * (2 ** (self._reconnect_attempts - 1)))
            delay += random.uniform(0.0, 1.0)  # jitter
            self._set_status("reconnecting", f"percobaan {self._reconnect_attempts}")
            time.sleep(delay)

    def _on_ws_open(self, ws: websocket.WebSocketApp) -> None:
        self._reconnect_attempts = 0
        # Join berurutan saat open: connection, bo, account, asset.
        for msg in join_messages():
            self._ws_send(json.dumps(msg))
        self.joins_sent = True
        self._set_status("connected")
        if self._heartbeat_thread is None or not self._heartbeat_thread.is_alive():
            self._heartbeat_thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
            self._heartbeat_thread.start()

    def _heartbeat_loop(self) -> None:
        while not self._closing and self._ws is not None:
            time.sleep(HEARTBEAT_INTERVAL)
            try:
                if self._ws is not None and self._ws.sock and self._ws.sock.connected:
                    for msg in heartbeat_messages(self.ref_counter):
                        self._ws_send(json.dumps(msg))
            except Exception:
                log.exception("heartbeat gagal")

    def _on_ws_message(self, _ws: websocket.WebSocketApp, message: str) -> None:
        try:
            raw = json.loads(message)
        except (ValueError, TypeError):
            log.debug("pesan non-JSON diabaikan")
            return
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict):
                    self.dispatch(item)
        elif isinstance(raw, dict):
            self.dispatch(raw)

    def _on_ws_error(self, _ws: websocket.WebSocketApp, error: Exception) -> None:
        log.warning("ws error: %s", error)

    def _on_ws_close(self, _ws: websocket.WebSocketApp, status_code: int, msg: str) -> None:
        if not self._closing:
            self._set_status("disconnected", f"ws close {status_code}")

    async def send_order(self, message: dict) -> None:
        ws = self._ws
        if ws is None or not ws.sock or not ws.sock.connected:
            raise RetryableConnectionError("ws tidak terhubung")
        try:
            self._ws_send(json.dumps(message))
        except Exception as exc:
            raise RetryableConnectionError(f"gagal kirim order: {exc}") from exc

    async def close(self) -> None:
        self._closing = True
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        self._set_status("disconnected")


def make_connection(cfg: AppConfig) -> ConnectionBase:
    if cfg.mode == "mock":
        return MockConnection(cfg)
    return LiveConnection(cfg)
