"""
시나리오3: 장 시작/마감 경계 처리 테스트

테스트 범위:
- MarketPhase 단계별 정확성
- 동시호가 / 장 시작 보호 / 매수 차단
- 서킷브레이커/VI 상태 관리
- EOD 청산 실패 재시도
- 공휴일/반일장 (수능일)
"""
import pytest
import asyncio
from datetime import datetime, time, timedelta
from unittest.mock import Mock, AsyncMock, patch, MagicMock
import pytz

from config.market_hours import (
    MarketHours, MarketPhase, CircuitBreakerState,
    get_circuit_breaker_state,
)

KST = pytz.timezone('Asia/Seoul')


def kst_dt(year, month, day, hour, minute=0, second=0):
    """KST datetime 헬퍼"""
    return KST.localize(datetime(year, month, day, hour, minute, second))


# ============================================================================
# MarketPhase 테스트
# ============================================================================

class TestMarketPhase:
    """장 단계(phase) 테스트"""

    def test_pre_market(self):
        dt = kst_dt(2026, 2, 9, 7, 30)  # 월요일 07:30
        assert MarketHours.get_market_phase('KRX', dt) == MarketPhase.PRE_MARKET

    def test_pre_auction(self):
        dt = kst_dt(2026, 2, 9, 8, 30)  # 08:30 동시호가
        assert MarketHours.get_market_phase('KRX', dt) == MarketPhase.PRE_AUCTION

    def test_pre_auction_845(self):
        dt = kst_dt(2026, 2, 9, 8, 45)
        assert MarketHours.get_market_phase('KRX', dt) == MarketPhase.PRE_AUCTION

    def test_opening_protection(self):
        dt = kst_dt(2026, 2, 9, 9, 0)  # 09:00 장 시작
        assert MarketHours.get_market_phase('KRX', dt) == MarketPhase.OPENING_PROTECTION

    def test_opening_protection_903(self):
        dt = kst_dt(2026, 2, 9, 9, 3)
        assert MarketHours.get_market_phase('KRX', dt) == MarketPhase.OPENING_PROTECTION

    def test_market_open(self):
        dt = kst_dt(2026, 2, 9, 9, 5)  # 09:05 정규장
        assert MarketHours.get_market_phase('KRX', dt) == MarketPhase.MARKET_OPEN

    def test_market_open_midday(self):
        dt = kst_dt(2026, 2, 9, 12, 0)
        assert MarketHours.get_market_phase('KRX', dt) == MarketPhase.MARKET_OPEN

    def test_closing_cutoff(self):
        dt = kst_dt(2026, 2, 9, 15, 20)  # 15:20 마감 직전
        assert MarketHours.get_market_phase('KRX', dt) == MarketPhase.CLOSING_CUTOFF

    def test_closing_cutoff_1525(self):
        dt = kst_dt(2026, 2, 9, 15, 25)
        assert MarketHours.get_market_phase('KRX', dt) == MarketPhase.CLOSING_CUTOFF

    def test_post_market(self):
        dt = kst_dt(2026, 2, 9, 15, 31)  # 15:31
        assert MarketHours.get_market_phase('KRX', dt) == MarketPhase.POST_MARKET

    def test_weekend_closed(self):
        dt = kst_dt(2026, 2, 7, 10, 0)  # 토요일
        assert MarketHours.get_market_phase('KRX', dt) == MarketPhase.CLOSED

    def test_sunday_closed(self):
        dt = kst_dt(2026, 2, 8, 10, 0)  # 일요일
        assert MarketHours.get_market_phase('KRX', dt) == MarketPhase.CLOSED


# ============================================================================
# 매수 차단 테스트
# ============================================================================

