"""매도 판정 가격 재확인 — 튄 호가 한 번으로 익절·손절되는 길 막기 (2026-12-17 사장님 「지금 고치기」).

근거: `scratchpad/ideas_20261216/round2/SYNTHESIS2.md` 1장(016920 11-25 · 로그
`logs/daytrading/robotrader_daytrading_20261125_074500.log:3098~3116`) · 3장 반론(«보류(다음 틱)» 는 진짜 손절을
늦추므로 안 됨 → «즉시 재조회 1회»).

016920 실제 수치: 매입가 976 · 익절가 1,074(10%) · 같은 루프 수집기 값 1,043(+6.86%) · 판정 조회값 1,095(+12.19%)
→ 시장가 439주 → 3초 뒤 1,037 체결.

규칙(`PositionMonitor._confirm_sell_price`):
  가격 문턱 매도 신호(익절·손절·장기보유 익절/손절·트레일링)가 난 순간에만, 판정가와 이번 루프 수집기 값
  (`position.current_price`)의 수익률 차가 3%p 를 «넘으면» KIS 현재가를 즉시 1회 더 묻고 그 값으로 같은 조건을
  다시 본다. 조건이면 재조회가로 판다 · 아니면 이번 틱 보류 · 재조회 실패(None·예외·0원·차단기 열림)면 판정가로
  판다(기존대로). 보유기간 매도 등 가격 무관 매도는 건드리지 않는다. 킬 스위치 `SELL_PRICE_RECHECK=off`.

KIS·DB·텔레그램 호출 0 — 시세 조회·엔진·수집기는 전부 가짜다(차단기 시험은 실제 `_url_fetch` 를 타되 차단기를
열어 두고 `requests.get/post` 를 막는다).
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

import core.trading.position_monitor as pm_mod
from core.models import OHLCVData, Position, Stock, StockState, TradingStock
from core.trading.position_monitor import PositionMonitor

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 11, 25, 14, 48, 49, tzinfo=KST)   # 016920 신호 시각(09:00~09:05 손절 유예 밖)
CODE = "016920"
QTY = 439
AVG = 976.0
TAG = "[매도가격재확인]"
API = "get_current_price_for_sell"


class CapLogger:
    def __init__(self):
        self.lines = []

    def _add(self, level, msg):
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


def tag_lines(logs):
    return [m for _, m in logs if m.startswith(TAG)]


async def run_tick(api, collector_price, avg=AVG, *, tp=0.10, sl=0.10, paper=False, owner=True,
                   max_holding_days=None, days_held=0, stale=False, trailing_high=None,
                   collector_age_sec=2.0):
    """실제 루프 순서 그대로 1틱: ① 수집기 값 → `_update_position_prices`(position.current_price) → ③ 매도 판정.

    api = 판정 조회(1번째)·재조회(2번째)가 돌려줄 값 목록 — 숫자(가격) · None · 예외 · callable(code).
    목록보다 많이 부르면 IndexError → 판정 오류로 매도 0 → 시험이 깨진다(호출 수 상한을 함께 잰다).
    """
    calls = []
    queue = list(api)

    class Intraday:
        def get_current_price_for_sell(self, code):
            calls.append(API)
            item = queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            if callable(item):
                return item(code)
            if item is None:
                return None
            return {"stock_code": code, "current_price": float(item)}

        def get_cached_current_price(self, code):
            return None   # 운영에서도 늘 None(price_service.py:73 주석)

    class Collector:
        def get_stock(self, code):
            if collector_price is None:
                return None
            s = Stock(code=code, name="카스")
            p = float(collector_price)
            s.add_ohlcv(OHLCVData(timestamp=NOW - timedelta(seconds=collector_age_sec), stock_code=code,
                                  open_price=p, high_price=p, low_price=p, close_price=p, volume=0))
            return s

    class Engine:
        config = SimpleNamespace()   # paper_trading 값 없음 → [기업행위 의심] 훅 무동작(DB 0)
        virtual_trading = None

        async def execute_real_sell(self, ts, reason):
            calls.append(("execute_real_sell", reason))
            return True

        async def execute_virtual_sell(self, ts, price, reason):
            calls.append(("execute_virtual_sell", float(price), reason))
            return True

    ts = TradingStock(stock_code=CODE, stock_name="카스", state=StockState.POSITIONED, selected_time=NOW)
    ts.position = Position(stock_code=CODE, quantity=QTY, avg_price=avg)
    ts.target_profit_rate = tp
    ts.stop_loss_rate = sl
    ts.days_held = days_held
    ts.is_stale = stale
    if owner:
        ts.owner_strategy = SimpleNamespace(name="daytrading_3methods_breakout", max_holding_days=max_holding_days)
    if trailing_high is not None:
        ts.trailing_stop_activated = True
        ts.highest_price_since_buy = float(trailing_high)
    sm = SimpleNamespace(stocks_by_state={StockState.POSITIONED: {(CODE, "dt"): ts}})

    mon = PositionMonitor(sm, Mock(), Intraday(), Collector())
    mon.logger = CapLogger()
    mon._paper_trading = paper
    mon.decision_engine = Engine()
    with patch.object(pm_mod, "now_kst", lambda: NOW), \
            patch.object(pm_mod.observe_lines, "wall_now", lambda: NOW):   # 로그용 «수집 N초 전» 시계
        await mon._update_position_prices()
        await mon._check_positioned_stocks_for_sell()
    return SimpleNamespace(
        calls=calls,
        api_calls=calls.count(API),
        sells=[c for c in calls if isinstance(c, tuple)],
        logs=mon.logger.lines,
        unused=queue,
    )


@pytest.fixture(autouse=True)
def _recheck_env_unset(monkeypatch):
    monkeypatch.delenv("SELL_PRICE_RECHECK", raising=False)


# ---------------------------------------------------------------------------
# ① 튄 값은 막힌다
# ---------------------------------------------------------------------------

class TestSpikeBlocked:

    @pytest.mark.parametrize("paper", [False, True])
    async def test_016920_spike_take_profit_is_held(self, paper):
        """11-25 016920: 판정 1,095(+12.19%) vs 수집기 1,043(+6.86%) → 재조회 1,043 → 익절 아님 → 안 판다."""
        r = await run_tick([1095, 1043], collector_price=1043, paper=paper)
        assert r.sells == []
        assert r.api_calls == 2            # 판정 1 + 재조회 1 (상한 1회)
        assert r.unused == []
        lines = tag_lines(r.logs)
        assert len(lines) == 1
        line = lines[0]
        for part in (CODE, "익절", "1,095", "+12.19%", "1,043", "+6.86%", "5.33%p", "보류"):
            assert part in line, (part, line)
        # 익절 신호 줄도 없다(신호가 확정되지 않았다)
        assert not [m for _, m in r.logs if "익절 신호" in m]

    @pytest.mark.parametrize("paper", [False, True])
    async def test_spike_down_stop_loss_is_held(self, paper):
        """진짜로는 −5%(927)인데 판정 조회에 870(−10.86%)이 한 번 오면 → 재조회 927 → 손절 아님 → 안 판다."""
        r = await run_tick([870, 927], collector_price=927, paper=paper)
        assert r.sells == []
        assert r.api_calls == 2
        lines = tag_lines(r.logs)
        assert len(lines) == 1 and "손절" in lines[0] and "870" in lines[0] and "927" in lines[0]
        assert "보류" in lines[0]

    async def test_spike_then_next_tick_judges_fresh(self):
        """보류는 «이번 틱만» — 다음 틱은 처음부터 다시 판정(새 판정가가 진짜면 그대로 판다)."""
        r1 = await run_tick([1095, 1043], collector_price=1043, paper=True)
        assert r1.sells == []
        r2 = await run_tick([1080], collector_price=1078, paper=True)   # 다음 틱: 두 값이 붙어 있음 → 재조회 0
        assert r2.api_calls == 1
        assert r2.sells == [("execute_virtual_sell", 1080.0, "목표 익절 도달 (10.66% >= 10.00%)")]

    async def test_stale_lot_take_profit_spike_is_held(self):
        """장기보유 익절(> 0%)도 같은 규칙: 판정 1,040(+4%) vs 수집기 990(−1%) → 재조회 990 → 안 판다."""
        r = await run_tick([1040, 990], collector_price=990, avg=1000.0, stale=True, paper=True)
        assert r.sells == []
        assert r.api_calls == 2
        assert "장기보유 익절" in tag_lines(r.logs)[0]

    async def test_stale_lot_stop_loss_spike_is_held(self):
        """장기보유 손절(≤ −3%)도 같은 규칙: 판정 960(−4%) vs 수집기 1,000(0%) → 재조회 1,000 → 안 판다."""
        r = await run_tick([960, 1000], collector_price=1000, avg=1000.0, stale=True, paper=True)
        assert r.sells == []
        assert r.api_calls == 2
        assert "장기보유 손절" in tag_lines(r.logs)[0]

    async def test_legacy_trailing_stop_spike_down_is_held(self):
        """비전략(레거시) 트레일링: 최고 1,100 → 스톱 1,067 · 판정 1,040 vs 수집기 1,090 → 재조회 1,090 → 안 판다."""
        r = await run_tick([1040, 1090], collector_price=1090, avg=1000.0, owner=False, trailing_high=1100,
                           paper=True)
        assert r.sells == []
        assert r.api_calls == 2
        assert "트레일링" in tag_lines(r.logs)[0]


# ---------------------------------------------------------------------------
# ② 진짜 움직임은 그대로(즉시) 판다
# ---------------------------------------------------------------------------

class TestRealMoveStillSells:

    @pytest.mark.parametrize("paper", [False, True])
    async def test_300080_like_real_crash_sells_immediately(self, paper):
        """300080형(10-27 · 판 전 분봉 저가 = 신호값 → 진짜 급락) — 수치는 같은 꼴의 가상값.
        매입 11,250 · 손절가 10,125 · 수집기 10,600(−5.78%) · 판정 10,100(−10.22%)
        → 재조회도 10,100 → 같은 틱에 판다."""
        r = await run_tick([10100, 10100], collector_price=10600, avg=11250.0, paper=paper)
        reason = "손절 실행 (-10.22% <= -10.00%)"
        if paper:
            assert r.sells == [("execute_virtual_sell", 10100.0, reason)]
        else:
            assert r.sells == [("execute_real_sell", reason)]
        assert r.api_calls == 2
        lines = tag_lines(r.logs)
        assert len(lines) == 1 and "손절" in lines[0] and "매도" in lines[0] and "보류" not in lines[0]

    async def test_recheck_lower_still_stop_sells_at_recheck_price(self):
        """재조회가 더 낮아도(10,000) 조건이면 판다 — 페이퍼 체결가 = 재조회가(더 새 값)."""
        r = await run_tick([10100, 10000], collector_price=10600, avg=11250.0, paper=True)
        assert r.sells == [("execute_virtual_sell", 10000.0, "손절 실행 (-11.11% <= -10.00%)")]

    async def test_recheck_confirms_take_profit_sells_at_recheck_price(self):
        """판정 1,095 → 재조회 1,080(+10.66%)도 익절 → 판다(사유·페이퍼 체결가 = 재조회가)."""
        r = await run_tick([1095, 1080], collector_price=1043, paper=True)
        assert r.sells == [("execute_virtual_sell", 1080.0, "목표 익절 도달 (10.66% >= 10.00%)")]
        assert r.api_calls == 2

    async def test_old_reference_after_outage_still_rechecks_and_sells(self):
        """비교값이 오래됨(수집 600초 전 · 조회 장애 뒤) — 나이로 재조회를 건너뛰지 않는다.
        판정 1,095 vs 옛 수집기 1,000 → 재조회 1,090(+11.68%) → 판다 · 로그에 나이 600초."""
        r = await run_tick([1095, 1090], collector_price=1000, paper=True, collector_age_sec=600)
        assert r.sells == [("execute_virtual_sell", 1090.0, "목표 익절 도달 (11.68% >= 10.00%)")]
        assert r.api_calls == 2
        assert "600초" in tag_lines(r.logs)[0]


# ---------------------------------------------------------------------------
# ③ 차가 3%p 이하면 재조회 0회
# ---------------------------------------------------------------------------

class TestGapAtOrBelowThreshold:

    @pytest.mark.parametrize("collector_price", [1100, 1075, 1070])   # 차 0 · 2.5 · 정확히 3.0 %p
    async def test_take_profit_no_recheck(self, collector_price):
        r = await run_tick([1100], collector_price=collector_price, avg=1000.0, paper=True)
        assert r.api_calls == 1
        assert r.sells == [("execute_virtual_sell", 1100.0, "목표 익절 도달 (10.00% >= 10.00%)")]
        assert tag_lines(r.logs) == []

    async def test_stop_loss_exactly_3pp_no_recheck(self):
        r = await run_tick([895], collector_price=925, avg=1000.0)
        assert r.api_calls == 1
        assert r.sells == [("execute_real_sell", "손절 실행 (-10.50% <= -10.00%)")]
        assert tag_lines(r.logs) == []

    async def test_just_over_3pp_rechecks(self):
        r = await run_tick([1100, 1100], collector_price=1069, avg=1000.0, paper=True)   # 3.1%p
        assert r.api_calls == 2
        assert r.sells == [("execute_virtual_sell", 1100.0, "목표 익절 도달 (10.00% >= 10.00%)")]

    async def test_no_signal_no_recheck_even_with_big_gap(self):
        """신호가 안 나면 차가 커도 재조회 0(신호 순간에만)."""
        r = await run_tick([1060], collector_price=1000, avg=1000.0)   # +6% · 차 6%p · 익절 10% 미만
        assert r.api_calls == 1
        assert r.sells == []
        assert tag_lines(r.logs) == []


# ---------------------------------------------------------------------------
# ④ 재조회 실패 → 기존대로(판정가로) 판다
# ---------------------------------------------------------------------------

def _breaker_open_recheck(monkeypatch):
    """실제 `PriceService → get_inquire_price → kis._url_fetch` 를 타되 차단기를 OPEN 으로 둔다(HTTP 0).

    차단기 모듈은 `sys.modules` 의 것을 쓴다 — `_url_fetch` 가 함수 안에서 `from api.circuit_breaker import ...` 로
    거기서 찾고, `tests/dryrun/test_abnormal_scenarios.py` 가 그 자리를 다른 모듈 객체로 바꿔 둔다
    (`tests/test_circuit_breaker.py` `_modules()` 와 같은 대응).
    """
    import sys

    import api.circuit_breaker  # noqa: F401
    import requests
    from core.intraday.price_service import PriceService

    cb_mod = sys.modules["api.circuit_breaker"]
    breaker = cb_mod.CircuitBreaker("kis_api", cb_mod.CircuitBreakerConfig(failure_threshold=1,
                                                                           recovery_timeout=3600.0))
    breaker.record_failure()
    assert breaker.state == cb_mod.CircuitState.OPEN
    monkeypatch.setattr(cb_mod, "_default_breaker", breaker)

    def _no_http(*a, **k):
        raise AssertionError("HTTP 호출 금지(차단기 OPEN 이면 여기까지 오지 않아야 한다)")

    monkeypatch.setattr(requests, "get", _no_http)
    monkeypatch.setattr(requests, "post", _no_http)
    return breaker, PriceService(SimpleNamespace()).get_current_price_for_sell


class TestRecheckFailureSellsAsBefore:

    @pytest.mark.parametrize("failure", [None, RuntimeError("EGW00300"), 0], ids=["none", "raise", "zero"])
    @pytest.mark.parametrize("paper", [False, True])
    async def test_take_profit_sells_at_signal_price(self, failure, paper):
        r = await run_tick([1095, failure], collector_price=1043, paper=paper)
        reason = "목표 익절 도달 (12.19% >= 10.00%)"
        if paper:
            assert r.sells == [("execute_virtual_sell", 1095.0, reason)]
        else:
            assert r.sells == [("execute_real_sell", reason)]
        assert r.api_calls == 2
        lines = tag_lines(r.logs)
        assert len(lines) == 1 and "재조회 실패" in lines[0] and "판정가로 매도" in lines[0]

    async def test_stop_loss_sells_when_recheck_raises(self):
        r = await run_tick([870, RuntimeError("timeout")], collector_price=927)
        assert r.sells == [("execute_real_sell", "손절 실행 (-10.86% <= -10.00%)")]
        assert r.api_calls == 2

    async def test_breaker_open_recheck_counts_as_failure(self, monkeypatch):
        breaker, real_recheck = _breaker_open_recheck(monkeypatch)
        r = await run_tick([1095, real_recheck], collector_price=1043, paper=True)
        assert r.sells == [("execute_virtual_sell", 1095.0, "목표 익절 도달 (12.19% >= 10.00%)")]
        assert r.api_calls == 2
        assert breaker.stats["total_blocked"] == 1     # 재조회는 차단기에 막혔다(HTTP 0)
        assert "재조회 실패" in tag_lines(r.logs)[0]

    async def test_internal_error_falls_back_to_signal_price(self, monkeypatch):
        """확인 코드 자체가 터져도 판정가로 판다(손절을 막지 않는 쪽)."""
        monkeypatch.setattr(pm_mod, "SELL_PRICE_RECHECK_GAP", "not-a-number")
        r = await run_tick([1095], collector_price=1043, paper=True)
        assert r.sells == [("execute_virtual_sell", 1095.0, "목표 익절 도달 (12.19% >= 10.00%)")]
        assert r.api_calls == 1


# ---------------------------------------------------------------------------
# ⑤ 건드리지 않는 것 — 가격 무관 매도 · 비교값 없음
# ---------------------------------------------------------------------------

class TestUntouched:

    async def test_max_holding_sell_has_no_recheck(self):
        r = await run_tick([1095], collector_price=1043, max_holding_days=3, days_held=5)
        assert r.api_calls == 1
        assert r.sells == [("execute_real_sell", "보유기간 5일 초과 (한도: 3일)")]
        assert tag_lines(r.logs) == []

    async def test_no_reference_price_sells_as_before(self):
        """수집기가 한 번도 값을 못 받음(position.current_price 0) → 비교 불가 → 재조회 0 · 기존대로 판다."""
        r = await run_tick([1095], collector_price=None, paper=True)
        assert r.api_calls == 1
        assert r.sells == [("execute_virtual_sell", 1095.0, "목표 익절 도달 (12.19% >= 10.00%)")]
        assert tag_lines(r.logs) == []

    async def test_signal_price_from_collector_fallback_has_zero_gap(self):
        """판정 조회 실패 → 수집기 폴백(판정가 = 비교값) → 차 0 → 재조회 0 · 기존대로."""
        r = await run_tick([None], collector_price=870, paper=True)
        assert r.api_calls == 1
        assert r.sells == [("execute_virtual_sell", 870.0, "손절 실행 (-10.86% <= -10.00%)")]
        assert tag_lines(r.logs) == []


# ---------------------------------------------------------------------------
# ⑥ 킬 스위치 off = 기존과 같다
# ---------------------------------------------------------------------------

CASES_OFF = {
    # 이름: (api, 수집기, 매입가, 기존 코드가 내는 매도)
    "016920_spike_tp": ([1095], 1043, AVG, ("execute_virtual_sell", 1095.0, "목표 익절 도달 (12.19% >= 10.00%)")),
    "spike_sl": ([870], 927, AVG, ("execute_virtual_sell", 870.0, "손절 실행 (-10.86% <= -10.00%)")),
    "real_crash": ([10100], 10600, 11250.0, ("execute_virtual_sell", 10100.0, "손절 실행 (-10.22% <= -10.00%)")),
}


class TestKillSwitch:

    @pytest.mark.parametrize("value", ["off", "0", "false", "no", "disable", "disabled", " OFF "])
    @pytest.mark.parametrize("name", sorted(CASES_OFF))
    async def test_off_is_identical_to_before(self, monkeypatch, value, name):
        api, col, avg, sell = CASES_OFF[name]
        monkeypatch.setenv("SELL_PRICE_RECHECK", value)
        r = await run_tick(api, collector_price=col, avg=avg, paper=True)
        assert r.calls == [API, sell]       # 판정 조회 1회 → 그 값으로 매도(수정 전과 같음)
        assert tag_lines(r.logs) == []

    @pytest.mark.parametrize("value", ["on", "1", "true", "yes", "maybe", ""])
    async def test_other_values_stay_on(self, monkeypatch, value):
        monkeypatch.setenv("SELL_PRICE_RECHECK", value)
        r = await run_tick([1095, 1043], collector_price=1043, paper=True)
        assert r.sells == [] and r.api_calls == 2

    def test_enabled_helper(self, monkeypatch):
        assert pm_mod.is_sell_price_recheck_enabled() is True
        monkeypatch.setenv("SELL_PRICE_RECHECK", "Off")
        assert pm_mod.is_sell_price_recheck_enabled() is False

    def test_threshold_constant(self):
        assert pm_mod.SELL_PRICE_RECHECK_GAP == 0.03
