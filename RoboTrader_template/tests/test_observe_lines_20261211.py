"""관측 줄 3묶음 — 로그만 더하고 매매 동작은 그대로 (2026-12-11 사장님 「관측 줄만 먼저」).

근거: `scratchpad/eod_20261210/VERIFY_window_safety2.md` §4·§6 (조회 실패 틱의 판정 가격 나이 ·
시장가 매도 지연의 봇 몫 · 11-06 002320 «매도거부» 6건 미감지).

검증 축:
  ⓐ 세 묶음 줄이 조건대로 찍힌다 — [관측-가격나이] · [관측-체결시각] · [관측-주문거부]
  ⓑ 동작 불변 — 가격 조회 성공 / 실패 → 폴백 / 한 번도 성공 못 함 / 가격 0 응답 에서 매도 판정
     (신호 유무·사유·수량)과 가격 조회·주문 경로의 호출 순서·인자가 «수정 전 코드(f72fea6)가 낸 값»
     (GOLDEN_*)과 같고, 관측 on · off · 관측 코드 예외 세 경우가 서로 같다.
  ⓒ 관측 코드가 예외를 던져도 판정·주문·체결 처리는 그대로 간다(WARNING 은 객체당 1줄).
  ⓓ 킬 스위치 OBSERVE_LINES=off 면 새 줄 0.
KIS·DB·텔레그램 호출 0 — 브로커·엔진·수집기는 전부 가짜다.
"""
import asyncio
import contextlib
import random
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

import core.observe_lines as ol
import core.orders.order_base as ob_mod
import core.orders.order_monitor as om_mod
import core.trading.position_monitor as pm_mod
from core.models import (OHLCVData, Order, OrderStatus, OrderType, Position, Stock, StockState,
                         TradingStock)
from core.order_manager import OrderManager
from core.trading.position_monitor import PositionMonitor

KST = timezone(timedelta(hours=9))
PM_NOW = datetime(2026, 12, 11, 10, 0, 0, tzinfo=KST)        # 09:00~09:05 손절 유예 밖
OM_ORDERED = datetime(2026, 12, 11, 9, 1, 52, tzinfo=KST)    # 12-09 041460 꼴: 09:01:52 주문
OM_NOW = datetime(2026, 12, 11, 9, 4, 18, tzinfo=KST)        # → 09:04:18 확정(146초)

CODE = "005930"
QTY = 25
AVG = 100_000.0
COLLECTOR_AGE_SEC = 40
ODNO = "0004483900"
OBS = "[관측"


class CapLogger:
    """로그 줄을 (수준, 문자열) 로 모은다."""

    def __init__(self):
        self.lines = []

    def _add(self, level, msg, *args, **kwargs):
        self.lines.append((level, str(msg)))

    def debug(self, msg, *a, **k):
        self._add("DEBUG", msg)

    def info(self, msg, *a, **k):
        self._add("INFO", msg)

    def warning(self, msg, *a, **k):
        self._add("WARNING", msg)

    def error(self, msg, *a, **k):
        self._add("ERROR", msg)

    def critical(self, msg, *a, **k):
        self._add("CRITICAL", msg)


def obs_lines(logs, prefix=OBS):
    return [m for _, m in logs if m.startswith(prefix)]


def non_obs_logs(logs):
    return [(lv, m) for lv, m in logs if not m.startswith(OBS)]


# ---------------------------------------------------------------------------
# 하네스 — 같은 하네스를 수정 전 코드(f72fea6)에도 물려 GOLDEN 을 뽑았다(scratchpad 1회 스크립트).
# ---------------------------------------------------------------------------

# 시나리오: (1단 API 동작, API 가격, 수집기 마지막 값)
PM_SCENARIOS = {
    "api_ok_stop": ("price", 89_000.0, None),      # 가격 조회 성공 → 손절
    "api_ok_hold": ("price", 95_000.0, None),      # 가격 조회 성공 → 신호 없음
    "fallback_stop": ("none", None, 89_000.0),     # 실패 → 폴백(수집기 마지막 값) → 손절
    "fallback_hold": ("raise", None, 95_000.0),    # 예외 → 폴백 → 신호 없음
    "never": ("none", None, 0.0),                  # 한 번도 성공 못 함 → 판정 건너뜀
    "zero": ("price", 0.0, 95_000.0),              # 가격 0 응답 → 폴백 없이 판정 건너뜀
}


def _collector_stock(last_price, ts):
    s = Stock(code=CODE, name="테스트")
    if last_price > 0:
        s.add_ohlcv(OHLCVData(timestamp=ts, stock_code=CODE, open_price=last_price,
                              high_price=last_price, low_price=last_price, close_price=last_price, volume=0))
    return s


async def run_pm_scenario(monitor_cls, scenario, paper=False, now_modules=(pm_mod,)):
    kind, api_price, col_price = PM_SCENARIOS[scenario]
    calls = []

    class Intraday:
        def get_current_price_for_sell(self, code):
            calls.append(("get_current_price_for_sell", code))
            if kind == "raise":
                raise RuntimeError("EGW00300")
            if kind == "none":
                return None
            return {"stock_code": code, "current_price": api_price}

        def get_cached_current_price(self, code):
            calls.append(("get_cached_current_price", code))
            return None

    class Collector:
        def get_stock(self, code):
            calls.append(("data_collector.get_stock", code))
            if col_price is None:
                return None
            return _collector_stock(col_price, PM_NOW - timedelta(seconds=COLLECTOR_AGE_SEC))

    class Engine:
        config = SimpleNamespace()   # paper_trading 값 없음 → [기업행위 의심] 훅 무동작(DB 0)
        virtual_trading = None

        async def execute_real_sell(self, ts, reason):
            calls.append(("execute_real_sell", ts.stock_code, ts.position.quantity, reason))
            return True

        async def execute_virtual_sell(self, ts, price, reason):
            calls.append(("execute_virtual_sell", ts.stock_code, ts.position.quantity, float(price), reason))
            return True

    ts = TradingStock(stock_code=CODE, stock_name="테스트", state=StockState.POSITIONED, selected_time=PM_NOW)
    ts.position = Position(stock_code=CODE, quantity=QTY, avg_price=AVG)
    ts.stop_loss_rate = 0.10
    ts.target_profit_rate = 0.10
    ts.owner_strategy = SimpleNamespace(name="DT", max_holding_days=None)
    sm = SimpleNamespace(stocks_by_state={StockState.POSITIONED: {(CODE, "dt"): ts}})

    mon = monitor_cls(sm, Mock(), Intraday(), Collector())
    mon.logger = CapLogger()
    mon._paper_trading = paper
    mon.decision_engine = Engine()
    with contextlib.ExitStack() as stack:
        for mod in now_modules:
            stack.enter_context(patch.object(mod, "now_kst", lambda: PM_NOW))
        await mon._check_positioned_stocks_for_sell()
    return {
        "calls": calls,
        "is_selling": ts.is_selling,
        "sell_fail_counts": dict(mon._sell_fail_counts),
        "logs": mon.logger.lines,
    }


