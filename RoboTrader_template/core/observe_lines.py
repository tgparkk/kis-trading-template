"""관측 줄 — 로그 «만» 더한다 (2026-12-11 사장님 「관측 줄만 먼저」 · 매매 동작 변화 0).

12-10 창구 안전 2건(조회 실패 틱의 손절·익절 판정 가격 · 시장가 매도 지연 · 11-06 거부 주문 미감지)을
가르기 위한 관측 줄 세 묶음. 근거 = `scratchpad/eod_20261210/VERIFY_window_safety2.md` §4·§6.

| 접두 | 호출부 | 언제 |
|---|---|---|
| `[관측-가격나이]` | `PositionMonitor._execute_sell`(신호 틱) · `_check_positioned_stocks_for_sell`(신호 없는 틱) | 매도 신호 틱마다 1줄(줄이지 않음) · 신호 없는 틱은 폴백·판정 건너뜀·나이 문턱 초과일 때만 — 종목당 첫 줄은 바로, 그 뒤 60초에 1줄 + `생략=N`(`QuietTickThrottle`) |
| `[관측-체결시각]` | `OrderMonitorMixin._handle_full_fill` | 「주문 완전 체결 확정」 줄 바로 뒤 1줄 |
| `[관측-주문거부]` | `OrderMonitorMixin._process_order_status` | 상태 조회 응답 `rjct_qty`(거부수량) > 0 — 주문당 1번 WARNING |

🔴 여기 함수의 결과는 판정·주문·대기·재시도·반환값·DB 기록 어디에도 쓰이지 않는다. 호출부는 예외를 삼킨다
   (실패하면 객체당 WARNING 1줄 뒤 무시 — `warn_once`).
🔴 새 KIS 호출 없음 — 이미 받은 응답의 필드만 읽는다.
   · 현재가 응답(FHKST01010100 inquire-price)에는 매도/매수 1호가·체결 시각 필드가 없다(KIS 공식 예제
     `examples_llm/domestic_stock/inquire_price` 열 목록) → 신호 시각 호가는 싣지 못한다.
   · 체결 조회 응답(TTTC0081R inquire-daily-ccld output1)에는 KIS 쪽 체결 시각 열이 없다(36열 · `ord_tmd`
     = 주문시각 · `infm_tmd` = 통보시각인데 10-19~12-11 원본 211행 전부 빈칸) → 체결 줄에는 KIS 주문시각과
     «봇이 직전에 미체결로 본 시각» 을 싣는다(체결은 그 사이에 일어났다 = 봇이 늦게 안 몫의 상한).
   · 거부: 같은 0081R 행의 `rjct_qty`(거부수량) · `sll_buy_dvsn_cd_name`(매도매수구분명, 예 「매도거부」).
     사유 칸은 응답에 없다.

킬 스위치: env `OBSERVE_LINES` = `on`(기본) | `off`/`0`/`false`/`no`/`disable`/`disabled`(대소문자·공백 무시) →
세 묶음을 한꺼번에 끈다. `.env` 는 `config/env_bootstrap.py` 가 읽고 OS env 가 이긴다. 호출 시점에 읽는다.
모르는 값은 on — 판정을 바꾸지 않는 로그라 오타로 조용히 꺼지는 쪽이 더 나쁘다(`CORP_ACTION_PRICE_ALERT` 와 같은 꼴).

시계: 관측 전용 `wall_now()`·`mono_now()`(= `time.perf_counter()`) 를 쓴다 — `utils.korean_time.now_kst` 를
부르지 않으므로 판정 코드의 `now_kst` 호출 횟수·순서가 이 모듈 때문에 바뀌지 않는다. 매매 코드의 쿨다운·타임아웃
시계와도 섞지 않는다.
"""
import os
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional

import pytz

KILL_SWITCH_ENV = "OBSERVE_LINES"
_OFF_VALUES = frozenset({"off", "0", "false", "no", "disable", "disabled"})

# 신호 없는 틱에서 «줄을 찍을지» 만 정한다 — 판정에는 쓰지 않는다.
PRICE_AGE_LOG_THRESHOLD_SEC = 30.0

# 신호 없는 틱 줄 줄임 간격(종목당). 60초 = 장애 «구간» 을 분 단위로 되짚기엔 충분하고, 틱(≈3초)마다 찍으면
# 36종목 종일 장애 하루 ≈28만 줄(≈56MB)로 회전 한도(10MB × 8)를 넘어 그날 아침 로그가 밀려나는 것을
# 종목당 분당 1줄(≈1.4만 줄)로 묶는다(12-11 리뷰 M1 · 사장님 「로그 줄임 넣고 재리뷰」). 판정에는 쓰지 않는다.
QUIET_TICK_LOG_INTERVAL_SEC = 60.0
# 감시에서 빠진 종목(매도·상태 변경)의 줄임 상태를 지우는 시간. 감시 중 종목은 루프마다(≈3초) 갱신되므로
# 5분 넘게 안 보이면 감시 밖으로 본다. 지울 때 남은 생략 수는 `계기=정리` 1줄로 털어 잃지 않는다.
QUIET_TICK_STATE_TTL_SEC = 300.0
TRIGGER_RECOVERED = "복귀"   # 계기 있던 종목이 정상 틱으로 돌아옴(남은 생략 털기)
TRIGGER_EVICTED = "정리"     # 감시에서 빠진 종목의 상태를 지움(남은 생략 털기)

