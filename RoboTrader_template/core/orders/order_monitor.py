"""
주문 모니터링 로직 모듈
- 미체결 주문 상태 확인
- 체결 확인 및 처리
- 오탐지 복구
"""
import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING

from .. import observe_lines
from ..models import OrderType, OrderStatus
from utils.korean_time import now_kst, is_market_open
from utils.async_helpers import run_with_timeout
from config.constants import MARKET_CLOSED_WAIT_INTERVAL, ORDER_MONITOR_INTERVAL, ORDER_MONITOR_ERROR_INTERVAL, COMMISSION_RATE, SECURITIES_TAX_RATE

if TYPE_CHECKING:
    from .order_base import OrderManagerBase


class OrderMonitorMixin:
    """주문 모니터링 관련 메서드들을 모아둔 Mixin 클래스"""

    async def start_monitoring(self: 'OrderManagerBase') -> None:
        """미체결 주문 모니터링 시작"""
        self.is_monitoring = True
        self.logger.info("주문 모니터링 시작")

        while self.is_monitoring:
            try:
                if not is_market_open():
                    await asyncio.sleep(MARKET_CLOSED_WAIT_INTERVAL)  # 장 마감 시 1분 대기
                    continue

                await self._monitor_pending_orders()
                await asyncio.sleep(ORDER_MONITOR_INTERVAL)  # 3초마다 체크 (체결 빠른 확인)

            except Exception as e:
                self.logger.error(f"주문 모니터링 중 오류: {e}")
                await asyncio.sleep(ORDER_MONITOR_ERROR_INTERVAL)

    async def check_pending_orders_once(self: 'OrderManagerBase') -> None:
        """미체결 주문 1회 확인 (메인루프에서 호출)"""
        try:
            await self._monitor_pending_orders()
        except Exception as e:
            self.logger.error(f"미체결 주문 1회 확인 오류: {e}")

    async def _monitor_pending_orders(self: 'OrderManagerBase') -> None:
        """미체결 주문 모니터링"""
        current_time = now_kst()
        orders_to_process = list(self.pending_orders.keys())

        # 오탐지 복구: 최근 완료된 주문 중 실제 미체결인 것 확인
        await self._check_false_positive_filled_orders(current_time)

        # VI/CB 상태 1회 조회 (루프 내 모든 주문에 동일 적용)
        try:
            from config.market_hours import get_circuit_breaker_state
            cb_state = get_circuit_breaker_state()
            market_halted = cb_state.is_market_halted()
        except Exception as cb_err:
            self.logger.debug(f"VI/CB 상태 조회 실패: {cb_err}")
            cb_state = None
            market_halted = False

        for order_id in orders_to_process:
            try:
                order = self.pending_orders.get(order_id)
                if order is None:
                    continue
                timeout_time = self.order_timeouts.get(order_id)

                # VI/CB 가드: 시장 halt 또는 종목 VI 발동 중이면 매수 주문 즉시 취소
                # (매도는 보유 청산 기회를 막으면 안 되므로 유지)
                if order.order_type == OrderType.BUY and cb_state is not None:
                    vi_active = False
                    try:
                        vi_active = cb_state.is_vi_active(order.stock_code)
                    except Exception:
                        pass
                    if (market_halted or vi_active) and order_id in getattr(self, '_cancel_confirmed_ids', ()):
                        # N4(2026-10-08): 취소가 이미 접수된 주문(체결수량 확정 대기)은 다시 취소하지
                        # 않는다 — 경보는 한 번만, 종결은 시간 타임아웃 경로(_resolve_cancel_confirmed)가 맡는다.
                        reason = "시장 CB" if market_halted else "종목 VI"
                        if order_id in self._vi_notified_ids:
                            self.logger.debug(f"{reason} 발동 중 - 취소 접수 확인 대기 주문: {order_id} ({order.stock_code})")
                        else:
                            self._vi_notified_ids.add(order_id)
                            self.logger.warning(
                                f"{reason} 발동 - 취소 접수 확인 대기 주문(재취소 생략): {order_id} ({order.stock_code})"
                            )
                            if self.telegram:
                                try:
                                    await self.telegram.notify_system_status(
                                        f"[{reason}] 취소 접수 주문에 VI — 확정 대기: {order.stock_code} 주문 {order_id}"
                                    )
                                except Exception:
                                    pass
                    elif market_halted or vi_active:
                        reason = "시장 CB" if market_halted else "종목 VI"
                        self.logger.warning(
                            f"{reason} 발동 - 매수 주문 즉시 취소: {order_id} ({order.stock_code})"
                        )
                        cancel_success = await self._cancel_with_retry(order_id)
                        if cancel_success and self.telegram:
                            try:
                                await self.telegram.notify_system_status(
                                    f"[{reason}] 진행 중 매수 주문 취소: {order.stock_code} 주문 {order_id}"
                                )
                            except Exception:
                                pass
                        continue

                # B(2026-10-09): 보류 주문(취소 미반영 · 예약·슬롯 유지)은 취소 없이 «상태 조회만» 해 체결·소멸을
                # 발견하면 종결한다(_recheck_held_order). 시간·4봉 타임아웃 대상이 아니다.
                if order_id in getattr(self, '_cancel_held_ids', ()):
                    await self._recheck_held_order(order_id)
                    continue

                # 1. 체결 상태 확인
                await self._check_order_status(order_id)

                # 주문이 처리되었으면 더 이상 확인하지 않음
                if order_id not in self.pending_orders:
                    continue

                # 2. 타임아웃 체크 (5분 기준)
                if timeout_time and current_time > timeout_time:
                    self.logger.info(f"시간 기반 타임아웃 감지: {order_id} ({order.stock_code}) "
                                   f"- 경과시간: {(current_time - order.timestamp).total_seconds():.0f}초")
                    await self._handle_timeout(order_id)
                    continue  # 취소된 주문은 더 이상 처리하지 않음

                # 2-1. 매수 주문의 4분봉 체크 (4봉 후 취소)
                if order.order_type == OrderType.BUY and order.order_3min_candle_time:
                    if self._has_4_candles_passed(order.order_3min_candle_time):
                        await self._handle_4candle_timeout(order_id)
                        continue  # 취소된 주문은 더 이상 처리하지 않음

                # 3. 가격 변동 시 정정 검토 (비활성화)
                # await self._check_price_adjustment(order_id)

            except Exception as e:
                self.logger.error(f"주문 모니터링 중 오류 {order_id}: {e}")

    async def _check_false_positive_filled_orders(self: 'OrderManagerBase', current_time) -> None:
        """오탐지된 체결 주문 복구 (매수 30분, 매도 10분 이내 완료된 주문 확인)"""
        try:
            if not self.completed_orders:
                return

            # 30초 주기 제한 (API 부하 방지)
            if hasattr(self, '_last_false_positive_check') and self._last_false_positive_check:
                if (current_time - self._last_false_positive_check).total_seconds() < 30:
                    return
            self._last_false_positive_check = current_time

            # 최근 20건, 매수는 30분/매도는 10분 이내 완료된 주문 확인
            recent_completed = [
                order for order in self.completed_orders[-20:]
                if order.status == OrderStatus.FILLED
                and (
                    (order.order_type == OrderType.BUY and
                     (current_time - order.timestamp).total_seconds() <= 1800)
                    or
                    (order.order_type == OrderType.SELL and
                     (current_time - order.timestamp).total_seconds() <= 600)
                )
            ]

            if not recent_completed:
                return

            self.logger.debug(f"오탐지 복구 체크: 최근 완료된 {len(recent_completed)}건 확인")

            for order in recent_completed:
                # API에서 실제 상태 재확인 (타임아웃 10초)
                status_data = await run_with_timeout(
                    self.executor,
                    self.broker.get_order_status,
                    order.order_id,
                    timeout_seconds=10, default=None
                )

                if status_data:
                    # 「목록 어디에도 없음」(status_unknown)은 미체결 증거가 아니다 — 체결된
                    # 주문은 원래 정정취소가능 목록에 없다. 체결 수량 칸이 비어 0 으로 읽혀
                    # 오탐으로 되살리면 다음 성공 조회에서 같은 체결을 한 번 더 처리한다
                    # (NEW-B3 · P1-5, 2026-10-04). 조회 실패는 broker 가 None 으로 준다.
                    if status_data.get('status_unknown'):
                        self.logger.debug(
                            f"오탐 점검 보류(상태 불명): {order.order_id} ({order.stock_code})")
                        continue
                    # 실제로는 미체결인지 확인
                    try:
                        filled_qty = int(str(status_data.get('tot_ccld_qty', 0)).replace(',', '').strip() or 0)
                        remaining_qty = int(str(status_data.get('rmn_qty', 0)).replace(',', '').strip() or 0)
                        is_actual_unfilled = bool(status_data.get('actual_unfilled', False))
                        cancelled = status_data.get('cncl_yn', 'N')

                        # 오탐지 감지: 체결로 처리했지만 실제로는 미체결
                        if (filled_qty == 0 or remaining_qty > 0 or is_actual_unfilled) and cancelled != 'Y':
                            self.logger.warning(f"체결 오탐지 감지: {order.order_id} ({order.stock_code})")
                            self.logger.warning(f"   - 실제 상태: 체결={filled_qty}, 잔여={remaining_qty}, 미체결={is_actual_unfilled}")

                            # pending_orders로 복구
                            await self._restore_false_positive_order(order, current_time)

                    except Exception as parse_err:
                        self.logger.debug(f"오탐지 체크 파싱 오류 {order.order_id}: {parse_err}")

        except Exception as e:
            self.logger.error(f"오탐지 복구 체크 오류: {e}")

    async def _restore_false_positive_order(self: 'OrderManagerBase', order, current_time) -> None:
        """오탐지된 주문을 pending_orders로 복구"""
        try:
            # completed_orders에서 제거
            if order in self.completed_orders:
                self.completed_orders.remove(order)

            # pending_orders로 복구
            order.status = OrderStatus.PENDING
            self.pending_orders[order.order_id] = order

            # 타임아웃 재설정 (남은 시간 계산)
            elapsed_seconds = (current_time - order.timestamp).total_seconds()
            remaining_timeout = max(30, 180 - elapsed_seconds)  # 최소 30초는 남겨둠
            self.order_timeouts[order.order_id] = current_time + timedelta(seconds=remaining_timeout)

            # 중복 주문 방지 맵 복구 (_move_to_completed에서 해제되었으므로 다시 등록)
            if hasattr(self, '_register_active_order'):
                self._register_active_order(order.stock_code, order.order_id, order.order_type)

            self.logger.warning(f"오탐지 주문 복구: {order.order_id} ({order.stock_code}) "
                              f"- 남은 타임아웃: {remaining_timeout:.0f}초")

            # FundManager 상태 복원 (체결 확인 취소: invested → reserved)
            if order.order_type == OrderType.BUY and hasattr(self, 'fund_manager') and self.fund_manager:
                try:
                    buy_amount = order.get_filled_price() * order.quantity
                    if buy_amount > 0:
                        self.fund_manager.reverse_confirm(order.order_id, buy_amount)
                        self.logger.info(f"[오탐지 복구] FundManager 체결 취소 완료: {order.order_id} - {buy_amount:,.0f}원")
                except Exception as fm_err:
                    self.logger.warning(f"[오탐지 복구] FundManager 복원 실패: {order.order_id} - {fm_err}")

            # 텔레그램 알림
            if self.telegram:
                await self.telegram.notify_system_status(
                    f"오탐지 복구: {order.stock_code} 주문 {order.order_id} 복구됨"
                )

        except Exception as e:
            self.logger.error(f"오탐지 주문 복구 실패 {order.order_id}: {e}")

    async def _check_order_status(self: 'OrderManagerBase', order_id: str) -> bool:
        """주문 상태 확인.

        Returns:
            False = 조회 «실패»(broker None·타임아웃·예외) — 호출자는 이를 «미체결» 로
                    읽으면 안 된다(타임아웃 종결 연기 판단에 쓴다 · 2026-10-04 리뷰 중요1).
            True  = 조회 성공(상태 반영함) 또는 더 볼 것 없음(이미 pending 아님 ·
                    취소 접수 확인된 주문 — 체결수량 판정은 _resolve_cancel_confirmed 가 한다).
        """
        try:
            if order_id not in self.pending_orders:
                return True
            if order_id in getattr(self, '_cancel_confirmed_ids', ()):
                return True

            order = self.pending_orders[order_id]

            # API 호출을 별도 스레드에서 실행 (타임아웃 10초)
            status_data = await run_with_timeout(
                self.executor,
                self.broker.get_order_status,
                order_id,
                timeout_seconds=10, default=None
            )

            if status_data:
                await self._process_order_status(order_id, order, status_data)
                return True
            return False

        except Exception as e:
            self.logger.error(f"주문 상태 확인 실패 {order_id}: {e}")
            return False

    async def _process_order_status(self: 'OrderManagerBase', order_id: str, order, status_data: dict) -> None:
        """주문 상태 데이터 처리"""
        # 방어적 파싱 (쉼표/공백 등 제거)
        try:
            filled_qty = int(str(status_data.get('tot_ccld_qty', 0)).replace(',', '').strip() or 0)
        except Exception:
            filled_qty = 0
        try:
            remaining_qty = int(str(status_data.get('rmn_qty', 0)).replace(',', '').strip() or 0)
        except Exception:
            remaining_qty = 0
        cancelled = status_data.get('cncl_yn', 'N')
        is_actual_unfilled = bool(status_data.get('actual_unfilled', False))
        is_status_unknown = bool(status_data.get('status_unknown', False))

        # [관측-주문거부]·[관측-체결시각] 메모 — 로그 전용 · 아래 분기·대기·반환값 불변 · 예외 삼킴
        self._observe_order_status(order_id, order, status_data, filled_qty, is_status_unknown)

        # 상태 업데이트
        order.filled_quantity = filled_qty
        order.remaining_quantity = remaining_qty

        if cancelled == 'Y':
            order.status = OrderStatus.CANCELLED
            self._move_to_completed(order_id)
            self.logger.info(f"주문 취소 확인: {order_id}")
        elif is_status_unknown:
            # 상태 불명은 «판정 유보» 만 한다 — 여기서 장부를 닫지 않는다.
            # P1-6(2026-10-04): 종전엔 5분 초과 시 «취소 없이» TIMEOUT 으로 장부만 닫아
            # (handle_order_timeout 미호출) 슬롯이 BUY/SELL_PENDING 에 고착되고, KIS 에
            # 살아 있던 주문이 나중에 체결되면 손절 감시 없는 고아 보유가 됐다.
            # 종결은 시간 타임아웃 경로(_monitor_pending_orders → _handle_timeout)가 맡는다:
            # 취소 재시도 → 실패면 재확인 → 강제 정리(슬롯 복구 handle_order_timeout) +
            # 텔레그램 「주문 취소 실패 - 수동 확인 필요」. 모든 실전 주문은 접수 시
            # order_timeouts 가 잡히므로(매수 300초·매도 180초) 그 경로는 반드시 온다.
            elapsed_time = (now_kst() - order.timestamp).total_seconds()
            if elapsed_time > 300:  # 5분 = 300초
                self.logger.warning(
                    f"주문 상태 불명 5분 초과: {order_id} - 경과: {elapsed_time:.0f}초 "
                    f"— 장부 종결 안 함(취소 경로=시간 타임아웃에 위임)")
            else:
                # 5분 미만이면 판정 유보
                self.logger.debug(f"주문 상태 불명, 판정 유보: {order_id} - 경과: {elapsed_time:.0f}초")
        elif is_actual_unfilled:
            # 실제 미체결 플래그가 명시된 경우 대기 유지
            self.logger.debug(f"실제 미체결 상태: {order_id} - 잔여 {remaining_qty}")
        elif remaining_qty == 0 and filled_qty == order.quantity and filled_qty > 0:
            # 완전 체결 확인
            await self._handle_full_fill(order_id, order, status_data, filled_qty)
        elif filled_qty > 0 and remaining_qty > 0:
            # 부분 체결 확인
            await self._handle_partial_fill(order_id, order, status_data, filled_qty, remaining_qty)
        else:
            # 그 외의 경우는 모두 미체결로 처리
            self.logger.debug(f"주문 대기 (미체결): {order_id} - 체결 {filled_qty}, 잔여 {remaining_qty}")

    async def _handle_full_fill(self: 'OrderManagerBase', order_id: str, order, status_data: dict, filled_qty: int) -> None:
        """완전 체결 처리"""
        # 초엄격 체결 확인 조건 (오탐지 방지 강화)
        # 1. 잔여수량 정확히 0
        # 2. 체결수량이 주문수량과 정확히 일치
        # 3. 체결수량이 0보다 큼
        # 4. actual_unfilled 플래그가 없음
        # 5. API 주문수량 일치 확인
        # 6. 취소 여부 재확인

        # 기본 검증
        if filled_qty != order.quantity:
            self.logger.warning(f"체결수량 불일치로 체결 판정 보류: 주문 {order.quantity}주, 체결 {filled_qty}주")
            return

        # API 응답의 주문수량 확인
        api_ord_qty = 0
        try:
            api_ord_qty = int(str(status_data.get('ord_qty', 0)).replace(',', '').strip() or 0)
        except (ValueError, TypeError) as e:
            self.logger.debug(f"API 주문수량 파싱 실패: {e}")

        if api_ord_qty > 0 and api_ord_qty != order.quantity:
            self.logger.warning(f"API 주문수량 불일치로 체결 판정 보류: 로컬 {order.quantity}주, API {api_ord_qty}주")
            return

        # 추가 안전 검증: 취소 여부 재확인
        cancelled = status_data.get('cncl_yn', 'N')
        if cancelled == 'Y':
            self.logger.warning(f"취소된 주문으로 체결 판정 보류: {order_id}")
            return

        # 추가 안전 검증: 실제 미체결 플래그 재확인
        is_actual_unfilled = bool(status_data.get('actual_unfilled', False))
        if is_actual_unfilled:
            self.logger.warning(f"실제 미체결 플래그로 체결 판정 보류: {order_id}")
            return

        # 실제 체결가 추출 (실전 매매용)
        filled_price = order.price  # 기본값: 주문가
        try:
            # avg_prvs(평균체결가) 또는 ccld_unpr(체결단가) 확인
            avg_prvs = status_data.get('avg_prvs', status_data.get('ccld_unpr', ''))
            if avg_prvs and str(avg_prvs).replace(',', '').strip():
                filled_price = float(str(avg_prvs).replace(',', '').strip())
                if filled_price != order.price:
                    pass
        except (ValueError, TypeError) as e:
            self.logger.warning(f"체결가 파싱 오류: {e}, 주문가 사용")
            filled_price = order.price

        # 시장가 주문(price=0) 등으로 체결가가 0 이하이면 체결 처리 보류
        if filled_price <= 0:
            self.logger.warning(
                f"체결가 비정상(0원): {order_id} ({order.stock_code}) - 다음 사이클 재확인"
            )
            return  # pending_orders에 남겨두고 다음 모니터링에서 재확인

        order.filled_price = filled_price
        order.status = OrderStatus.FILLED

        # 텔레그램 체결 알림용 실현 손익 (매도 체결 + FundManager 계산 성공 시에만 채워짐)
        sell_pnl = None

        # FundManager 연동
        if self.fund_manager:
            try:
                actual_amount = filled_price * filled_qty
                # 보유 레지스트리의 owner. 주문이 실어온 표기가 아니라 **슬롯
                # 객체의 현재 owner** 를 쓴다 — 등록과 해제가 같은 소스를 읽어야
                # 짝이 맞는다(trading_analyzer:197·trading_decision_engine:882 와
                # 동일 관례, test_multiowner_partial_sell_replay 가 고정).
                #
                # owner 를 아예 안 넘기면 (code, None) 엔트리가 생기고, 아침
                # 복원이 넣어둔 (code, 'rs_leader') 와 둘이 되어 매도 시 owner
                # 없는 제거가 [모호제거] 로 «영구 보류» 된다 — 그 종목이 남은
                # 세션 내내 보유 슬롯을 점유한다(리뷰 R2).
                #
                # ⚠️ 반대로 order.owner_strategy 를 그대로 쓰면 «다른» 누수가 난다:
                # 그 값은 주문 접수 시점의 스냅샷(=폴더키)인데 매수 성공 직후
                # trading_context:529 가 슬롯 owner 를 클래스명으로 덮어써서,
                # 나중 매도 주문은 클래스명을 싣는다 → add/remove 표기가 갈려
                # 엔트리가 영구 잔류한다(2026-08-14 자체 검증).
                _owner_slot = self._get_owned_trading_stock(order)
                order_owner = (
                    getattr(_owner_slot, 'owner_strategy_name', '') or ''
                ).strip() or None
                if order.order_type == OrderType.BUY:
                    # 매수: 예약 → 투자 확정
                    self.fund_manager.confirm_order(order_id, actual_amount)
                    self.fund_manager.add_position(order.stock_code, order_owner)
                elif order.order_type == OrderType.SELL:
                    sell_amount = actual_amount
                    # 매수원가 기준으로 invested_funds 회수 (손익 차이는 total_funds 조정)
                    buy_cost = 0  # 기본값 (fallback 실패 시)
                    buy_price_per_share = 0
                    pnl_estimated = False  # 매수원가를 폴백으로 추정했으면 손익은 «확정값» 이 아니다(알림 표시용)

                    # 1차: TradingStock의 position에서 매수원가 조회.
                    # 위에서 이미 owner 소유 슬롯을 잡아 뒀다 — 종목코드 단독
                    # 조회는 다중소유에서 «남의 평단»을 집어 회수액(invested
                    # 회수)과 pnl 을 통째로 틀리게 만든다(리뷰 R2 동반 결함).
                    try:
                        if (_owner_slot and _owner_slot.position
                                and _owner_slot.position.avg_price > 0):
                            buy_price_per_share = _owner_slot.position.avg_price
                    except Exception:
                        pass

                    # 2차: position 조회 실패 시 order.price 사용 (지정가 매도의 경우만, 시장가=0 제외)
                    if buy_price_per_share <= 0 and order.price > 0:
                        buy_price_per_share = order.price  # fallback
                        pnl_estimated = True

                    # 3차: 시장가 매도(price=0)이고 position도 없으면, 체결가를 매수가로 추정
                    if buy_price_per_share <= 0:
                        buy_price_per_share = filled_price  # 최후 fallback (pnl = 0으로 처리)
                        pnl_estimated = True
                        self.logger.warning(f"매수원가 조회 실패, 체결가로 대체: {order.stock_code}")

                    buy_cost = buy_price_per_share * filled_qty
                    self.fund_manager.release_investment(
                        buy_cost, stock_code=order.stock_code, owner=order_owner)
                    # 매매 손익을 total_funds와 available_funds에 반영 (수수료/세금 포함)
                    buy_commission = buy_cost * COMMISSION_RATE
                    sell_commission = sell_amount * COMMISSION_RATE
                    sell_tax = sell_amount * SECURITIES_TAX_RATE
                    pnl = sell_amount - buy_cost - buy_commission - sell_commission - sell_tax
                    if pnl != 0:
                        self.fund_manager.adjust_pnl(pnl)
                    # 추정 원가 기반 손익(=수수료·세금 또는 슬리피지 수준)은 텔레그램에 확정 손익으로 내지 않는다
                    sell_pnl = None if pnl_estimated else pnl
            except Exception as e:
                self.logger.warning(f"FundManager 체결 처리 실패: {order_id} - {e}")

        self._move_to_completed(order_id)
        self.logger.info(f"주문 완전 체결 확정: {order_id} ({order.stock_code}) - {filled_qty}주 @{filled_price:,.0f}원")
        # [관측-체결시각] 체결 확정 줄 옆 1줄 — 로그 전용 · 아래 DB 저장·콜백·알림 불변 · 예외 삼킴
        self._observe_fill_timing(order_id, order, status_data)

        # 실전 매매 시 DB에 거래 기록 저장
        await self._save_real_trade_to_db(order, filled_price)

        # TradingStockManager에 즉시 알림 (콜백)
        if self.trading_manager:
            try:
                await self.trading_manager.on_order_filled(order)
            except Exception as callback_err:
                self.logger.error(f"체결 콜백 오류: {callback_err}")

        # 텔레그램 체결 알림
        if self.telegram:
            await self.telegram.notify_order_filled({
                'stock_code': order.stock_code,
                'stock_name': order.stock_name or f'Stock_{order.stock_code}',
                'order_type': order.order_type.value,
                'quantity': order.quantity,
                'price': filled_price  # 실제 체결가 사용
            }, pnl=sell_pnl)

    async def _handle_partial_fill(self: 'OrderManagerBase', order_id: str, order, status_data: dict,
                                   filled_qty: int, remaining_qty: int) -> None:
        """부분 체결 처리"""
        if filled_qty + remaining_qty == order.quantity:
            order.status = OrderStatus.PARTIAL
            order.filled_quantity = filled_qty
            order.remaining_quantity = remaining_qty

            # 부분 체결가 추출
            partial_filled_price = order.price
            try:
                avg_prvs = status_data.get('avg_prvs', status_data.get('ccld_unpr', ''))
                if avg_prvs and str(avg_prvs).replace(',', '').strip():
                    partial_filled_price = float(str(avg_prvs).replace(',', '').strip())
            except (ValueError, TypeError):
                partial_filled_price = order.price

            self.logger.info(f"주문 부분 체결: {order_id} ({order.stock_code}) - "
                           f"{filled_qty}/{order.quantity}주 @{partial_filled_price:,.0f}원 (잔여 {remaining_qty}주)")

            # 부분 체결 시 텔레그램 알림
            if self.telegram:
                await self.telegram.notify_system_status(
                    f"부분 체결: {order.stock_code} {filled_qty}/{order.quantity}주 체결, {remaining_qty}주 미체결"
                )
        else:
            self.logger.warning(f"수량 불일치: 체결({filled_qty}) + 잔여({remaining_qty}) != 주문({order.quantity})")

    # =========================================================================
    # 관측 줄 (로그 전용 · 판정·대기·재시도·DB 불변 · 2026-12-11 「관측 줄만 먼저」)
    #   줄 꼴·킬 스위치 = core/observe_lines.py · 두 메서드 모두 예외를 밖으로 내보내지 않는다.
    # =========================================================================

    def _observe_order_status(self: 'OrderManagerBase', order_id: str, order, status_data: dict,
                              filled_qty: int, is_status_unknown: bool) -> None:
        """① `rjct_qty` > 0 이면 [관측-주문거부] WARNING(주문당 1번) ② 응답이 «덜 체결» 을 명시하면
        그 시각을 «직전 미체결 확인» 으로 적어 둔다([관측-체결시각] 이 읽음 · 상태 불명은 적지 않는다)."""
        try:
            if not observe_lines.is_enabled():
                return
            now = observe_lines.wall_now()
            logged = getattr(self, '_observe_rejected_ids', None)
            if logged is None:
                logged = self._observe_rejected_ids = set()
            if order_id not in logged:
                line = observe_lines.rejection_line(
                    order_id, order, status_data, getattr(self, 'order_timeouts', {}).get(order_id), now)
                if line:
                    logged.add(order_id)
                    self.logger.warning(line)
            if not is_status_unknown and filled_qty < order.quantity:
                seen = getattr(self, '_observe_unfilled_seen', None)
                if seen is None:
                    seen = self._observe_unfilled_seen = {}
                seen[order_id] = now
        except Exception as e:
            observe_lines.warn_once(self, '주문 상태 관측', e)

    def _observe_fill_timing(self: 'OrderManagerBase', order_id: str, order, status_data: dict) -> None:
        """[관측-체결시각] — KIS 주문시각(ord_tmd) · 봇 주문 · 직전 미체결 확인 · 봇 확정 시각 1줄."""
        try:
            last_unfilled = getattr(self, '_observe_unfilled_seen', {}).pop(order_id, None)
            if not observe_lines.is_enabled():
                return
            self.logger.info(observe_lines.fill_timing_line(
                order_id, order, status_data, last_unfilled, observe_lines.wall_now()))
        except Exception as e:
            observe_lines.warn_once(self, '체결시각 줄', e)