def _om_row(kind, side):
    base = {"odno": ODNO, "ord_qty": str(QTY), "ord_tmd": "090152",
            "sll_buy_dvsn_cd": "01" if side == "sell" else "02"}
    if kind == "pending":       # 8036R 정정취소가능 목록 행
        return {**base, "tot_ccld_qty": "0", "psbl_qty": str(QTY), "_status": "pending"}
    if kind == "rejected":      # 0081R 원본 11-06 002320 꼴(체결 0 · 잔여 0 · 거부 25 · cncl_yn 빈칸)
        row = {**base, "tot_ccld_qty": "0", "rmn_qty": "0", "rjct_qty": str(QTY),
               "cncl_yn": "", "cncl_cfrm_qty": "0", "_status": "executed"}
        if side == "sell":
            row["sll_buy_dvsn_cd_name"] = "매도거부"   # 원본 값 그대로(매수 쪽 이름은 원본에 없어 넣지 않음)
        return row
    if kind == "filled":        # 0081R 전량 체결 행
        return {**base, "tot_ccld_qty": str(QTY), "rmn_qty": "0", "rjct_qty": "0", "cncl_yn": "",
                "avg_prvs": "10000", "_status": "executed"}
    if kind == "unknown":       # broker.get_order_status «두 목록 어디에도 없음»
        return {"odno": ODNO, "_status": "unknown", "status_unknown": True, "cncl_yn": "N"}
    if kind == "fail":          # 조회 실패
        return None
    raise ValueError(kind)


# 시나리오: (매수/매도, 조회마다 돌려줄 행, 조회 시각)
OM_SCENARIOS = {
    "sell_rejected_x2": ("sell", ["rejected", "rejected"], ["09:02:00", "09:02:03"]),
    "sell_pending_then_filled": ("sell", ["pending", "pending", "filled"], ["09:02:00", "09:04:09", "09:04:18"]),
    "buy_unknown_then_filled": ("buy", ["unknown", "filled"], ["09:02:00", "09:04:18"]),
    "buy_rejected": ("buy", ["rejected"], ["09:02:00"]),
    "sell_query_fail_then_filled": ("sell", ["fail", "filled"], ["09:03:00", "09:04:18"]),
}


def _at(hms):
    h, m, s = (int(x) for x in hms.split(":"))
    return OM_NOW.replace(hour=h, minute=m, second=s)


class _Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class FakeBroker:
    def __init__(self, rows, times, clock=None):
        self.rows, self.times, self.clock, self.calls = list(rows), list(times), clock, []

    def get_order_status(self, order_id):
        i = len(self.calls)
        self.calls.append(order_id)
        if self.clock is not None:
            self.clock.t = _at(self.times[i])
        return self.rows[i]


async def run_om_scenario(om_cls, scenario, now_modules=(om_mod, ob_mod), clock=None):
    side, kinds, times = OM_SCENARIOS[scenario]
    rows = [_om_row(k, side) for k in kinds]
    broker = FakeBroker(rows, times, clock)
    config = Mock()
    config.paper_trading = False
    om = om_cls(config=config, broker=broker, telegram_integration=None, db_manager=None)
    om.logger = CapLogger()
    om.fund_manager = Mock()
    tm_cb = AsyncMock()
    om.trading_manager = SimpleNamespace(on_order_filled=tm_cb)
    tg = SimpleNamespace(notify_order_filled=AsyncMock(), notify_system_status=AsyncMock())
    om.telegram = tg
    db_saves = []

    async def _save(order, price):
        db_saves.append((order.order_id, order.order_type.value, float(price)))

    om._save_real_trade_to_db = _save
    order = Order(order_id=ODNO, stock_code="002320" if side == "sell" else "041460",
                  order_type=OrderType.SELL if side == "sell" else OrderType.BUY,
                  price=0.0 if side == "sell" else 10_000.0, quantity=QTY, timestamp=OM_ORDERED,
                  status=OrderStatus.PENDING, remaining_quantity=QTY)
    om.pending_orders[ODNO] = order
    om.order_timeouts[ODNO] = OM_ORDERED + timedelta(seconds=180)
    rets = []
    try:
        with contextlib.ExitStack() as stack:
            for mod in now_modules:
                stack.enter_context(patch.object(mod, "now_kst", lambda: OM_NOW))
            for _ in rows:
                rets.append(await om._check_order_status(ODNO))
    finally:
        om.cleanup()
    return {
        "returns": rets,
        "status": order.status.value,
        "filled_quantity": order.filled_quantity,
        "remaining_quantity": order.remaining_quantity,
        "filled_price": order.filled_price,
        "pending": ODNO in om.pending_orders,
        "completed": [o.order_id for o in om.completed_orders],
        "fund_calls": [(c[0], tuple(c[1]), tuple(sorted(c[2].items()))) for c in om.fund_manager.method_calls],
        "db_saves": db_saves,
        "fill_callbacks": len(tm_cb.await_args_list),
        "telegram_filled": [(a.args, tuple(sorted(a.kwargs.items()))) for a in tg.notify_order_filled.await_args_list],
        "broker_calls": len(broker.calls),
        "logs": om.logger.lines,
    }


def _behavior(result):
    """비교용 — 관측 줄([관측…])만 빼고 전부(호출·상태·기존 로그 줄)."""
    out = dict(result)
    out["logs"] = non_obs_logs(result["logs"])
    return out


# 수정 전 코드(f72fea6 의 position_monitor.py · order_monitor.py 를 `git show` 로 따로 적재)로 같은 하네스를
# 돌린 결과(2026-12-11 1회 대조 · 스크립트 전문 = 작업 보고 TEST_RESULT.md 부록). 판정·호출이 바뀌면 여기가 깨진다.
_STOP_REASON = "손절 실행 (-11.00% <= -10.00%)"
GOLDEN_PM_CALLS = {
    ("api_ok_stop", False): [("get_current_price_for_sell", CODE), ("execute_real_sell", CODE, QTY, _STOP_REASON)],
    ("api_ok_hold", False): [("get_current_price_for_sell", CODE)],
    ("fallback_stop", False): [("get_current_price_for_sell", CODE), ("get_cached_current_price", CODE),
                               ("data_collector.get_stock", CODE), ("execute_real_sell", CODE, QTY, _STOP_REASON)],
    ("fallback_hold", False): [("get_current_price_for_sell", CODE), ("get_cached_current_price", CODE),
                               ("data_collector.get_stock", CODE)],
    ("never", False): [("get_current_price_for_sell", CODE), ("get_cached_current_price", CODE),
                       ("data_collector.get_stock", CODE)],
    ("zero", False): [("get_current_price_for_sell", CODE)],
    ("api_ok_stop", True): [("get_current_price_for_sell", CODE),
                            ("execute_virtual_sell", CODE, QTY, 89_000.0, _STOP_REASON)],
    ("fallback_stop", True): [("get_current_price_for_sell", CODE), ("get_cached_current_price", CODE),
                              ("data_collector.get_stock", CODE),
                              ("execute_virtual_sell", CODE, QTY, 89_000.0, _STOP_REASON)],
}
GOLDEN_OM = {
    # scenario: (조회별 반환, 상태, 체결수량, 잔여수량, 미체결 남음, fund 호출 이름, DB 저장 수, 콜백 수)
    "sell_rejected_x2": ([True, True], "pending", 0, 0, True, [], 0, 0),
    "sell_pending_then_filled": ([True, True, True], "filled", QTY, 0, False,
                                 ["release_investment", "adjust_pnl"], 1, 1),
    "buy_unknown_then_filled": ([True, True], "filled", QTY, 0, False, ["confirm_order", "add_position"], 1, 1),
    "buy_rejected": ([True], "pending", 0, 0, True, [], 0, 0),
    "sell_query_fail_then_filled": ([False, True], "filled", QTY, 0, False,
                                    ["release_investment", "adjust_pnl"], 1, 1),
}


@pytest.fixture(autouse=True)
def _observe_on(monkeypatch):
    monkeypatch.delenv(ol.KILL_SWITCH_ENV, raising=False)


def _raise(*_a, **_k):
    raise RuntimeError("관측 고장")


