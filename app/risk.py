"""Manajemen risiko level stake & sesi.

- Stake = base_stake. Kalah: kali multiplier, bulatkan 1000.
  Menang atau draw: reset. Maksimal max_martingale_steps lalu reset.
- Tolak bila stake > saldo.
- Hentikan sesi bila loss harian, target profit, atau max_consecutive_losses.
- Cooldown setelah settlement.
"""
from __future__ import annotations

import time
from typing import Any

from app.config import AppConfig

STAKE_ROUNDING = 1000


def round_stake(value: float) -> int:
    """Bulatkan stake ke kelipatan 1000 terdekat, minimum 1000."""
    rounded = int(round(value / STAKE_ROUNDING)) * STAKE_ROUNDING
    return max(STAKE_ROUNDING, rounded)


class RiskManager:
    """State risiko satu sesi berjalan."""

    def __init__(self, cfg: AppConfig, start_balance: float = 0.0) -> None:
        self.cfg = cfg
        self.base_stake = int(cfg.base_stake)
        self.multiplier = float(cfg.martingale_multiplier)
        self.max_steps = int(cfg.max_martingale_steps)
        self.cooldown_seconds = float(cfg.cooldown_seconds)
        self.session_start_balance = float(start_balance)

        self.step = 0
        self.consecutive_losses = 0
        self.trades_placed = 0
        self.daily_profit = 0.0
        self.cooldown_until = 0.0
        self.stopped_reason: str | None = None

    # -- stake --------------------------------------------------------------
    def stake(self) -> int:
        """Stake berjalan: base * multiplier^step, dibulatkan 1000."""
        return round_stake(self.base_stake * (self.multiplier ** self.step))

    def on_result(self, result: str, profit: float, now: float | None = None) -> None:
        """Catat hasil settlement: menang/draw reset martingale, kalah naik step."""
        ts = now if now is not None else time.time()
        self.daily_profit += float(profit)
        if result == "loss":
            self.consecutive_losses += 1
            if self.step < self.max_steps:
                self.step += 1
            else:
                self.step = 0  # sudah di step maksimum -> reset
        else:
            # win / draw / unknown tidak menaikkan martingale
            if result in ("win", "draw"):
                self.consecutive_losses = 0
                self.step = 0
        self.cooldown_until = ts + self.cooldown_seconds

    def on_order_sent(self) -> None:
        self.trades_placed += 1

    # -- guard --------------------------------------------------------------
    def in_cooldown(self, now: float | None = None) -> bool:
        ts = now if now is not None else time.time()
        return ts < self.cooldown_until

    def cooldown_remaining(self, now: float | None = None) -> float:
        ts = now if now is not None else time.time()
        return max(0.0, self.cooldown_until - ts)

    def loss_limit(self) -> float:
        return abs(self.session_start_balance) * float(self.cfg.daily_stop_loss_pct) / 100.0

    def profit_target(self) -> float:
        return abs(self.session_start_balance) * float(self.cfg.daily_target_profit_pct) / 100.0

    def check_stop(self) -> str | None:
        """Alasan penghentian sesi, atau None. Berhenti tepat di batas."""
        if self.stopped_reason:
            return self.stopped_reason
        reason = None
        # Guard loss/target hanya bila saldo awal diketahui (> 0). Tanpa ini,
        # limit = 0 dan sesi langsung dianggap stop loss saat saldo belum
        # terbaca (bug fatal saat start live).
        if self.session_start_balance > 0:
            if self.daily_profit <= -self.loss_limit():
                reason = "daily stop loss tercapai"
            elif self.daily_profit >= self.profit_target():
                reason = "target profit harian tercapai"
        if reason is None:
            if self.consecutive_losses >= self.cfg.max_consecutive_losses:
                reason = "max_consecutive_losses tercapai"
            elif self.trades_placed >= self.cfg.max_trades_per_session:
                reason = "max_trades_per_session tercapai"
        if reason:
            self.stopped_reason = reason
        return reason

    def can_trade(self, balance: float, now: float | None = None) -> tuple[bool, str]:
        """(boleh_trade, alasan). Alasan kosong bila boleh."""
        ts = now if now is not None else time.time()
        if self.stopped_reason:
            return False, self.stopped_reason
        stop = self.check_stop()
        if stop:
            return False, stop
        if self.in_cooldown(ts):
            return False, f"cooldown {self.cooldown_remaining(ts):.1f}s"
        if self.stake() > balance:
            return False, f"stake {self.stake()} > saldo {balance}"
        return True, ""

    def reset_daily(self, start_balance: float | None = None) -> None:
        """Reset harian: stake, loss, profit, status."""
        self.step = 0
        self.consecutive_losses = 0
        self.trades_placed = 0
        self.daily_profit = 0.0
        self.cooldown_until = 0.0
        self.stopped_reason = None
        if start_balance is not None:
            self.session_start_balance = float(start_balance)

    def snapshot(self) -> dict[str, Any]:
        return {
            "stake": self.stake(),
            "step": self.step,
            "consecutive_losses": self.consecutive_losses,
            "trades_placed": self.trades_placed,
            "daily_profit": self.daily_profit,
            "stopped_reason": self.stopped_reason,
            "cooldown_remaining": self.cooldown_remaining(),
        }