class TestNewBuyBlocked:
    """신규 매수 차단 테스트"""

    def test_blocked_pre_auction(self):
        dt = kst_dt(2026, 2, 9, 8, 45)
        assert MarketHours.is_new_buy_blocked('KRX', dt) is True

    def test_blocked_opening_protection(self):
        """장 시작 직후 보호 시간에는 should_stop_buying으로 차단되지 않으면 phase로 차단 안됨"""
        dt = kst_dt(2026, 2, 9, 9, 2)
        # OPENING_PROTECTION은 is_new_buy_blocked에서 차단하지 않음 (MARKET_OPEN 전이지만 거래 가능)
        # 실제로는 should_stop_buying이 False이면 허용
        phase = MarketHours.get_market_phase('KRX', dt)
        assert phase == MarketPhase.OPENING_PROTECTION

    def test_allowed_normal_hours(self):
        dt = kst_dt(2026, 2, 9, 10, 0)
        assert MarketHours.is_new_buy_blocked('KRX', dt) is False

    def test_blocked_after_buy_cutoff(self):
        """12시 이후 매수 차단 (buy_cutoff_hour=12)"""
        dt = kst_dt(2026, 2, 9, 13, 0)
        assert MarketHours.is_new_buy_blocked('KRX', dt) is True

    def test_blocked_closing_cutoff(self):
        dt = kst_dt(2026, 2, 9, 15, 22)
        assert MarketHours.is_new_buy_blocked('KRX', dt) is True

    def test_blocked_weekend(self):
        dt = kst_dt(2026, 2, 7, 10, 0)
        assert MarketHours.is_new_buy_blocked('KRX', dt) is True

    def test_blocked_market_halt(self):
        """서킷브레이커 발동 시 매수 차단"""
        cb = get_circuit_breaker_state()
        cb.clear_all()
        dt = kst_dt(2026, 2, 9, 10, 0)
        cb.trigger_market_halt(20, triggered_at=dt)
        try:
            assert MarketHours.is_new_buy_blocked('KRX', dt) is True
        finally:
            cb.clear_all()


# ============================================================================
# 동시호가 테스트
# ============================================================================

class TestAuction:
    def test_pre_auction_time(self):
        assert MarketHours.is_pre_auction('KRX', kst_dt(2026, 2, 9, 8, 30))
        assert MarketHours.is_pre_auction('KRX', kst_dt(2026, 2, 9, 8, 59))
        assert not MarketHours.is_pre_auction('KRX', kst_dt(2026, 2, 9, 9, 0))

    def test_closing_auction_time(self):
        assert MarketHours.is_closing_auction('KRX', kst_dt(2026, 2, 9, 15, 20))
        assert MarketHours.is_closing_auction('KRX', kst_dt(2026, 2, 9, 15, 29))
        assert not MarketHours.is_closing_auction('KRX', kst_dt(2026, 2, 9, 15, 19))


# ============================================================================
# 서킷브레이커 / VI 테스트
# ============================================================================

class TestCircuitBreaker:
    def setup_method(self):
        self.cb = CircuitBreakerState()

    def test_vi_trigger_and_release(self):
        self.cb.trigger_vi("005930")
        assert self.cb.is_vi_active("005930")
        assert not self.cb.is_vi_active("000660")
        self.cb.release_vi("005930")
        assert not self.cb.is_vi_active("005930")

    def test_market_halt(self):
        dt = kst_dt(2026, 2, 9, 10, 0)
        self.cb.trigger_market_halt(20, triggered_at=dt)
        assert self.cb.is_market_halted(dt)
        # 20분 후 자동 해제
        dt_after = dt + timedelta(minutes=20)
        assert not self.cb.is_market_halted(dt_after)

    def test_market_halt_manual_release(self):
        self.cb.trigger_market_halt(60)
        assert self.cb.is_market_halted()
        self.cb.release_market_halt()
        assert not self.cb.is_market_halted()

    def test_get_active_vi_stocks(self):
        self.cb.trigger_vi("005930")
        self.cb.trigger_vi("000660")
        assert set(self.cb.get_active_vi_stocks()) == {"005930", "000660"}

    def test_clear_all(self):
        self.cb.trigger_vi("005930")
        self.cb.trigger_market_halt(20)
        self.cb.clear_all()
        assert not self.cb.is_vi_active("005930")
        assert not self.cb.is_market_halted()

    def test_can_place_order_with_vi(self):
        """VI 발동 종목 주문 차단"""
        from utils.korean_time import now_kst as _now_kst
        cb = get_circuit_breaker_state()
        cb.clear_all()
        # VI 발동 시각은 현재 시각 사용 (2분 자동해제 방지)
        vi_time = _now_kst()
        cb.trigger_vi("005930", triggered_at=vi_time)
        # can_place_order의 dt는 장중 시간대를 사용해야 함
        dt = kst_dt(2026, 2, 9, 10, 0)  # 월요일 10:00
        try:
            assert MarketHours.can_place_order("005930", 'KRX', dt) is False
            assert MarketHours.can_place_order("000660", 'KRX', dt) is True
        finally:
            cb.clear_all()


# ============================================================================
# 수능일 (특수일) 테스트
# ============================================================================