def _apply_mode(monkeypatch, mode):
    if mode == "off":
        monkeypatch.setenv(ol.KILL_SWITCH_ENV, "off")
    elif mode == "raise_enabled":         # 관측 진입 첫 줄에서 예외
        monkeypatch.setattr(ol, "is_enabled", _raise)
    elif mode == "raise_late":            # 메모·줄 만들기 도중 예외
        for name in ("wall_now", "price_age_line", "quiet_tick_trigger", "rejection_line", "fill_timing_line"):
            monkeypatch.setattr(ol, name, _raise)
    elif mode == "raise_throttle":        # (2차) 줄임 상태 코드에서 예외
        monkeypatch.setattr(ol.QuietTickThrottle, "lines", _raise)
    else:
        assert mode == "on"


MODES = ["on", "off", "raise_enabled", "raise_late", "raise_throttle"]


# ---------------------------------------------------------------------------
# ⓑ 동작 불변 (+ ⓒ 예외 · ⓓ 킬 스위치 를 같은 표로)
# ---------------------------------------------------------------------------

class TestPositionMonitorBehaviorUnchanged:
    @pytest.mark.parametrize("scenario, paper", sorted(GOLDEN_PM_CALLS))
    async def test_calls_equal_pre_change_golden_in_every_mode(self, monkeypatch, scenario, paper):
        results = {}
        for mode in MODES:
            with monkeypatch.context() as mp:
                _apply_mode(mp, mode)
                results[mode] = await run_pm_scenario(PositionMonitor, scenario, paper=paper)
            assert results[mode]["calls"] == GOLDEN_PM_CALLS[(scenario, paper)], mode
        base = _behavior(results["off"])
        for mode in MODES:
            assert _behavior(results[mode]) == base, mode   # 기존 로그 줄·상태까지 같다
        # ⓓ 꺼짐 = 새 줄 0 · ⓒ 예외 = 기록 실패 WARNING 은 객체당 1줄 이하
        assert obs_lines(results["off"]["logs"]) == []
        for mode in ("raise_enabled", "raise_late"):
            fails = [m for m in obs_lines(results[mode]["logs"]) if m.startswith("[관측] 기록 실패")]
            assert len(fails) <= 1, (mode, fails)


class TestOrderMonitorBehaviorUnchanged:
    @pytest.mark.parametrize("scenario", sorted(GOLDEN_OM))
    async def test_outcomes_equal_pre_change_golden_in_every_mode(self, monkeypatch, scenario):
        results = {}
        for mode in MODES:
            with monkeypatch.context() as mp:
                _apply_mode(mp, mode)
                results[mode] = await run_om_scenario(OrderManager, scenario)
        rets, status, filled, remaining, pending, fund, n_db, n_cb = GOLDEN_OM[scenario]
        base = _behavior(results["off"])
        for mode in MODES:
            r = results[mode]
            assert r["returns"] == rets, mode
            assert (r["status"], r["filled_quantity"], r["remaining_quantity"], r["pending"]) == \
                (status, filled, remaining, pending), mode
            assert [c[0] for c in r["fund_calls"]] == fund, mode
            assert (len(r["db_saves"]), r["fill_callbacks"]) == (n_db, n_cb), mode
            assert _behavior(r) == base, mode
        assert obs_lines(results["off"]["logs"]) == []
        for mode in ("raise_enabled", "raise_late"):
            fails = [m for m in obs_lines(results[mode]["logs"]) if m.startswith("[관측] 기록 실패")]
            assert len(fails) <= 1, (mode, fails)


# ---------------------------------------------------------------------------
# ⓐ [관측-가격나이]
# ---------------------------------------------------------------------------

@pytest.fixture
def fixed_wall(monkeypatch):
    monkeypatch.setattr(ol, "wall_now", lambda: PM_NOW)


class TestPriceAgeLines:
    async def test_signal_tick_api_one_line_next_to_signal(self, fixed_wall):
        r = await run_pm_scenario(PositionMonitor, "api_ok_stop")
        lines = obs_lines(r["logs"])
        assert len(lines) == 1
        line = lines[0]
        assert line.startswith(f"{ol.PREFIX_PRICE_AGE} {CODE} 계기=신호 출처=api 가격=89,000 ")
        assert "api=ok" in line and f"사유={_STOP_REASON}" in line
        msgs = [m for _, m in r["logs"]]
        i = msgs.index(line)
        assert "손절 신호:" in msgs[i - 1]          # 신호 줄 바로 뒤

    async def test_signal_tick_with_fallback_logs_once_with_age(self, fixed_wall):
        r = await run_pm_scenario(PositionMonitor, "fallback_stop")
        lines = obs_lines(r["logs"])
        assert len(lines) == 1                     # 신호 줄만 — 신호 없는 틱 줄과 겹치지 않는다
        assert f"계기=신호 출처=data_collector 가격=89,000 나이={COLLECTOR_AGE_SEC}.0s 수신=09:59:20" in lines[0]
        assert "api=none" in lines[0]

    async def test_quiet_tick_api_ok_no_line(self, fixed_wall):
        r = await run_pm_scenario(PositionMonitor, "api_ok_hold")
        assert obs_lines(r["logs"]) == []

    async def test_quiet_tick_fallback_line(self, fixed_wall):
        r = await run_pm_scenario(PositionMonitor, "fallback_hold")
        lines = obs_lines(r["logs"])
        assert len(lines) == 1
        assert lines[0].startswith(
            f"{ol.PREFIX_PRICE_AGE} {CODE} 계기=폴백 출처=data_collector 가격=95,000 "
            f"나이={COLLECTOR_AGE_SEC}.0s 수신=09:59:20 ")
        assert lines[0].endswith("api=error")

    async def test_quiet_tick_never_succeeded(self, fixed_wall):
        r = await run_pm_scenario(PositionMonitor, "never")
        lines = obs_lines(r["logs"])
        assert len(lines) == 1
        assert lines[0].startswith(f"{ol.PREFIX_PRICE_AGE} {CODE} 계기=건너뜀 출처=none 가격=- 나이=- 수신=- api소요=")
        assert lines[0].endswith("api=none")

    async def test_quiet_tick_zero_price(self, fixed_wall):
        r = await run_pm_scenario(PositionMonitor, "zero")
        lines = obs_lines(r["logs"])
        assert len(lines) == 1
        assert f"{CODE} 계기=건너뜀 출처=api 가격=0 " in lines[0] and lines[0].endswith("api=ok")

    async def test_paper_signal_line(self, fixed_wall):
        r = await run_pm_scenario(PositionMonitor, "fallback_stop", paper=True)
        lines = obs_lines(r["logs"])
        assert len(lines) == 1 and "계기=신호 출처=data_collector" in lines[0]

    async def test_stale_note_from_earlier_tick_is_not_reused(self, fixed_wall):
        mon = PositionMonitor(Mock(), Mock(), Mock(), Mock())
        mon.logger = CapLogger()
        mon._observe_note_price(CODE, 95_000.0, ol.SOURCE_COLLECTOR, "none", 0.01, None)
        ts = SimpleNamespace(stock_code=CODE)
        mon._observe_price_quiet_tick(ts, ol.mono_now() + 100.0)   # 메모가 이 틱 시작 «전» 것
        assert obs_lines(mon.logger.lines) == []
        mon._observe_price_quiet_tick(ts, ol.mono_now() - 100.0)
        assert len(obs_lines(mon.logger.lines)) == 1

    def test_quiet_tick_trigger_threshold_is_log_only(self):
        assert ol.quiet_tick_trigger(ol.SOURCE_API, 100.0, 1.0) is None
        assert ol.quiet_tick_trigger(ol.SOURCE_API, 100.0, ol.PRICE_AGE_LOG_THRESHOLD_SEC) is None
        assert ol.quiet_tick_trigger(ol.SOURCE_API, 100.0, ol.PRICE_AGE_LOG_THRESHOLD_SEC + 0.1) == "나이초과"
        assert ol.quiet_tick_trigger(ol.SOURCE_COLLECTOR, 100.0, 0.5) == "폴백"
        assert ol.quiet_tick_trigger(ol.SOURCE_CACHE, 100.0, 0.5) == "폴백"
        assert ol.quiet_tick_trigger(ol.SOURCE_API, 0.0, 0.0) == "건너뜀"
        assert ol.quiet_tick_trigger(ol.SOURCE_NONE, None, None) == "건너뜀"

    async def test_signal_line_when_no_note(self):
        """메모 없이 _execute_sell 이 불려도(직접 호출) 줄은 찍히고 매도는 그대로."""
        mon = PositionMonitor(Mock(), Mock(), Mock(), Mock())
        mon.logger = CapLogger()
        mon._paper_trading = False
        mon.decision_engine = SimpleNamespace(execute_real_sell=AsyncMock(return_value=True))
        ts = TradingStock(stock_code=CODE, stock_name="t", state=StockState.POSITIONED, selected_time=PM_NOW)
        ts.position = Position(stock_code=CODE, quantity=QTY, avg_price=AVG)
        await mon._execute_sell(ts, 89_000.0, "손절")
        mon.decision_engine.execute_real_sell.assert_awaited_once_with(ts, "손절")
        lines = obs_lines(mon.logger.lines)
        assert len(lines) == 1 and "계기=신호 출처=기록없음" in lines[0]


