"""
포지션 모니터링 모듈

보유 종목 현재가 업데이트 및 손익절 모니터링
"""
import asyncio
import os
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, TYPE_CHECKING, Optional

from .. import observe_lines
from ..models import TradingStock, StockState
from strategies.base import SignalType
from utils.logger import setup_logger
from utils.rate_limited_logger import RateLimitedLogger
from utils.korean_time import now_kst, is_market_open
from .corp_action_price_alert import CorpActionPriceAlertHook, is_alert_enabled
from config.constants import (
    STALE_SELL_PROFIT_THRESHOLD,
    STALE_SELL_LOSS_THRESHOLD,
    TRAILING_STOP_ACTIVATION_RATE,
    TRAILING_STOP_CALLBACK_RATE,
)
from config.market_hours import MarketHours

# Circuit Breaker 상수
CB_MAX_FAILURES = 3           # 일반 오류 circuit breaker 활성화 실패 횟수
CB_COOLDOWN_MINUTES = 30      # circuit breaker 대기 시간 (분)
CB_SYSTEM_ALERT_THRESHOLD = 5 # 시스템 경고 임계값 (동시 활성 종목 수)

# 매도 판정 가격 재확인 (2026-12-17 사장님 「지금 고치기」 · 11-25 016920 튄 호가 1번에 익절)
#   가격 문턱 매도 신호 순간, 판정가와 이번 루프 수집기 값(position.current_price)의 수익률 차가
#   이 값을 «넘으면» KIS 현재가를 즉시 1회 더 묻는다 → PositionMonitor._confirm_sell_price.
SELL_PRICE_RECHECK_GAP = 0.03
SELL_PRICE_RECHECK_ENV = "SELL_PRICE_RECHECK"
SELL_PRICE_RECHECK_TAG = "[매도가격재확인]"
_SELL_PRICE_RECHECK_OFF = frozenset({"off", "0", "false", "no", "disable", "disabled"})


def is_sell_price_recheck_enabled() -> bool:
    """킬 스위치 — 호출 시점에 읽는다. off/0/false/no/disable/disabled(대소문자·공백 무시)만 끈다 —
    미설정·오타는 켬(CORP_ACTION_PRICE_ALERT · OBSERVE_LINES 와 같은 꼴)."""
    raw = os.environ.get(SELL_PRICE_RECHECK_ENV)
    return raw is None or raw.strip().lower() not in _SELL_PRICE_RECHECK_OFF


if TYPE_CHECKING:
    from .stock_state_manager import StockStateManager
    from .order_completion_handler import OrderCompletionHandler
    from ..intraday_stock_manager import IntradayStockManager
    from ..data_collector import RealTimeDataCollector


