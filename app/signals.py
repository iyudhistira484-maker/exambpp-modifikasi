"""Sinyal trading - deterministik, dihitung pada candle close.

Aturan:
- EMA 9 vs 21 -> arah tren.
- RSI 14 tolak > 78 (overbought) / < 22 (oversold).
- Bollinger 20/2 -> mean-reversion di band luar.
- Skip bila ATR(14) di bawah persentil 30 dari 100 candle.
- Konfirmasi minimal 2 candle searah.
Keluaran: arah, confidence 0..1, alasan. Semua keputusan (termasuk penolakan)
punya alasan yang bisa dicatat ke log.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import fmean, pstdev
from typing import Sequence

from app.market import Candle

MIN_CANDLES = 25
ATR_PERCENTILE = 30.0
ATR_WINDOW = 100
RSI_OVERBOUGHT = 78.0
RSI_OVERSOLD = 22.0
RSI_HEALTHY_LOW = 30.0
RSI_HEALTHY_HIGH = 70.0


@dataclass
class Signal:
    direction: str | None  # "call" | "put" | None (ditolak)
    confidence: float  # 0..1
    reason: str

    @property
    def accepted(self) -> bool:
        return self.direction is not None


def ema_series(values: Sequence[float], period: int) -> list[float]:
    if period <= 0:
        raise ValueError("period harus > 0")
    vals = list(values)
    if len(vals) < period:
        raise ValueError("data kurang dari period EMA")
    k = 2.0 / (period + 1)
    out = [fmean(vals[:period])]
    for v in vals[period:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def rsi(values: Sequence[float], period: int = 14) -> float:
    vals = list(values)
    if len(vals) < period + 1:
        raise ValueError("data kurang untuk RSI")
    deltas = [vals[i + 1] - vals[i] for i in range(len(vals) - 1)]
    gains = [max(0.0, d) for d in deltas]
    losses = [max(0.0, -d) for d in deltas]
    avg_gain = fmean(gains[:period])
    avg_loss = fmean(losses[:period])
    for i in range(period, len(deltas)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    if avg_gain == 0:
        return 0.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def bollinger(values: Sequence[float], period: int = 20, dev: float = 2.0):
    vals = list(values)
    if len(vals) < period:
        raise ValueError("data kurang untuk Bollinger")
    window = vals[-period:]
    mid = fmean(window)
    sd = pstdev(window)
    return mid, mid + dev * sd, mid - dev * sd


def true_ranges(candles: Sequence[Candle]) -> list[float]:
    trs: list[float] = []
    for i, c in enumerate(candles):
        if i == 0:
            trs.append(c.high - c.low)
        else:
            pc = candles[i - 1].close
            trs.append(max(c.high - c.low, abs(c.high - pc), abs(c.low - pc)))
    return trs


def atr_series(candles: Sequence[Candle], period: int = 14) -> list[float]:
    trs = true_ranges(candles)
    if len(trs) < period:
        raise ValueError("data kurang untuk ATR")
    return [fmean(trs[i - period + 1 : i + 1]) for i in range(period - 1, len(trs))]


def atr(candles: Sequence[Candle], period: int = 14) -> float:
    return atr_series(candles, period)[-1]


def percentile(values: Sequence[float], p: float) -> float:
    vals = sorted(values)
    if not vals:
        raise ValueError("percentile dari data kosong")
    if len(vals) == 1:
        return vals[0]
    idx = (p / 100.0) * (len(vals) - 1)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return vals[lo]
    frac = idx - lo
    return vals[lo] * (1 - frac) + vals[hi] * frac


class SignalEngine:
    """Evaluasi sinyal dari daftar candle close (deterministik)."""

    def __init__(
        self,
        ema_fast: int = 9,
        ema_slow: int = 21,
        rsi_period: int = 14,
        bb_period: int = 20,
        bb_dev: float = 2.0,
        atr_period: int = 14,
    ) -> None:
        self.ema_fast = ema_fast
        self.ema_slow = ema_slow
        self.rsi_period = rsi_period
        self.bb_period = bb_period
        self.bb_dev = bb_dev
        self.atr_period = atr_period

    def evaluate(self, candles: Sequence[Candle]) -> Signal:
        closed = [c for c in candles if c.closed] or list(candles)
        if len(closed) < MIN_CANDLES:
            return Signal(None, 0.0, f"insufficient data: {len(closed)}/{MIN_CANDLES} candle")

        closes = [c.close for c in closed]

        # --- volatilitas: ATR(14) vs persentil 30 dari 100 candle terakhir
        try:
            atr_vals = atr_series(closed, self.atr_period)
            current_atr = atr_vals[-1]
            window = atr_vals[-ATR_WINDOW:]
            p30 = percentile(window, ATR_PERCENTILE)
        except ValueError as exc:
            return Signal(None, 0.0, f"insufficient data: {exc}")
        if current_atr < p30:
            return Signal(
                None, 0.0, f"atr {current_atr:.4f} < p30 {p30:.4f} (volatilitas rendah)"
            )

        # --- indikator utama
        ema_fast = ema_series(closes, self.ema_fast)[-1]
        ema_slow = ema_series(closes, self.ema_slow)[-1]
        rsi14 = rsi(closes, self.rsi_period)
        bb_mid, bb_up, bb_low = bollinger(closes, self.bb_period, self.bb_dev)

        if ema_fast > ema_slow:
            trend_dir = "call"
        elif ema_fast < ema_slow:
            trend_dir = "put"
        else:
            return Signal(None, 0.0, "ema9 == ema21, tren datar")

        last = closed[-1]
        band_dir: str | None = None
        if last.close <= bb_low:
            band_dir = "call"  # mean-reversion dari band bawah
        elif last.close >= bb_up:
            band_dir = "put"  # mean-reversion dari band atas

        direction = band_dir or trend_dir

        # --- konfirmasi minimal 2 candle searah
        c1, c2 = closed[-2], closed[-1]
        if direction == "call":
            ok_conf = (c1.close > c1.open) and (c2.close > c2.open)
        else:
            ok_conf = (c1.close < c1.open) and (c2.close < c2.open)
        if not ok_conf:
            return Signal(None, 0.0, "tidak ada konfirmasi 2 candle searah")

        # --- filter RSI (arah-spesifik):
        # CALL ditolak bila RSI > 78 (overbought), PUT ditolak bila RSI < 22
        # (oversold). Mean-reversion di band bawah tetap boleh CALL saat RSI
        # rendah - itu justru sinyalnya.
        if direction == "call" and rsi14 > RSI_OVERBOUGHT:
            return Signal(None, 0.0, f"rsi {rsi14:.1f} > {RSI_OVERBOUGHT:.0f} (overbought, call ditolak)")
        if direction == "put" and rsi14 < RSI_OVERSOLD:
            return Signal(None, 0.0, f"rsi {rsi14:.1f} < {RSI_OVERSOLD:.0f} (oversold, put ditolak)")

        # --- confidence 0..1
        confidence = 0.4
        confidence += 0.25 if direction == trend_dir else 0.0
        confidence += 0.2 if RSI_HEALTHY_LOW <= rsi14 <= RSI_HEALTHY_HIGH else 0.0
        confidence += 0.15 if band_dir is not None and band_dir == direction else 0.0
        confidence = max(0.0, min(1.0, confidence))

        reason = (
            f"arah {direction} (trend {trend_dir} ema{self.ema_fast}>{self.ema_slow} "
            f"{'bullish' if ema_fast > ema_slow else 'bearish'}; rsi {rsi14:.1f}; "
            f"band {'outer ' + band_dir if band_dir else 'dalam'}; atr {current_atr:.4f})"
        )
        return Signal(direction, round(confidence, 3), reason)