# ---------------------------------------------------------------------------
# ⓐ [관측-주문거부] · [관측-체결시각]
# ---------------------------------------------------------------------------

class TestOrderLines:
    async def test_rejected_sell_one_warning_per_order(self, monkeypatch):
        clock = _Clock(OM_NOW)
        monkeypatch.setattr(ol, "wall_now", clock)
        r = await run_om_scenario(OrderManager, "sell_rejected_x2", clock=clock)
        warns = [m for lv, m in r["logs"] if lv == "WARNING" and m.startswith(ol.PREFIX_REJECT)]
        assert warns == [
            f"{ol.PREFIX_REJECT} 002320 주문={ODNO} 구분=매도 주문수량=25 거부수량=25 체결수량=0 잔여수량=0 "
            f"KIS구분명=매도거부 KIS주문시각=09:01:52 경과=8.0s 타임아웃까지=172.0s "
            f"조회목록=executed 이후동작=변경없음(타임아웃까지 대기)"
        ]
        assert r["pending"] is True and r["status"] == "pending"   # 그 뒤 동작 = 그대로 대기

    async def test_rejected_buy_line(self, monkeypatch):
        clock = _Clock(OM_NOW)
        monkeypatch.setattr(ol, "wall_now", clock)
        r = await run_om_scenario(OrderManager, "buy_rejected", clock=clock)
        warns = obs_lines(r["logs"], ol.PREFIX_REJECT)
        assert len(warns) == 1
        assert "041460 주문=0004483900 구분=매수 주문수량=25 거부수량=25" in warns[0]
        assert "KIS구분명=-" in warns[0]

    async def test_no_rejection_line_when_rjct_zero_or_absent(self):
        for scenario in ("sell_pending_then_filled", "buy_unknown_then_filled", "sell_query_fail_then_filled"):
            r = await run_om_scenario(OrderManager, scenario)
            assert obs_lines(r["logs"], ol.PREFIX_REJECT) == [], scenario

    async def test_fill_timing_line_with_last_unfilled_check(self, monkeypatch):
        clock = _Clock(OM_NOW)
        monkeypatch.setattr(ol, "wall_now", clock)
        r = await run_om_scenario(OrderManager, "sell_pending_then_filled", clock=clock)
        msgs = [m for _, m in r["logs"]]
        lines = obs_lines(r["logs"], ol.PREFIX_FILL_TIME)
        assert lines == [
            f"{ol.PREFIX_FILL_TIME} 002320 주문={ODNO} 구분=매도 KIS주문시각=09:01:52 봇주문=09:01:52 "
            f"직전미체결확인=09:04:09 봇확정=09:04:18 주문→확정=146.0s KIS주문→확정=146.0s 직전미체결→확정=9.0s"
        ]
        assert msgs[msgs.index(lines[0]) - 1].startswith("주문 완전 체결 확정:")   # 체결 확인 줄 바로 뒤

    async def test_fill_timing_without_prior_unfilled_evidence(self, monkeypatch):
        """상태 불명·조회 실패는 «미체결 확인» 이 아니다 → 직전미체결확인=-."""
        for scenario in ("buy_unknown_then_filled", "sell_query_fail_then_filled"):
            clock = _Clock(OM_NOW)
            monkeypatch.setattr(ol, "wall_now", clock)
            r = await run_om_scenario(OrderManager, scenario, clock=clock)
            lines = obs_lines(r["logs"], ol.PREFIX_FILL_TIME)
            assert len(lines) == 1, scenario
            assert "직전미체결확인=- " in lines[0] and lines[0].endswith("직전미체결→확정=-"), scenario


# ---------------------------------------------------------------------------
# 순수 함수 · 킬 스위치
# ---------------------------------------------------------------------------

class TestPureHelpers:
    @pytest.mark.parametrize("value", ["off", "0", "false", "NO", " Disabled ", "disable"])
    def test_kill_switch_off_values(self, value):
        assert ol.is_enabled({ol.KILL_SWITCH_ENV: value}) is False

    @pytest.mark.parametrize("value", ["on", "1", "true", "yes", "", "ofx"])
    def test_kill_switch_other_values_stay_on(self, value):
        assert ol.is_enabled({ol.KILL_SWITCH_ENV: value}) is True

    def test_kill_switch_unset_is_on(self):
        assert ol.is_enabled({}) is True

    def test_to_int(self):
        assert ol.to_int("25") == 25
        assert ol.to_int(" 1,234 ") == 1234
        assert ol.to_int(25.0) == 25
        assert ol.to_int("") is None and ol.to_int(None) is None and ol.to_int("x") is None

    def test_kis_hhmmss_on(self):
        assert ol.kis_hhmmss_on("090152", OM_NOW) == OM_NOW.replace(hour=9, minute=1, second=52)
        assert ol.kis_hhmmss_on("90152", OM_NOW) == OM_NOW.replace(hour=9, minute=1, second=52)
        assert ol.kis_hhmmss_on("", OM_NOW) is None
        assert ol.kis_hhmmss_on("256100", OM_NOW) is None
        assert ol.kis_hhmmss_on("090152", None) is None

    def test_rejection_line_none_without_rejection(self):
        order = SimpleNamespace(stock_code=CODE, order_type=OrderType.SELL, timestamp=OM_ORDERED)
        assert ol.rejection_line(ODNO, order, {"rjct_qty": "0"}, None, OM_NOW) is None
        assert ol.rejection_line(ODNO, order, {}, None, OM_NOW) is None
        assert ol.rejection_line(ODNO, order, {"rjct_qty": ""}, None, OM_NOW) is None

    def test_seconds_between_mixed_tz_is_none(self):
        assert ol.seconds_between(OM_NOW, OM_NOW.replace(tzinfo=None)) is None


# ===========================================================================
# 2차(12-11 밤 · 사장님 「로그 줄임 넣고 재리뷰」) — 신호 없는 틱 줄 줄임(리뷰 M1) · perf_counter(L5) ·
# 리뷰 L9 가 «빠졌다» 고 한 경우(CancelledError 전파 · 차단기 켜짐 · 같은 종목 두 슬롯)
# ===========================================================================

