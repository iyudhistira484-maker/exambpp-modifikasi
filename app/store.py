"""Penyimpanan SQLite (SQLAlchemy) + logika profit harian.

Tabel: sessions, trades (termasuk selisih kirim -> expire_at), signals.
Profit harian dihitung sejak 00:00 WIB (UTC+7) menurut jam server.
Data > 90 hari dihapus tiap start.
"""
from __future__ import annotations

import datetime as dt
import time
from pathlib import Path
from typing import Any

from sqlalchemy import Boolean, Float, Integer, String, Text, create_engine, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session as SASession, mapped_column

WIB = dt.timezone(dt.timedelta(hours=7))
PURGE_DAYS = 90


class Base(DeclarativeBase):
    pass


class SessionRow(Base):
    __tablename__ = "sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    started_at: Mapped[float] = mapped_column(Float, default=0.0)
    ended_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="running")
    mode: Mapped[str] = mapped_column(String(16), default="mock")
    start_balance: Mapped[float] = mapped_column(Float, default=0.0)
    end_balance: Mapped[float | None] = mapped_column(Float, nullable=True)
    profit: Mapped[float] = mapped_column(Float, default=0.0)


class TradeRow(Base):
    __tablename__ = "trades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ref: Mapped[str] = mapped_column(String(32), default="")
    uuid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ric: Mapped[str] = mapped_column(String(64), default="")
    wallet_type: Mapped[str] = mapped_column(String(16), default="demo")
    trend: Mapped[str] = mapped_column(String(8), default="")
    stake: Mapped[float] = mapped_column(Float, default=0.0)
    payout_pct: Mapped[float] = mapped_column(Float, default=0.0)
    opened_at: Mapped[float] = mapped_column(Float, default=0.0)
    sent_at: Mapped[float] = mapped_column(Float, default=0.0)
    expire_at: Mapped[float] = mapped_column(Float, default=0.0)
    send_to_expire_ms: Mapped[float] = mapped_column(Float, default=0.0)  # audit
    result: Mapped[str] = mapped_column(String(16), default="pending")
    profit: Mapped[float] = mapped_column(Float, default=0.0)
    open_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    end_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    reason: Mapped[str] = mapped_column(String(255), default="")
    raw: Mapped[str] = mapped_column(Text, default="{}")


class SignalRow(Base):
    __tablename__ = "signals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[float] = mapped_column(Float, default=0.0)
    ric: Mapped[str] = mapped_column(String(64), default="")
    direction: Mapped[str | None] = mapped_column(String(8), nullable=True)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    reason: Mapped[str] = mapped_column(String(255), default="")
    executed: Mapped[bool] = mapped_column(Boolean, default=False)


def wib_midnight_epoch(now: float | None = None) -> float:
    """Epoch detik dari 00:00 WIB hari ini (menurut 'jam server' = now)."""
    ts = now if now is not None else time.time()
    local = dt.datetime.fromtimestamp(ts, tz=WIB)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.timestamp()


class Store:
    """Wrapper akses DB SQLite."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(
            f"sqlite:///{self.db_path}", future=True, connect_args={"check_same_thread": False}
        )
        Base.metadata.create_all(self.engine)
        self._sa = SASession(self.engine, expire_on_commit=False)

    # -- sesi ---------------------------------------------------------------
    def start_session(self, start_balance: float = 0.0, mode: str = "mock") -> int:
        row = SessionRow(
            started_at=time.time(), status="running", mode=mode, start_balance=start_balance
        )
        self._sa.add(row)
        self._sa.commit()
        return int(row.id)

    def end_session(
        self, session_id: int, end_balance: float = 0.0, profit: float = 0.0, status: str = "stopped"
    ) -> None:
        row = self._sa.get(SessionRow, session_id)
        if row is not None:
            row.ended_at = time.time()
            row.end_balance = end_balance
            row.profit = profit
            row.status = status
            self._sa.commit()

    # -- trades -------------------------------------------------------------
    def record_trade(self, **fields: Any) -> int:
        row = TradeRow(**fields)
        self._sa.add(row)
        self._sa.commit()
        return int(row.id)

    def update_trade(self, trade_id: int, **fields: Any) -> None:
        row = self._sa.get(TradeRow, trade_id)
        if row is None:
            return
        for k, v in fields.items():
            setattr(row, k, v)
        self._sa.commit()

    def get_trade(self, trade_id: int) -> TradeRow | None:
        return self._sa.get(TradeRow, trade_id)

    def get_trade_by_uuid(self, uuid: str) -> TradeRow | None:
        return self._sa.execute(
            select(TradeRow).where(TradeRow.uuid == uuid).limit(1)
        ).scalar_one_or_none()

    def open_trades(self) -> list[TradeRow]:
        """Trade yang belum punya hasil final (pending / unknown)."""
        rows = self._sa.execute(select(TradeRow)).scalars().all()
        return [r for r in rows if r.result in ("pending", "unknown")]

    def recent_trades(self, limit: int = 10) -> list[dict[str, Any]]:
        rows = self._sa.execute(
            select(TradeRow).order_by(TradeRow.id.desc()).limit(limit)
        ).scalars().all()
        return [
            {
                "id": r.id,
                "session_id": r.session_id,
                "ref": r.ref,
                "uuid": r.uuid,
                "ric": r.ric,
                "wallet_type": r.wallet_type,
                "trend": r.trend,
                "stake": r.stake,
                "payout_pct": r.payout_pct,
                "sent_at": r.sent_at,
                "expire_at": r.expire_at,
                "send_to_expire_ms": r.send_to_expire_ms,
                "result": r.result,
                "profit": r.profit,
                "open_rate": r.open_rate,
                "end_rate": r.end_rate,
                "reason": r.reason,
            }
            for r in rows
        ]

    def session_trades(self, session_id: int) -> list[TradeRow]:
        return list(
            self._sa.execute(
                select(TradeRow).where(TradeRow.session_id == session_id)
            ).scalars().all()
        )

    # -- profit harian ------------------------------------------------------
    def daily_profit(self, now: float | None = None) -> float:
        cutoff = wib_midnight_epoch(now)
        rows = self._sa.execute(
            select(TradeRow).where(TradeRow.sent_at >= cutoff)
        ).scalars().all()
        return float(sum(r.profit for r in rows))

    # -- signals ------------------------------------------------------------
    def record_signal(
        self,
        ric: str,
        direction: str | None,
        confidence: float,
        reason: str,
        executed: bool = False,
        ts: float | None = None,
    ) -> int:
        row = SignalRow(
            ts=ts if ts is not None else time.time(),
            ric=ric,
            direction=direction,
            confidence=confidence,
            reason=reason,
            executed=executed,
        )
        self._sa.add(row)
        self._sa.commit()
        return int(row.id)

    # -- perawatan ----------------------------------------------------------
    def purge_older_than(self, days: int = PURGE_DAYS, now: float | None = None) -> int:
        """Hapus data lama (> N hari). Dipanggil tiap start."""
        cutoff = (now if now is not None else time.time()) - days * 86400
        n = 0
        for row in self._sa.execute(select(TradeRow)).scalars().all():
            if row.sent_at < cutoff:
                self._sa.delete(row)
                n += 1
        for row in self._sa.execute(select(SignalRow)).scalars().all():
            if row.ts < cutoff:
                self._sa.delete(row)
                n += 1
        for row in self._sa.execute(select(SessionRow)).scalars().all():
            if row.started_at < cutoff:
                self._sa.delete(row)
                n += 1
        self._sa.commit()
        return n

    def close(self) -> None:
        try:
            self._sa.commit()
        finally:
            self._sa.close()