PREFIX_PRICE_AGE = "[관측-가격나이]"
PREFIX_FILL_TIME = "[관측-체결시각]"
PREFIX_REJECT = "[관측-주문거부]"

# 가격 출처 = position_monitor._get_current_price 의 3단 이름 그대로
SOURCE_API = "api"                        # 1. API 직접 호출(get_current_price_for_sell)
SOURCE_CACHE = "cache"                    # 2. 캐시된 현재가 폴백(get_cached_current_price)
SOURCE_COLLECTOR = "data_collector"       # 3. data_collector fallback(마지막 수집 성공값)
SOURCE_NONE = "none"                      # 세 단 모두 값 없음

_KST = pytz.timezone("Asia/Seoul")


def is_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """킬 스위치 — `_OFF_VALUES` 일 때만 False. 미설정·오타는 on."""
    env = os.environ if environ is None else environ
    raw = env.get(KILL_SWITCH_ENV)
    if raw is None:
        return True
    return str(raw).strip().lower() not in _OFF_VALUES


def wall_now() -> datetime:
    """관측 전용 벽시계(KST · tz-aware)."""
    return datetime.now(_KST)


def mono_now() -> float:
    """관측 전용 단조시계 — `time.perf_counter()`(Windows 3.9 의 `time.monotonic()` 은 해상도 15.6ms 라
    `api소요` 가 0.00/0.02s 로 뭉개진다 · 12-11 리뷰 L5)."""
    return time.perf_counter()


def warn_once(owner: Any, where: str, err: BaseException) -> None:
    """관측 기록 실패 — 객체당 WARNING 1줄(`owner.logger`), 그 뒤 조용히. 이 함수도 예외를 내보내지 않는다."""
    try:
        if getattr(owner, "_observe_lines_warned", False):
            return
        owner._observe_lines_warned = True
        owner.logger.warning(f"[관측] 기록 실패 — 이후 같은 오류는 무시(매매 영향 0): {where}: {err!r}")
    except Exception:
        pass


def to_int(value: Any) -> Optional[int]:
    """KIS 문자열 수량('25' · ' 1,234 ' · 25 · 25.0) → int. 빈칸·None·숫자 아님 → None."""
    if value is None:
        return None
    try:
        s = str(value).replace(",", "").strip()
        if not s:
            return None
        return int(float(s))
    except (TypeError, ValueError):
        return None


def seconds_between(later: Any, earlier: Any) -> Optional[float]:
    """later - earlier (초). 한쪽이 없거나 naive/aware 가 섞이면 None."""
    if later is None or earlier is None:
        return None
    try:
        return (later - earlier).total_seconds()
    except Exception:
        return None


def kis_hhmmss_on(hhmmss: Any, ref: Optional[datetime]) -> Optional[datetime]:
    """KIS `HHMMSS`(예 '090152') 를 ref 의 날짜·시간대에 얹는다. 형식이 아니면 None."""
    if ref is None or hhmmss is None:
        return None
    s = str(hhmmss).strip()
    if not s.isdigit() or len(s) > 6:
        return None
    s = s.zfill(6)
    try:
        return ref.replace(hour=int(s[0:2]), minute=int(s[2:4]), second=int(s[4:6]), microsecond=0)
    except ValueError:
        return None


def _fmt_price(price: Any) -> str:
    try:
        return f"{float(price):,.0f}"
    except (TypeError, ValueError):
        return "-"


def _fmt_sec(sec: Optional[float], digits: int = 1) -> str:
    if sec is None:
        return "-"
    return f"{sec:.{digits}f}s"


def _fmt_hms(dt: Any) -> str:
    try:
        return dt.strftime("%H:%M:%S")
    except Exception:
        return "-"