CODE_B = "000660"
SLOTS_TWO_SAME = ((CODE, "dt"), (CODE, "ma20"))
SLOTS_TWO_CODES = ((CODE, "dt"), (CODE_B, "dt"))
STEP = 3.0   # 틱 간격(초) — 메인 루프 LOOP_INTERVAL 꼴


async def run_pm_ticks(monitor_cls, ticks, paper=False, slots=((CODE, "dt"),), breaker=False,
                       now_modules=(pm_mod,), throttle_clock=None, step_sec=STEP):
    """여러 틱 하네스 — 같은 모니터로 `_check_positioned_stocks_for_sell` 을 틱 수만큼 돌린다.

    ticks = 틱마다 시나리오 이름(모든 종목 같음) 또는 {종목: 시나리오}. slots = (종목, 슬롯 이름) 묶음 — 같은 종목을
    두 번 넣으면 «같은 종목 두 슬롯». breaker=True 면 매도 차단기가 켜진 채로 시작(1분 전 활성 · 쿨다운 30분 안).
    throttle_clock(_Clock) 을 주면 줄임 시계로 주입하고 틱마다 step_sec 씩 민다(수정 전 코드에는 안 쓰이는 속성 —
    같은 하네스를 f72fea6 판에도 물려 GOLDEN_PM_TICK_CALLS 를 뽑았다).
    """
    calls = []
    current = {}

    class Intraday:
        def get_current_price_for_sell(self, code):
            calls.append(("get_current_price_for_sell", code))
            kind, api_price, _ = PM_SCENARIOS[current[code]]
            if kind == "raise":
                raise RuntimeError("EGW00300")
            if kind == "none":
                return None
            return {"stock_code": code, "current_price": api_price}

        def get_cached_current_price(self, code):
            calls.append(("get_cached_current_price", code))
            return None

    class Collector:
        def get_stock(self, code):
            calls.append(("data_collector.get_stock", code))
            col_price = PM_SCENARIOS[current[code]][2]
            if col_price is None:
                return None
            s = Stock(code=code, name="테스트")
            if col_price > 0:
                s.add_ohlcv(OHLCVData(timestamp=PM_NOW - timedelta(seconds=COLLECTOR_AGE_SEC), stock_code=code,
                                      open_price=col_price, high_price=col_price, low_price=col_price,
                                      close_price=col_price, volume=0))
            return s

    class Engine:
        config = SimpleNamespace()   # paper_trading 값 없음 → [기업행위 의심] 훅 무동작(DB 0)
        virtual_trading = None

        async def execute_real_sell(self, ts, reason):
            calls.append(("execute_real_sell", ts.stock_code, ts.position.quantity, reason, ts.owner_strategy.name))
            return True

        async def execute_virtual_sell(self, ts, price, reason):
            calls.append(("execute_virtual_sell", ts.stock_code, ts.position.quantity, float(price), reason,
                          ts.owner_strategy.name))
            return True

    stocks = {}
    for code, slot in slots:
        ts = TradingStock(stock_code=code, stock_name="테스트", state=StockState.POSITIONED, selected_time=PM_NOW)
        ts.position = Position(stock_code=code, quantity=QTY, avg_price=AVG)
        ts.stop_loss_rate = 0.10
        ts.target_profit_rate = 0.10
        ts.owner_strategy = SimpleNamespace(name=slot, max_holding_days=None)
        stocks[(code, slot)] = ts
    sm = SimpleNamespace(stocks_by_state={StockState.POSITIONED: stocks})
    mon = monitor_cls(sm, Mock(), Intraday(), Collector())
    mon.logger = CapLogger()
    mon._paper_trading = paper
    mon.decision_engine = Engine()
    if breaker:
        for code, _ in slots:
            mon._sell_fail_counts[code] = 3
            mon._sell_fail_times[code] = PM_NOW - timedelta(minutes=1)
    if throttle_clock is not None:
        mon._observe_quiet_throttle = ol.QuietTickThrottle(clock=throttle_clock)
    codes = sorted({c for c, _ in slots})
    per_tick = []
    with contextlib.ExitStack() as stack:
        for mod in now_modules:
            stack.enter_context(patch.object(mod, "now_kst", lambda: PM_NOW))
        for spec in ticks:
            current.clear()
            current.update(spec if isinstance(spec, dict) else {c: spec for c in codes})
            n0 = len(calls)
            await mon._check_positioned_stocks_for_sell()
            per_tick.append(calls[n0:])
            if throttle_clock is not None:
                throttle_clock.t += step_sec
    return {
        "calls": per_tick,
        "is_selling": {f"{c}/{s}": ts.is_selling for (c, s), ts in stocks.items()},
        "sell_fail_counts": dict(mon._sell_fail_counts),
        "breaker_codes": sorted(mon._sell_fail_times),
        "logs": mon.logger.lines,
    }


# 줄임 시퀀스(3초 간격): 폴백 25틱(0~72초) → 건너뜀 3틱(75~81초) → 정상 2틱(84·87초) → 폴백 2틱(90·93초)
THROTTLE_SEQ = ["fallback_hold"] * 25 + ["never"] * 3 + ["api_ok_hold"] * 2 + ["fallback_hold"] * 2

PM_TICK_CASES = {
    "breaker_api_ok_stop_x2": dict(ticks=["api_ok_stop"] * 2, breaker=True),
    "breaker_fallback_stop_paper": dict(ticks=["fallback_stop"], breaker=True, paper=True),
    "two_slots_api_ok_stop": dict(ticks=["api_ok_stop"], slots=SLOTS_TWO_SAME),
    "two_slots_fallback_stop_paper": dict(ticks=["fallback_stop"], slots=SLOTS_TWO_SAME, paper=True),
    "two_slots_fallback_hold_x2": dict(ticks=["fallback_hold"] * 2, slots=SLOTS_TWO_SAME),
    "repeat_signal_real_x3": dict(ticks=["api_ok_stop"] * 3),
    "repeat_signal_paper_x5": dict(ticks=["fallback_stop"] * 5, paper=True),
    "throttle_sequence": dict(ticks=THROTTLE_SEQ),
    "two_codes": dict(ticks=[{CODE: "fallback_hold", CODE_B: "api_ok_hold"}] * 2
                      + [{CODE: "fallback_hold", CODE_B: "never"}] * 2
                      + [{CODE: "api_ok_hold", CODE_B: "never"}],
                      slots=SLOTS_TWO_CODES),
}


def _fetch(code, fallback):
    """`_get_current_price` 호출 모양 — 1단만(성공·0 응답) 또는 1·2·3단 전부(실패 → 폴백)."""
    out = [("get_current_price_for_sell", code)]
    if fallback:
        out += [("get_cached_current_price", code), ("data_collector.get_stock", code)]
    return out


def _real(slot):
    return ("execute_real_sell", CODE, QTY, _STOP_REASON, slot)


def _paper(slot):
    return ("execute_virtual_sell", CODE, QTY, 89_000.0, _STOP_REASON, slot)