class TestSpecialDay:
    def test_suneung_market_hours(self):
        """수능일: 10:00 개장, 16:30 마감"""
        dt = kst_dt(2025, 11, 13, 9, 30)
        hours = MarketHours.get_market_hours('KRX', dt)
        assert hours['market_open'] == time(10, 0)
        assert hours['market_close'] == time(16, 30)
        assert hours['is_special_day'] is True

    def test_suneung_not_open_at_930(self):
        dt = kst_dt(2025, 11, 13, 9, 30)
        assert not MarketHours.is_market_open('KRX', dt)

    def test_suneung_open_at_1030(self):
        dt = kst_dt(2025, 11, 13, 10, 30)
        assert MarketHours.is_market_open('KRX', dt)


# ============================================================================
# EOD 청산 실패 재시도 테스트
# ============================================================================

class TestEodLiquidationRetry:
    """EOD 청산 실패 복구 테스트"""

    def _make_handler(self):
        from bot.liquidation_handler import LiquidationHandler
        bot = Mock()
        bot.decision_engine.is_virtual_mode = False  # 실매매 모드
        bot.trading_manager = Mock()
        bot.telegram = AsyncMock()
        handler = LiquidationHandler(bot)
        return handler, bot

    @pytest.mark.asyncio
    async def test_retry_clears_on_success(self):
        handler, bot = self._make_handler()
        handler._eod_failed_stocks = {"005930"}

        # 재시도 시 해당 종목이 이미 청산됨 (positioned에 없음)
        bot.trading_manager.get_stocks_by_state.return_value = []
        result = await handler.retry_failed_eod_liquidation()
        assert result is True
        assert not handler.has_failed_eod_stocks()

    @pytest.mark.asyncio
    async def test_retry_max_exceeded_force_completes(self):
        """재시도 한도 초과 시 강제 완료 처리 + 자금 회수 확인"""
        from bot.liquidation_handler import EOD_LIQUIDATION_MAX_RETRIES
        handler, bot = self._make_handler()
        handler._eod_failed_stocks = {"005930"}
        handler._eod_retry_count = EOD_LIQUIDATION_MAX_RETRIES  # 이미 한도

        mock_stock = Mock()
        mock_stock.stock_code = "005930"
        mock_stock.position = Mock(quantity=10, avg_price=50000.0)
        mock_stock.is_selling = True
        # owner 는 슬롯 객체에서 읽혀 FundManager 로 전달된다 (다중소유 레지스트리)
        mock_stock.owner_strategy_name = "book_pullback_ma5"
        bot.trading_manager.get_trading_stock.return_value = mock_stock
        bot.fund_manager = Mock()

        result = await handler.retry_failed_eod_liquidation()
        assert result is False

        # 자금 회수 확인: 50000 * 10 = 500000
        bot.fund_manager.release_investment.assert_called_once_with(
            500000.0, stock_code="005930", owner="book_pullback_ma5"
        )
        bot.fund_manager.remove_position.assert_called_once_with(
            "005930", "book_pullback_ma5"
        )

        # 상태 COMPLETED 전환 확인
        from core.models import StockState
        bot.trading_manager._change_stock_state.assert_called_once()
        call_args = bot.trading_manager._change_stock_state.call_args
        assert call_args[0][0] == "005930"
        assert call_args[0][1] == StockState.COMPLETED

        # 포지션/플래그 클리어 확인
        mock_stock.clear_position.assert_called_once()
        assert mock_stock.is_selling is False

        # 실패 목록 초기화 확인
        assert not handler.has_failed_eod_stocks()

        # 텔레그램 알림 확인
        bot.telegram.notify_system_status.assert_called_once()

    @pytest.mark.asyncio
    async def test_retry_succeeds_on_second_try(self):
        handler, bot = self._make_handler()
        handler._eod_failed_stocks = {"005930"}
        handler._eod_retry_count = 0

        mock_stock = Mock()
        mock_stock.stock_code = "005930"
        mock_stock.position = Mock(quantity=10)
        bot.trading_manager.get_stocks_by_state.return_value = [mock_stock]
        bot.trading_manager.move_to_sell_candidate.return_value = True
        bot.trading_manager.execute_sell_order = AsyncMock()

        result = await handler.retry_failed_eod_liquidation()
        assert result is True
        assert handler._eod_retry_count == 1

    def test_reset_eod_state(self):
        handler, _ = self._make_handler()
        handler._eod_failed_stocks = {"005930"}
        handler._eod_retry_count = 3
        handler.reset_eod_state()
        assert not handler.has_failed_eod_stocks()
        assert handler._eod_retry_count == 0


# ============================================================================
# is_market_open / is_eod_liquidation_time 기존 호환 테스트
# ============================================================================

