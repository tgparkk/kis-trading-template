"""손절 유예 «개장 뒤 5분» = 그날의 개장 시각부터 (2026-12-24 사장님 「고치기」 · 2027-01-04 10:00 개장).

`PositionMonitor._analyze_sell_for_stock` 의 유예가 «9시 · 5분» 으로 박혀 있어, 10:00 에 여는 날(새해 첫 거래일 ·
수능일)에는 개장 직후 5분에도 손절이 나갔다. 이제 `MarketHours.get_market_hours('KRX', 지금)['market_open']`
부터 5분이다. 평소 날(09:00 개장)은 옛 식과 하루 전수로 같아야 하고, 설정을 못 읽으면 옛 식으로 돌아간다.

KIS·DB·텔레그램 호출 0 — 시세·매도 실행·수집기는 전부 가짜, 판정 함수만 진짜다.
"""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytz

import core.trading.position_monitor as pm_mod
from core.models import Position, StockState, TradingStock
from core.trading.position_monitor import PositionMonitor

KST = pytz.timezone('Asia/Seoul')
CODE = "005930"
AVG = 10_000.0
STOP = 8_900.0      # −11% : 손절선 −10% · 장기보유 손절선 −3% 둘 다 넘음
TAKE = 11_200.0     # +12% : 익절선 +10% 넘음
FLAT = 10_100.0     # +1% : 익절선·손절선 안 닿음(장기보유 익절선 0% 만 넘음)

NORMAL_DAYS = [(2026, 12, 30), (2027, 1, 5), (2026, 11, 18)]
LATE_OPEN_DAYS = [(2027, 1, 4), (2026, 11, 19), (2025, 11, 13)]   # 새해 첫 거래일 · 수능일 2


def kst_dt(year, month, day, hour, minute=0, second=0, microsecond=0):
    return KST.localize(datetime(year, month, day, hour, minute, second, microsecond))


def old_formula_in_grace(now):
    """고치기 전 식 그대로(core/trading/position_monitor.py · main 0521f33 L248~251)."""
    return now.hour == 9 and now.minute < 5


class Judge:
    """보유 1종목을 «지금 = now» 로 1틱 판정한다 → 판 사유(안 팔면 None)."""

    def __init__(self, monkeypatch, price, stale=False):
        intraday, collector = Mock(), Mock()
        intraday.get_current_price_for_sell.return_value = {"current_price": price}
        collector.get_stock.return_value = None
        self.mon = PositionMonitor(Mock(), Mock(), intraday, collector)
        self.mon.logger = Mock()
        self.mon._execute_sell = AsyncMock()
        self.stock = TradingStock(stock_code=CODE, stock_name="시험", state=StockState.POSITIONED,
                                  selected_time=kst_dt(2026, 11, 2, 9, 1))
        self.stock.position = Position(stock_code=CODE, quantity=10, avg_price=AVG)
        self.stock.target_profit_rate, self.stock.stop_loss_rate = 0.10, 0.10
        self.stock.is_stale, self.stock.days_held = stale, 1
        self.stock.owner_strategy = SimpleNamespace(name="s", max_holding_days=None)
        self.now = None
        monkeypatch.setattr(pm_mod, "now_kst", lambda: self.now)

    async def __call__(self, now):
        self.now = now
        self.mon._execute_sell.reset_mock()
        await self.mon._analyze_sell_for_stock(self.stock)
        self.mon.logger.error.assert_not_called()     # 바깥 except(「매도 분석 오류」)로 새지 않았다
        calls = self.mon._execute_sell.await_args_list
        assert len(calls) <= 1
        return calls[0].args[2] if calls else None


STOP_KINDS = [pytest.param(False, "손절 실행", id="stop"), pytest.param(True, "장기보유 종목 손절", id="stale_stop")]


# ---------------------------------------------------------------------------
# 평소 날 — 글자 하나 안 바뀜
# ---------------------------------------------------------------------------

class TestNormalDayUnchanged:

    @pytest.mark.parametrize("day", NORMAL_DAYS)
    @pytest.mark.parametrize("stale,reason", STOP_KINDS)
    async def test_0904_59_held_0905_00_sells(self, monkeypatch, day, stale, reason):
        judge = Judge(monkeypatch, STOP, stale)
        assert await judge(kst_dt(*day, 9, 0, 0)) is None
        assert await judge(kst_dt(*day, 9, 4, 59)) is None
        assert await judge(kst_dt(*day, 9, 4, 59, 999_999)) is None
        assert (await judge(kst_dt(*day, 9, 5, 0))).startswith(reason)

    @pytest.mark.parametrize("stale", [False, True])
    async def test_every_minute_of_the_day_equals_old_formula(self, monkeypatch, stale):
        """00:00:00 ~ 23:59:59 매 분의 첫·끝 초 2,880시각 — 유예 여부가 옛 식과 전부 같다."""
        judge = Judge(monkeypatch, STOP, stale)
        diff, held = [], []
        for minute in range(24 * 60):
            for second in (0, 59):
                now = kst_dt(2027, 1, 5, *divmod(minute, 60), second)
                in_grace = await judge(now) is None
                if in_grace != old_formula_in_grace(now):
                    diff.append(now.strftime('%H:%M:%S'))
                if in_grace:
                    held.append(now.strftime('%H:%M'))
        assert diff == []
        assert sorted(set(held)) == ['09:00', '09:01', '09:02', '09:03', '09:04']

    async def test_take_profit_not_held_in_grace(self, monkeypatch):
        judge = Judge(monkeypatch, TAKE)
        assert (await judge(kst_dt(2027, 1, 5, 9, 0, 0))).startswith("목표 익절 도달")


