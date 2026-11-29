"""Data pasar: ring buffer 500 tick, agregasi candle per interval.

- Candle berjalan ditandai (closed=False); sinyal hanya membaca candle close.
- Parser tick live: TODO - event mentah belum terbukti, dipetakan saat run
  pertama mode live (lihat parse_tick_event).
"""
from __future__ import annotations

import logging
import math
import random
import time
from collections import deque
from dataclasses import dataclass, field

log = logging.getLogger("cello.market")

RING_SIZE = 500
CANDLE_HISTORY = 200


@dataclass
class Tick:
    ts: float
    price: float


@dataclass
class Candle:
    start: float  # epoch detik, kelipatan interval
    open: float
    high: float
    low: float
    close: float
    closed: bool = False

    def as_dict(self) -> dict:
        return {
            "start": self.start,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "closed": self.closed,
        }


def interval_start(ts: float, interval: int) -> int:
    return (int(math.floor(ts)) // interval) * interval


class MarketData:
    """Ring buffer tick + candle per interval."""

    def __init__(self, interval_seconds: int = 5) -> None:
        self.interval = int(interval_seconds)
        self.ticks: deque[Tick] = deque(maxlen=RING_SIZE)
        self._closed: deque[Candle] = deque(maxlen=CANDLE_HISTORY)
        self.current: Candle | None = None
        self.total_closed = 0  # jumlah candle close sepanjang sesi

    def add_tick(self, ts: float, price: float) -> None:
        if ts < (self.ticks[-1].ts if self.ticks else 0):
            return  # buang tick yang out-of-order
        self.ticks.append(Tick(ts=ts, price=price))
        start = interval_start(ts, self.interval)
        if self.current is None:
            self.current = Candle(start=start, open=price, high=price, low=price, close=price)
            return
        if start > self.current.start:
            self.current.closed = True
            self._closed.append(self.current)
            self.total_closed += 1
            self.current = Candle(start=start, open=price, high=price, low=price, close=price)
            return
        c = self.current
        c.high = max(c.high, price)
        c.low = min(c.low, price)
        c.close = price

    def closed_candles(self) -> list[Candle]:
        return list(self._closed)

    def chart_candles(self, limit: int = 120) -> list[Candle]:
        """Untuk chart: candle close terakhir + candle berjalan."""
        out = list(self._closed)[-limit:]
        if self.current is not None:
            out.append(self.current)
        return out

    def new_closed_count(self) -> int:
        return len(self._closed)

    def pop_new_closed(self, seen: int) -> tuple[list[Candle], int]:
        """Kembalikan candle close baru sejak counter `seen` dan counter terkini.

        Aman terhadap overflow ring candle (deque maxlen): counter total yang
        dipakai, bukan indeks list.
        """
        new_count = self.total_closed - seen
        if new_count <= 0:
            return [], self.total_closed
        candles = list(self._closed)
        take = min(new_count, len(candles))
        return candles[-take:], self.total_closed

    def last_price(self) -> float | None:
        if self.ticks:
            return self.ticks[-1].price
        return None


# ---------------------------------------------------------------------------
# Parser tick (live) - TODO: belum terbukti, dipetakan dari log run pertama.
# ---------------------------------------------------------------------------

# Nama field harga kandidat yang dicoba, berurutan.
_PRICE_FIELDS = ("price", "last", "last_price", "rate", "close", "lastRate", "close_price")
_EVENT_HINTS = ("tick", "quote", "price", "candle", "rate")


def parse_tick_event(raw: dict) -> Tick | None:
    """Coba ekstrak Tick dari event mentah.

    TODO(live): identifikasi event tick beserta field harganya pada run pertama
    mode live (semua event tak dikenal di-log DEBUG sekali), lalu kunci parser
    ini ke nama event & field yang terbukti.
    """
    if not isinstance(raw, dict):
        return None
    payload = raw.get("payload") if isinstance(raw.get("payload"), dict) else raw
    event = str(raw.get("event", "")).lower()

    price = None
    for f in _PRICE_FIELDS:
        v = payload.get(f)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            price = float(v)
            break
        if isinstance(v, str):
            try:
                price = float(v)
                break
            except ValueError:
                continue
    if price is None:
        return None

    hint_hit = any(h in event for h in _EVENT_HINTS)
    ts = payload.get("timestamp") or payload.get("ts") or payload.get("time")
    if isinstance(ts, (int, float)):
        ts_f = float(ts)
        if ts_f > 1e12:  # milidetik
            ts_f /= 1000.0
    else:
        ts_f = time.time()
    # event tanpa petunjuk tetap diterima bila punya harga yang valid
    if not hint_hit and event and event not in ("", "message"):
        return Tick(ts=ts_f, price=price)  # masih diterima; pemetaan TODO
    return Tick(ts=ts_f, price=price)


# ---------------------------------------------------------------------------
# Sintetis (mock) - random walk
# ---------------------------------------------------------------------------

def synthetic_tick(prev_price: float, rng: random.Random | None = None) -> float:
    """Random walk kecil untuk tick sintetis mode mock."""
    r = rng or random
    step = r.gauss(0.0, 1.0)
    return max(0.01, prev_price + step)


def synthetic_tick_series(
    n: int, start: float = 1000.0, rng: random.Random | None = None
) -> list[float]:
    r = rng or random
    out = [start]
    for _ in range(n - 1):
        out.append(synthetic_tick(out[-1], r))
    return out
