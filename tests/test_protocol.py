"""Test protokol: expiry grid, payload order, join, settlement, parser."""
import pytest

from app.protocol import (
    JOIN_SEQUENCE,
    MIN_REMAINING_MS,
    RefCounter,
    auth_headers,
    base_origin,
    build_order,
    calc_expire_at,
    can_enter,
    heartbeat_messages,
    is_expiry_complaint,
    join_messages,
    login_headers,
    parse_balance,
    parse_close_deal_batch,
    parse_opened,
    parse_payout,
    parse_reply,
    remaining_ms,
    settle_result,
)


# --- expiry grid (paling kritis) -------------------------------------------

def test_grid_expire_at_interval_5():
    assert calc_expire_at(100.0, 5, "grid") == 105
    assert calc_expire_at(101.2, 5, "grid") == 105
    assert calc_expire_at(104.999, 5, "grid") == 105
    assert calc_expire_at(103.7, 5, "grid") == 105


def test_grid_expire_at_exact_boundary():
    # detik tepat di batas -> expiry = batas berikutnya (sisa = interval)
    assert calc_expire_at(105, 5, "grid") == 110
    assert calc_expire_at(120, 15, "grid") == 135
    assert calc_expire_at(90, 30, "grid") == 120
    assert calc_expire_at(60, 60, "grid") == 120


def test_grid_expire_at_intervals_15_30_60():
    assert calc_expire_at(101, 15, "grid") == 105   # floor(101/15)*15+15
    assert calc_expire_at(104.9, 15, "grid") == 105
    assert calc_expire_at(44, 30, "grid") == 60
    assert calc_expire_at(89.5, 30, "grid") == 90
    assert calc_expire_at(61, 60, "grid") == 120
    assert calc_expire_at(119, 60, "grid") == 120


def test_grid_always_on_interval_boundary_and_remaining_in_range():
    for interval in (5, 15, 30, 60):
        for frac in (0.0, 0.001, 0.5, 0.999, 1.0):
            now = 1000.0 + interval * frac
            exp = calc_expire_at(now, interval, "grid")
            assert exp % interval == 0, f"expire_at {exp} tidak di batas interval {interval}"
            rem = exp - now
            assert 0 < rem <= interval


def test_absolute_strategy():
    assert calc_expire_at(100.7, 5, "absolute") == 105
    assert calc_expire_at(103.2, 5, "absolute") == 108
    assert calc_expire_at(100.0, 15, "absolute") == 115


# --- jendela entry ----------------------------------------------------------

def test_can_enter_window_min_remaining():
    assert can_enter(103.5, 105, 5000) is True       # sisa 1500 ms persis
    assert can_enter(103.5001, 105, 5000) is False   # sisa 1499.9 ms
    assert can_enter(103.6, 105, 5000) is False      # sisa 1400 ms
    assert MIN_REMAINING_MS == 1500


def test_can_enter_entry_offset_window():
    # di luar entry_offset_ms sebelum expire_at -> tolak
    assert can_enter(99.0, 105, 5000) is False       # sisa 6000 ms > offset
    assert can_enter(100.0, 105, 5000) is True       # sisa 5000 ms = offset
    assert can_enter(102.0, 105, 1000) is False      # sisa 3000 ms > offset 1000
    assert can_enter(104.2, 105, 1000) is False      # sisa 800 ms < 1500 ms
    assert can_enter(103.2, 105, 2000) is True       # sisa 1800 ms di dalam jendela


def test_can_enter_floor_window_for_longer_intervals():
    # interval 15s: saat candle close sisa = 15000 ms. Tanpa floor, jendela
    # entry_offset_ms=5000 membuat entry tidak pernah bisa (trading mati).
    assert can_enter(100.0, 115, 5000) is False
    assert can_enter(100.0, 115, 5000, floor_window_ms=15000) is True
    # floor tidak melonggarkan batas keamanan 1500 ms
    assert can_enter(113.6, 115, 5000, floor_window_ms=15000) is False


# --- order ------------------------------------------------------------------