def quiet_tick_trigger(source: Optional[str], price: Any, age_sec: Optional[float],
                       threshold: float = PRICE_AGE_LOG_THRESHOLD_SEC) -> Optional[str]:
    """신호 없는 틱에 줄을 찍을 까닭. 없으면 None(= 줄 없음).

    건너뜀 = 판정에 쓸 가격이 없거나 0 이하(판정 자체를 안 함) · 폴백 = 1단(API) 아닌 값으로 판정 ·
    나이초과 = 판정 가격의 나이가 문턱 초과.
    """
    try:
        p = float(price) if price is not None else None
    except (TypeError, ValueError):
        p = None
    if p is None or p <= 0:
        return "건너뜀"
    if source != SOURCE_API:
        return "폴백"
    if age_sec is not None and age_sec > threshold:
        return "나이초과"
    return None


def price_age_line(stock_code: str, trigger: str, source: Optional[str], price: Any,
                   age_sec: Optional[float], received_at: Any, api_sec: Optional[float],
                   api_result: str, reason: Optional[str] = None, skipped: int = 0) -> str:
    line = (f"{PREFIX_PRICE_AGE} {stock_code} 계기={trigger} 출처={source or SOURCE_NONE} "
            f"가격={_fmt_price(price)} 나이={_fmt_sec(age_sec)} 수신={_fmt_hms(received_at)} "
            f"api소요={_fmt_sec(api_sec, 2)} api={api_result}")
    if skipped:
        line += f" 생략={skipped}"
    if reason:
        line += f" 사유={reason}"
    return line


class _Streak:
    """한 종목의 «계기 있는 틱» 이 이어지는 동안의 줄임 상태."""

    __slots__ = ("trigger", "source", "last_line", "last_seen", "skipped")

    def __init__(self, trigger: str, source: str, now: float) -> None:
        self.trigger = trigger      # 직전 줄의 계기(폴백·건너뜀·나이초과)
        self.source = source        # 직전 줄의 출처(api·cache·data_collector·none)
        self.last_line = now        # 직전 줄을 찍은 시각(관측 단조시계)
        self.last_seen = now        # 이 종목을 마지막으로 본 시각(TTL 정리용)
        self.skipped = 0            # 직전 줄 뒤로 같은 계기·출처라 찍지 않은 틱 수


class QuietTickThrottle:
    """`[관측-가격나이]` 신호 없는 틱 줄 줄임 — 종목당 상태 기계(로그 전용 · 판정·주문과 무관).

    `lines()` 는 그 틱에 찍을 줄 목록만 돌려준다(보통 0~1줄). 상태는 «계기 있는 틱이 이어지는 종목» 에만 있다.
      · 상태 없음 + 계기 있음          → 바로 1줄 · 상태 만듦
      · 계기나 출처가 직전 줄과 다름     → 바로 1줄(+ 직전 상태의 `생략=N`) · 상태 바꿈   (전이는 놓치지 않는다)
      · 같음 · 직전 줄 뒤 60초 이상     → 1줄(+ `생략=N`) · 생략 0 으로
      · 같음 · 60초 안                → 줄 없음 · 생략 +1
      · 계기 없음(정상 틱) + 상태 있음  → 생략 > 0 이면 `계기=복귀` 1줄 · 상태 지움
      · TTL(5분) 넘게 안 보인 상태      → 생략 > 0 이면 `계기=정리` 1줄 · 상태 지움   (감시에서 빠진 종목)
    `생략=N` = 같은 종목의 직전 줄과 계기·출처가 같아 찍지 않은 틱 수. 그래서 언제나
    «계기 있는 틱 수» = (복귀·정리 아닌 줄 수) + (모든 줄의 생략 합) + (아직 털지 않은 생략) 이고,
    줄 수는 줄임 없이 틱마다 찍을 때(1차)보다 많아지지 않는다.
    크기 상한 = 계기가 이어지는 감시 중 종목 수 + 최근 TTL 안에 감시에서 빠진 종목 수(정리는 60초마다).
    시계 = 관측 단조시계(`mono_now` · 시험은 `clock` 주입) — 매매 코드의 now_kst·쿨다운·타임아웃과 섞지 않는다.
    신호 틱(`계기=신호`)은 여기를 거치지 않는다(줄이지 않음 · 상태도 안 건드림).
    """

    __slots__ = ("interval_sec", "ttl_sec", "_clock", "_state", "_last_sweep")

    def __init__(self, interval_sec: float = QUIET_TICK_LOG_INTERVAL_SEC,
                 ttl_sec: float = QUIET_TICK_STATE_TTL_SEC,
                 clock: Optional[Callable[[], float]] = None) -> None:
        self.interval_sec = interval_sec
        self.ttl_sec = ttl_sec
        self._clock = clock
        self._state: Dict[str, _Streak] = {}
        self._last_sweep: Optional[float] = None

    def __len__(self) -> int:
        return len(self._state)

    def lines(self, stock_code: str, trigger: Optional[str], source: Optional[str], price: Any,
              age_sec: Optional[float], received_at: Any, api_sec: Optional[float],
              api_result: str) -> List[str]:
        now = self._clock() if self._clock is not None else mono_now()
        out = self._sweep(now)
        src = source or SOURCE_NONE
        st = self._state.get(stock_code)
        if trigger is None:
            if st is not None:
                del self._state[stock_code]
                if st.skipped > 0:
                    out.append(price_age_line(stock_code, TRIGGER_RECOVERED, src, price, age_sec, received_at,
                                              api_sec, api_result, skipped=st.skipped))
            return out
        if st is None or st.trigger != trigger or st.source != src:
            carried = st.skipped if st is not None else 0
            self._state[stock_code] = _Streak(trigger, src, now)
            out.append(price_age_line(stock_code, trigger, src, price, age_sec, received_at, api_sec, api_result,
                                      skipped=carried))
            return out
        st.last_seen = now
        if now - st.last_line >= self.interval_sec:
            out.append(price_age_line(stock_code, trigger, src, price, age_sec, received_at, api_sec, api_result,
                                      skipped=st.skipped))
            st.last_line, st.skipped = now, 0
        else:
            st.skipped += 1
        return out

    def _sweep(self, now: float) -> List[str]:
        """TTL 넘게 안 보인 종목 상태를 지운다(60초에 한 번). 남은 생략이 있으면 `계기=정리` 줄로 턴다."""
        if self._last_sweep is not None and now - self._last_sweep < self.interval_sec:
            return []
        self._last_sweep = now
        out = []
        for code in [c for c, st in self._state.items() if now - st.last_seen > self.ttl_sec]:
            st = self._state.pop(code)
            if st.skipped > 0:
                out.append(price_age_line(code, TRIGGER_EVICTED, st.source, None, None, None, None, "-",
                                          skipped=st.skipped))
        return out


