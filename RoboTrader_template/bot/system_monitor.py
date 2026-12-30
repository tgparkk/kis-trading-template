"""
시스템 모니터링 모듈
시스템 상태 모니터링 및 주기적 작업을 담당합니다.
"""
import asyncio
from typing import TYPE_CHECKING

from utils.logger import setup_logger
from utils.korean_time import now_kst, is_market_open, get_previous_trading_day
from utils.korean_holidays import is_holiday, get_holiday_name
from config.market_hours import MarketHours
from tools.daily_trading_summary import print_today_trading_summary
from collectors.eod_collection import run_data_collection

if TYPE_CHECKING:
    from main import DayTradingBot


# 장전 regime 지수 갱신 throttle 상수 (2026-06-29 폭격 루프 수정)
# 연속 실패 시 재시도 최소 간격(분). 직전 시도 후 [n번째 실패] 인덱스로 참조하며
# 상한(마지막 값)에 캡된다. 1→2→5→15분.
_REGIME_REFRESH_BACKOFF_MINUTES = (1, 2, 5, 15)
# 거래일당 최대 시도 횟수. 초과 시 그날은 재시도 중단(다음 거래일 리셋).
_REGIME_REFRESH_MAX_ATTEMPTS_PER_DAY = 12
# DB 멱등 스킵 판정 대상 지수 코드(daily_prices stock_code).
INDEX_CODES_FOR_SKIP = ("KOSPI", "KOSDAQ")

# P1 프로브(2026-09-15 §F-1): daytrading 급락축 auto 의 관측 «분모»를 남기는 줄.
RESOLUTION_PROBE_LOG_TAG = "[게이트지수해석-프로브]"
# 후보 소유자 표기는 폴더키다(core/trading_context.py:285-297 가 폴더키로 비교).
_DAYTRADING_KEY = "daytrading_3methods_breakout"