def test_order_payload_amount_in_cents_and_fields():
    msg = build_order(
        ref="1", ric="Z-CRY/IDX", deal_type="demo", amount_rupiah=14000,
        expire_at=1700000005, trend="call", created_at_ms=1700000000000,
    )
    assert msg["topic"] == "bo"
    assert msg["event"] == "create"
    assert msg["join_ref"] == "9"
    p = msg["payload"]
    assert p["amount"] == 1400000          # rupiah -> sen
    assert p["created_at"] == 1700000000000
    assert p["ric"] == "Z-CRY/IDX"
    assert p["deal_type"] == "demo"
    assert p["expire_at"] == 1700000005
    assert p["option_type"] == "turbo"
    assert p["trend"] == "call"
    assert p["tournament_id"] is None
    assert p["is_state"] is False


def test_order_trend_normalized_and_validated():
    msg = build_order(ref="2", ric="X", deal_type="demo", amount_rupiah=1000,
                      expire_at=1, trend="PUT")
    assert msg["payload"]["trend"] == "put"
    with pytest.raises(ValueError):
        build_order(ref="3", ric="X", deal_type="demo", amount_rupiah=1000,
                    expire_at=1, trend="sideways")


def test_ref_counter_increments_never_empty():
    rc = RefCounter()
    refs = [rc.next() for _ in range(5)]
    assert refs == ["1", "2", "3", "4", "5"]
    assert all(r for r in refs)


def test_join_sequence_order():
    msgs = join_messages()
    assert len(msgs) == 4
    assert [(m["topic"], m["join_ref"]) for m in msgs] == JOIN_SEQUENCE
    assert [m["topic"] for m in msgs] == ["connection", "bo", "account", "asset"]
    for m in msgs:
        assert m["event"] == "phx_join"
        assert m["payload"] == {}
        assert m["ref"] == ""


def test_heartbeat_messages():
    rc = RefCounter()
    hb = heartbeat_messages(rc)
    assert hb[0]["topic"] == "phoenix" and hb[0]["event"] == "heartbeat"
    assert hb[1]["topic"] == "connection" and hb[1]["event"] == "ping"
    assert hb[0]["ref"] and hb[1]["ref"]


# --- settlement -------------------------------------------------------------

def test_settle_result_naik_turun_sama():
    assert settle_result(100, 101, "call") == "win"
    assert settle_result(100, 101, "put") == "loss"
    assert settle_result(100, 99, "put") == "win"
    assert settle_result(100, 99, "call") == "loss"
    assert settle_result(100, 100, "call") == "draw"
    assert settle_result(100, 100, "put") == "draw"


# --- parser -----------------------------------------------------------------

def test_parse_balance_drops_two_digits():
    acc, bal = parse_balance({"account_type": "demo", "balance": "10000000"})
    assert acc == "demo"
    assert bal == 100000.0
    acc2, bal2 = parse_balance({"account_type": "real", "balance": "1400000"})
    assert acc2 == "real"
    assert bal2 == 14000.0


def test_parse_payout_and_opened():
    ric, pct = parse_payout({
        "ric": "Z-CRY/IDX",
        "trading_tools_settings": {"ftt": {"base_payment_rate_standard": 87.5}},
    })
    assert ric == "Z-CRY/IDX" and pct == 87.5
    assert parse_opened({"uuid": "abc-123"}) == "abc-123"


def test_parse_close_deal_batch():
    parsed = parse_close_deal_batch({
        "ric": "Z-CRY/IDX", "finished_at": 1700000010,
        "end_rate": 101.5, "open_rate": 100.5,
    })
    assert parsed["ric"] == "Z-CRY/IDX"
    assert parsed["end_rate"] == 101.5
    assert parsed["open_rate"] == 100.5


def test_parse_reply_accept_reject():
    ok = parse_reply({"response": {"uuid": "u-1"}})
    assert ok["accepted"] is True and ok["uuid"] == "u-1"
    bad = parse_reply({"response": {"reasons": ["invalid expire_at"]}})
    assert bad["accepted"] is False and bad["reasons"] == ["invalid expire_at"]
    assert is_expiry_complaint(["invalid expire_at"]) is True
    assert is_expiry_complaint(["market closed"]) is False


# --- header bug fix ---------------------------------------------------------

def test_headers_origin_not_doubled():
    h = login_headers("dev123", "stockity.id")
    assert h["origin"] == "https://stockity.id"
    assert h["referer"] == "https://stockity.id/"
    assert "https://https://" not in h["origin"]
    assert base_origin("stockity.id") == "https://stockity.id"
    ah = auth_headers("dev123", "TOKEN", "stockity.id")
    assert ah["authorization-token"] == "TOKEN"
    assert "authtoken=TOKEN" in ah["cookie"]
    assert "device_id=dev123" in ah["cookie"]
