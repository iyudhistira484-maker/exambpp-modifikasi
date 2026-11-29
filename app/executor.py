"""Eksekusi trade + engine pipeline.

- Satu order terbuka pada satu waktu (asyncio.Lock) - tidak ada order dobel
  saat WS putus-pasang.
- Entry hanya dalam jendela entry_offset_ms sebelum expire_at dengan sisa
  waktu >= 1500 ms.
- Simpan ref, tunggu settlement dengan timeout interval + 20 detik.
  Timeout -> UNKNOWN, tanpa retry buta.
- Pipeline: tick -> candle close -> sinyal -> risk -> order.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from app.config import AppConfig
from app.market import Candle
from app.protocol import (
    MIN_REMAINING_MS,
    RefCounter,
    build_order,
    calc_expire_at,
    can_enter,
    is_expiry_complaint,
    remaining_ms,
    settle_result,
)
from app.risk import RiskManager
from app.signals import Signal, SignalEngine
from app.state import AppState, RuntimeContext, StateMachine
from app.store import Store, wib_midnight_epoch

log = logging.getLogger("cello.executor")

SEND_RETRIES = 3
SEND_RETRY_DELAY = 2.0
RECONCILE_TIMEOUT = 15.0


@dataclass
class PendingBid:
    trade_id: int
    ref: str
    ric: str
    trend: str
    stake: float
    payout_pct: float
    expire_at: int
    sent_at: float
    send_to_expire_ms: float
    wallet_type: str = "demo"
    uuid: str | None = None
    status: str = "pending"
    open_rate: float | None = None
    reason: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class Executor:
    """Satu order terbuka pada satu waktu."""

    def __init__(
        self,
        ctx: RuntimeContext,
        store: Store,
        risk: RiskManager,
        cfg: AppConfig,
        connection: Any,
        machine: StateMachine,
        ref_counter: RefCounter | None = None,
    ) -> None:
        self.ctx = ctx
        self.store = store
        self.risk = risk
        self.cfg = cfg
        self.conn = connection
        self.machine = machine
        self.ref_counter = ref_counter or RefCounter()
        self._lock = asyncio.Lock()
        self._pending: PendingBid | None = None
        self._settle_event = asyncio.Event()
        self.expiry_fallback = False  # True -> pakai absolute setelah server komplain

    # -- snapshot untuk dashboard ------------------------------------------
    def bid_snapshot(self) -> dict[str, Any] | None:
        bid = self._pending
        if bid is None:
            return None
        rem = remaining_ms(time.time(), bid.expire_at)
        span = max(1.0, bid.send_to_expire_ms)
        progress = max(0.0, min(1.0, 1.0 - (rem / span)))
        return {
            "ref": bid.ref,
            "uuid": bid.uuid,
            "ric": bid.ric,
            "trend": bid.trend,
            "stake": bid.stake,
            "payout_pct": bid.payout_pct,
            "expire_at": bid.expire_at,
            "remaining_ms": max(0.0, rem),
            "progress": progress,
            "status": bid.status,
        }

    # -- entry --------------------------------------------------------------
    async def try_enter(self, signal: Signal, now: float | None = None) -> PendingBid | None:
        """Kirim order bila semua guard lolos; tunggu settlement penuh."""
        if not signal.accepted or signal.confidence < self.cfg.min_confidence:
            return None
        async with self._lock:
            if self._pending is not None:
                log.info("entry dilewat: masih ada bid terbuka (anti order dobel)")
                return None
            if self.machine.state != AppState.ARMED:
                return None
            if not (self.conn.joins_sent and self.conn.balance_received):
                log.info("entry dilewat: join/balance belum lengkap")
                return None

            balance = float(self.ctx.balances.get(self.cfg.wallet_type, 0.0))
            if balance < self.risk.base_stake:
                self.ctx.fatal("saldo kurang")
                return None
            ok, reason = self.risk.can_trade(balance)
            if not ok:
                log.info("entry ditolak risk: %s", reason)
                return None

            ts = now if now is not None else time.time()
            strategy = "absolute" if self.expiry_fallback else self.cfg.expiry_strategy
            expire_at = calc_expire_at(ts, self.cfg.interval_seconds, strategy)
            if not can_enter(
                ts, expire_at, self.cfg.entry_offset_ms,
                floor_window_ms=self.cfg.interval_seconds * 1000,
            ):
                log.info(
                    "entry dilewat: sisa %.0f ms di luar jendela entry (min %d ms)",
                    remaining_ms(ts, expire_at),
                    MIN_REMAINING_MS,
                )
                return None

            ref = self.ref_counter.next()
            sent_at = time.time()
            stake = self.risk.stake()
            payout = float(self.ctx.payouts.get(self.cfg.asset_ric, self.cfg.payout_pct))
            send_to_expire_ms = (float(expire_at) - sent_at) * 1000.0
            trade_id = self.store.record_trade(
                session_id=self.ctx.session_id,
                ref=ref,
                ric=self.cfg.asset_ric,
                wallet_type=self.cfg.wallet_type,
                trend=signal.direction,
                stake=float(stake),
                payout_pct=payout,
                opened_at=sent_at,
                sent_at=sent_at,
                expire_at=float(expire_at),
                send_to_expire_ms=send_to_expire_ms,
                result="pending",
                reason=signal.reason,
            )
            bid = PendingBid(
                trade_id=trade_id,
                ref=ref,
                ric=self.cfg.asset_ric,
                trend=str(signal.direction),
                stake=float(stake),
                payout_pct=payout,
                expire_at=int(expire_at),
                sent_at=sent_at,
                send_to_expire_ms=send_to_expire_ms,
                wallet_type=self.cfg.wallet_type,
                reason=signal.reason,
            )
            self._pending = bid
            self._settle_event.clear()
            self.machine.transition(AppState.IN_TRADE)
            self.ctx.emit()

            msg = build_order(
                ref=ref,
                ric=bid.ric,
                deal_type=bid.wallet_type,
                amount_rupiah=bid.stake,
                expire_at=bid.expire_at,
                trend=bid.trend,
                created_at_ms=int(sent_at * 1000),
            )
            # Retry maksimal 3 kali jeda 2 detik untuk masalah jaringan.
            # Sebelum tiap percobaan, pastikan sisa waktu masih >= 1500 ms —
            # jangan sampai order nyaris kedaluwarsa saat terkirim.
            sent = False
            last_err: Exception | None = None
            for attempt in range(SEND_RETRIES):
                if remaining_ms(time.time(), bid.expire_at) < MIN_REMAINING_MS:
                    last_err = RuntimeError("sisa waktu < 1500 ms, order dibatalkan")
                    break
                try:
                    await self.conn.send_order(msg)
                    sent = True
                    break
                except Exception as exc:  # noqa: BLE001
                    last_err = exc
                    log.warning("kirim order gagal (try %d): %s", attempt + 1, exc)
                    await asyncio.sleep(SEND_RETRY_DELAY)
            if not sent:
                self.store.update_trade(
                    trade_id, result="unknown", reason=f"gagal kirim: {last_err}"
                )
                self._pending = None
                self._release_state_after_settle()
                self.ctx.emit()
                return None

            self.risk.on_order_sent()
            log.info(
                "order terkirim ref=%s trend=%s stake=%d expire_at=%d selisih=%.0fms",
                ref, bid.trend, stake, bid.expire_at, send_to_expire_ms,
            )

            # Tunggu settlement: timeout = interval + 20 detik.
            try:
                await asyncio.wait_for(
                    self._settle_event.wait(), timeout=self.cfg.interval_seconds + 20
                )
            except asyncio.TimeoutError:
                log.warning("settlement timeout ref=%s -> UNKNOWN", bid.ref)
                self._finalize(bid, "unknown", None, None)
            return bid

    # -- callback dari connection ------------------------------------------
    def on_opened(self, bid_uuid: str, payload: dict) -> None:
        bid = self._pending
        if bid is None:
            return
        bid.uuid = bid_uuid
        bid.status = "open"
        try:
            import json

            self.store.update_trade(bid.trade_id, uuid=bid_uuid, raw=json.dumps(payload, default=str))
        except Exception:
            self.store.update_trade(bid.trade_id, uuid=bid_uuid)
        if self.machine.state == AppState.IN_TRADE:
            self.machine.transition(AppState.SETTLE)
        self.ctx.emit()

    def on_reply(self, parsed: dict) -> None:
        bid = self._pending
        if parsed.get("accepted"):
            if bid is not None and parsed.get("uuid"):
                bid.uuid = str(parsed["uuid"])
                self.store.update_trade(bid.trade_id, uuid=bid.uuid)
            return
        reasons = list(parsed.get("reasons", []))
        if is_expiry_complaint(reasons):
            # Fallback: server menolak expire_at -> pakai absolute.
            log.warning("server komplain expire_at (%s) -> fallback absolute", "; ".join(reasons))
            self.expiry_fallback = True
        if bid is None:
            return
        log.warning("order ditolak ref=%s alasan=%s", bid.ref, "; ".join(reasons))
        self.store.update_trade(
            bid.trade_id, result="rejected", reason="; ".join(reasons)[:250]
        )
        self._pending = None
        self._settle_event.set()  # bangunkan waiter - jangan tunggu timeout penuh
        self._release_state_after_settle()
        self.ctx.emit()

    def on_close(self, parsed: dict) -> None:
        """Settlement dari close_deal_batch."""
        bid = self._pending
        # Cocokkan ke bid yang menunggu: ric sama DAN waktu finish dekat
        # expire_at bid ini (close telat dari bid lama jangan men-settle bid
        # baru - itu salah hitung yang merugikan).
        window_s = self.cfg.interval_seconds * 1.5
        if (
            bid is not None
            and bid.ric == parsed["ric"]
            and abs(parsed["finished_at"] - float(bid.expire_at)) <= window_s
        ):
            result = settle_result(parsed["open_rate"], parsed["end_rate"], bid.trend)
            self._finalize(bid, result, parsed["open_rate"], parsed["end_rate"])
            return
        # Rekonsiliasi: cocokkan ke trade terbuka di DB (pending saja - baris
        # UNKNOWN sudah final, jangan dihitung menang/kalah).
        for row in self.store.open_trades():
            if row.result != "pending":
                continue
            if row.ric != parsed["ric"]:
                continue
            if abs(parsed["finished_at"] - float(row.expire_at)) > window_s:
                continue
            result = settle_result(parsed["open_rate"], parsed["end_rate"], row.trend)
            profit = self._profit(result, float(row.stake), float(row.payout_pct))
            self.store.update_trade(
                row.id,
                result=result,
                profit=profit,
                open_rate=parsed["open_rate"],
                end_rate=parsed["end_rate"],
                reason=(row.reason or "") + " [reconciled]",
            )
            log.info("reconcile: trade %s -> %s", row.id, result)
            return

    # -- internal -----------------------------------------------------------
    @staticmethod
    def _profit(result: str, stake: float, payout_pct: float) -> float:
        if result == "win":
            return stake * payout_pct / 100.0
        if result == "loss":
            return -stake
        return 0.0  # draw / unknown / rejected

    def _finalize(
        self, bid: PendingBid, result: str, open_rate: float | None, end_rate: float | None
    ) -> None:
        profit = self._profit(result, bid.stake, bid.payout_pct)
        self.store.update_trade(
            bid.trade_id,
            result=result,
            profit=profit,
            open_rate=open_rate,
            end_rate=end_rate,
        )
        self.risk.on_result(result, profit, now=time.time())
        self._pending = None
        self._settle_event.set()
        log.info(
            "settlement ref=%s result=%s profit=%.0f (stake %.0f, payout %.1f%%)",
            bid.ref, result, profit, bid.stake, bid.payout_pct,
        )
        self._release_state_after_settle()
        stop = self.risk.check_stop()
        if stop:
            self.ctx.fatal(f"sesi dihentikan: {stop}")
        self.ctx.emit()

    def _release_state_after_settle(self) -> None:
        if self.machine.state == AppState.IN_TRADE:
            self.machine.transition(AppState.SETTLE)
        if self.machine.state == AppState.SETTLE:
            if self.cfg.cooldown_seconds > 0:
                self.machine.transition(AppState.COOLDOWN)
            else:
                self.machine.transition(AppState.IDLE)


# ---------------------------------------------------------------------------
# Rekonsiliasi saat start
# ---------------------------------------------------------------------------

async def reconcile_at_start(ctx: RuntimeContext, store: Store, machine: StateMachine, cfg: AppConfig) -> None:
    """Cari trade terbuka di DB. Bila ada -> RECONCILING, cocokkan ke riwayat
    server (event close). Tidak ditemukan -> UNKNOWN, jangan dihitung
    menang/kalah."""
    open_rows = store.open_trades()
    if not open_rows:
        return
    if machine.state == AppState.IDLE:
        machine.transition(AppState.RECONCILING)
    ctx.emit()
    timeout = RECONCILE_TIMEOUT if cfg.mode == "live" else 0.5
    deadline = time.time() + timeout
    while time.time() < deadline:
        still_open = store.open_trades()
        if not still_open:
            break
        await asyncio.sleep(0.5)
    for row in store.open_trades():
        store.update_trade(row.id, result="unknown", profit=0.0, reason="reconcile: tidak ditemukan di riwayat server")
        log.info("reconcile: trade %s -> UNKNOWN", row.id)
    if machine.state == AppState.RECONCILING:
        machine.transition(AppState.IDLE)
    ctx.emit()


# ---------------------------------------------------------------------------
# Engine pipeline
# ---------------------------------------------------------------------------

class TradeEngine:
    """Loop: ARMED gate -> candle close -> sinyal -> executor."""

    def __init__(
        self,
        ctx: RuntimeContext,
        store: Store,
        risk: RiskManager,
        cfg: AppConfig,
        machine: StateMachine,
        market: Any,
        executor: Executor,
        signal_engine: SignalEngine | None = None,
    ) -> None:
        self.ctx = ctx
        self.store = store
        self.risk = risk
        self.cfg = cfg
        self.machine = machine
        self.market = market
        self.executor = executor
        self.signal_engine = signal_engine or SignalEngine()
        self._seen_closed = 0
        self._day_marker = wib_midnight_epoch()

    async def run(self) -> None:
        log.info("engine mulai (mode=%s, interval=%ds)", self.cfg.mode, self.cfg.interval_seconds)
        while self.ctx.running:
            await asyncio.sleep(0.25)
            if not self.ctx.running:
                break

            # Reset harian: stake, loss, profit, status.
            today = wib_midnight_epoch()
            if today > self._day_marker:
                self._day_marker = today
                balance = float(self.ctx.balances.get(self.cfg.wallet_type, 0.0))
                self.risk.reset_daily(start_balance=balance)
                log.info("reset harian dijalankan")

            # ARMED hanya setelah 4 join terkirim + 1 event balance.
            if self.machine.state == AppState.IDLE:
                if self.executor.conn.joins_sent and self.executor.conn.balance_received:
                    if self.risk.check_stop():
                        self.ctx.fatal(f"sesi dihentikan: {self.risk.stopped_reason}")
                        continue
                    self.machine.transition(AppState.ARMED)
                    self.ctx.emit()

            # Candle close baru -> evaluasi sinyal per candle (pakai prefix
            # sejarah per saat close, bukan list akhir yang sama).
            new_candles, self._seen_closed = self.market.pop_new_closed(self._seen_closed)
            n_new = len(new_candles)
            if n_new:
                all_candles = self.market.closed_candles()
                start = len(all_candles) - n_new
                for i in range(n_new):
                    prefix = all_candles[: start + i + 1]
                    await self._on_candle_close(prefix)

            # Keluar COOLDOWN bila waktunya habis.
            if self.machine.state == AppState.COOLDOWN and not self.risk.in_cooldown():
                self.machine.transition(AppState.IDLE)
                self.ctx.emit()
        log.info("engine berhenti")

    async def _on_candle_close(self, candles: list[Candle]) -> None:
        sig = self.signal_engine.evaluate(candles)
        decision = {
            "ts": time.time(),
            "direction": sig.direction,
            "confidence": sig.confidence,
            "reason": sig.reason,
            "executed": False,
        }
        self.ctx.last_decision = decision
        # Semua keputusan termasuk penolakan masuk log.
        log.info(
            "keputusan sinyal: %s conf=%.2f alasan=%s",
            sig.direction or "REJECT", sig.confidence, sig.reason,
        )
        bid = None
        if (
            sig.accepted
            and sig.confidence >= self.cfg.min_confidence
            and self.machine.state == AppState.ARMED
        ):
            bid = await self.executor.try_enter(sig)
        decision["executed"] = bid is not None
        self.store.record_signal(
            ric=self.cfg.asset_ric,
            direction=sig.direction,
            confidence=sig.confidence,
            reason=sig.reason,
            executed=bid is not None,
        )
        self.ctx.emit()