# ---------------------------------------------------------------------------
# 늦게 여는 날 — 그날 개장(10:00)부터 5분
# ---------------------------------------------------------------------------

class TestLateOpenDay:

    @pytest.mark.parametrize("day", LATE_OPEN_DAYS)
    @pytest.mark.parametrize("stale,reason", STOP_KINDS)
    async def test_1004_59_held_1005_00_sells(self, monkeypatch, day, stale, reason):
        judge = Judge(monkeypatch, STOP, stale)
        assert await judge(kst_dt(*day, 10, 0, 0)) is None
        assert await judge(kst_dt(*day, 10, 4, 59)) is None
        assert (await judge(kst_dt(*day, 10, 5, 0))).startswith(reason)

    async def test_grace_is_exactly_the_five_minutes_after_1000(self, monkeypatch):
        judge = Judge(monkeypatch, STOP)
        held = [f"{h:02d}:{m:02d}" for h in range(24) for m in range(60)
                if await judge(kst_dt(2027, 1, 4, h, m)) is None]
        assert held == ['10:00', '10:01', '10:02', '10:03', '10:04']

    async def test_take_profit_not_held_in_grace(self, monkeypatch):
        judge = Judge(monkeypatch, TAKE)
        assert (await judge(kst_dt(2027, 1, 4, 10, 0, 0))).startswith("목표 익절 도달")


# ---------------------------------------------------------------------------
# 유예는 손절만 — 보유기간 초과 매도·장기보유 익절은 유예 5분 안에도 그대로 나간다
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("day,open_hour", [
    pytest.param((2027, 1, 5), 9, id="normal"), pytest.param((2027, 1, 4), 10, id="late_open")])
class TestGraceHoldsOnlyStopLoss:

    async def test_max_holding_sell_not_held_in_grace(self, monkeypatch, day, open_hour):
        judge = Judge(monkeypatch, FLAT)
        judge.stock.days_held = judge.stock.owner_strategy.max_holding_days = 7
        assert await judge(kst_dt(*day, open_hour, 0, 0)) == "보유기간 7일 초과 (한도: 7일)"
        assert await judge(kst_dt(*day, open_hour, 4, 59)) == "보유기간 7일 초과 (한도: 7일)"

    async def test_stale_take_profit_not_held_in_grace(self, monkeypatch, day, open_hour):
        judge = Judge(monkeypatch, FLAT, stale=True)
        assert await judge(kst_dt(*day, open_hour, 0, 0)) == "장기보유 종목 우선 청산: 수익률 1.00% (보유 1일)"
        assert await judge(kst_dt(*day, open_hour, 4, 59)) == "장기보유 종목 우선 청산: 수익률 1.00% (보유 1일)"


# ---------------------------------------------------------------------------
# 거래시간 설정을 못 읽으면 — 옛 식(9시 · 5분) · 예외를 밖으로 내지 않음 · 손절은 계속 판정
# ---------------------------------------------------------------------------

def _raise(exc):
    def get_market_hours(*_a, **_k):
        raise exc
    return get_market_hours


class TestUnreadableHoursFallsBack:

    @pytest.mark.parametrize("get_market_hours", [
        _raise(RuntimeError("boom")),
        _raise(ValueError("Unknown market: KRX")),
        lambda *_a, **_k: {},                          # market_open 키 없음
        lambda *_a, **_k: {"market_open": None},
        lambda *_a, **_k: {"market_open": "10:00"},    # 시각이 아닌 값
        lambda *_a, **_k: None,
    ], ids=["raises", "value_error", "no_key", "none_value", "str_value", "none_dict"])
    @pytest.mark.parametrize("day", [(2027, 1, 5), (2027, 1, 4)])
    async def test_old_formula_and_no_exception(self, monkeypatch, get_market_hours, day):
        monkeypatch.setattr(pm_mod, "MarketHours", SimpleNamespace(get_market_hours=get_market_hours))
        judge = Judge(monkeypatch, STOP)
        assert await judge(kst_dt(*day, 9, 0, 0)) is None
        assert await judge(kst_dt(*day, 9, 4, 59)) is None
        assert (await judge(kst_dt(*day, 9, 5, 0))).startswith("손절 실행")
        assert (await judge(kst_dt(*day, 10, 0, 0))).startswith("손절 실행")
        assert "개장 시각" in judge.mon.logger.warning.call_args.args[0]   # 조용히 넘어가지 않는다
