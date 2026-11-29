"""Mesin state aplikasi.

IDLE -> ARMED -> IN_TRADE -> SETTLE -> COOLDOWN -> IDLE,
plus RECONCILING dan STOPPED. Transisi tidak valid raise InvalidTransition.
Ada transisi ke STOPPED dari semua state.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class AppState(str, Enum):
    IDLE = "IDLE"
    ARMED = "ARMED"
    IN_TRADE = "IN_TRADE"
    SETTLE = "SETTLE"
    COOLDOWN = "COOLDOWN"
    RECONCILING = "RECONCILING"
    STOPPED = "STOPPED"


class InvalidTransition(Exception):
    """Transisi state tidak sah."""


# Transisi yang diizinkan. STOPPED bisa dicapai dari semua state (ditambahkan
# otomatis di bawah).
_ALLOWED: dict[AppState, set[AppState]] = {
    AppState.IDLE: {AppState.ARMED, AppState.RECONCILING},
    AppState.ARMED: {AppState.IN_TRADE, AppState.IDLE, AppState.RECONCILING},
    AppState.IN_TRADE: {AppState.SETTLE, AppState.RECONCILING},
    AppState.SETTLE: {AppState.COOLDOWN, AppState.IDLE, AppState.RECONCILING},
    AppState.COOLDOWN: {AppState.IDLE},
    AppState.RECONCILING: {AppState.IDLE, AppState.ARMED},
    AppState.STOPPED: {AppState.IDLE},
}
for _s in AppState:
    _ALLOWED[_s].add(AppState.STOPPED)  # transisi ke STOPPED dari semua state


class StateMachine:
    """State machine aplikasi dengan riwayat transisi."""

    def __init__(self, initial: AppState = AppState.IDLE) -> None:
        self._state = initial
        self.history: list[tuple[float, AppState, AppState]] = []

    @property
    def state(self) -> AppState:
        return self._state

    def can(self, to: AppState) -> bool:
        return to in _ALLOWED[self._state]

    def transition(self, to: AppState) -> AppState:
        if not self.can(to):
            raise InvalidTransition(f"{self._state.value} -> {to.value} tidak diizinkan")
        self.history.append((time.time(), self._state, to))
        self._state = to
        return self._state


@dataclass
class RuntimeContext:
    """Wadah referensi runtime yang dipakai api / engine / tray."""

    config: Any
    store: Any
    risk: Any
    machine: StateMachine
    market: Any
    connection: Any = None
    executor: Any = None
    balances: dict[str, float] = field(default_factory=dict)
    payouts: dict[str, float] = field(default_factory=dict)
    session_id: int | None = None
    session_started_at: float | None = None
    running: bool = False
    last_error: str | None = None
    server_status: str = "disconnected"
    last_decision: dict[str, Any] | None = None
    on_notify: Any = None  # fn(reason) - notifikasi tray
    start_fn: Any = None  # async fn() -> dict
    stop_fn: Any = None  # async fn() -> dict
    test_fn: Any = None  # async fn() -> dict
    on_config_change: Any = None  # fn(cfg) - sinkronkan config baru ke app
    _listeners: list = field(default_factory=list)
    _loop: Any = None

    def add_listener(self, fn) -> None:
        self._listeners.append(fn)

    def emit(self) -> None:
        """Kirim snapshot terbaru ke seluruh listener (mis. WebSocket)."""
        snap = self.snapshot()
        for fn in list(self._listeners):
            try:
                fn(snap)
            except Exception:
                pass

    def snapshot(self) -> dict[str, Any]:
        cfg = self.config
        bid = None
        if self.executor is not None:
            bid = self.executor.bid_snapshot()
        profit_today = 0.0
        trades = []
        if self.store is not None:
            try:
                profit_today = self.store.daily_profit()
                trades = [t for t in self.store.recent_trades(10)]
            except Exception:
                pass
        runtime = 0.0
        if self.session_started_at:
            runtime = max(0.0, time.time() - self.session_started_at)
        candles = []
        if self.market is not None:
            try:
                candles = [c.as_dict() for c in self.market.chart_candles(120)]
            except Exception:
                pass
        return {
            "app": "Cello Trading",
            "state": self.machine.state.value,
            "running": self.running,
            "server_status": self.server_status,
            "mode": cfg.mode,
            "wallet_type": cfg.wallet_type,
            "asset_ric": cfg.asset_ric,
            "interval_seconds": cfg.interval_seconds,
            "balance": self.balances.get(cfg.wallet_type, 0.0),
            "payout_pct": self.payouts.get(cfg.asset_ric, cfg.payout_pct),
            "profit_today": profit_today,
            "runtime_seconds": runtime,
            "current_bid": bid,
            "last_error": self.last_error,
            "last_decision": self.last_decision,
            "trades": trades,
            "candles": candles,
            "risk": {
                "stake": self.risk.stake() if self.risk else 0,
                "consecutive_losses": getattr(self.risk, "consecutive_losses", 0),
                "trades_placed": getattr(self.risk, "trades_placed", 0),
                "stop_reason": getattr(self.risk, "stopped_reason", None),
            },
        }

    def fatal(self, reason: str) -> None:
        """Error fatal: STOPPED + notifikasi."""
        self.last_error = reason
        try:
            if self.machine.state != AppState.STOPPED:
                self.machine.transition(AppState.STOPPED)
        except InvalidTransition:
            pass
        self.running = False
        if self.on_notify is not None:
            try:
                self.on_notify(reason)
            except Exception:
                pass
        self.emit()