class PositionMonitor:
    """
    포지션 모니터링 관리자

    주요 기능:
    1. 종목 상태 모니터링 루프
    2. 포지션 현재가 업데이트
    3. 손익절 조건 체크
    4. 매도 실행
    """

    def __init__(self, state_manager: 'StockStateManager',
                 completion_handler: 'OrderCompletionHandler',
                 intraday_manager: 'IntradayStockManager',
                 data_collector: 'RealTimeDataCollector') -> None:
        """
        초기화

        Args:
            state_manager: 종목 상태 관리자
            completion_handler: 주문 체결 처리자
            intraday_manager: 장중 종목 관리자
            data_collector: 실시간 데이터 수집기
        """
        self.state_manager = state_manager
        self.completion_handler = completion_handler
        self.intraday_manager = intraday_manager
        self.data_collector = data_collector
        self.logger = RateLimitedLogger(setup_logger(__name__))

        # 모니터링 설정
        self.is_monitoring = False
        self.monitor_interval = 3  # 3초마다 상태 체크 (체결 확인 빠르게)

        # decision_engine은 나중에 설정됨 (순환 참조 방지)
        self.decision_engine = None

        # fund_manager (나중에 set_fund_manager로 설정)
        self.fund_manager = None

        # paper_trading 모드 캐싱
        self._paper_trading = False

        # 전략 (sell signal 생성용, 나중에 set_strategy로 설정)
        self._strategy = None

        # 로깅 플래그
        self._sell_check_logged = False

        # Circuit Breaker 상태
        self._sell_fail_counts: Dict[str, int] = {}      # 종목별 연속 실패 횟수
        self._sell_fail_times: Dict[str, datetime] = {}   # 종목별 circuit breaker 활성화 시각
        self._system_alert_fired = False                   # 시스템 경고 발송 여부 (1회만)

        # Emergency Sell Path: 재시도 타이밍 관리
        self._last_pending_retry_time: Optional[datetime] = None   # 마지막 retry 시각
        self._last_pending_summary_time: Optional[datetime] = None  # 마지막 요약 로그 시각
        self._RETRY_INTERVAL_MINUTES = 5    # 재시도 간격 (분)
        self._SUMMARY_INTERVAL_MINUTES = 30  # 요약 로그 간격 (분)

    def set_decision_engine(self, decision_engine: Any) -> None:
        """매매 판단 엔진 설정 (순환 참조 방지를 위해 별도 메서드)"""
        self.decision_engine = decision_engine

    def set_strategy(self, strategy: Any) -> None:
        """전략 설정 (매도 시그널 생성용)"""
        self._strategy = strategy

    async def start_monitoring(self) -> None:
        """종목 상태 모니터링 시작"""
        self.is_monitoring = True
        self.logger.info("종목 상태 모니터링 시작")

        while self.is_monitoring:
            try:
                if not is_market_open():
                    await asyncio.sleep(60)  # 장 마감 시 1분 대기
                    continue

                await self._monitor_stock_states()
                await asyncio.sleep(self.monitor_interval)

            except Exception as e:
                self.logger.error(f"종목 상태 모니터링 오류: {e}")
                await asyncio.sleep(10)

    async def check_positions_once(self) -> None:
        """보유종목 1회 체크 (현재가 업데이트 + 매도 판단, 메인루프에서 호출)"""
        try:
            await self._monitor_stock_states()
        except Exception as e:
            self.logger.error(f"보유종목 1회 체크 오류: {e}")

    async def _monitor_stock_states(self) -> None:
        """종목 상태 모니터링"""
        try:
            # 주문 완료 확인
            await self.completion_handler.check_order_completions()

            # 포지션 현재가 업데이트
            await self._update_position_prices()

            # 보유 종목 매도 판단 (손익절 체크)
            await self._check_positioned_stocks_for_sell()

            # Emergency Sell Path: 미저장 매도 기록 재시도 및 요약 로그
            await self._check_pending_sell_retries()

        except Exception as e:
            self.logger.error(f"종목 상태 모니터링 중 오류: {e}")

    async def _update_position_prices(self) -> None:
        """포지션 현재가 업데이트"""
        try:
            positioned_stocks = list(
                self.state_manager.stocks_by_state[StockState.POSITIONED].values()
            )

            for trading_stock in positioned_stocks:
                if trading_stock.position:
                    # 현재가 조회
                    price_data = self.data_collector.get_stock(trading_stock.stock_code)
                    if price_data and price_data.last_price > 0:
                        try:
                            current_price = float(price_data.last_price)
                            if current_price > 0:
                                trading_stock.position.update_current_price(current_price)
                        except (ValueError, TypeError) as e:
                            self.logger.warning(f"{trading_stock.stock_code} 현재가 변환 실패: {e}")

        except Exception as e:
            self.logger.error(f"포지션 현재가 업데이트 오류: {e}")

    async def _check_positioned_stocks_for_sell(self) -> None:
        """보유 종목 매도 판단 (손익절 체크)"""
        try:
            positioned_stocks = list(
                self.state_manager.stocks_by_state[StockState.POSITIONED].values()
            )

            if not positioned_stocks:
                return

            # 최초 1회만 로깅 (너무 많은 로그 방지)
            if not self._sell_check_logged:
                self.logger.info(
                    f"보유 종목 손익절 체크 시작: {len(positioned_stocks)}개 종목"
                )
                self._sell_check_logged = True

            for trading_stock in positioned_stocks:
                if not trading_stock.position:
                    continue

                # decision_engine이 설정되어 있어야 매도 판단 가능
                if not self.decision_engine:
                    continue

                obs_tick_start = time.perf_counter()  # [관측-가격나이] 이 틱의 기록만 보게 하는 표식(로그 전용)
                try:
                    await self._analyze_sell_for_stock(trading_stock)
                except Exception as e:
                    self.logger.error(f"{trading_stock.stock_code} 매도 판단 오류: {e}")
                # [관측-가격나이] 신호 없는 틱 — 폴백·건너뜀·나이 문턱 초과 · 종목당 60초 1줄+생략(판정 불변 · 예외 삼킴)
                self._observe_price_quiet_tick(trading_stock, obs_tick_start)

        except Exception as e:
            self.logger.error(f"보유 종목 매도 판단 오류: {e}")

    async def _analyze_sell_for_stock(self, trading_stock: TradingStock) -> None:
        """개별 종목 매도 판단"""
        try:
            stock_code = trading_stock.stock_code

            # 현재가 조회 - 손익절 정확성을 위해 API 직접 호출 우선
            current_price = await self._get_current_price(stock_code)

            # 현재가 조회 실패 시 종료
            if current_price is None or current_price <= 0:
                self.logger.debug(f"{stock_code} 현재가 조회 실패 - 손익절 체크 스킵")
                return

            # 간단한 손익절 체크
            if trading_stock.position:
                buy_price = float(trading_stock.position.avg_price)
                current_price = float(current_price)
                profit_rate = (current_price - buy_price) / buy_price

                # [기업행위 의심] 기준가 불연속 경보 — 실전 전용 · 로그/텔레그램만 · 판정 불변
                # (2026-10-10 사장님 (a′)). 예외는 안에서 삼킨다. 손익절 보류는 (a)안 몫.
                self._corp_action_price_alert(trading_stock, profit_rate)

                # 개장 뒤 5분에는 손절 체크 안 함 (익절만) — 평소 09:00~09:05 · 특수일은 그날 개장 시각부터
                current_time = now_kst()
                try:
                    market_open = MarketHours.get_market_hours('KRX', current_time)['market_open']
                    opened_at = current_time.replace(
                        hour=market_open.hour, minute=market_open.minute, second=0, microsecond=0)
                    is_before_rebalancing = opened_at <= current_time < opened_at + timedelta(minutes=5)
                except Exception as e:
                    # 거래시간 설정을 못 읽어도 매도 판단은 멈추지 않는다 — 평소 개장(09:00) 기준
                    self.logger.warning(f"개장 시각 조회 실패 — 손절 유예를 09:00~09:05 로 판정: {e}")
                    is_before_rebalancing = (
                        current_time.hour == 9 and
                        current_time.minute < 5
                    )

                # 장기보유 종목 우선 청산 (더 타이트한 임계값 적용)
                if getattr(trading_stock, 'is_stale', False) is True:
                    if profit_rate > STALE_SELL_PROFIT_THRESHOLD:
                        current_price = self._confirm_sell_price(
                            trading_stock, current_price, buy_price, '장기보유 익절',
                            lambda p, r: r > STALE_SELL_PROFIT_THRESHOLD)
                        if current_price is None:
                            return  # 재조회 값이 조건 아님 → 이번 틱 보류
                        profit_rate = (current_price - buy_price) / buy_price
                        reason = (
                            f"장기보유 종목 우선 청산: 수익률 {profit_rate:.2%} "
                            f"(보유 {getattr(trading_stock, 'days_held', '?')}일)"
                        )
                        self.logger.info(
                            f"🕐 {stock_code} {reason}"
                        )
                        await self._execute_sell(trading_stock, current_price, reason)
                        return

                    if not is_before_rebalancing and profit_rate <= -STALE_SELL_LOSS_THRESHOLD:
                        current_price = self._confirm_sell_price(
                            trading_stock, current_price, buy_price, '장기보유 손절',
                            lambda p, r: r <= -STALE_SELL_LOSS_THRESHOLD)
                        if current_price is None:
                            return  # 재조회 값이 조건 아님 → 이번 틱 보류
                        profit_rate = (current_price - buy_price) / buy_price
                        reason = (
                            f"장기보유 종목 손절: 수익률 {profit_rate:.2%} "
                            f"(<= -{STALE_SELL_LOSS_THRESHOLD:.0%}, "
                            f"보유 {getattr(trading_stock, 'days_held', '?')}일)"
                        )
                        self.logger.info(
                            f"🕐 {stock_code} {reason}"
                        )
                        await self._execute_sell(trading_stock, current_price, reason)
                        return

                # 보유기간 초과 체크 (max_holding_days, 우선순위: stale > trailing > max_holding > take_profit > strategy_signal)
                # 우선순위: trading_stock.owner_strategy → self._strategy
                strategy_for_sell = trading_stock.owner_strategy or self._strategy
                if strategy_for_sell and getattr(strategy_for_sell, 'max_holding_days', None) is not None:
                    days_held = getattr(trading_stock, 'days_held', None)
                    if days_held is None:
                        # VirtualTradingManager 경유로 days_held 계산 시도
                        if (self.decision_engine and
                                hasattr(self.decision_engine, 'virtual_trading') and
                                self.decision_engine.virtual_trading is not None):
                            # 슬롯별 매수기록ID 로 조회 — 같은 종목을 여러 전략이
                            # 보유해도 이 슬롯의 보유기간만 정확히 반영한다.
                            rid = getattr(trading_stock, '_virtual_buy_record_id', None)
                            days_held = self.decision_engine.virtual_trading.get_days_held(
                                stock_code, rid)
                        else:
                            days_held = 0
                    # 연속 운영(무재시작) 중 days_held 가 0/None 으로 고착되면 max_hold
                    # 백스톱이 영영 미발동한다 → 매수 체결 시각(last_buy_time)에서 거래일
                    # 수를 직접 보강. 당일 매수는 거래일 0이라 조기매도되지 않는다
                    # (사전-실전 감사 #9, 2026-06-24).
                    if not days_held and getattr(trading_stock, 'last_buy_time', None) is not None:
                        try:
                            from utils.korean_holidays import count_trading_days_between
                            days_held = count_trading_days_between(
                                trading_stock.last_buy_time, now_kst()
                            )
                        except Exception:
                            pass
                    max_days = strategy_for_sell.max_holding_days
                    if isinstance(days_held, int) and days_held >= max_days:
                        reason = f"보유기간 {days_held}일 초과 (한도: {max_days}일)"
                        self.logger.info(f"{stock_code} {reason}")
                        await self._execute_sell(trading_stock, current_price, reason)
                        return

                # 트레일링 스톱 체크
                # ★전략-소유 포지션은 공통 트레일링(+5%/-3%)을 적용하지 않는다.
                # 전략별 손익비(tp/sl)·max_hold·고유 청산(MA/EMA trail 등)이 governing —
                # 멀티버스 백테스트와 정합(사장님 결정 2026-06-24 "전략별 손익비 우선").
                # 공통 트레일링은 비전략(레거시) 포지션에만 안전망으로 유지한다.
                if strategy_for_sell is None:
                    self._check_trailing_stop(trading_stock, current_price, buy_price, profit_rate)
                    if trading_stock.trailing_stop_activated:
                        trailing_stop_price = (
                            trading_stock.highest_price_since_buy
                            * (1 - TRAILING_STOP_CALLBACK_RATE)
                        )
                        if current_price <= trailing_stop_price:
                            current_price = self._confirm_sell_price(
                                trading_stock, current_price, buy_price, '트레일링',
                                lambda p, r: p <= trailing_stop_price)
                            if current_price is None:
                                return  # 재조회 값이 조건 아님 → 이번 틱 보류
                            profit_rate = (current_price - buy_price) / buy_price
                            reason = (
                                f"트레일링 스톱 매도: 현재가 {current_price:,.0f}원 "
                                f"<= 최고가({trading_stock.highest_price_since_buy:,.0f}원) "
                                f"대비 -{TRAILING_STOP_CALLBACK_RATE:.0%} "
                                f"(수익률 {profit_rate:.2%})"
                            )
                            self.logger.info(f"{stock_code} {reason}")
                            await self._execute_sell(trading_stock, current_price, reason)
                            return

                # 목표 익절률 체크
                # ★음수 tp 방어: 갭업 체결 등으로 target_profit_rate가 음수로 산정되면
                #   "profit_rate >= 음수" 가 매수 직후 즉시 참이 되어 조기 청산된다
                #   (089970 2026-06-12). 양수일 때만 익절 판정에 진입한다.
                if hasattr(trading_stock, 'target_profit_rate') and trading_stock.target_profit_rate \
                        and trading_stock.target_profit_rate > 0:
                    if profit_rate >= trading_stock.target_profit_rate:
                        current_price = self._confirm_sell_price(
                            trading_stock, current_price, buy_price, '익절',
                            lambda p, r: r >= trading_stock.target_profit_rate)
                        if current_price is None:
                            return  # 재조회 값이 조건 아님 → 이번 틱 보류
                        profit_rate = (current_price - buy_price) / buy_price
                        reason = (
                            f"목표 익절 도달 ({profit_rate:.2%} >= "
                            f"{trading_stock.target_profit_rate:.2%})"
                        )
                        self.logger.info(f"{stock_code} 익절 신호: {reason}")
                        await self._execute_sell(trading_stock, current_price, reason)
                        return

                # 손절률 체크 (리밸런싱 전에는 스킵)
                if not is_before_rebalancing:
                    if hasattr(trading_stock, 'stop_loss_rate') and trading_stock.stop_loss_rate:
                        if profit_rate <= -trading_stock.stop_loss_rate:
                            current_price = self._confirm_sell_price(
                                trading_stock, current_price, buy_price, '손절',
                                lambda p, r: r <= -trading_stock.stop_loss_rate)
                            if current_price is None:
                                return  # 재조회 값이 조건 아님 → 이번 틱 보류
                            profit_rate = (current_price - buy_price) / buy_price
                            reason = (
                                f"손절 실행 ({profit_rate:.2%} <= "
                                f"-{trading_stock.stop_loss_rate:.2%})"
                            )
                            self.logger.info(f"{stock_code} 손절 신호: {reason}")
                            await self._execute_sell(trading_stock, current_price, reason)
                            return

                # 전략 매도 시그널 체크 (손익절 안 걸린 경우)
                # 우선순위: trading_stock.owner_strategy → self._strategy
                if strategy_for_sell and hasattr(strategy_for_sell, 'generate_signal'):
                    try:
                        # 장중 데이터 조회 (intraday)
                        intraday_data = None
                        price_data = self.data_collector.get_stock(stock_code)
                        if price_data and hasattr(price_data, 'ohlcv_data') and len(price_data.ohlcv_data) > 0:
                            import pandas as pd
                            intraday_data = pd.DataFrame(price_data.ohlcv_data)
                            # OHLCVData 데이터클래스 필드명 → 전략이 기대하는 표준 컬럼명으로 변환
                            _col_map = {
                                'open_price': 'open',
                                'high_price': 'high',
                                'low_price': 'low',
                                'close_price': 'close',
                            }
                            intraday_data = intraday_data.rename(
                                columns={k: v for k, v in _col_map.items() if k in intraday_data.columns}
                            )

                        if intraday_data is not None and len(intraday_data) > 0:
                            signal = strategy_for_sell.generate_signal(
                                stock_code, intraday_data, timeframe='intraday'
                            )
                            if signal and signal.signal_type in (SignalType.SELL, SignalType.STRONG_SELL):
                                reason = ", ".join(signal.reasons) if signal.reasons else f"{strategy_for_sell.name} 매도신호"
                                self.logger.info(f"{stock_code} 전략 매도 신호: {reason} (신뢰도: {signal.confidence}%)")
                                await self._execute_sell(trading_stock, current_price, reason)
                                return
                    except Exception as strategy_err:
                        self.logger.warning(f"{stock_code} 전략 매도신호 생성 오류: {strategy_err}")

        except Exception as e:
            self.logger.error(f"{trading_stock.stock_code} 매도 분석 오류: {e}")

    async def _get_current_price(self, stock_code: str) -> Optional[float]:
        """
        현재가 조회 (여러 소스에서 시도)

        Args:
            stock_code: 종목 코드

        Returns:
            현재가 또는 None
        """
        current_price = None
        # [관측-가격나이] 메모(로그 전용 · 판정·반환값 불변) — 지역 변수만 두고 기록은 맨 끝에 한 번.
        obs_source = None        # 판정에 넘기는 값이 나온 단(api/cache/data_collector)
        obs_api = 'none'         # 1단 결과: ok / none / error
        obs_carrier = None       # 2·3단 값의 수신 시각을 들고 있는 객체(캐시 dict · 수집기 Stock)
        obs_t0 = time.perf_counter()

        # 1. API 직접 호출 (최신 가격, 손익절 판단에 가장 정확)
        try:
            current_price_info = self.intraday_manager.get_current_price_for_sell(stock_code)
            if current_price_info:
                current_price = current_price_info.get('current_price')
                # 기준가(stck_sdpr) 보관 — [기업행위 의심] 경보용 · 실전 전용 · 반환값 불변
                self._corp_action_remember_base(stock_code, current_price_info)
        except Exception as api_err:
            obs_api = 'error'
            self.logger.warning(f"{stock_code} 현재가 API 조회 실패: {api_err}")
        obs_api_sec = time.perf_counter() - obs_t0
        if current_price is not None:
            obs_source, obs_api = observe_lines.SOURCE_API, 'ok'

        # 2. 캐시된 현재가 폴백 (API 실패 시)
        if current_price is None:
            current_price_info = self.intraday_manager.get_cached_current_price(stock_code)
            if current_price_info:
                current_price = current_price_info.get('current_price')
                obs_source, obs_carrier = observe_lines.SOURCE_CACHE, current_price_info
                self.logger.debug(f"{stock_code} 캐시된 현재가 사용: {current_price:,.0f}원")

        # 3. data_collector fallback (최종 수단)
        if current_price is None:
            price_data = self.data_collector.get_stock(stock_code)
            if price_data and price_data.last_price > 0:
                current_price = price_data.last_price
                obs_source, obs_carrier = observe_lines.SOURCE_COLLECTOR, price_data
                self.logger.debug(
                    f"{stock_code} data_collector 현재가 사용: {current_price:,.0f}원"
                )

        self._observe_note_price(stock_code, current_price, obs_source, obs_api, obs_api_sec, obs_carrier)
        return current_price

    def _confirm_sell_price(self, trading_stock: TradingStock, signal_price: float, buy_price: float,
                            kind: str, still_triggers: Callable[[float, float], bool]) -> Optional[float]:
        """가격 문턱 매도 신호 순간의 판정가 확인 (2026-12-17 「지금 고치기」 · 11-25 016920).

        판정가(`_get_current_price`)와 이번 루프 수집기 값(`position.current_price`)의 수익률 차가
        `SELL_PRICE_RECHECK_GAP` 를 넘을 때만 KIS 현재가를 «즉시» 1회 더 묻고 그 값으로 같은 조건
        (`still_triggers(가격, 수익률)`)을 다시 본다(다음 틱까지 기다리지 않는다 — 진짜 손절을 늦추지 않게).

        반환 = 팔 가격 또는 None:
          · 판정가 — 차 ≤ 문턱 · 비교값 없음(0) · 킬 스위치 off · 재조회 실패(None·예외·0원·차단기 열림)
            · 이 함수 안 예외 → 기존 동작 그대로(손절을 막지 않는 쪽)
          · 재조회가 — 재조회 값으로도 조건
          · None — 재조회 값이 조건 아님 → 이번 틱은 팔지 않는다(다음 틱 ≈3초 뒤 처음부터 다시 판정)
        비교값의 나이는 판정에 쓰지 않는다(로그만): 심판은 재조회 값이고 비교값은 «재조회를 할지» 만 정한다.
        오래된 비교값(조회 장애 뒤)이면 재조회가 한 번 더 붙을 뿐 판정은 새로 받은 두 값으로 한다.
        """
        if not is_sell_price_recheck_enabled():
            return signal_price
        code = trading_stock.stock_code
        try:
            ref_price = float(getattr(trading_stock.position, 'current_price', 0) or 0)
            if ref_price <= 0 or buy_price <= 0:
                return signal_price
            gap = abs(signal_price - ref_price) / buy_price
            if gap <= SELL_PRICE_RECHECK_GAP:
                return signal_price
            recheck, fail = None, None
            try:
                info = self.intraday_manager.get_current_price_for_sell(code)
                recheck = float(info.get('current_price') or 0) if info else None
            except Exception as e:
                fail = f"{type(e).__name__}: {e}"
            confirmed = False
            if recheck is None or recheck <= 0:
                result = signal_price
                verdict = f"재조회 실패({fail or recheck}) → 기존대로 판정가로 매도"
            else:
                recheck_rate = (recheck - buy_price) / buy_price
                if still_triggers(recheck, recheck_rate):
                    result, confirmed = recheck, True
                    verdict = f"재조회 {recheck:,.0f}({recheck_rate:+.2%}) → 조건 그대로 · 재조회가로 매도"
                else:
                    result = None
                    verdict = (f"재조회 {recheck:,.0f}({recheck_rate:+.2%}) → 조건 아님 · "
                               f"이번 틱 보류(다음 틱 다시 판정)")
        except Exception as e:
            self.logger.warning(
                f"{SELL_PRICE_RECHECK_TAG} {code} 확인 오류 — 판정가로 매도(기존대로): {e!r}")
            return signal_price

        # 로그 한 줄(두 값 · 차 · 재조회 값 · 결과) — 예외 삼킴 · 결과 불변
        try:
            age_txt = "수집 시각 모름"
            stock = self.data_collector.get_stock(code)
            bars = getattr(stock, 'ohlcv_data', None)
            if bars and float(getattr(stock, 'last_price', 0) or 0) == ref_price:
                age = observe_lines.seconds_between(observe_lines.wall_now(), getattr(bars[-1], 'timestamp', None))
                if age is not None:
                    age_txt = f"수집 {age:.0f}초 전"
            line = (
                f"{SELL_PRICE_RECHECK_TAG} {code} {kind} "
                f"판정가 {signal_price:,.0f}({(signal_price - buy_price) / buy_price:+.2%}) · "
                f"비교가 {ref_price:,.0f}({(ref_price - buy_price) / buy_price:+.2%} · {age_txt}) · "
                f"차 {gap:.2%}p > {SELL_PRICE_RECHECK_GAP:.2%}p → {verdict}"
            )
            (self.logger.info if confirmed else self.logger.warning)(line)
        except Exception:
            pass
        return result

    # =========================================================================
    # [관측-가격나이] 판정에 쓴 가격의 출처·나이 (로그 전용 · 판정 불변 · 2026-12-11 「관측 줄만 먼저」)
    #   줄 꼴·킬 스위치 = core/observe_lines.py · 세 메서드 모두 예외를 밖으로 내보내지 않는다.
    # =========================================================================

    def _observe_note_price(self, stock_code: str, price: Any, source: Optional[str],
                            api_result: str, api_sec: Optional[float], carrier: Any) -> None:
        """`_get_current_price` 가 돌려줄 값의 출처·수신 시각을 종목별로 적어 둔다(다음 두 메서드가 읽음)."""
        try:
            notes = getattr(self, '_observe_price_notes', None)
            if notes is None:
                notes = self._observe_price_notes = {}
            if not observe_lines.is_enabled():
                notes.pop(stock_code, None)
                return
            received_wall = None
            received_mono = None
            if source == observe_lines.SOURCE_API:
                received_wall = observe_lines.wall_now()
                received_mono = observe_lines.mono_now()
            elif source == observe_lines.SOURCE_CACHE and isinstance(carrier, dict):
                received_wall = carrier.get('update_time')
            elif source == observe_lines.SOURCE_COLLECTOR:
                bars = getattr(carrier, 'ohlcv_data', None)
                if bars:
                    received_wall = getattr(bars[-1], 'timestamp', None)
            notes[stock_code] = {
                'price': price, 'source': source or observe_lines.SOURCE_NONE, 'api': api_result,
                'api_sec': api_sec, 'received_wall': received_wall, 'received_mono': received_mono,
                'noted_mono': observe_lines.mono_now(), 'signaled': False,
            }
        except Exception as e:
            try:
                getattr(self, '_observe_price_notes', {}).pop(stock_code, None)
            except Exception:
                pass
            observe_lines.warn_once(self, '가격나이 메모', e)

    def _observe_price_age_sec(self, note: Dict[str, Any]) -> Optional[float]:
        if note.get('received_mono') is not None:
            return observe_lines.mono_now() - note['received_mono']
        return observe_lines.seconds_between(observe_lines.wall_now(), note.get('received_wall'))

    def _observe_price_signal(self, trading_stock: TradingStock, reason: str) -> None:
        """매도 신호 틱 — 신호 줄 바로 뒤 1줄(항상)."""
        try:
            if not observe_lines.is_enabled():
                return
            code = trading_stock.stock_code
            note = getattr(self, '_observe_price_notes', {}).get(code)
            if note is None:
                self.logger.info(observe_lines.price_age_line(
                    code, '신호', '기록없음', None, None, None, None, '-', reason))
                return
            note['signaled'] = True
            self.logger.info(observe_lines.price_age_line(
                code, '신호', note['source'], note['price'], self._observe_price_age_sec(note),
                note['received_wall'], note['api_sec'], note['api'], reason))
        except Exception as e:
            observe_lines.warn_once(self, '가격나이 신호 줄', e)

    def _observe_price_quiet_tick(self, trading_stock: TradingStock, tick_start_mono: float) -> None:
        """신호 없는 틱 — 폴백·판정 건너뜀·나이 문턱 초과일 때 줄. 이 틱에 적힌 메모만 본다.
        줄임(종목당 첫 줄 바로 · 그 뒤 60초 1줄 + `생략=N` · 전이 즉시 · 정상 복귀 때 남은 생략 털기)은
        `observe_lines.QuietTickThrottle` 이 정한다 — 계기 없는 틱도 넘겨야 «복귀» 를 안다."""
        try:
            if not observe_lines.is_enabled():
                return
            code = trading_stock.stock_code
            note = getattr(self, '_observe_price_notes', {}).get(code)
            if note is None or note['signaled'] or note['noted_mono'] < tick_start_mono:
                return
            age = self._observe_price_age_sec(note)
            trigger = observe_lines.quiet_tick_trigger(note['source'], note['price'], age)
            throttle = getattr(self, '_observe_quiet_throttle', None)
            if throttle is None:
                throttle = self._observe_quiet_throttle = observe_lines.QuietTickThrottle()
            for line in throttle.lines(code, trigger, note['source'], note['price'], age,
                                       note['received_wall'], note['api_sec'], note['api']):
                self.logger.info(line)
        except Exception as e:
            observe_lines.warn_once(self, '가격나이 틱 줄', e)

    # =========================================================================
    # [기업행위 의심] 기준가 불연속 경보 (실전 전용 · 판정 불변 · 2026-10-10 (a′))
    #   로직 본체 = core/trading/corp_action_price_alert.py
    # =========================================================================

    def _corp_action_alert_hook(self) -> Optional[CorpActionPriceAlertHook]:
        """실전 인스턴스 + 킬 스위치 on 일 때만 훅을 돌려준다(아니면 None).

        실전 판정은 `config.paper_trading` 이 «명시적으로» False 이고 매도 경로 플래그
        (`_paper_trading`)도 False 일 때뿐이다. 값이 없거나 True 면 페이퍼로 본다 —
        페이퍼에서는 DB 조회·로그·상태 생성이 하나도 없다.
        """
        if getattr(self, '_paper_trading', True) is not False:
            return None
        config = getattr(getattr(self, 'decision_engine', None), 'config', None)
        if getattr(config, 'paper_trading', None) is not False:
            return None
        if not is_alert_enabled():
            return None
        hook = getattr(self, '_corp_action_alert', None)
        if hook is None:
            hook = CorpActionPriceAlertHook(self.logger)
            self._corp_action_alert = hook
        return hook

    def _corp_action_remember_base(self, stock_code: str, price_info: Dict[str, Any]) -> None:
        """KIS 기준가(`prev_close` = stck_sdpr) 보관. 예외는 밖으로 내보내지 않는다."""
        try:
            hook = self._corp_action_alert_hook()
            if hook is None:
                return
            hook.remember_base_price(stock_code, price_info.get('prev_close'), now_kst().date())
        except Exception as e:
            try:
                self.logger.debug(f"{stock_code} 기준가 보관 오류(무시): {e}")
            except Exception:
                pass

    def _corp_action_price_alert(self, trading_stock: TradingStock, profit_rate: float) -> None:
        """기준가 불연속이면 로그·텔레그램 경보만. 반환값 없음 · 예외 삼킴 · 판정 불변."""
        try:
            hook = self._corp_action_alert_hook()
            if hook is None:
                return
            position = trading_stock.position
            db_manager = getattr(self.decision_engine, 'db_manager', None)
            hook.check(
                trade_date=now_kst().date(),
                stock_code=trading_stock.stock_code,
                stock_name=getattr(trading_stock, 'stock_name', '') or '',
                quantity=getattr(position, 'quantity', None),
                avg_price=getattr(position, 'avg_price', 0),
                profit_rate=profit_rate,
                stop_loss_rate=getattr(trading_stock, 'stop_loss_rate', None),
                target_profit_rate=getattr(trading_stock, 'target_profit_rate', None),
                price_repo=getattr(db_manager, 'price_repo', None),
                telegram=getattr(self.decision_engine, 'telegram', None),
            )
        except Exception as e:
            try:
                self.logger.debug(f"{trading_stock.stock_code} 기업행위 경보 점검 오류(무시): {e}")
            except Exception:
                pass

    async def _execute_sell(self, trading_stock: TradingStock,
                           sell_price: float, reason: str) -> None:
        """매도 실행 (실패 시 재시도 포함, Circuit Breaker 적용)"""
        stock_code = trading_stock.stock_code
        max_retries = 3
        retry_delay = 2  # 초

        # [관측-가격나이] 매도 신호 틱 1줄 — 신호 줄 바로 뒤 · 판정·주문 불변 · 예외 삼킴
        self._observe_price_signal(trading_stock, reason)

        # Circuit Breaker 체크 (활성 상태이면 매도 시도 자체를 차단)
        if self._is_circuit_breaker_active(stock_code):
            remaining = self._sell_fail_times[stock_code] + timedelta(minutes=CB_COOLDOWN_MINUTES) - now_kst()
            # 보유 종목의 «매도 시도 자체»가 통째로 막힌 사건이다. DEBUG 면
            # 운영 로그(INFO 이상)에서 사라져 정상과 구분되지 않는다
            # (2026-09-15 §F-5 ④).
            # 🟡 남은 시간은 «분 단위»(`:.0f`)로만 찍는다 — RateLimitedLogger 의
            #    중복 판별 키는 `message[:100]`(`utils/rate_limited_logger.py`)
            #    이라, `:.1f` 면 6초짜리 틱마다 키가 달라져 분당 5회 상한이
            #    **한 번도 안 걸린다**(30분 쿨다운 × 3초 틱 = 종목당 ~600줄).
            #    분 단위면 키가 분당 1회만 바뀌어 상한이 실제로 묶는다.
            self.logger.warning(
                f"{stock_code} Circuit Breaker 활성 중 - 매도 스킵 "
                f"(남은 시간: {remaining.total_seconds() / 60:.0f}분)"
            )
            return

        # 매도 타임아웃 복원 직후 쿨다운 체크 (10초)
        last_timeout = getattr(trading_stock, 'last_sell_timeout_time', None)
        if last_timeout:
            elapsed = (now_kst() - last_timeout).total_seconds()
            if elapsed < 10:
                self.logger.debug(f"{stock_code} 매도 타임아웃 쿨다운 중 ({elapsed:.0f}초 경과)")
                return

        for attempt in range(1, max_retries + 1):
            try:
                # 이미 매도 진행 중이면 중복 방지
                if trading_stock.is_selling:
                    self.logger.warning(f"{stock_code} 이미 매도 진행 중 (중복 방지)")
                    return

                # is_selling 설정 (중복 매도 방지)
                # 가상매매: 이 메서드 내에서 설정/해제 완결
                # 실매매: execute_sell_order에서도 설정하지만, 여기서 먼저 설정해야
                #         decision_engine 호출 전 다른 코루틴의 중복 매도를 차단
                trading_stock.is_selling = True

                # decision_engine을 통해 매도 실행
                if self.decision_engine:
                    if self._paper_trading:
                        success = await self.decision_engine.execute_virtual_sell(
                            trading_stock, sell_price, reason
                        )
                        if success:
                            # is_selling 해제 (가상매도 성공)
                            trading_stock.is_selling = False
                            self._record_sell_success(stock_code)
                            # fund_manager 업데이트는 execute_virtual_sell() 내부에서 일원화 처리
                            self.logger.info(f"{stock_code} 가상 매도 완료: {reason}")
                            return
                        else:
                            # is_selling 해제 (가상매도 실패 - 재시도 가능하게)
                            trading_stock.is_selling = False
                            self.logger.warning(f"{stock_code} 가상 매도 실패: {reason}")
                            continue
                    else:
                        success = await self.decision_engine.execute_real_sell(
                            trading_stock, reason
                        )
                        if success:
                            self._record_sell_success(stock_code)
                            self.logger.info(f"{stock_code} 실제 매도 주문 완료: {reason}")
                            return

                # 매도 실패 - is_selling 해제 (재시도 루프용)
                # 실매매: execute_sell_order 내부에서 이미 해제됨 (중복이지만 안전)
                # move_to_sell_candidate 실패 등 OE 미도달 시 여기서 해제
                trading_stock.is_selling = False
                if attempt < max_retries:
                    self.logger.warning(
                        f"{stock_code} 매도 실패 (시도 {attempt}/{max_retries}), "
                        f"{retry_delay}초 후 재시도: {reason}"
                    )
                    await asyncio.sleep(retry_delay)
                    retry_delay *= 2  # 지수 백오프
                else:
                    self.logger.error(
                        f"🚨 {stock_code} 매도 {max_retries}회 실패! "
                        f"수동 확인 필요: {reason}"
                    )
                    self._record_sell_failure(stock_code)

            except (TypeError, ValueError) as e:
                # 코드 버그: 즉시 circuit breaker 활성화 (재시도 무의미)
                # is_selling 해제 (안전장치 - 예외 경로)
                trading_stock.is_selling = False
                self.logger.error(
                    f"{stock_code} 매도 실행 코드 버그 ({type(e).__name__}): {e}"
                )
                self._record_sell_failure(stock_code, error=e)
                return  # 재시도 없이 즉시 중단

            except Exception as e:
                # is_selling 해제 (안전장치 - 예외 경로)
                trading_stock.is_selling = False
                if attempt < max_retries:
                    self.logger.warning(
                        f"{stock_code} 매도 실행 오류 (시도 {attempt}/{max_retries}): {e}"
                    )
                    await asyncio.sleep(retry_delay)
                    retry_delay *= 2
                else:
                    self.logger.error(
                        f"🚨 {stock_code} 매도 실행 최종 실패: {e}"
                    )
                    self._record_sell_failure(stock_code, error=e)

    def _check_trailing_stop(
        self,
        trading_stock: TradingStock,
        current_price: float,
        buy_price: float,
        profit_rate: float,
    ) -> None:
        """
        트레일링 스톱 상태 업데이트 (최고가 갱신 및 활성화 판단).

        - 최고가(highest_price_since_buy) 갱신: 항상 수행
        - 활성화 조건: 수익률 >= TRAILING_STOP_ACTIVATION_RATE
        - 활성화 후에는 비활성화하지 않음 (once-activated)
        """
        # 최고가 갱신
        if (
            trading_stock.highest_price_since_buy is None
            or current_price > trading_stock.highest_price_since_buy
        ):
            trading_stock.highest_price_since_buy = current_price

        # 활성화 판단 (한 번만 로그)
        if (
            not trading_stock.trailing_stop_activated
            and profit_rate >= TRAILING_STOP_ACTIVATION_RATE
        ):
            trading_stock.trailing_stop_activated = True
            self.logger.info(
                f"{trading_stock.stock_code} 트레일링 스톱 활성화: "
                f"수익률 {profit_rate:.2%} (매수가 {buy_price:,.0f}원, "
                f"현재가 {current_price:,.0f}원)"
            )

    # =========================================================================
    # Circuit Breaker 관련 메서드
    # =========================================================================

    def _is_circuit_breaker_active(self, stock_code: str) -> bool:
        """
        해당 종목의 circuit breaker가 활성 상태인지 확인.
        쿨다운 시간이 경과했으면 자동으로 해제하고 False 반환.
        """
        if stock_code not in self._sell_fail_times:
            return False

        activated_at = self._sell_fail_times[stock_code]
        elapsed = now_kst() - activated_at

        if elapsed >= timedelta(minutes=CB_COOLDOWN_MINUTES):
            # 쿨다운 경과 → circuit breaker 해제
            self.logger.warning(
                f"⚡ {stock_code} Circuit Breaker 해제"
            )
            del self._sell_fail_times[stock_code]
            self._sell_fail_counts.pop(stock_code, None)
            # 시스템 경고 재발송 가능하도록 리셋 체크
            self._check_system_alert_reset()
            return False

        return True

    def _activate_circuit_breaker(self, stock_code: str) -> None:
        """종목의 circuit breaker를 활성화"""
        self._sell_fail_times[stock_code] = now_kst()
        self.logger.warning(
            f"⚡ {stock_code} 매도 Circuit Breaker 활성화 "
            f"- {self._sell_fail_counts.get(stock_code, 0)}회 연속 실패, "
            f"{CB_COOLDOWN_MINUTES}분 대기"
        )
        self._check_system_alert()

    def _record_sell_failure(self, stock_code: str, error: Optional[Exception] = None) -> None:
        """
        매도 실패를 기록하고, 임계값 도달 시 circuit breaker 활성화.
        TypeError/ValueError(코드 버그)이면 즉시 활성화.
        """
        # 코드 버그 (TypeError, ValueError)인 경우 즉시 circuit breaker 활성화
        if error is not None and isinstance(error, (TypeError, ValueError)):
            self._sell_fail_counts[stock_code] = CB_MAX_FAILURES
            self.logger.error(
                f"{stock_code} 코드 버그 감지 ({type(error).__name__}: {error}) "
                f"- 즉시 Circuit Breaker 활성화"
            )
            self._activate_circuit_breaker(stock_code)
            return

        # 일반 오류: 카운트 증가
        self._sell_fail_counts[stock_code] = self._sell_fail_counts.get(stock_code, 0) + 1

        if self._sell_fail_counts[stock_code] >= CB_MAX_FAILURES:
            self._activate_circuit_breaker(stock_code)

    def _record_sell_success(self, stock_code: str) -> None:
        """매도 성공 시 해당 종목의 실패 카운터 초기화"""
        if stock_code in self._sell_fail_counts:
            del self._sell_fail_counts[stock_code]
        if stock_code in self._sell_fail_times:
            del self._sell_fail_times[stock_code]
            self._check_system_alert_reset()

    def _check_system_alert(self) -> None:
        """동시에 5개 이상 종목 circuit breaker 활성 시 CRITICAL 경고 (1회만)"""
        active_count = len(self._sell_fail_times)
        if active_count >= CB_SYSTEM_ALERT_THRESHOLD and not self._system_alert_fired:
            self.logger.critical(
                f"🚨 시스템 경고: {active_count}개 종목 매도 불가 - 코드 점검 필요"
            )
            self._system_alert_fired = True

    def _check_system_alert_reset(self) -> None:
        """활성 circuit breaker 수가 임계값 아래로 내려가면 경고 플래그 리셋"""
        active_count = len(self._sell_fail_times)
        if active_count < CB_SYSTEM_ALERT_THRESHOLD and self._system_alert_fired:
            self._system_alert_fired = False

    def reset_circuit_breaker(self, stock_code: str) -> None:
        """특정 종목의 circuit breaker 수동 리셋"""
        removed = False
        if stock_code in self._sell_fail_counts:
            del self._sell_fail_counts[stock_code]
            removed = True
        if stock_code in self._sell_fail_times:
            del self._sell_fail_times[stock_code]
            removed = True

        if removed:
            self.logger.info(f"{stock_code} Circuit Breaker 수동 리셋 완료")
            self._check_system_alert_reset()
        else:
            self.logger.info(f"{stock_code} Circuit Breaker 활성 상태 아님 (리셋 불필요)")

    def reset_all_circuit_breakers(self) -> None:
        """모든 종목의 circuit breaker 리셋"""
        count = len(self._sell_fail_times)
        self._sell_fail_counts.clear()
        self._sell_fail_times.clear()
        self._system_alert_fired = False
        self.logger.info(f"전체 Circuit Breaker 리셋 완료 (활성 {count}개 해제)")

    def get_circuit_breaker_status(self) -> Dict[str, Any]:
        """
        현재 circuit breaker 상태 반환

        Returns:
            Dict with keys:
                - active_breakers: 활성 circuit breaker 목록 (종목코드, 활성화시각, 남은시간)
                - failure_counts: 종목별 실패 횟수 (circuit breaker 미활성 포함)
                - system_alert_fired: 시스템 경고 발송 여부
        """
        current_time = now_kst()
        active_breakers: List[Dict[str, Any]] = []

        for stock_code, activated_at in self._sell_fail_times.items():
            elapsed = current_time - activated_at
            remaining = timedelta(minutes=CB_COOLDOWN_MINUTES) - elapsed
            remaining_seconds = max(0, remaining.total_seconds())

            active_breakers.append({
                'stock_code': stock_code,
                'activated_at': activated_at.isoformat(),
                'remaining_minutes': round(remaining_seconds / 60, 1),
                'fail_count': self._sell_fail_counts.get(stock_code, 0),
            })

        return {
            'active_breakers': active_breakers,
            'active_count': len(active_breakers),
            'failure_counts': dict(self._sell_fail_counts),
            'system_alert_fired': self._system_alert_fired,
        }

    # =========================================================================
    # Emergency Sell Path: 미저장 매도 기록 재시도
    # =========================================================================

    async def _check_pending_sell_retries(self) -> None:
        """
        미저장 매도 기록 재시도 및 주기적 요약 로그.

        - 재시도: 5분마다 실행
        - 요약 로그: 30분마다 출력 (장중, pending 건이 있을 때만)
        """
        try:
            # decision_engine → virtual_trading (VirtualTradingManager) 참조
            if not self.decision_engine or not hasattr(self.decision_engine, 'virtual_trading'):
                return

            vtm = self.decision_engine.virtual_trading
            if vtm is None:
                return

            current_time = now_kst()

            # 5분마다 재시도
            should_retry = (
                self._last_pending_retry_time is None
                or (current_time - self._last_pending_retry_time).total_seconds()
                >= self._RETRY_INTERVAL_MINUTES * 60
            )
            if should_retry and vtm.get_pending_sells_count() > 0:
                vtm.retry_pending_sells()
                self._last_pending_retry_time = current_time

            # 30분마다 요약 로그 (장중, pending 건이 있을 때)
            should_log = (
                self._last_pending_summary_time is None
                or (current_time - self._last_pending_summary_time).total_seconds()
                >= self._SUMMARY_INTERVAL_MINUTES * 60
            )
            if should_log and is_market_open() and vtm.get_pending_sells_count() > 0:
                vtm.log_pending_sells_summary()
                self._last_pending_summary_time = current_time

        except Exception as e:
            self.logger.debug(f"미저장 매도 기록 재시도 체크 오류: {e}")

    def stop_monitoring(self) -> None:
        """모니터링 중단"""
        self.is_monitoring = False
        self.logger.info("종목 상태 모니터링 중단")