# 수정 전 코드(f72fea6 판 position_monitor.py 를 `git show` 로 따로 적재)에 run_pm_ticks 를 물려 뽑은 틱별 호출
# (2026-12-11 밤 2차 1회 대조 — 스크립트·출력 = TEST_RESULT_2.md 부록 · 「GOLDEN일치=True」 9/9).
GOLDEN_PM_TICK_CALLS = {
    # 차단기 켜짐: 신호는 나지만 주문 호출 0(틱마다 1단 조회만)
    "breaker_api_ok_stop_x2": [_fetch(CODE, False)] * 2,
    "breaker_fallback_stop_paper": [_fetch(CODE, True)],
    # 같은 종목 두 슬롯: 슬롯마다 조회·판정·주문
    "two_slots_api_ok_stop": [_fetch(CODE, False) + [_real("dt")] + _fetch(CODE, False) + [_real("ma20")]],
    "two_slots_fallback_stop_paper": [_fetch(CODE, True) + [_paper("dt")] + _fetch(CODE, True) + [_paper("ma20")]],
    "two_slots_fallback_hold_x2": [_fetch(CODE, True) * 2] * 2,
    # 실전: 첫 틱 주문 뒤 is_selling 이 남아 다음 틱들은 «이미 매도 진행 중» 으로 주문 호출 0
    "repeat_signal_real_x3": [_fetch(CODE, False) + [_real("dt")], _fetch(CODE, False), _fetch(CODE, False)],
    "repeat_signal_paper_x5": [_fetch(CODE, True) + [_paper("dt")]] * 5,
    "throttle_sequence": [_fetch(CODE, s != "api_ok_hold") for s in THROTTLE_SEQ],
    "two_codes": [_fetch(CODE, True) + _fetch(CODE_B, False)] * 2
                 + [_fetch(CODE, True) + _fetch(CODE_B, True)] * 2
                 + [_fetch(CODE, False) + _fetch(CODE_B, True)],
}


class TestPositionMonitorTicksBehaviorUnchanged:
    """2차 동작 불변 — 여러 틱·차단기·두 슬롯·두 종목에서 수정 전 호출(GOLDEN)과 같고, 모드끼리 같다.
    모드에 `raise_throttle`(줄임 상태 코드 예외)을 더했다 — 1차 표(TestPositionMonitorBehaviorUnchanged)도 같은 MODES 를 돈다."""

    @pytest.mark.parametrize("name", sorted(PM_TICK_CASES))
    async def test_calls_equal_pre_change_golden_in_every_mode(self, monkeypatch, name):
        results = {}
        for mode in MODES:
            with monkeypatch.context() as mp:
                _apply_mode(mp, mode)
                results[mode] = await run_pm_ticks(PositionMonitor, throttle_clock=_Clock(0.0),
                                                   **PM_TICK_CASES[name])
            assert results[mode]["calls"] == GOLDEN_PM_TICK_CALLS[name], mode
        base = _behavior(results["off"])
        for mode in MODES:
            assert _behavior(results[mode]) == base, mode
        assert obs_lines(results["off"]["logs"]) == []
        for mode in ("raise_enabled", "raise_late", "raise_throttle"):
            fails = [m for m in obs_lines(results[mode]["logs"]) if m.startswith("[관측] 기록 실패")]
            assert len(fails) <= 1, (mode, fails)


# ---------------------------------------------------------------------------
# 줄임 상태 기계 — 순수(시계 주입 · 실제 sleep 없음)
# ---------------------------------------------------------------------------

def _feed(th, clock, t, code, trigger, source=ol.SOURCE_COLLECTOR, price=95_000.0):
    clock.t = t
    api = "ok" if trigger is None else "error"
    return th.lines(code, trigger, source, price, 40.0 if trigger else 0.0, PM_NOW, 0.01, api)


def _skipped(line):
    m = re.search(r" 생략=(\d+)", line)
    return int(m.group(1)) if m else 0


def _trigger(line):
    return re.search(r" 계기=(\S+) ", line).group(1)


class TestQuietTickThrottle:
    def test_interval_constant_is_60s_and_log_only(self):
        assert ol.QUIET_TICK_LOG_INTERVAL_SEC == 60.0
        assert ol.QUIET_TICK_STATE_TTL_SEC == 300.0

    def test_first_line_now_then_one_per_60s_with_exact_skip_count(self):
        clock = _Clock(0.0)
        th = ol.QuietTickThrottle(clock=clock)
        emitted = {}
        for i in range(41):                                   # 0, 3, …, 120초
            out = _feed(th, clock, i * STEP, CODE, "폴백")
            if out:
                emitted[i * STEP] = out
        assert sorted(emitted) == [0.0, 60.0, 120.0]
        assert all(len(v) == 1 for v in emitted.values())
        assert " 생략=" not in emitted[0.0][0]                  # 첫 줄엔 생략 없음(0)
        assert _skipped(emitted[60.0][0]) == 19                # 3~57초 19틱
        assert _skipped(emitted[120.0][0]) == 19               # 63~117초 19틱
        assert emitted[0.0][0].startswith(f"{ol.PREFIX_PRICE_AGE} {CODE} 계기=폴백 출처=data_collector 가격=95,000 ")

    def test_trigger_change_logs_immediately_with_previous_skip_count(self):
        clock = _Clock(0.0)
        th = ol.QuietTickThrottle(clock=clock)
        assert len(_feed(th, clock, 0, CODE, "폴백")) == 1
        assert _feed(th, clock, 3, CODE, "폴백") == []
        assert _feed(th, clock, 6, CODE, "폴백") == []
        out = _feed(th, clock, 9, CODE, "건너뜀", source=ol.SOURCE_NONE, price=None)
        assert len(out) == 1
        assert _trigger(out[0]) == "건너뜀" and " 출처=none " in out[0] and _skipped(out[0]) == 2

    def test_source_change_logs_immediately(self):
        clock = _Clock(0.0)
        th = ol.QuietTickThrottle(clock=clock)
        _feed(th, clock, 0, CODE, "폴백")
        assert _feed(th, clock, 3, CODE, "폴백") == []
        out = _feed(th, clock, 6, CODE, "폴백", source=ol.SOURCE_CACHE)
        assert len(out) == 1 and " 출처=cache " in out[0] and _skipped(out[0]) == 1

    def test_recovery_flushes_remaining_skips_then_restarts(self):
        clock = _Clock(0.0)
        th = ol.QuietTickThrottle(clock=clock)
        _feed(th, clock, 0, CODE, "폴백")
        for t in (3, 6, 9):
            assert _feed(th, clock, t, CODE, "폴백") == []
        out = _feed(th, clock, 12, CODE, None, source=ol.SOURCE_API)
        assert len(out) == 1
        assert _trigger(out[0]) == ol.TRIGGER_RECOVERED and " 출처=api " in out[0] and _skipped(out[0]) == 3
        assert len(th) == 0
        assert _feed(th, clock, 15, CODE, None, source=ol.SOURCE_API) == []
        again = _feed(th, clock, 18, CODE, "폴백")               # 새 장애 = 60초 기다리지 않고 바로
        assert len(again) == 1 and " 생략=" not in again[0]

    def test_recovery_with_nothing_skipped_is_silent(self):
        clock = _Clock(0.0)
        th = ol.QuietTickThrottle(clock=clock)
        _feed(th, clock, 0, CODE, "폴백")
        assert _feed(th, clock, 3, CODE, None, source=ol.SOURCE_API) == []
        assert len(th) == 0

    def test_normal_ticks_keep_no_state(self):
        clock = _Clock(0.0)
        th = ol.QuietTickThrottle(clock=clock)
        for i in range(100):
            assert _feed(th, clock, i * STEP, CODE, None, source=ol.SOURCE_API) == []
        assert len(th) == 0

    def test_codes_are_independent(self):
        clock = _Clock(0.0)
        th = ol.QuietTickThrottle(clock=clock)
        assert len(_feed(th, clock, 0, CODE, "폴백")) == 1
        assert _feed(th, clock, 3, CODE, "폴백") == []
        out_b = _feed(th, clock, 3, CODE_B, "폴백")              # B 의 첫 줄은 A 와 상관없이 바로
        assert len(out_b) == 1 and f" {CODE_B} " in out_b[0] and " 생략=" not in out_b[0]
        assert _feed(th, clock, 6, CODE_B, None, source=ol.SOURCE_API) == []   # B 복귀(생략 0)
        out_a = _feed(th, clock, 60, CODE, "폴백")
        assert len(out_a) == 1 and _skipped(out_a[0]) == 1      # A 의 생략엔 B 가 안 섞임
        assert len(th) == 1

    def test_unwatched_code_is_evicted_after_ttl_and_flushed(self):
        clock = _Clock(0.0)
        th = ol.QuietTickThrottle(clock=clock)
        _feed(th, clock, 0, CODE, "폴백")
        _feed(th, clock, 3, CODE, "폴백")
        _feed(th, clock, 6, CODE, "폴백")                       # A 생략 2 남긴 채 감시에서 빠짐(매도 등)
        evicted = []
        for i in range(3, 134):                                # 그 뒤 B 만 계속 감시(9~399초)
            for line in _feed(th, clock, i * STEP, CODE_B, "폴백"):
                if f" {CODE} " in line:
                    evicted.append((i * STEP, line))
        assert len(evicted) == 1
        t_evict, line = evicted[0]
        assert 6 + ol.QUIET_TICK_STATE_TTL_SEC < t_evict <= 6 + ol.QUIET_TICK_STATE_TTL_SEC + 2 * ol.QUIET_TICK_LOG_INTERVAL_SEC
        assert line == (f"{ol.PREFIX_PRICE_AGE} {CODE} 계기=정리 출처=data_collector 가격=- 나이=- 수신=- "
                        f"api소요=- api=- 생략=2")
        assert len(th) == 1                                    # B 만 남음

    def test_state_size_shrinks_to_watched_codes(self):
        clock = _Clock(0.0)
        th = ol.QuietTickThrottle(clock=clock)
        many = [f"{i:06d}" for i in range(50)]
        for code in many:                                      # 50종목이 한 번씩 폴백
            _feed(th, clock, 0, code, "폴백")
        assert len(th) == 50
        watched = many[:3]
        for i in range(1, 140):                                # 그 뒤 3종목만 감시(≈7분)
            for code in watched:
                _feed(th, clock, i * STEP, code, "폴백")
        assert len(th) == len(watched)

    def test_line_count_identity_and_never_more_than_every_tick(self):
        """«계기 있는 틱 수» = (복귀·정리 아닌 줄) + (생략 합) · 줄 수 ≤ 틱마다 찍을 때(1차)."""
        rng = random.Random(20261211)
        clock = _Clock(0.0)
        th = ol.QuietTickThrottle(clock=clock)
        codes = [CODE, CODE_B, "035720"]
        choices = [(None, ol.SOURCE_API), ("폴백", ol.SOURCE_COLLECTOR), ("폴백", ol.SOURCE_CACHE),
                   ("건너뜀", ol.SOURCE_NONE), ("건너뜀", ol.SOURCE_API), ("나이초과", ol.SOURCE_API)]
        lines, trigger_ticks, t = [], 0, 0.0
        for _ in range(3000):
            t += rng.choice([0.5, 3.0, 3.0, 3.0, 20.0, 90.0])
            code = rng.choice(codes)
            trig, src = rng.choice(choices) if rng.random() < 0.6 else (None, ol.SOURCE_API)
            trigger_ticks += trig is not None
            lines += _feed(th, clock, t, code, trig, source=src)
        lines += _feed(th, clock, t + 10_000, "999999", None, source=ol.SOURCE_API)   # 남은 생략 전부 정리
        assert len(th) == 0
        counted = sum(1 for ln in lines if _trigger(ln) not in (ol.TRIGGER_RECOVERED, ol.TRIGGER_EVICTED))
        assert counted + sum(_skipped(ln) for ln in lines) == trigger_ticks
        assert 0 < len(lines) <= trigger_ticks


