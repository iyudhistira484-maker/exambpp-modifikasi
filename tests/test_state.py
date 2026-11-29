"""Test state machine: rantai transisi, transisi tidak valid, STOPPED."""
import pytest

from app.state import AppState, InvalidTransition, StateMachine


def test_full_chain_idle_armed_in_trade_settle_cooldown_idle():
    sm = StateMachine()
    assert sm.state == AppState.IDLE
    sm.transition(AppState.ARMED)
    sm.transition(AppState.IN_TRADE)
    sm.transition(AppState.SETTLE)
    sm.transition(AppState.COOLDOWN)
    sm.transition(AppState.IDLE)
    assert sm.state == AppState.IDLE
    assert len(sm.history) == 5


def test_invalid_transition_raises():
    sm = StateMachine()
    with pytest.raises(InvalidTransition):
        sm.transition(AppState.IN_TRADE)   # IDLE -> IN_TRADE tidak sah
    with pytest.raises(InvalidTransition):
        sm.transition(AppState.SETTLE)
    assert sm.state == AppState.IDLE  # state tidak berubah

    sm.transition(AppState.STOPPED)
    with pytest.raises(InvalidTransition):
        sm.transition(AppState.ARMED)     # STOPPED -> ARMED tidak sah
    with pytest.raises(InvalidTransition):
        sm.transition(AppState.IN_TRADE)


def test_stopped_reachable_from_every_state():
    for s in AppState:
        sm = StateMachine(s)
        assert sm.can(AppState.STOPPED), f"{s} harus bisa ke STOPPED"
        sm.transition(AppState.STOPPED)
        assert sm.state == AppState.STOPPED


def test_reconciling_flow():
    sm = StateMachine()
    sm.transition(AppState.RECONCILING)
    sm.transition(AppState.ARMED)
    sm.transition(AppState.IN_TRADE)
    sm.transition(AppState.RECONCILING)   # putus saat posisi terbuka
    sm.transition(AppState.IDLE)
    assert sm.state == AppState.IDLE


def test_can_predicate():
    sm = StateMachine()
    assert sm.can(AppState.ARMED) is True
    assert sm.can(AppState.COOLDOWN) is False