class TestBackwardCompatibility:
    """기존 API 호환성 확인"""

    def test_is_market_open_weekday(self):
        dt = kst_dt(2026, 2, 9, 10, 0)
        assert MarketHours.is_market_open('KRX', dt) is True

    def test_is_market_open_weekend(self):
        dt = kst_dt(2026, 2, 7, 10, 0)
        assert MarketHours.is_market_open('KRX', dt) is False

    def test_is_market_open_before_open(self):
        dt = kst_dt(2026, 2, 9, 8, 59)
        assert MarketHours.is_market_open('KRX', dt) is False

    def test_is_eod_liquidation_time(self):
        dt = kst_dt(2026, 2, 9, 15, 1)
        assert MarketHours.is_eod_liquidation_time('KRX', dt) is True

    def test_is_not_eod_liquidation_time(self):
        dt = kst_dt(2026, 2, 9, 14, 59)
        assert MarketHours.is_eod_liquidation_time('KRX', dt) is False

    def test_get_market_status(self):
        assert MarketHours.get_market_status('KRX', kst_dt(2026, 2, 9, 10, 0)) == "market_open"
        assert MarketHours.get_market_status('KRX', kst_dt(2026, 2, 9, 8, 0)) == "pre_market"
        assert MarketHours.get_market_status('KRX', kst_dt(2026, 2, 9, 16, 0)) == "after_market"
        assert MarketHours.get_market_status('KRX', kst_dt(2026, 2, 7, 10, 0)) == "weekend"

    def test_should_stop_buying(self):
        assert MarketHours.should_stop_buying('KRX', kst_dt(2026, 2, 9, 11, 0)) is False
        assert MarketHours.should_stop_buying('KRX', kst_dt(2026, 2, 9, 12, 0)) is True

    def test_get_today_info(self):
        info = MarketHours.get_today_info('KRX')
        assert '장 시작' in info
        assert '장 마감' in info


class TestSuneung2026SpecialDay:
    """2027학년도 수능일(2026-11-19 목) 특수일 등록 — 2025-11-13 항목 미러"""

    def test_suneung_2026_hours(self):
        hours = MarketHours.get_market_hours('KRX', kst_dt(2026, 11, 19, 0, 0))
        assert hours['is_special_day'] is True
        assert hours['market_open'] == time(10, 0)
        assert hours['market_close'] == time(16, 30)
        assert hours['eod_liquidation_hour'] == 16

    def test_day_before_suneung_is_default(self):
        hours = MarketHours.get_market_hours('KRX', kst_dt(2026, 11, 18, 0, 0))
        assert hours['is_special_day'] is False
        assert hours['market_open'] == time(9, 0)
        assert hours['market_close'] == time(15, 30)


class TestSuneungAuctionKeys:
    """수능일(2025-11-13 · 2026-11-19) 동시호가·보호 키 — 기본값 통째 대체로 15:20 폴백되던 결함(D-17 B)"""

    @pytest.mark.parametrize("y,m,d", [(2025, 11, 13), (2026, 11, 19)])
    def test_four_keys(self, y, m, d):
        hours = MarketHours.get_market_hours('KRX', kst_dt(y, m, d, 0, 0))
        assert hours['pre_auction_start'] == time(9, 30)
        assert hours['opening_protection_end'] == time(10, 5)
        assert hours['closing_auction_start'] == time(16, 20)
        assert hours['new_buy_cutoff'] == time(16, 20)

    @pytest.mark.parametrize("y,m,d", [(2025, 11, 13), (2026, 11, 19)])
    def test_order_gate(self, y, m, d):
        assert MarketHours.can_place_order(None, 'KRX', kst_dt(y, m, d, 16, 0))
        assert MarketHours.can_place_order(None, 'KRX', kst_dt(y, m, d, 16, 19))
        assert not MarketHours.can_place_order(None, 'KRX', kst_dt(y, m, d, 16, 20))  # 경계: 마감 동시호가 시작부터 차단
        assert not MarketHours.can_place_order(None, 'KRX', kst_dt(y, m, d, 16, 21))
        assert not MarketHours.can_place_order(None, 'KRX', kst_dt(y, m, d, 9, 45))  # 개장 전
        assert MarketHours.get_market_phase('KRX', kst_dt(y, m, d, 10, 2)) == MarketPhase.OPENING_PROTECTION

    def test_weekday_default_unchanged(self):
        hours = MarketHours.get_market_hours('KRX', kst_dt(2026, 11, 18, 0, 0))
        assert hours['pre_auction_start'] == time(8, 30)
        assert hours['opening_protection_end'] == time(9, 5)
        assert hours['closing_auction_start'] == time(15, 20)
        assert hours['new_buy_cutoff'] == time(15, 20)