# ---------------------------------------------------------------------------
# 줄임 — PositionMonitor 를 거쳐(여러 틱 · 시계 주입)
# ---------------------------------------------------------------------------

class TestQuietTickThrottleThroughMonitor:
    async def test_sequence_lines(self, fixed_wall):
        clock = _Clock(0.0)
        r = await run_pm_ticks(PositionMonitor, THROTTLE_SEQ, throttle_clock=clock)
        lines = obs_lines(r["logs"])
        fb = f"{ol.PREFIX_PRICE_AGE} {CODE} 계기=폴백 출처=data_collector 가격=95,000 나이=40.0s 수신=09:59:20 api소요="
        assert len(lines) == 5, lines
        assert lines[0].startswith(fb) and lines[0].endswith("api=error")                      # 0초 첫 줄
        assert lines[1].startswith(fb) and lines[1].endswith("api=error 생략=19")              # 60초
        assert lines[2].startswith(f"{ol.PREFIX_PRICE_AGE} {CODE} 계기=건너뜀 출처=none 가격=- 나이=- 수신=- ")
        assert lines[2].endswith("api=none 생략=4")                                            # 75초 전이
        assert lines[3].startswith(f"{ol.PREFIX_PRICE_AGE} {CODE} 계기=복귀 출처=api 가격=95,000 ")
        assert lines[3].endswith("api=ok 생략=2")                                              # 84초 복귀
        assert lines[4].startswith(fb) and lines[4].endswith("api=error")                      # 90초 새 장애
        # 1차(틱마다 1줄)였다면 계기 있는 틱 30줄 → 5줄 · 합 보존: 4(복귀 아닌 줄) + 25(생략) + 1(아직 남음) = 30
        assert sum(_skipped(ln) for ln in lines) == 25

    async def test_signal_lines_are_not_throttled(self, fixed_wall):
        r = await run_pm_ticks(PositionMonitor, ["fallback_stop"] * 5, paper=True, throttle_clock=_Clock(0.0))
        msgs = [m for _, m in r["logs"]]
        signals = [i for i, m in enumerate(msgs) if "손절 신호:" in m]
        obs = obs_lines(r["logs"])
        assert len(signals) == 5 and len(obs) == 5
        for i in signals:                                      # 신호 줄마다 바로 뒤 1줄(1:1)
            assert msgs[i + 1].startswith(f"{ol.PREFIX_PRICE_AGE} {CODE} 계기=신호 출처=data_collector ")

    async def test_breaker_on_signal_line_but_no_order(self, fixed_wall):
        r = await run_pm_ticks(PositionMonitor, ["api_ok_stop"] * 2, breaker=True, throttle_clock=_Clock(0.0))
        assert r["calls"] == GOLDEN_PM_TICK_CALLS["breaker_api_ok_stop_x2"]   # 주문 호출 0(수정 전과 같음)
        msgs = [m for _, m in r["logs"]]
        idx = [i for i, m in enumerate(msgs) if m.startswith(ol.PREFIX_PRICE_AGE)]
        assert len(idx) == 2 and all("계기=신호 출처=api" in msgs[i] for i in idx)
        for i in idx:                                          # 신호 줄 ≠ 주문 나감 — 바로 뒤가 차단기 스킵 줄
            assert "손절 신호:" in msgs[i - 1]
            assert "Circuit Breaker 활성 중 - 매도 스킵" in msgs[i + 1]

    async def test_two_slots_same_code_share_one_throttle_entry(self, fixed_wall):
        r = await run_pm_ticks(PositionMonitor, ["fallback_hold"] * 21, slots=SLOTS_TWO_SAME,
                               throttle_clock=_Clock(0.0))
        obs = obs_lines(r["logs"])
        # 0초 dt 슬롯 첫 줄 → ma20 슬롯(같은 종목·같은 상태)은 생략 · 60초 dt 슬롯 줄 = 생략 1 + 2×19 = 39
        assert len(obs) == 2
        assert " 생략=" not in obs[0] and _skipped(obs[1]) == 39

    async def test_two_slots_same_code_signal_line_per_slot(self, fixed_wall):
        r = await run_pm_ticks(PositionMonitor, ["api_ok_stop"], slots=SLOTS_TWO_SAME, throttle_clock=_Clock(0.0))
        assert r["calls"] == GOLDEN_PM_TICK_CALLS["two_slots_api_ok_stop"]
        assert len([m for m in obs_lines(r["logs"]) if "계기=신호" in m]) == 2

    async def test_two_codes_independent(self, fixed_wall):
        r = await run_pm_ticks(PositionMonitor, throttle_clock=_Clock(0.0), **PM_TICK_CASES["two_codes"])
        obs = obs_lines(r["logs"])
        assert len(obs) == 3
        assert obs[0].startswith(f"{ol.PREFIX_PRICE_AGE} {CODE} 계기=폴백 ") and " 생략=" not in obs[0]
        assert obs[1].startswith(f"{ol.PREFIX_PRICE_AGE} {CODE_B} 계기=건너뜀 ") and " 생략=" not in obs[1]
        assert obs[2].startswith(f"{ol.PREFIX_PRICE_AGE} {CODE} 계기=복귀 ") and _skipped(obs[2]) == 3

    async def test_kill_switch_off_zero_lines_and_throttle_untouched(self, monkeypatch, fixed_wall):
        monkeypatch.setenv(ol.KILL_SWITCH_ENV, "off")
        seen = []
        real_lines = ol.QuietTickThrottle.lines

        def spy(self, *a, **k):
            seen.append(a[0])
            return real_lines(self, *a, **k)

        monkeypatch.setattr(ol.QuietTickThrottle, "lines", spy)
        r = await run_pm_ticks(PositionMonitor, THROTTLE_SEQ, throttle_clock=_Clock(0.0))
        assert obs_lines(r["logs"]) == [] and seen == []

    async def test_default_throttle_is_created_lazily_per_monitor(self, fixed_wall):
        """시계 주입 없이도(운영 꼴) 첫 줄은 바로 · 같은 순간의 다음 틱은 생략."""
        r = await run_pm_ticks(PositionMonitor, ["fallback_hold"] * 3)
        obs = obs_lines(r["logs"])
        assert len(obs) == 1 and obs[0].startswith(f"{ol.PREFIX_PRICE_AGE} {CODE} 계기=폴백 ")