class SystemMonitor:
    """시스템 모니터링 클래스"""

    def __init__(self, bot: 'DayTradingBot') -> None:
        self.bot = bot
        self.logger = setup_logger(__name__)
        self._last_daily_report_date = None
        # 게이트지수 해석 집계 전용 래치. **기존 래치와 독립이다** — 위 래치는
        # print_today_trading_summary() 성공 후에만 세팅돼, 리포트가 예외를 내면
        # 15:35~15:59 창에서 EOD 블록이 ~300회 재진입한다(_log_regime_index_resolution
        # docstring 참조).
        self._last_regime_index_summary_date = None
        # 주입 가능한 시계(테스트 결정론). 기본 실제 KST 시계.
        self._clock = now_kst
        # 직전 equity 스냅샷이 «실제로 쓴» 전략 행 수. 벤치마크 당일 수익률의
        # 행수 가드 기대값으로 넘긴다(할당 원장 수와 다를 수 있다 — 아래 참조).
        self._last_equity_n_strategies = None

        # 대시보드 초기화
        self._init_dashboard()

    def _init_dashboard(self):
        """시장현황 대시보드 초기화"""
        self._dashboard = None
        try:
            from market_dashboard.dashboard import MarketDashboard
            from market_dashboard.global_market import GlobalMarketCollector
            from market_dashboard.domestic_market import DomesticMarketCollector
            from config.constants import GLOBAL_MARKET_CACHE_TTL, DOMESTIC_MARKET_CACHE_TTL

            self._dashboard = MarketDashboard(
                domestic_collector=DomesticMarketCollector.from_kis_api(
                    cache_ttl_seconds=DOMESTIC_MARKET_CACHE_TTL
                ),
                global_collector=GlobalMarketCollector(
                    cache_ttl_seconds=GLOBAL_MARKET_CACHE_TTL
                ),
            )
            self.logger.info("시장현황 대시보드 초기화 완료")
        except Exception as e:
            self.logger.warning(f"시장현황 대시보드 초기화 실패 (무시): {e}")

    async def run_system_monitoring_task(self) -> None:
        """시스템 모니터링 태스크"""
        try:
            self.logger.info("시스템 모니터링 태스크 시작")

            last_api_refresh = now_kst()
            last_market_check = now_kst()
            last_portfolio_snapshot = now_kst()

            while self.bot.is_running:
                current_time = now_kst()

                # API 24시간마다 재초기화
                if (current_time - last_api_refresh).total_seconds() >= 86400:  # 24시간
                    await self._refresh_api()
                    last_api_refresh = current_time

                # 08:30 전일 데이터 수집 및 08:55 퀀트 스크리닝 실행 (장 시작 전)
                await self._handle_premarket_tasks(current_time)

                # 15:35 장 마감 후 일일 매매 리포트 생성
                await self._handle_postmarket_tasks(current_time)

                # 30분마다 포트폴리오 스냅샷 저장 (장중에만)
                if (current_time - last_portfolio_snapshot).total_seconds() >= 30 * 60:
                    if is_market_open():
                        await self._save_portfolio_snapshot(current_time)
                    last_portfolio_snapshot = current_time

                # 시스템 모니터링 루프 대기 (5초 주기)
                await asyncio.sleep(5)

                # 30분마다 시스템 상태 로깅
                if (current_time - last_market_check).total_seconds() >= 30 * 60:
                    await self._log_system_status()
                    last_market_check = current_time

        except Exception as e:
            self.logger.error(f"시스템 모니터링 태스크 오류: {e}")
            await self.bot.telegram.notify_error("SystemMonitoring", e)

    async def _handle_premarket_tasks(self, current_time) -> None:
        """장 시작 전 태스크 처리"""
        # 전략의 get_target_stocks()를 통한 후보 종목 자동 등록
        await self._register_strategy_target_stocks()

        # 장전 regime 지수 자동 갱신 (EOD 15:48 FDR 일시실패로 SSOT 동결 보정,
        # 하루 1회·성공 시에만 가드 설정 → 실패 시 다음 루프 재시도, 2026-06-26)
        await self._run_premarket_regime_index_refresh()

        # 장전 브리핑 (하루 1회)
        await self._run_premarket_briefing()

    def _resolve_strategy_key(self, strategy) -> str:
        """전략 인스턴스의 폴더키(self.bot.strategies 의 dict 키)를 역조회한다.

        SELECTED 소유자 표기는 **폴더키**여야 한다. SELECTED 소비자인
        TradingContext.get_selected_stocks 가 owner 미지정 시 _strategy_key
        (= 폴더키, main.py:447-449·464 가 dict 키를 넘긴다)와 비교하기 때문이다
        (core/trading_context.py:285-297). 클래스명(strategy.name)으로 등록하면
        어느 전략에게도 안 보이는 유령 슬롯이 된다(65bf870 유형의 매칭 0).

        인자 표기를 믿지 않고 **객체 동일성(is)** 으로 키를 얻으므로 표기-불변이다
        (01d336e·6f63b60 관례).

        ⚠️ 폴백 ""는 **기존 동작 보존이 아니다**(2026-07-24 리뷰 정정). 수정 전에는
        해석 실패든 성공이든 클래스명이 들어가 아무에게도 안 보이는 유령 슬롯이었다.
        ""는 무기명 = **공유 슬롯**이라 반대로 **모든 전략 컨텍스트에 보인다**
        (get_selected_stocks 의 owner 미지정 비교가 ""에 대해 항상 통과). 그러면
        core/trading_context.py:103-109 가 무한정 get_trading_stock(code) 로 떨어져
        두 전략이 같은 TradingStock 을 변이하는 f4c3683 실패 모드가 되므로,
        공유 슬롯은 유령 슬롯보다 나쁘다.

        그럼에도 표기를 추측해 넣지는 않는다(추측은 확정적 유령 슬롯). 대신
        **일어나면 안 되는 경로**로 취급해 조용히 넘기지 않고 WARNING 을 남긴다 —
        main.py:192/238 이 bot.strategies 를 dict 로 보장하므로 프로덕션에서는
        도달하지 않아야 하며, 도달했다면 형상이 깨진 것이다.
        """
        strategies = getattr(self.bot, 'strategies', None)
        if isinstance(strategies, dict):
            for key, instance in strategies.items():
                if instance is strategy:
                    return key
        self.logger.warning(
            f"[소유자미해결] 전략 폴더키 역조회 실패 "
            f"(strategy={getattr(strategy, 'name', strategy)!r}, "
            f"strategies={type(strategies).__name__}) — "
            f"owner=''(공유 슬롯)로 등록된다. 모든 전략에 노출되어 "
            f"동일 슬롯 동시 변이 위험(f4c3683 유형)."
        )
        return ""

    async def _register_strategy_target_stocks(self) -> None:
        """전략의 get_target_stocks()에서 후보 종목을 가져와 등록"""
        try:
            # 이미 등록했으면 스킵 (하루에 1회)
            if hasattr(self, '_strategy_stocks_registered_date'):
                today = now_kst().date()
                if self._strategy_stocks_registered_date == today:
                    return
            
            strategy = getattr(self.bot, 'strategy', None)
            if not strategy or not hasattr(strategy, 'get_target_stocks'):
                return

            target_stocks = strategy.get_target_stocks()
            if not target_stocks:
                return

            trading_manager = getattr(self.bot, 'trading_manager', None)
            if not trading_manager or not hasattr(trading_manager, 'add_selected_stock'):
                return

            owner_key = self._resolve_strategy_key(strategy)

            self.logger.info(f"전략 후보 종목 {len(target_stocks)}개 등록 시작")
            registered = 0
            for stock_code in target_stocks:
                try:
                    # 종목명 조회: broker.get_stock_name 우선, 실패 시 stock_code 그대로
                    stock_name = stock_code
                    try:
                        broker = getattr(self.bot, 'broker', None)
                        if broker and hasattr(broker, 'get_stock_name'):
                            fetched = broker.get_stock_name(stock_code)
                            if fetched:
                                stock_name = fetched
                    except Exception:
                        pass
                    # 소유자를 등록 시점에 바인딩한다(add_selected_stock 내부에서
                    # TradingStock(owner_strategy_name=...) 으로 생성 —
                    # order_execution.py:119). 등록 후 재조회해서 라벨을 덮어쓰던
                    # 기존 코드는 두 가지 결함이 있었다(2026-07-24):
                    #  ① get_trading_stock(stock_code) 무한정 조회는 다중소유 종목에서
                    #     삽입순 첫 소유자(= 다른 전략)의 슬롯을 반환한다.
                    #  ② TradingStock.strategy_name 은 owner_strategy_name 의 별칭
                    #     프로퍼티라(core/models.py:206-213) 그 대입이 '표시용 이름'이
                    #     아니라 소유권 자체를 덮어쓴다 → 남의 슬롯 오귀속.
                    # 등록 시 바인딩하면 재조회 자체가 불필요하다(owner 지정 조회로
                    # 매칭된 슬롯이든 신규 생성 슬롯이든 owner 는 이미 owner_key).
                    success = await trading_manager.add_selected_stock(
                        stock_code=stock_code,
                        stock_name=stock_name,
                        selection_reason=f"{strategy.name} get_target_stocks()",
                        owner_strategy=owner_key,
                    )
                    if success:
                        registered += 1
                except Exception as e:
                    self.logger.warning(f"전략 후보 종목 등록 실패 ({stock_code}): {e}")

            self._strategy_stocks_registered_date = now_kst().date()
            self.logger.info(f"전략 후보 종목 등록 완료: {registered}/{len(target_stocks)}개")

        except Exception as e:
            self.logger.error(f"전략 후보 종목 등록 오류: {e}")

    async def _run_premarket_briefing(self) -> None:
        """장전 브리핑 실행 (하루 1회)"""
        if self._dashboard is None:
            return
        if self._dashboard.is_briefing_done_today():
            return
        try:
            import asyncio
            await asyncio.to_thread(self._dashboard.generate_premarket_briefing)
            self.logger.info("장전 브리핑 출력 완료")
        except Exception as e:
            self.logger.warning(f"장전 브리핑 오류 (무시): {e}")

    async def _handle_postmarket_tasks(self, current_time) -> None:
        """장 마감 후 태스크 처리 (거래일에만 — 휴장일은 전체 스킵)"""
        if current_time.hour == 15 and current_time.minute >= 35:
            if self._last_daily_report_date != current_time.date():
                # 휴장일(주말·공휴일) 게이트 — 이 블록은 '거래일 마감' 후속처리라
                # 휴장일엔 전 항목이 무의미하거나 유해하다(2026-07-17 제헌절, 컷오버
                # 후 첫 평일 공휴일 대비). 항목별 근거:
                #   - 데이터수집: KIS 가 휴장일 요청에 직전 거래일(T-1) 봉을 반환 →
                #     replace_minute_day 가 T-1 분봉을 DELETE 후 재적재. 부분 재fetch 면
                #     조용히 절단된다(최대 위험).
                #   - equity 스냅샷: _resave_paper_trading_state 가 오늘 날짜로
                #     paper_trading_state 를 UPSERT → _load_calendar 가 휴장일을 거래일로
                #     주워 paper_strategy_equity 에 유령 행 생성(자산곡선 오염).
                #   - regime 지수 갱신: 휴장일엔 신규 일봉이 없어 0행 → "stale 우려"
                #     WARNING 오탐 + FDR 불필요 호출.
                #   - 스크리너 스냅샷 검증: 장이 없어 훅 자체가 안 도므로 "훅 미실행"
                #     WARNING 오탐.
                #   - 매매 리포트/자금 정합성: 체결이 없어 빈 리포트·전일과 동일한
                #     검증 재출력(노이즈).
                # 게이트는 is_holiday(주말 OR 공휴일)만 사용한다. is_market_open() 은
                # 15:35 가 장마감 후라 거래일에도 False → 매일 수집이 죽으므로 금지.
                # _last_daily_report_date 래치를 재사용해 5초 루프마다 재로깅하지 않는다.
                if is_holiday(current_time):
                    self._last_daily_report_date = current_time.date()
                    # 이름 없는 휴장일 = holidays 라이브러리엔 없고 KIS chk-holiday
                    # 캐시에만 있는 날(예: 제헌절 — 2008 년부터 법정공휴일 아님).
                    # 판정 출처를 남겨 다음날 EOD 점검이 즉시 추적 가능하게 한다.
                    reason = get_holiday_name(current_time) or "KIS 지정 휴장일"
                    self.logger.info(
                        f"휴장일({current_time.strftime('%Y-%m-%d')} {reason}) — "
                        f"EOD 후속 작업 전체 스킵 (데이터수집·equity·regime·리포트)"
                    )
                    return

                # EOD 자금 정합성 검증 — 인스턴스 게이트 «앞» 이다(리뷰 I1).
                #   이 검사는 산출물을 «만들지» 않는다: `fund_manager.verify_fund_integrity()`
                #   로 이 프로세스 «자기 자신의» 내부 등식(total == available + reserved +
                #   invested)을 확인하고 어긋나면 CRITICAL 한 줄을 남길 뿐이다 — DB UPSERT 0 ·
                #   파일 쓰기 0 ⇒ 두 봇이 같이 돌아도 경합이 없다. «계좌 단위» 점검이라
                #   실계좌 인스턴스야말로 해야 한다(끄면 실전의 유일한 EOD CRITICAL 이 사라진다).
                # ⚠️ 인스턴스는 바로 아래에서 return 하므로 래치를 이 검사 «전» 에 세팅한다 —
                #    안 그러면 5초 루프가 15:35~15:59 를 ~300회 재진입해 같은 검사를 300번 돌린다.
                from config import settings as _settings
                _is_instance = _settings.INSTANCE_ID != "default"
                if _is_instance:
                    self._last_daily_report_date = current_time.date()

                try:
                    self._verify_eod_fund_integrity()
                except Exception as verify_err:
                    self.logger.error(f"EOD 자금 정합성 검증 오류: {verify_err}")

                # 🔴 실전 인스턴스 게이트(P1-9) — 아래 EOD 후속작업은 전부 「하루치
                #    산출물을 «만드는»」 일이다: 매매 리포트·게이트지수 집계·스크리너 검증·
                #    equity 스냅샷·EOD regime 갱신·데이터 수집·벤치마크.
                #    이것들은 계좌 단위가 아니라 «날짜 단위» 산출물이라 봇 한 대만
                #    돌려야 한다. 인스턴스가 같이 돌면 같은 행을 두 번 UPSERT 하고(equity),
                #    같은 분봉을 DELETE 후 재적재하며(수집), 리포트가 두 벌 찍힌다.
                #    생성은 페이퍼 봇(default) 몫, 인스턴스는 «소비 전용» 이다.
                #    ⚠️ «장전» regime 갱신(`_handle_premarket_tasks`)은 이 게이트에 넣지
                #       않았다 — 멱등 UPSERT 라 이중 실행이 데이터를 깨지 않고, 인스턴스가
                #       장 시작 전에 지수 신선도를 자기 힘으로 보장해야 하기 때문이다.
                #       의도적 공유다(리뷰 I2). 저녁 갱신만 페이퍼 봇에 위임한다.
                if _is_instance:
                    self.logger.info(
                        f"실전 인스턴스({_settings.INSTANCE_ID}) — EOD «생성» 작업 전체 스킵 "
                        f"(리포트·equity·데이터수집·EOD regime·벤치마크는 페이퍼 봇이 생성한다). "
                        f"자금 정합성 검증은 «했다»."
                    )
                    return

                self.logger.info(f"15:35+ 장 마감 후 일일 매매 리포트 생성 ({current_time.strftime('%H:%M:%S')})")
                try:
                    print_today_trading_summary(self._build_current_price_lookup())
                    self._last_daily_report_date = current_time.date()
                    self.logger.info("일일 매매 리포트 생성 완료")
                except Exception as report_err:
                    self.logger.error(f"일일 매매 리포트 생성 오류: {report_err}")

                # EOD 급락게이트 지수 해석 집계 (auto 활성화 판정용 양성 증거).
                # 배치 근거:
                #  ① 이 줄은 '오늘의 매매 판단이 어떻게 굴러갔나'에 관한 것이라
                #     매매 리포트·자금 정합성과 같은 묶음이 맞다(데이터 수집은
                #     '내일 쓸 입력'을 만드는 별개 관심사다).
                #  ② 데이터 수집은 수분짜리 단계다 — 그 뒤에 두면 수집 중
                #     프로세스가 죽는 날의 증거가 통째로 사라진다.
                #  ③ run_data_collection 은 끝에서 매핑 캐시를 리셋한다. 그 뒤에
                #     두면 '오늘의 게이트 동작'과 '내일 매핑 재적재'가 로그에서
                #     붙어 읽는 사람이 인과를 뒤집기 쉽다.
                try:
                    self._log_regime_index_resolution(current_time)
                except Exception as gi_err:
                    self.logger.error(f"EOD 게이트지수 해석 집계 오류: {gi_err}")

                # EOD 스크리너 스냅샷 저장 여부 검증 (D6)
                try:
                    self._verify_screener_snapshot()
                except Exception as snap_err:
                    self.logger.error(f"EOD 스크리너 스냅샷 검증 오류: {snap_err}")

                # EOD 전략별 equity 스냅샷 적재 (paper_strategy_equity, 멱등)
                try:
                    self._run_equity_snapshot()
                except Exception as eq_err:
                    self.logger.error(f"EOD equity 스냅샷 적재 오류: {eq_err}")

                # EOD regime 지수(KOSPI/KOSDAQ) 일봉 갱신 → 게이트 SSOT(daily_prices)
                # 자동 신선화. 수동 backfill 미실행 시 게이트 stale/fail-open 방지(2026-06-24).
                try:
                    # (모듈 최상단 import asyncio 를 쓴다. 여기 함수-지역 import 를
                    #  두면 asyncio 가 이 함수 전체에서 «지역 이름» 이 되어, 이 줄보다
                    #  앞에 있는 asyncio 사용이 UnboundLocalError 로 죽는다.)
                    await asyncio.to_thread(self._run_regime_index_refresh)
                except Exception as ri_err:
                    self.logger.error(f"EOD regime 지수 갱신 오류: {ri_err}")

                # EOD 데이터 수집(일봉·분봉·지수 → kis_template) + grace 교차비교
                try:
                    await self._run_data_collection(current_time)
                except Exception as dc_err:
                    self.logger.error(f"EOD 데이터 수집 오류: {dc_err}")

                # EOD equity 재스냅샷: step6 가 당일(T) 공식종가를 kis_template 으로
                # 수집한 뒤 다시 평가해 15:35 1차 스냅샷의 stale 보유평가(당일종가 미적재
                # 시 전일종가 폴백, 2026-06-25 버그)를 T-close 로 덮어쓴다. 멱등(전구간
                # UPSERT)이라 재호출이 최종 권위가 된다. 예외는 EOD 흐름을 막지 않는다.
                try:
                    self._run_equity_snapshot()
                except Exception as eq2_err:
                    self.logger.error(f"EOD equity 재스냅샷 적재 오류: {eq2_err}")

                # EOD 벤치마크 한 줄 (계기 전용 — 매매 판단 불변). **맨 끝이다.**
                # 배치 근거 — 당일 수익률을 equity 원장 안에서만 계산하므로 두 조건이
                # 모두 필요하다:
                #  ① 오늘자 paper_strategy_equity 행이 «있어야» 한다(스냅샷 뒤).
                #  ② 그 행의 보유평가가 «T 종가» 여야 한다. 1차 스냅샷(15:35)은
                #     당일 종가가 daily_prices 에 아직 없어(EOD 수집이 ~16:11) 보유분을
                #     D-1 종가로 평가한다 — 바로 위 재스냅샷 주석이 말하는 stale 값이다.
                #     포트의 ~70% 가 보유분이라 1차 값으로 찍으면 당일 수익률이
                #     구조적으로 치우친다(2026-08-27 실측 ≈ -0.7%p).
                #  ⇒ 데이터 수집 + 재스냅샷 «뒤» 가 유일하게 맞는 자리다.
                # 반대로 직전일 판정이 오늘을 주워오지 않는 근거는 순서가 아니라
                # 쿼리의 엄격 부등호(trade_date < today)다.
                # to_thread: 지수 조회가 동기 HTTP 라 최악 ~240초 블로킹이 가능하다 —
                # 이벤트 루프(주문·체결 감시)를 그동안 세우면 안 된다.
                try:
                    await asyncio.to_thread(self._log_eod_benchmark, current_time)
                except Exception as bench_err:
                    self.logger.error(f"EOD 벤치마크 로깅 오류: {bench_err}")

    def _build_current_price_lookup(self):
        """일일 매매 리포트에 넘길 **in-memory 현재가 조회자**를 만든다 (없으면 None).

        리포트는 15:35 에 도는데 daily_prices 의 당일 행은 16:01 EOD 수집에서
        들어온다. 그래서 DB 만 보면 구조적으로 항상 전일 종가가 나온다. 봇
        프로세스 안에서는 장중 갱신된 현재가가 메모리에 있으므로 그걸 1순위로
        쓴다(tools/daily_trading_summary.py 의 3단계 해석).

        🔑 **`POSITIONED` TradingStock 의 `position.current_price` 를 고른 이유**
          - **sync 다.** `print_today_trading_summary()` 는 sync 이고 여기서는
            async 루프 안에서 직접 호출된다. `TradingContext.get_current_price`
            는 async 라 못 쓴다(스레드/루프 배선이 필요해진다).
          - **살아 있는 유일한 경로다.** `main.py:441` 이 매 반복
            `trading_manager.check_positions_once()` → `_monitor_stock_states()`
            → `_update_position_prices()` 를 돌려 POSITIONED 종목의
            `position.update_current_price()` 를 갱신한다
            (core/trading/position_monitor.py:145-165). 대상 집합이 정확히
            «보유 종목» 이라 리포트 §2 와 일치한다.
          - **API 를 안 친다.** `IntradayStockManager.get_current_price_for_sell`
            은 이름과 달리 호출마다 KIS 현재가 API 를 친다
            (core/intraday/price_service.py:45) — 보유 60종목이면 15:35 에 60회
            추가 호출이고, 거래정지 종목에서 "현재가 정보 없음" ERROR 를 더
            찍는다. 리포트가 시세를 새로 사오는 건 취지도 아니다.

        🔴 **`IntradayStockManager.get_cached_current_price` 는 쓰지 않는다 —
           그 캐시는 프로덕션에서 절대 채워지지 않는다.** 유일한 writer 가
           `realtime_updater._update_current_price_data`(:436)인데 이건
           `batch_update_realtime_data`(:357) 안에서만 불리고, 그 함수는
           **프로덕션 호출자가 0건**이다(tests 제외 전수 확인). 즉
           `selected_stocks[code].current_price_info` 는 항상 None 이다.
           같은 캐시를 읽는 `position_monitor.py:395` 와
           `trading_analyzer.py:296` 도 조용히 폴백만 타고 있다 — 「호출자
           0건」 죽은 가드 계열의 또 다른 사례이며 **별건으로 보고한다**.

        0/None(미갱신 포지션·거래정지)의 판정은 여기서 하지 않는다 — 리포트의
        `_resolve_current_price` 가 «<=0 은 1단계 실패» 로 보고 당일 일봉으로
        내려간다. 판정 규칙을 한 곳에만 둔다.

        참조 불가·예외 시 None 을 돌려주면 리포트는 CLI 와 같은 2·3단계만 탄다.
        """
        manager = getattr(getattr(self, 'bot', None), 'trading_manager', None)
        if manager is None or not hasattr(manager, 'get_stocks_by_state'):
            return None

        try:
            from core.models import StockState
            positioned = manager.get_stocks_by_state(StockState.POSITIONED) or []
        except Exception as e:
            self.logger.warning(f"일일 리포트 현재가 스냅샷 생성 실패 (무시): {e}")
            return None

        # 리포트 시점에 한 번만 스냅샷을 뜬다(종목당 재조회 불필요·일관된 시점).
        # 같은 종목을 여러 전략이 보유하면 TradingStock 이 복수지만 현재가는
        # 종목 속성이므로 먼저 나온 유효값을 쓴다.
        snapshot = {}
        for ts in positioned:
            code = getattr(ts, 'stock_code', None)
            position = getattr(ts, 'position', None)
            price = getattr(position, 'current_price', None) if position else None
            if code and price:  # 0.0/None 은 담지 않는다(2단계로 내려가게)
                snapshot.setdefault(code, float(price))

        self.logger.info(
            f"일일 리포트 현재가 메모리 스냅샷: {len(snapshot)}종목 "
            f"(POSITIONED {len(positioned)}종목)"
        )
        return snapshot.get

    def _log_regime_index_resolution(self, current_time) -> None:
        """급락게이트 지수 해석 집계를 거래일당 1회 남기고 리셋한다.

        「WARNING 이 안 뜬다」는 auto 가 도는 증거가 아니다 — **이 줄이 양성
        증거다.** 2026-08-03 EOD 때 "KOSPI 종목을 무보호로 매수했는가"를 판정
        못 했던 상황을 다시 만들지 않기 위한 계층이다.

        활성화 전(8전략 전부 non-auto)에도 유의미하다: 전 건이
        configured==resolved 로 찍히는 것 자체가 **카운터가 살아 있다**는
        증거다(활성화 첫날에 이 줄을 처음 보게 되면 검증된 줄이 아니다).

        🔴 **자체 날짜 래치를 쓰는 이유** — 바깥 `_last_daily_report_date` 는
           `print_today_trading_summary()` **성공 후에만** 세팅된다. 리포트가
           예외를 내면 래치가 안 걸려 15:35~15:59 창(5초 루프)에서 이 블록이
           ~300회 재진입한다. 그러면 첫 줄에 전량이 담기고 **나머지 299줄이
           전부 `총 0건`**(출력 시점 리셋)이라, 증거가 사라지진 않아도 tail 로
           읽는 사람은 「auto 가 안 돌았다」로 읽는다 — 이 계층이 없애려던
           바로 그 거짓 음성이다.

           ⚠️ 기존 래치를 고치는 쪽이 근본 수정이지만 그건 **별건**이다(equity·
              수집 등 다른 EOD 단계의 재진입 동작까지 함께 바꾼다). 여기서는
              이 카운터만 독립적으로 1회로 묶는다.

           래치는 출력 **전에** 건다: `log_resolution_summary` 는 `finally` 에서
           무조건 리셋하므로, 출력이 터진 뒤 재진입하면 어차피 `총 0건` 만
           찍힌다. 그 줄이 바로 위 거짓 음성이므로 시도 자체를 1회로 묶는다.
        """
        today = current_time.date()
        if self._last_regime_index_summary_date == today:
            return
        self._last_regime_index_summary_date = today

        from core.regime.market_classifier import log_resolution_summary
        log_resolution_summary(self.logger)
        self._log_regime_index_probe()

    def _log_regime_index_probe(self) -> None:
        """daytrading 후보의 «시장 분포»를 거래일당 한 줄로 박제한다.

        닫으려는 결함(2026-09-15 결정 패널 §F-1): 09-14·09-15 EOD 에서
        daytrading 급락축 auto 의 P1·P2 가 **판정 불가**였다. 그날 후보가 전부
        KOSDAQ 이었는지, KOSPI 후보가 있었는데 매수신호가 0 이었는지를 로그만으로
        가릴 수 없었기 때문이다. 이 줄이 그 «분모»를 남긴다.

        🔴 **§D-1 — 집계 오염 금지.** `resolve_regime_index` 는 순수 함수가
           아니다(모듈 전역 `_resolution_counts` 를 변경하고, 바로 위
           `log_resolution_summary` 가 그 카운터를 읽는다). 후보 전건을 여기서
           그대로 훑으면 라이브 해석 집계에 **합성 건수가 주입**돼 P1 의 분모가
           오염된다. 그래서 반드시 `count=False` 로 부른다.

        호출 인자는 라이브 경로(`core/trading_decision_engine.py:353`)와 같은
        형태다 — `(configured, 종목코드, strategy_name=폴더키)` + 우회 플래그.

        ⚠️ **읽는 법**: 이 줄은 «15:35 시점의 SELECTED 스냅샷»이다. 당일 매수된
           후보는 SELECTED→BUY_PENDING→POSITIONED 로 빠져나갔으므로 여기 안
           잡힌다. 즉 「그날 평가된 후보 전체」가 아니라 「끝까지 안 산 후보」의
           시장 분포다. P1 의 분모로 쓸 때 이 정의를 함께 적을 것 — 그래서
           줄 끝에 `기준=` 꼬리표를 **줄 자신이 들고 다니게** 했다.
           🔴 게다가 **실패·타임아웃 매수는 SELECTED 로 되돌아온다**
           (`core/trading/stock_state_manager.py:16` BUY_PENDING→SELECTED ·
           `core/trading/order_execution.py:256,272`). 그러니 이 모집단은
           「안 산 후보」가 아니라 **「15:35 시점에 안 사고 있는 후보」**다 —
           사려다 실패한 종목이 섞여 있고, 그 수는 이 줄만으로는 안 갈린다.

        관측 전용이라 어떤 실패도 EOD 를 끊지 않는다.
        """
        try:
            from bot.initializer import effective_regime_index
            from core.models import StockState
            from core.regime.market_classifier import (
                get_stock_market,
                resolve_regime_index,
            )

            tm = getattr(self.bot, 'trading_manager', None)
            if tm is None:
                return
            selected = tm.get_stocks_by_state(StockState.SELECTED) or []
            codes = [
                getattr(s, 'stock_code', None) for s in selected
                if getattr(s, 'strategy_name', None) == _DAYTRADING_KEY
            ]
            codes = [c for c in codes if c]

            # 🟡 설정값은 «읽는다» — 리터럴 "auto" 를 박으면 설정이 KOSDAQ 인
            #    날에도 auto 인 척하는 줄이 남아, 계기가 거짓말을 한다.
            #    라이브 경로(`core/trading_context.py:346`)와 같은 실효값
            #    규약을 쓰려고 `effective_regime_index` 를 **재사용**한다
            #    (그 docstring 이 「함수 하나만 둔다」고 못 박은 바로 그 식).
            strategies = getattr(self.bot, 'strategies', None) or {}
            configured = effective_regime_index(strategies.get(_DAYTRADING_KEY))

            n_kospi = sum(1 for c in codes if get_stock_market(c) == "KOSPI")
            n_kosdaq = sum(1 for c in codes if get_stock_market(c) == "KOSDAQ")

            resolved = [
                resolve_regime_index(
                    configured, c, strategy_name=_DAYTRADING_KEY, count=False
                )
                for c in codes
            ]
            # `auto→` 라벨은 configured == "auto" 일 때만 의미가 있다. 다른
            # 설정에서 resolved 를 그대로 세면 「해석이 갈렸다」는 거짓 증거가
            # 된다(non-auto 는 설정값을 그대로 돌려줄 뿐이다).
            if configured == "auto":
                a = resolved.count("KOSPI")
                b = resolved.count("KOSDAQ")
                c_both = resolved.count("both")
            else:
                a = b = c_both = 0

            self.logger.info(
                f"{RESOLUTION_PROBE_LOG_TAG} daytrading 설정={configured} "
                f"KOSPI후보={n_kospi} KOSDAQ후보={n_kosdaq} "
                f"auto→KOSPI={a} auto→KOSDAQ={b} both={c_both} "
                f"기준=미매수SELECTED@15:35(매수체결분 제외)"
            )
        except Exception as e:  # noqa: BLE001 — 관측 전용, EOD 를 끊지 않는다
            self.logger.warning(f"{RESOLUTION_PROBE_LOG_TAG} 산출 실패: {e}")

    def _run_equity_snapshot(self) -> None:
        """EOD 전략별 일별 equity 를 paper_strategy_equity 에 적재 (하루 1회).

        현금식은 라이브 누적 재구성(restore_strategy_ledger_from_records)과 동일.
        멱등(전 구간 UPSERT)이라 실패해도 다음 거래일 재계산되며, 예외는
        EOD 흐름을 막지 않도록 호출측에서 흡수한다. cash_match=False 면 라이브
        SSOT(paper_trading_state)와 현금 불일치이므로 WARNING.
        """
        from db.connection import DatabaseConnection
        from tools.paper_strategy_equity import run_daily_equity_snapshot

        # 0) post-EOD 체결 반영: paper_trading_state 재저장.
        #    save_paper_trading_state는 15:00 EOD청산 훅에서 1회 저장되나, 그 후
        #    15:00~15:30 position_monitor 손절이 virtual_balance를 갱신해도 재저장되지
        #    않아 stale → equity 리플레이와 현금 불일치(2026-06-23 033780 손절 +344,726).
        #    스냅샷 직전 재저장으로 paper_trading_state를 최종 잔고에 일치시킨다.
        self._resave_paper_trading_state()

        with DatabaseConnection.get_connection() as conn:
            result = run_daily_equity_snapshot(conn)
        if not result.get("ok"):
            self.logger.warning(f"EOD equity 스냅샷 스킵: {result.get('reason')}")
            return
        # 벤치마크 행수 가드의 기대값 = «이 스냅샷이 실제로 쓴 전략 수».
        # 할당 원장(_strategy_initial) 수를 쓰면 안 된다 — 스냅샷 writer 는
        # virtual_trading_records 에 «체결이 있는» 전략만 쓰므로, 갓 배정돼 아직
        # 거래가 없는 전략이 하나라도 있으면 두 수가 영구히 어긋나 당일이
        # 영원히 n/a 가 된다(진단 단서도 없이).
        self._last_equity_n_strategies = result.get("n_strategies")
        if result.get("cash_match"):
            self.logger.info(
                f"EOD equity 스냅샷 적재 완료: {result['trade_date']} "
                f"{result['n_strategies']}전략, 현금합 {result['total_cash']:,.0f}원 "
                f"= paper_trading_state ✅"
            )
        else:
            self.logger.warning(
                f"EOD equity 스냅샷 적재 완료(현금 불일치 ⚠️): {result['trade_date']} "
                f"리플레이 현금합 {result['total_cash']:,.0f} vs "
                f"paper_trading_state {result.get('eod_balance')}"
            )

    async def _run_premarket_regime_index_refresh(self) -> None:
        """장전 regime 지수(KOSPI/KOSDAQ) 자동 갱신 (하루 1회, 성공 시에만 가드).

        EOD 15:48 _run_regime_index_refresh 가 FDR 일시실패로 {KOSPI:0,KOSDAQ:0}
        을 반환하면 게이트 SSOT(daily_prices)가 동결(stale)돼 exclude_bear 전략을
        잘못 게이팅한다(2026-06-26 진단). 장전에 한 번 더 갱신해 보정한다.

        과거(2026-06-26~28 도입판)에는 실패 시 가드 미설정 → "다음 루프 재시도"라
        모니터 루프(~9초)마다 무제한 FDR 재호출이 발생했고, 이 폭격이 FDR 제공자
        세션 차단(LOGOUT)을 자기강화시켜 하루 종일 빠져나오지 못했다(2026-06-29 실측
        23,908회 실패). 이를 막기 위해 다음 throttle 을 적용한다:
          1) DB 멱등 스킵: 오늘자 KOSPI/KOSDAQ 일봉이 이미 있으면 FDR 미호출·성공처리.
          2) 쿨다운/지수 백오프: 직전 시도 후 _REGIME_REFRESH_BACKOFF_MINUTES(1→2→5→15분,
             상한 캡) 경과 전엔 재호출 금지.
          3) 일일 시도 캡: 거래일당 _REGIME_REFRESH_MAX_ATTEMPTS_PER_DAY 회 초과 시 중단.
          4) 성공 게이트: 그날 성공하면 더 호출 안 함.
        거래일이 바뀌면 카운터/백오프가 리셋된다. 예외는 정상흐름을 막지 않도록 흡수.
        """
        try:
            clock = getattr(self, '_clock', None) or now_kst
            nowdt = clock()
            today = nowdt.date()

            # 4) 성공 게이트: 오늘 이미 갱신 성공
            if getattr(self, '_regime_index_refreshed_date', None) == today:
                return

            # 거래일 전환 시 throttle 상태 리셋
            if getattr(self, '_regime_refresh_state_date', None) != today:
                self._regime_refresh_state_date = today
                self._regime_refresh_attempts = 0
                self._regime_refresh_last_attempt_at = None

            # 1) DB 멱등 스킵: 이미 백필돼 있으면 FDR 두들기지 않음
            if self._regime_indices_present_for(today):
                self._regime_index_refreshed_date = today
                self.logger.info("장전 regime 지수 이미 최신(DB 존재) — FDR 호출 스킵")
                return

            # 3) 일일 시도 캡
            if self._regime_refresh_attempts >= _REGIME_REFRESH_MAX_ATTEMPTS_PER_DAY:
                return

            # 2) 쿨다운/지수 백오프
            last = getattr(self, '_regime_refresh_last_attempt_at', None)
            if last is not None:
                idx = min(self._regime_refresh_attempts - 1,
                          len(_REGIME_REFRESH_BACKOFF_MINUTES) - 1)
                wait_sec = _REGIME_REFRESH_BACKOFF_MINUTES[max(idx, 0)] * 60
                if (nowdt - last).total_seconds() < wait_sec:
                    return

            # 시도 기록 후 실제 갱신
            self._regime_refresh_attempts += 1
            self._regime_refresh_last_attempt_at = nowdt
            res = await asyncio.to_thread(self._run_regime_index_refresh)
            if isinstance(res, dict) and res and min(res.values()) > 0:
                self._regime_index_refreshed_date = today
                self.logger.info(f"장전 regime 지수 갱신 완료: {res}")
            else:
                # 가드 미설정 → 쿨다운/백오프 경과 후 재시도(폭격 방지)
                self.logger.warning(
                    f"장전 regime 지수 갱신 실패/0행 — 재시도 대기"
                    f"(시도 {self._regime_refresh_attempts}/"
                    f"{_REGIME_REFRESH_MAX_ATTEMPTS_PER_DAY}): {res}"
                )
        except Exception as e:
            self.logger.warning(f"장전 regime 지수 갱신 오류 (무시): {e}")

    def _regime_indices_present_for(self, trade_date) -> bool:
        """robotrader.daily_prices 에 trade_date 자 KOSPI·KOSDAQ 일봉이 모두 있으면 True.

        이미 백필돼 있으면 FDR 를 호출하지 않기 위한 멱등 스킵 게이트.
        참조 불가/예외 시 False(스킵 안 함 → 기존 동작 유지).
        """
        try:
            repo = getattr(getattr(self.bot, 'db_manager', None), 'price_repo', None)
            if repo is None:
                from db.repositories.price import PriceRepository
                repo = PriceRepository()
            for name in INDEX_CODES_FOR_SKIP:
                latest = repo.get_latest_daily_price(name)
                if not latest:
                    return False
                d = latest.get('date')
                if hasattr(d, 'date'):
                    d = d.date()
                if d != trade_date:
                    return False
            return True
        except Exception as e:
            self.logger.warning(f"regime 지수 DB 존재 확인 오류 (무시): {e}")
            return False

    def _run_regime_index_refresh(self) -> dict:
        """regime 게이트 SSOT(daily_prices KOSPI/KOSDAQ)를 FDR로 최신화(멱등).

        게이트는 robotrader.daily_prices 의 KOSPI/KOSDAQ 일봉을 읽는데, 이를 채우던
        scripts/backfill_kospi_index.py 가 수동·미스케줄이라 동결되면 게이트가
        stale/fail-open 된다(2026-06-24 진단). 매 EOD FDR 로 자동 갱신해 방지한다.
        예외는 EOD 흐름을 막지 않도록 흡수한다.

        Returns:
            refresh_regime_indices 결과 dict({"KOSPI": n, "KOSDAQ": n}). 예외 시 빈 dict.
            (EOD 경로는 반환값을 안 쓰므로 호환 유지; 장전 가드 판단용으로 사용.)
        """
        try:
            from core.regime.index_refresh import refresh_regime_indices
            repo = getattr(getattr(self.bot, 'db_manager', None), 'price_repo', None)
            if repo is None:
                from db.repositories.price import PriceRepository
                repo = PriceRepository()
            res = refresh_regime_indices(repo)
            # 어떤 지수든 0행이면 stale 우려 → WARNING. 전부 >0 이면 INFO.
            if isinstance(res, dict) and res and min(res.values()) > 0:
                self.logger.info(f"regime 지수 갱신 완료: {res}")
            else:
                self.logger.warning(f"regime 지수 갱신 결과 0행 — stale 우려: {res}")
            return res
        except Exception as e:
            self.logger.warning(f"regime 지수 갱신 오류 (무시): {e}")
            return {}

    def _resave_paper_trading_state(self) -> None:
        """가상모드면 현재 virtual_balance를 paper_trading_state에 재저장.

        15:00 EOD청산 이후(15:00~15:30) position_monitor 손절 등 post-EOD 체결이
        virtual_balance를 갱신하므로, equity 스냅샷 직전 최종 잔고로 동기화한다.
        실전모드/참조불가/예외는 EOD 흐름을 막지 않도록 흡수한다.
        """
        try:
            de = getattr(self.bot, 'decision_engine', None)
            if not getattr(de, 'is_virtual_mode', False):
                return
            vm = getattr(de, 'virtual_trading', None)
            if vm is None:
                self.logger.warning("paper_trading_state 재저장 생략: virtual_trading 참조 불가")
                return
            vm.save_paper_trading_state()
        except Exception as e:
            self.logger.warning(f"paper_trading_state 재저장 오류 (무시): {e}")

    async def _run_data_collection(self, current_time) -> None:
        """EOD 데이터 수집(비차단). ~수분 루프라 to_thread로 모니터 태스크 비차단."""
        import asyncio
        trade_date = current_time.strftime("%Y%m%d")
        result = await asyncio.to_thread(run_data_collection, trade_date)
        daily = result.get("daily", {})
        minute = result.get("minute", {})
        index = result.get("index", {})
        market_map = result.get("stock_market", {})
        foreign = result.get("foreign_flow", {})
        # 수급 3축(investor·program·short) — 신선도 가드가 붙어 있어 보통은 {"skipped": ...} 다.
        flow = {k: result.get(k, {}) for k in ("investor_trend", "program_trade", "short_sale",
                          "credit_balance", "overtime")}
        rec = result.get("reconcile", {})
        self.logger.info(
            f"EOD 데이터 수집 완료: 일봉 {daily} · 분봉 {minute} · 지수 {index}"
            f" · 시장매핑 {market_map} · 외국인수급 {foreign} · 수급3축 {flow}"
            + (f" · 교차비교 {rec}" if rec else " · (전환완료 비교생략)")
        )
        # 🔴 수급 3축 실패를 요약 INFO 에 묻으면 안 된다. investor·program 은 공급 TR 이
        #    **최근 30 거래일만** 주므로 ***실패한 그날이 30일 뒤 영구 결손***이 된다.
        #    시장매핑과 같은 이유로 ERROR 승격한다 — 조용한 결손은 조용한 오염보다 나쁘다.
        for _k, _v in flow.items():
            if not isinstance(_v, dict):
                continue
            if "error" in _v:
                self.logger.error(f"EOD 수급 수집 실패({_k}): {_v['error']}")
            elif _v.get("failed"):
                self.logger.error(
                    f"EOD 수급 수집 부분 실패({_k}): {_v['failed']}종목 "
                    f"— 재시도 필요 {_v.get('failed_codes')}"
                )
        # 🔴 외국인 수급도 같은 대열이다 — 여태 이 승격에서만 빠져 있었다.
        #    `collectors/foreign_flow_fetcher.py` 는 응답이 HTTP != 200 이어도
        #    warning 한 줄 찍고 **빈 DataFrame** 을 돌려주므로 예외가 안 나고,
        #    `collect_foreign_flow` 는 {"codes": 2788, "rows": 0} 을 반환한다 ⇒ `error` 키가
        #    없어 `_safe` 도 안 걸리고 요약 INFO 한 줄로 끝난다. 조용한 결손이다.
        #    정상은 rows ≈ 24,000(실측 24,080 / 24,320)이라 ***rows == 0 은 모호하지 않다***.
        #    「rows 가 적다」식 비율 문턱은 종목수·거래일에 흔들려 오탐이 나므로 쓰지 않는다.
        #    codes == 0 은 「유니버스 자체가 비었다」는 **다른 사건**이라 사유를 갈라
        #    WARNING 으로 남긴다(외국인 수집 실패로 오귀속하면 경보가 무뎌진다).
        #    skipped 는 신선도 가드의 **정상** 결과다 — 정상을 실패로 세면 경보가 마비된다.
        #    disabled 는 수집 스위치 off(기본 · K-① 2026-11-05) = «수집 안 함» — 경보 대상 아님.
        if isinstance(foreign, dict) and not foreign.get("skipped") and not foreign.get("disabled"):
            if "error" in foreign:
                self.logger.error(f"EOD 외국인수급 수집 실패: {foreign['error']}")
            elif "codes" in foreign:
                if foreign.get("codes", 0) <= 0:
                    self.logger.warning(
                        f"EOD 외국인수급 유니버스 0종목 — 수집 대상이 없었다: {foreign}"
                    )
                elif foreign.get("rows", 0) == 0:
                    self.logger.error(
                        f"EOD 외국인수급 0행 — 응답에서 표를 못 찾음"
                        f"(리다이렉트/페이지 변경/차단 중 하나 · 정상 ≈24,000행 · "
                        f"fetcher 첫 실패 사유는 WARNING 참조): {foreign}"
                    )
        # 시장 매핑 실패는 요약 INFO 에 묻히면 안 된다. eod_collection._safe 가
        # 예외를 삼켜 {"error": ...} 로만 남기므로(:24-29), 여기서 ERROR 로
        # 승격하지 않으면 규모 하한 거부가 조용히 지나간다 — 며칠째 거부 중인데
        # 아무도 모르는 상태가 만들어진다. 조용한 거부는 조용한 오염만큼 나쁘다.
        if isinstance(market_map, dict) and "error" in market_map:
            self.logger.error(
                f"EOD 시장매핑 수집 실패(기존 매핑 보존): {market_map['error']}"
            )
        for ds, r in (rec or {}).items():
            if isinstance(r, dict) and r.get("verdict") not in ("PASS", "EMPTY", None):
                self.logger.warning(f"EOD 교차비교 {ds} 불일치: {r}")

    def _verify_screener_snapshot(self) -> None:
        """EOD 스크리너 스냅샷 실행 여부 검증 (D6)

        run_screener_snapshot_hook()이 오늘 실행됐는지를 1차 확인한다.
        실행됐으면 훅과 동일 기준(D-1 거래일)으로 DB 행 수를 조회해 로깅한다.
        0건은 이제 정상 결과로 간주하지 않는다(WARNING) — 날짜 기준이 훅과
        일치하는 이상 실제 이상 신호이기 때문이다(2026-07-31 정정, 과거
        "0건은 후보 없음" 문구는 CURRENT_DATE/D-1 날짜 불일치로 인한 구조적
        0건을 정상으로 위장시켰다).
        실행 기록이 없으면 WARNING.
        """
        from config.constants import SCREENER_SNAPSHOT_ENABLED
        if not SCREENER_SNAPSHOT_ENABLED:
            return

        today = now_kst().date()

        # 1차: 훅 실행 여부 확인 (DB 없이 판단 가능)
        lh = getattr(self.bot, 'liquidation_handler', None)
        snapshot_done_date = getattr(lh, '_snapshot_done_date', None) if lh else None
        if snapshot_done_date == today:
            # 훅이 오늘 실행됨 — DB 행 수도 참고로 로깅.
            # 훅(run_screener_snapshot_hook, liquidation_handler.py:595)은
            # scan_date=get_previous_trading_day(now_kst()).date() (D-1 거래일)로
            # 저장한다(당일 일봉은 quant 에 ~15:35 적재되므로 당일 키를 쓰면 빈
            # 유니버스가 됨). 검증도 동일 기준으로 조회해야 한다 — CURRENT_DATE로
            # 조회하면 훅이 정상 저장해도 구조적으로 항상 0건이 나와 거짓 안심을
            # 준다(2026-07-31 발견: 훅은 8전략 저장 성공, 검증은 0건 보고).
            try:
                scan_date = get_previous_trading_day(now_kst()).date()
                from db.connection import DatabaseConnection
                with DatabaseConnection.get_connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT COUNT(*) FROM screener_snapshots WHERE scan_date = %s",
                            (scan_date,)
                        )
                        row = cur.fetchone()
                        count = row[0] if row else 0
                if count == 0:
                    # 날짜 기준이 훅과 일치하는 이상 0건은 정상 결과가 아니라
                    # 이상 신호다(과거 "0건은 후보 없음" 문구는 날짜 불일치로 인한
                    # 구조적 0건을 정상으로 위장시켰다).
                    self.logger.warning(
                        f"EOD 스크리너 스냅샷 실행 완료했으나 DB 저장 0건 (D-1={scan_date}) — 이상 신호"
                    )
                else:
                    self.logger.info(f"EOD 스크리너 스냅샷 실행 완료 (D-1={scan_date}, DB 저장 {count}건)")
            except Exception as e:
                # scan_date 계산(get_previous_trading_day) 또는 DB 조회 실패 —
                # "실행 완료"가 아니라 검증 자체가 불가능한 상태이므로 INFO로
                # 조용히 넘기면 안 된다(2026-07-31 리뷰 지적: 이 핸들러가 삼키는
                # 범위에 scan_date 계산까지 포함되도록 넓어졌으므로 더더욱).
                self.logger.warning(f"EOD 스크리너 스냅샷 DB 조회 실패 — 검증 불가: {e}")
            return

        # 2차: 훅 미실행 → WARNING
        self.logger.warning("EOD 스크리너 스냅샷 훅이 오늘 실행되지 않음 (_snapshot_done_date 미설정)")

    def _verify_eod_fund_integrity(self) -> None:
        """EOD 자금 정합성 검증 (FundManager 내부 등식 확인)"""
        fund_manager = getattr(self.bot, 'fund_manager', None)
        if fund_manager is None:
            return

        integrity = fund_manager.verify_fund_integrity()
        if not integrity['is_valid']:
            self.logger.critical(
                f"EOD 자금 정합성 검증 실패: "
                f"차이={integrity['discrepancy']:,.0f}원, "
                f"total={integrity['total_funds']:,.0f}, "
                f"available={integrity['available_funds']:,.0f}, "
                f"reserved={integrity['reserved_funds']:,.0f}, "
                f"invested={integrity['invested_funds']:,.0f}"
            )
        else:
            self.logger.info(
                f"EOD 자금 정합성 검증 통과: "
                f"total={integrity['total_funds']:,.0f}원, "
                f"available={integrity['available_funds']:,.0f}, "
                f"reserved={integrity['reserved_funds']:,.0f}, "
                f"invested={integrity['invested_funds']:,.0f}, "
                f"보유종목={integrity['position_count']}개"
            )

    def _log_eod_benchmark(self, current_time) -> None:
        """EOD 벤치마크 한 줄 — 포트 성과 vs KOSPI/KOSDAQ (bot/eod_benchmark.py).

        페이퍼 기간 KOSPI 가 -23.6% 인데 로그엔 시장 성과가 없어 「-20% 누적」이
        알파인지 베타인지 판별할 수 없었다(2026-08-25 자문). 그 판별을 위한 계기다.

        행수 가드 기대값은 «직전 equity 스냅샷이 실제로 쓴 전략 수» 다
        (``_run_equity_snapshot`` 이 남긴 래치). 없으면 eod_benchmark 가 할당
        원장 수로 폴백한다.

        ⚠️ **어떤 예외도 EOD 흐름을 막지 않는다** — WARNING 한 줄로 끝낸다. 이 줄은
        관측용이지 운영 필수 단계가 아니다(EOD 블록의 마지막 단계라 뒤따르는 작업도
        없다 — 그래도 예외를 삼켜 두면 다음 루프 반복이 깨끗하다).
        """
        try:
            from bot.eod_benchmark import (collect_benchmark_inputs,
                                           format_benchmark_line)
            inputs = collect_benchmark_inputs(
                self.bot, today=current_time.date(),
                expected_strategies=getattr(self, "_last_equity_n_strategies", None),
            )
            self.logger.info(format_benchmark_line(**inputs))
        except Exception as bench_err:
            self.logger.warning(f"[벤치마크] 계산 실패: {bench_err}")

    async def _save_portfolio_snapshot(self, current_time) -> None:
        """포트폴리오 스냅샷 저장 -- 미구현"""
        self.logger.debug("포트폴리오 스냅샷 저장 기능 미구현 (스킵)")

    async def _log_system_status(self) -> None:
        """시스템 상태 로깅"""
        try:
            current_time = now_kst()
            from utils.korean_time import get_market_status
            market_status = get_market_status()

            # 주문 요약
            order_summary = self.bot.order_manager.get_order_summary()

            # 데이터 수집 상태
            candidate_stocks = self.bot.data_collector.get_candidate_stocks()
            data_counts = {stock.code: len(stock.ohlcv_data) for stock in candidate_stocks}

            # API 통계 수집
            from api import kis_auth
            api_stats = kis_auth.get_api_statistics()

            # API 매니저 통계
            api_manager_stats = (
                self.bot.broker.get_api_statistics()
                if hasattr(self.bot.broker, 'get_api_statistics')
                else {}
            )

            # 후보 선정 통계
            selection_stats = {}

            status_lines = [
                f"시스템 상태 [{current_time.strftime('%H:%M:%S')}]",
                f"  - 시장 상태: {market_status}",
                f"  - 미체결 주문: {order_summary['pending_count']}건",
                f"  - 완료 주문: {order_summary['completed_count']}건",
                f"  - 데이터 수집: {data_counts}",
                f"  - API 통계: 총 {api_stats['total_calls']}회 호출, "
                f"성공률 {api_stats['success_rate']}%, "
                f"속도제한 {api_stats['rate_limit_errors']}회 ({api_stats['rate_limit_rate']}%), "
                f"이어 씀 {api_stats['http_reused']} / 새 접속 {api_stats['http_new']} / "
                f"다시 접속 {api_stats['http_reconnected']} / 1초 넘은 호출 {api_stats['http_over_1s']} / "
                f"5초 넘은 호출 {api_stats['http_over_5s']}"
            ]

            # 후보 선정 통계 추가
            if selection_stats and selection_stats.get('total_analyzed', 0) > 0:
                status_lines.append(
                    f"  - 후보 선정: 전체 {selection_stats['total_analyzed']}개 분석, "
                    f"1차 통과 {selection_stats['passed_basic_filter']}개 "
                    f"({selection_stats.get('basic_filter_rate', 0)}%), "
                    f"최종 선정 {selection_stats['final_selected']}개 "
                    f"({selection_stats.get('final_selection_rate', 0)}%)"
                )

            self.logger.info("\n".join(status_lines))

            # 시장현황 대시보드 출력
            await self._run_market_dashboard()

        except Exception as e:
            self.logger.error(f"시스템 상태 로깅 오류: {e}")

    async def _run_market_dashboard(self) -> None:
        """시장현황 대시보드 출력"""
        if self._dashboard is None:
            return
        if not is_market_open():
            return  # 장 마감 후 불필요 갱신 방지
        try:
            import asyncio
            await asyncio.to_thread(self._dashboard.generate_dashboard)
        except Exception as e:
            self.logger.warning(f"시장현황 대시보드 오류 (무시): {e}")

    async def _refresh_api(self) -> None:
        """API 재초기화"""
        try:
            self.logger.info("API 24시간 주기 재초기화 시작")

            # API 매니저 재초기화
            if not await self.bot.broker.connect():
                self.logger.error("API 재초기화 실패")
                await self.bot.telegram.notify_error("API Refresh", "API 재초기화 실패")
                return False

            self.logger.info("API 재초기화 완료")
            await self.bot.telegram.notify_system_status("API 재초기화 완료")
            return True

        except Exception as e:
            self.logger.error(f"API 재초기화 오류: {e}")
            await self.bot.telegram.notify_error("API Refresh", e)
            return False

    def get_last_daily_report_date(self) -> None:
        """마지막 리포트 날짜 반환"""
        return self._last_daily_report_date

    def set_last_daily_report_date(self, date) -> None:
        """마지막 리포트 날짜 설정"""
        self._last_daily_report_date = date