def _side_label(order: Any) -> str:
    value = getattr(getattr(order, "order_type", None), "value", None)
    return {"buy": "매수", "sell": "매도"}.get(value, str(value))


def fill_timing_line(order_id: str, order: Any, status_row: Mapping[str, Any],
                     last_unfilled_at: Optional[datetime], confirmed_at: datetime) -> str:
    """체결 확정 줄 옆 — KIS 주문시각 · 봇 주문 시각 · 직전 미체결 확인 시각 · 봇 확정 시각.

    체결은 «직전 미체결 확인» 과 «봇 확정» 사이 어딘가에서 일어났다 → `직전미체결→확정` = 봇이 늦게 안 몫의
    상한(직전 확인이 없으면 `주문→확정` 이 상한).
    """
    ordered_at = getattr(order, "timestamp", None)
    kis_ord = kis_hhmmss_on(status_row.get("ord_tmd") if status_row else None, confirmed_at)
    return (f"{PREFIX_FILL_TIME} {getattr(order, 'stock_code', '?')} 주문={order_id} 구분={_side_label(order)} "
            f"KIS주문시각={_fmt_hms(kis_ord)} 봇주문={_fmt_hms(ordered_at)} "
            f"직전미체결확인={_fmt_hms(last_unfilled_at)} 봇확정={_fmt_hms(confirmed_at)} "
            f"주문→확정={_fmt_sec(seconds_between(confirmed_at, ordered_at))} "
            f"KIS주문→확정={_fmt_sec(seconds_between(confirmed_at, kis_ord))} "
            f"직전미체결→확정={_fmt_sec(seconds_between(confirmed_at, last_unfilled_at))}")


def rejection_line(order_id: str, order: Any, status_row: Mapping[str, Any],
                   timeout_at: Optional[datetime], now: datetime) -> Optional[str]:
    """`rjct_qty` > 0 이면 한 줄, 아니면 None. 뒤 동작은 바꾸지 않는다(타임아웃까지 대기 → 기존 경로)."""
    if not status_row:
        return None
    rejected = to_int(status_row.get("rjct_qty"))
    if rejected is None or rejected <= 0:
        return None
    kis_ord = kis_hhmmss_on(status_row.get("ord_tmd"), now)
    division = str(status_row.get("sll_buy_dvsn_cd_name") or "").strip() or "-"
    return (f"{PREFIX_REJECT} {getattr(order, 'stock_code', '?')} 주문={order_id} 구분={_side_label(order)} "
            f"주문수량={to_int(status_row.get('ord_qty'))} 거부수량={rejected} "
            f"체결수량={to_int(status_row.get('tot_ccld_qty'))} 잔여수량={to_int(status_row.get('rmn_qty'))} "
            f"KIS구분명={division} KIS주문시각={_fmt_hms(kis_ord)} "
            f"경과={_fmt_sec(seconds_between(now, getattr(order, 'timestamp', None)))} "
            f"타임아웃까지={_fmt_sec(seconds_between(timeout_at, now))} "
            f"조회목록={status_row.get('_status', '-')} 이후동작=변경없음(타임아웃까지 대기)")
