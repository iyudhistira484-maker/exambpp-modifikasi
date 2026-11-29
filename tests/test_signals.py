"""Test sinyal: sinyal sintetis, filter RSI/ATR, konfirmasi, mean-reversion."""
import math

import pytest

from app.market import Candle
from app.signals import (
    Signal,
    SignalEngine,
    atr_series,
    bollinger,
    ema_series,
    percentile,
    rsi,
)


def mk_fixed(closes):
    """Candle dengan true-range konstan 4.0 (wick tetap) -> ATR stabil."""
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        mid = (prev + c) / 2.0
        out.append(Candle(start=i * 5, open=prev, high=mid + 2, low=mid - 2, close=c, closed=True))
        prev = c
    return out


def mk_natural(closes):
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        out.append(Candle(
            start=i * 5, open=prev, high=max(prev, c) + 0.05,
            low=min(prev, c) - 0.05, close=c, closed=True,
        ))
        prev = c
    return out


def uptrend_closes():
    closes = []
    for k in range(10):
        b = 0.7 * k
        closes += [b + 0.8, b + 1.6, b + 0.9, b + 0.7]
    closes += [7.8, 8.4]
    return [100 + c for c in closes]


# --- indikator --------------------------------------------------------------

def test_ema_series_known_values():
    vals = [10.0, 12.0, 14.0, 16.0, 18.0]
    ema = ema_series(vals, 3)
    assert ema[0] == 12.0                       # SMA 3 pertama
    assert ema[1] == pytest.approx(14.0)        # 16*0.5 + 12*0.5
    assert ema[2] == pytest.approx(16.0)
    assert len(ema) == 3


def test_rsi_bounds_and_extremes():
    up = [100.0 + i for i in range(20)]
    down = [100.0 - i for i in range(20)]
    assert rsi(up, 14) == 100.0
    assert rsi(down, 14) == 0.0
    mixed = [100, 101, 100, 101, 100, 101, 100, 101, 100, 101, 100, 101, 100, 101, 100, 101]
    v = rsi(mixed, 14)
    assert 0 < v < 100


def test_bollinger_and_percentile():
    vals = [float(i) for i in range(20)]  # 0..19
    mid, up, low = bollinger(vals, 20, 2.0)
    assert mid == pytest.approx(9.5)
    assert up > mid > low
    assert percentile([1.0, 2.0, 3.0, 4.0], 30) == pytest.approx(1.9)
    assert percentile([5.0], 50) == 5.0


def test_atr_series_positive():
    candles = mk_fixed([100.0 + i for i in range(20)])
    vals = atr_series(candles, 14)
    assert all(v == pytest.approx(4.0) for v in vals)


# --- sinyal sintetis --------------------------------------------------------

def test_uptrend_produces_call():
    sig = SignalEngine().evaluate(mk_fixed(uptrend_closes()))
    assert sig.accepted is True
    assert sig.direction == "call"
    assert sig.confidence >= 0.6
    assert "trend call" in sig.reason


def test_downtrend_produces_put():
    closes = [200 - c for c in uptrend_closes()]  # cermin
    sig = SignalEngine().evaluate(mk_fixed(closes))
    assert sig.direction == "put"
    assert sig.confidence >= 0.6


def test_low_volatility_rejected_by_atr():
    closes = []
    for i in range(45):
        amp = 2.0 * (1 - i / 45.0) + 0.02
        closes.append(100 + amp * (1 if i % 2 == 0 else -1))
    sig = SignalEngine().evaluate(mk_natural(closes))
    assert sig.direction is None
    assert "volatilitas rendah" in sig.reason


def test_rsi_overbought_rejects_call():
    sig = SignalEngine().evaluate(mk_fixed([100.0 + i for i in range(30)]))
    assert sig.direction is None
    assert "overbought" in sig.reason


def test_rsi_oversold_rejects_put():
    sig = SignalEngine().evaluate(mk_fixed([100.0 - i for i in range(30)]))
    assert sig.direction is None
    assert "oversold" in sig.reason


def test_insufficient_data_rejected():
    sig = SignalEngine().evaluate(mk_fixed([100.0 + i for i in range(10)]))
    assert sig.direction is None
    assert "insufficient data" in sig.reason


def test_confirmation_two_candles_required():
    closes = [100.0 + i for i in range(29)]
    cands = mk_fixed(closes)
    # candle terakhir melawan arah (down) dengan range lebar agar ATR lolos
    cands.append(Candle(start=200, open=128, high=131, low=126, close=127, closed=True))
    sig = SignalEngine().evaluate(cands)
    assert sig.direction is None
    assert "konfirmasi" in sig.reason


def test_mean_reversion_at_lower_band_is_call():
    closes = [100.0] * 25 + [90.0, 90.5, 91.0]
    sig = SignalEngine().evaluate(mk_natural(closes))
    assert sig.direction == "call"
    assert "band outer call" in sig.reason
    assert sig.confidence > 0.4


def test_signal_dataclass_accepted_flag():
    assert Signal("call", 0.8, "x").accepted is True
    assert Signal(None, 0.0, "ditolak").accepted is False
    assert math.isfinite(SignalEngine().evaluate(mk_fixed(uptrend_closes())).confidence)