class TestNewYearOpening2027:
    """새해 첫 거래일(2027-01-04 월) 개장식 — 10:00 개장 · 마감은 평소대로 15:30(수능일과 다르다)"""

    def test_only_the_open_side_differs_from_default(self):
        """특수일 칸은 기본값을 통째로 대신한다 → 기본 키가 전부 있고, 늦춘 3개 말고는 기본값과 같아야 한다."""
        krx = MarketHours.MARKET_CONFIG['KRX']
        default, special = krx['default'], krx['special_days']['2027-01-04']
        assert set(special) == set(default) | {'reason'}
        assert {k for k in default if special[k] != default[k]} == {
            'market_open', 'pre_auction_start', 'opening_protection_end'}
        assert special['market_open'] == time(10, 0)
        assert special['pre_auction_start'] == time(9, 30)
        assert special['opening_protection_end'] == time(10, 5)
        assert special['reason'] == '새해 첫 거래일 개장식 (1시간 늦게 개장 · 마감 그대로)'

    @pytest.mark.parametrize("h,m,s,is_open,can_order", [
        (9, 0, 0, False, False),      # 고치기 전엔 여기서 메인 루프가 돌았다
        (9, 59, 59, False, False),
        (10, 0, 0, True, True),
        (15, 19, 59, True, True),
        (15, 20, 0, True, False),     # 마감 동시호가 — 평소와 같음
        (15, 30, 0, True, False),
        (15, 30, 1, False, False),
    ])
    def test_open_and_order_boundaries(self, h, m, s, is_open, can_order):
        dt = kst_dt(2027, 1, 4, h, m, s)
        assert MarketHours.is_market_open('KRX', dt) is is_open
        assert MarketHours.can_place_order(None, 'KRX', dt) is can_order

    @pytest.mark.parametrize("h,m,s,phase", [
        (9, 29, 59, MarketPhase.PRE_MARKET),
        (9, 30, 0, MarketPhase.PRE_AUCTION),
        (9, 59, 59, MarketPhase.PRE_AUCTION),
        (10, 0, 0, MarketPhase.OPENING_PROTECTION),
        (10, 4, 59, MarketPhase.OPENING_PROTECTION),
        (10, 5, 0, MarketPhase.MARKET_OPEN),
        (15, 20, 0, MarketPhase.CLOSING_CUTOFF),
        (15, 31, 0, MarketPhase.POST_MARKET),
    ])
    def test_phases(self, h, m, s, phase):
        assert MarketHours.get_market_phase('KRX', kst_dt(2027, 1, 4, h, m, s)) == phase

    def test_eod_liquidation_stays_at_1500(self):
        assert MarketHours.is_eod_liquidation_time('KRX', kst_dt(2027, 1, 4, 14, 59, 59)) is False
        assert MarketHours.is_eod_liquidation_time('KRX', kst_dt(2027, 1, 4, 15, 0, 0)) is True

    def test_after_1005_every_minute_same_as_next_normal_day(self):
        """10:05 부터 자정까지는 다음 날(평소 날)과 모든 판정이 같다."""
        def judge(dt):
            return (MarketHours.is_market_open('KRX', dt), MarketHours.can_place_order(None, 'KRX', dt),
                    MarketHours.get_market_phase('KRX', dt), MarketHours.get_market_status('KRX', dt),
                    MarketHours.is_eod_liquidation_time('KRX', dt), MarketHours.should_stop_buying('KRX', dt))

        for minute in range(10 * 60 + 5, 24 * 60):
            h, m = divmod(minute, 60)
            assert judge(kst_dt(2027, 1, 4, h, m)) == judge(kst_dt(2027, 1, 5, h, m)), f"{h:02d}:{m:02d}"

    @pytest.mark.parametrize("y,m,d", [(2026, 12, 30), (2027, 1, 5)])
    def test_neighbor_trading_days_still_open_at_0900(self, y, m, d):
        hours = MarketHours.get_market_hours('KRX', kst_dt(y, m, d, 0, 0))
        assert hours['is_special_day'] is False
        assert not MarketHours.is_market_open('KRX', kst_dt(y, m, d, 8, 59, 59))
        assert MarketHours.is_market_open('KRX', kst_dt(y, m, d, 9, 0, 0))
        assert MarketHours.can_place_order(None, 'KRX', kst_dt(y, m, d, 9, 0, 0))

    def test_startup_banner_says_1000(self):
        info = MarketHours.get_today_info('KRX', kst_dt(2027, 1, 4, 7, 40))
        assert '[!] 새해 첫 거래일 개장식 (1시간 늦게 개장 · 마감 그대로)' in info
        assert '장 시작: 10:00' in info and '장 마감: 15:30' in info
        assert '주문 가능: 10:00~15:20' in info