# ---------------------------------------------------------------------------
# L5 — 관측 시계 = perf_counter
# ---------------------------------------------------------------------------

class TestObserveClock:
    def test_mono_now_is_perf_counter(self, monkeypatch):
        monkeypatch.setattr(ol.time, "perf_counter", lambda: 42.5)
        assert ol.mono_now() == 42.5

    async def test_api_seconds_measured_with_perf_counter(self, monkeypatch):
        clock = _Clock(1000.0)
        monkeypatch.setattr(pm_mod.time, "perf_counter", clock)   # 이 시험 동안만(asyncio 시계는 monotonic)

        class Intraday:
            def get_current_price_for_sell(self, code):
                clock.t += 0.123                                  # 1단 조회가 0.123초 걸림
                return {"stock_code": code, "current_price": 95_000.0}

        mon = PositionMonitor(Mock(), Mock(), Intraday(), Mock())
        mon.logger = CapLogger()
        assert await mon._get_current_price(CODE) == 95_000.0
        assert mon._observe_price_notes[CODE]["api_sec"] == pytest.approx(0.123)


# ---------------------------------------------------------------------------
# L9 — 관측 코드는 BaseException(CancelledError·KeyboardInterrupt·SystemExit)을 삼키지 않는다
# ---------------------------------------------------------------------------

def _raiser(exc_type):
    def _r(*_a, **_k):
        raise exc_type()
    return _r


def _om_for_direct_call():
    config = Mock()
    config.paper_trading = False
    om = OrderManager(config=config, broker=None, telegram_integration=None, db_manager=None)
    om.logger = CapLogger()
    return om


BASE_EXCS = [asyncio.CancelledError, KeyboardInterrupt, SystemExit]


class TestBaseExceptionsPropagate:
    @pytest.mark.parametrize("exc", BASE_EXCS)
    def test_position_monitor_observe_methods(self, monkeypatch, exc):
        mon = PositionMonitor(Mock(), Mock(), Mock(), Mock())
        mon.logger = CapLogger()
        ts = SimpleNamespace(stock_code=CODE)
        mon._observe_note_price(CODE, 95_000.0, ol.SOURCE_COLLECTOR, "none", 0.01, None)   # 정상 메모 하나
        monkeypatch.setattr(ol, "is_enabled", _raiser(exc))
        with pytest.raises(exc):
            mon._observe_note_price(CODE, 95_000.0, ol.SOURCE_API, "ok", 0.01, None)
        with pytest.raises(exc):
            mon._observe_price_signal(ts, "손절")
        with pytest.raises(exc):
            mon._observe_price_quiet_tick(ts, 0.0)
        assert [m for _, m in mon.logger.lines if m.startswith("[관측] 기록 실패")] == []

    @pytest.mark.parametrize("exc", BASE_EXCS)
    def test_throttle_exception_propagates_from_quiet_tick(self, monkeypatch, exc):
        mon = PositionMonitor(Mock(), Mock(), Mock(), Mock())
        mon.logger = CapLogger()
        mon._observe_note_price(CODE, 95_000.0, ol.SOURCE_COLLECTOR, "none", 0.01, None)
        monkeypatch.setattr(ol.QuietTickThrottle, "lines", _raiser(exc))
        with pytest.raises(exc):
            mon._observe_price_quiet_tick(SimpleNamespace(stock_code=CODE), 0.0)

    @pytest.mark.parametrize("exc", BASE_EXCS)
    def test_order_monitor_observe_methods(self, monkeypatch, exc):
        om = _om_for_direct_call()
        try:
            order = Order(order_id=ODNO, stock_code="002320", order_type=OrderType.SELL, price=0.0, quantity=QTY,
                          timestamp=OM_ORDERED, status=OrderStatus.PENDING, remaining_quantity=QTY)
            monkeypatch.setattr(ol, "is_enabled", _raiser(exc))
            with pytest.raises(exc):
                om._observe_order_status(ODNO, order, _om_row("rejected", "sell"), 0, False)
            with pytest.raises(exc):
                om._observe_fill_timing(ODNO, order, _om_row("filled", "sell"))
        finally:
            om.cleanup()

    async def test_cancelled_error_propagates_through_sell_check_tick(self, monkeypatch):
        monkeypatch.setattr(ol.QuietTickThrottle, "lines", _raiser(asyncio.CancelledError))
        with pytest.raises(asyncio.CancelledError):
            await run_pm_ticks(PositionMonitor, ["fallback_hold"])

    async def test_cancelled_error_propagates_from_price_note(self, monkeypatch):
        monkeypatch.setattr(ol, "is_enabled", _raiser(asyncio.CancelledError))
        with pytest.raises(asyncio.CancelledError):
            await run_pm_scenario(PositionMonitor, "api_ok_stop")

    async def test_cancelled_error_propagates_from_signal_line(self, monkeypatch):
        """메모는 정상 · 신호 줄(_execute_sell 맨 앞)에서 CancelledError → 삼키지 않고 밖으로(주문 전)."""
        monkeypatch.setattr(ol, "price_age_line", _raiser(asyncio.CancelledError))
        with pytest.raises(asyncio.CancelledError):
            await run_pm_scenario(PositionMonitor, "api_ok_stop")

    async def test_cancelled_error_propagates_through_order_status_check(self, monkeypatch):
        monkeypatch.setattr(ol, "is_enabled", _raiser(asyncio.CancelledError))
        with pytest.raises(asyncio.CancelledError):
            await run_om_scenario(OrderManager, "sell_pending_then_filled")
