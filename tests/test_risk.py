"""Test risiko: martingale stake, guard stop tepat di batas, cooldown."""
import pytest

from app.config import AppConfig
from app.risk import RiskManager, round_stake


def make_risk(**over) -> RiskManager:
    base = dict(
        base_stake=14000, martingale_multiplier=2.0, max_martingale_steps=3,
        cooldown_seconds=0, max_trades_per_session=100,
        daily_stop_loss_pct=10.0, daily_target_profit_pct=20.0,
        max_consecutive_losses=10,
    )
    base.update(over)
    return RiskManager(AppConfig(**base), start_balance=1_000_000)


def test_round_stake_thousand():
    assert round_stake(14000) == 14000
    assert round_stake(18200) == 18000
    assert round_stake(18500) in (18000, 19000)  # banker's rounding
    assert round_stake(500) == 1000
    assert round_stake(0) == 1000
    assert round_stake(28000.7) == 28000


def test_check_stop_not_triggered_without_start_balance():
    """Saldo awal belum terbaca (0) -> jangan langsung dianggap stop loss."""
    r = make_risk()
    r.session_start_balance = 0.0
    assert r.check_stop() is None
    ok, _ = r.can_trade(balance=1_000_000, now=100.0)
    assert ok is True
    # setelah saldo diketahui, guard normal berlaku lagi
    r.session_start_balance = 1_000_000
    r.daily_profit = -100_000
    assert r.check_stop() == "daily stop loss tercapai"


def test_martingale_loss_multiplies_and_rounds():
    r = make_risk(martingale_multiplier=1.3)
    assert r.stake() == 14000
    r.on_result("loss", -14000, now=100.0)
    assert r.stake() == 18000          # 14000*1.3 = 18200 -> bulat 1000
    r.on_result("loss", -18000, now=101.0)
    assert r.stake() == 24000          # 18200*1.3 = 23660 -> 24000


def test_martingale_win_and_draw_reset():
    r = make_risk()
    r.on_result("loss", -14000, now=100.0)
    assert r.stake() == 28000
    r.on_result("win", 12180, now=101.0)
    assert r.stake() == 14000
    r.on_result("loss", -14000, now=102.0)
    r.on_result("draw", 0, now=103.0)
    assert r.stake() == 14000


def test_martingale_max_steps_then_reset():
    r = make_risk(max_martingale_steps=2, martingale_multiplier=2.0)
    r.on_result("loss", -14000, now=100.0)   # step 1
    assert r.stake() == 28000
    r.on_result("loss", -28000, now=101.0)   # step 2
    assert r.stake() == 56000
    r.on_result("loss", -56000, now=102.0)   # step sudah maks -> reset
    assert r.stake() == 14000


def test_reject_stake_above_balance():
    r = make_risk()
    ok, reason = r.can_trade(balance=10000, now=100.0)
    assert ok is False
    assert "stake" in reason or "saldo" in reason
    ok2, _ = r.can_trade(balance=14000, now=100.0)
    assert ok2 is True


def test_daily_stop_loss_exact_boundary():
    r = make_risk()  # start 1jt, limit 10% = 100rb
    r.daily_profit = -99_999
    assert r.check_stop() is None
    r.daily_profit = -100_000        # tepat di batas -> berhenti
    assert r.check_stop() == "daily stop loss tercapai"
    assert r.can_trade(balance=1_000_000, now=200.0)[0] is False


def test_daily_target_profit_exact_boundary():
    r = make_risk()  # target 20% = 200rb
    r.daily_profit = 199_999
    assert r.check_stop() is None
    r.daily_profit = 200_000
    assert r.check_stop() == "target profit harian tercapai"


def test_max_consecutive_losses_stops():
    r = make_risk(max_consecutive_losses=3)
    r.on_result("loss", -14000, now=100.0)
    r.on_result("loss", -14000, now=101.0)
    assert r.check_stop() is None
    r.on_result("loss", -14000, now=102.0)
    assert r.check_stop() == "max_consecutive_losses tercapai"


def test_max_trades_per_session_stops():
    r = make_risk(max_trades_per_session=2)
    r.on_order_sent()
    r.on_order_sent()
    assert r.check_stop() == "max_trades_per_session tercapai"


def test_cooldown_after_settlement():
    r = make_risk(cooldown_seconds=30)
    r.on_result("loss", -14000, now=100.0)
    assert r.in_cooldown(now=110.0) is True
    assert r.cooldown_remaining(now=110.0) == pytest.approx(20.0)
    assert r.in_cooldown(now=130.0) is False
    ok, reason = r.can_trade(balance=1_000_000, now=110.0)
    assert ok is False and "cooldown" in reason
    assert r.can_trade(balance=1_000_000, now=131.0)[0] is True


def test_reset_daily():
    r = make_risk()
    r.on_result("loss", -50_000, now=100.0)
    r.on_order_sent()
    r.reset_daily(start_balance=2_000_000)
    assert r.stake() == 14000
    assert r.daily_profit == 0.0
    assert r.consecutive_losses == 0
    assert r.trades_placed == 0
    assert r.stopped_reason is None
    assert r.session_start_balance == 2_000_000
