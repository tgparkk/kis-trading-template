"""
KIS API 인증/토큰 관리 모듈 (공식 문서 기반)
"""
import os
import json
import time
import threading
import yaml
import requests
from datetime import datetime
from http.cookiejar import DefaultCookiePolicy
from typing import Dict, Optional, NamedTuple
from utils.logger import setup_logger
from utils.korean_time import now_kst

# 설정 import (settings.py에서 .env 파일을 읽어서 제공)
from config.settings import (
    KIS_BASE_URL, APP_KEY, SECRET_KEY,
    ACCOUNT_NUMBER, HTS_ID, TOKEN_FILE
)
from config.constants import API_CALL_INTERVAL, API_MAX_RETRIES, API_RETRY_DELAY_BASE

logger = setup_logger(__name__)

# =============================================================================
# 네트워크 타임아웃 설정
# =============================================================================
API_CONNECT_TIMEOUT = 5     # 연결 타임아웃 (초)
API_READ_TIMEOUT = 30       # 읽기 타임아웃 (초)
API_REQUEST_TIMEOUT = (API_CONNECT_TIMEOUT, API_READ_TIMEOUT)  # requests용 튜플

# 조회(GET) 접속 이어 쓰기 — env KIS_HTTP_REUSE (2026-12-30 · 새 접속의 TLS 악수 2.2% 가 1초 초과)
HTTP_REUSE_MAX_IDLE = 15       # 마지막으로 쓴 지 이보다 오래된 접속은 닫고 새로 연다 (초)
HTTP_REUSE_READ_TIMEOUT = 5    # 이어 쓰는 접속의 읽기 타임아웃 (초) — 넘으면 새 접속으로 한 번 다시

# 토큰 파일 경로 (인스턴스별 분리 — 같은 cwd서 계좌 토큰 충돌 방지)
TOKEN_FILE_PATH = os.path.join(os.path.abspath(os.getcwd()), TOKEN_FILE)

# KIS 환경 설정 구조체
class KISEnv(NamedTuple):
    my_app: str      # 앱키
    my_sec: str      # 앱시크리트
    my_acct: str     # 계좌번호 (8자리)
    my_prod: str     # 계좌상품코드 (2자리)
    my_token: str    # 토큰
    my_url: str      # API URL

# 전역 변수
_TRENV: Optional[KISEnv] = None
_last_auth_time = now_kst()
_autoReAuth = True
_DEBUG = False

# API 호출 속도 제어를 위한 전역 변수들 추가
_api_lock = threading.Lock()  # 🆕 API 호출 동기화를 위한 락
_last_api_call_time = None
_min_api_interval = API_CALL_INTERVAL  # 최소 60ms 간격 (초당 약 16-17회, KIS 제한: 1초당 20건)
_max_retries = API_MAX_RETRIES  # 최대 재시도 횟수
_retry_delay_base = API_RETRY_DELAY_BASE  # 기본 재시도 지연 시간(초) - 속도 제한 오류 대응 강화

# 조회(GET) 접속 이어 쓰기 — 스레드마다 세션 하나(requests.Session 은 스레드끼리 나눠 쓰지 않는다)
_http_local = threading.local()
_http_stats_lock = threading.Lock()  # 접속·느린 호출 셈 전용(_api_lock 은 잠든 채 쥐고 있어 같이 쓰면 조회가 밀린다)

# API 호출 통계 수집
_api_stats = {
    'total_calls': 0,
    'success_calls': 0,
    'rate_limit_errors': 0,
    'other_errors': 0,
    'total_wait_time': 0.0,  # 총 대기 시간
    'last_rate_limit_time': None,  # 마지막 속도 제한 오류 발생 시간
    # 조회(GET)만 — 앞의 셋을 더하면 GET 수
    'http_reused': 0,  # 이어 쓴 접속으로 끝남
    'http_new': 0,  # 처음부터 새 접속(이어 쓰기가 꺼져 있으면 전부)
    'http_reconnected': 0,  # 이어 쓰던 접속이 끊김·무응답 → 새 접속으로 다시 보냄
    'http_over_1s': 0,  # 1초 넘게 걸림(실패 포함)
    'http_over_5s': 0  # 5초 넘게 걸림(1초 넘은 수에도 들어 있음)
}

# 기본 헤더
_base_headers = {
    "Content-Type": "application/json",
    "Accept": "text/plain",
    "charset": "UTF-8",
    'User-Agent': 'StockBot/1.0'
}


def save_token(my_token: str, my_expired: str) -> None:
    """토큰 저장"""
    valid_date = datetime.strptime(my_expired, '%Y-%m-%d %H:%M:%S')
    logger.debug(f'토큰 저장: {valid_date}')

    with open(TOKEN_FILE_PATH, 'w', encoding='utf-8') as f:
        f.write(f'token: {my_token}\n')
        f.write(f'valid-date: {valid_date}\n')


def read_token() -> Optional[str]:
    """토큰 읽기"""
    try:
        with open(TOKEN_FILE_PATH, encoding='UTF-8') as f:
            tkg_tmp = yaml.load(f, Loader=yaml.FullLoader)

        # 토큰 만료일시
        exp_dt = datetime.strftime(tkg_tmp['valid-date'], '%Y-%m-%d %H:%M:%S')
        # 현재일시
        now_dt = datetime.today().strftime("%Y-%m-%d %H:%M:%S")

        # 만료일시 > 현재일시 인 경우 기존 토큰 리턴
        if exp_dt > now_dt:
            return tkg_tmp['token']
        else:
            logger.debug(f'토큰 만료: {tkg_tmp["valid-date"]}')
            return None

    except Exception as e:
        logger.debug(f'토큰 읽기 오류: {e}')
        return None


def _getBaseHeader() -> Dict:
    """기본 헤더 반환"""
    if _autoReAuth:
        reAuth()
    return _base_headers.copy()


def _setTRENV(cfg: Dict) -> None:
    """KIS 환경 설정"""
    global _TRENV
    _TRENV = KISEnv(
        my_app=cfg['my_app'],
        my_sec=cfg['my_sec'],
        my_acct=cfg['my_acct'],
        my_prod=cfg['my_prod'],
        my_token=cfg['my_token'],
        my_url=cfg['my_url']
    )

def changeTREnv(token_key: str, svr: str = 'prod', product: str = '01') -> None:
    """환경 변경"""
    cfg = {}

    # settings.py에서 설정 로드
    cfg['my_app'] = APP_KEY
    cfg['my_sec'] = SECRET_KEY
    cfg['my_url'] = KIS_BASE_URL

    # 계좌번호 설정
    if ACCOUNT_NUMBER and len(ACCOUNT_NUMBER) >= 10:
        cfg['my_acct'] = ACCOUNT_NUMBER[:8]  # 앞 8자리
        cfg['my_prod'] = ACCOUNT_NUMBER[8:10]  # 뒤 2자리
    else:
        cfg['my_acct'] = ACCOUNT_NUMBER or ''
        cfg['my_prod'] = product

    cfg['my_token'] = token_key

    _setTRENV(cfg)


def _getResultObject(json_data: Dict):
    """결과 객체 생성"""
    from collections import namedtuple
    _tc_ = namedtuple('res', json_data.keys())
    return _tc_(**json_data)


def auth(svr: str = 'prod', product: str = '01') -> bool:
    """토큰 발급"""
    global _last_auth_time

    # 🔧 설정값 검증 추가
    if not APP_KEY or not SECRET_KEY:
        logger.error(f"KIS API 키 미설정 - APP_KEY: {'설정됨' if APP_KEY else '미설정'}, SECRET_KEY: {'설정됨' if SECRET_KEY else '미설정'}")
        return False

    if APP_KEY == 'your_app_key_here' or SECRET_KEY == 'your_app_secret_here':
        logger.error(f"❌ KIS API 키가 템플릿 값으로 설정되어 있습니다!")
        logger.error("🔧 .env 파일에서 실제 KIS API 키로 변경해주세요.")
        return False

    # 기존 토큰 확인
    saved_token = read_token()

    if saved_token is None:
        # 새 토큰 발급
        p = {
            "grant_type": "client_credentials",
            "appkey": APP_KEY,  # 실전/모의 동일한 키 사용
            "appsecret": SECRET_KEY
        }

        url = KIS_BASE_URL

        url += '/oauth2/tokenP'

        try:
            res = requests.post(url, data=json.dumps(p), headers=_getBaseHeader(), timeout=API_REQUEST_TIMEOUT)

            if res.status_code == 200:
                result = _getResultObject(res.json())
                my_token = result.access_token
                my_expired = result.access_token_token_expired
                save_token(my_token, my_expired)
                logger.info('✅ 토큰 발급 완료')
            else:
                logger.error(f'토큰 발급 실패 (상태코드: {res.status_code}): {res.text[:200]}')
                return False

        except Exception as e:
            logger.error(f'❌ 토큰 발급 오류: {e}')
            return False
    else:
        my_token = saved_token

    # 환경 설정
    changeTREnv(f"Bearer {my_token}", svr, product)

    # 헤더 업데이트
    if _TRENV:
        _base_headers["authorization"] = _TRENV.my_token
        _base_headers["appkey"] = _TRENV.my_app
        _base_headers["appsecret"] = _TRENV.my_sec
        logger.info("✅ KIS API 인증 헤더 설정 완료")
    else:
        logger.error("❌ _TRENV가 설정되지 않았습니다")
        return False

    _last_auth_time = now_kst()

    if _DEBUG:
        logger.debug(f'[{_last_auth_time}] 인증 완료!')

    return True


def reAuth(svr: str = 'prod', product: str = '01') -> None:
    """토큰 재발급"""
    n2 = now_kst()
    # 23시간 후에 미리 재발급 (24시간 = 86400초, 23시간 = 82800초)
    if (n2 - _last_auth_time).total_seconds() >= 82800:
        logger.info("🔄 토큰 자동 재발급 시작 (23시간 경과)")
        auth(svr, product)


def getTREnv() -> Optional[KISEnv]:
    """환경 정보 반환"""
    return _TRENV


def set_order_hash_key(headers: Dict, params: Dict) -> None:
    """주문 해시키 설정"""
    if not _TRENV:
        return

    url = f"{_TRENV.my_url}/uapi/hashkey"

    try:
        res = requests.post(url, data=json.dumps(params), headers=headers, timeout=API_REQUEST_TIMEOUT)
        if res.status_code == 200:
            headers['hashkey'] = _getResultObject(res.json()).HASH
    except Exception as e:
        logger.error(f"해시키 발급 오류: {e}")


class APIResp:
    """API 응답 처리 클래스"""

    def __init__(self, resp: requests.Response):
        self._rescode = resp.status_code
        self._resp = resp
        self._header = self._setHeader()
        self._body = self._setBody()
        self._err_code = self._body.msg_cd if hasattr(self._body, 'msg_cd') else ''
        self._err_message = self._body.msg1 if hasattr(self._body, 'msg1') else ''

    def getResCode(self) -> int:
        return self._rescode

    def _setHeader(self):
        from collections import namedtuple
        fld = {}
        for x in self._resp.headers.keys():
            if x.islower():
                # 하이픈 등 식별자로 사용 불가능한 문자를 언더스코어로 치환
                safe_key = x.replace('-', '_').replace('.', '_')
                fld[safe_key] = self._resp.headers.get(x)
        _th_ = namedtuple('header', fld.keys())
        return _th_(**fld)

    def _setBody(self):
        from collections import namedtuple
        try:
            body_data = self._resp.json()
            _tb_ = namedtuple('body', body_data.keys())
            return _tb_(**body_data)
        except (json.JSONDecodeError, ValueError, KeyError, TypeError) as e:
            # JSON 파싱 실패시 빈 객체 반환
            logger.debug(f"API 응답 body 파싱 실패: {e}")
            _tb_ = namedtuple('body', ['rt_cd', 'msg_cd', 'msg1'])
            return _tb_(rt_cd='1', msg_cd='ERROR', msg1='JSON 파싱 실패')

    def getHeader(self):
        return self._header

    def getBody(self):
        return self._body

    def getResponse(self):
        return self._resp

    def isOK(self) -> bool:
        try:
            return self.getBody().rt_cd == '0'
        except Exception as e:
            logger.debug(f"isOK 체크 실패: {e}")
            return False

    def getErrorCode(self) -> str:
        return self._err_code

    def getErrorMessage(self) -> str:
        return self._err_message

    def printError(self, url: str) -> None:
        logger.error(f'API 오류: {self.getResCode()} - {url}')
        logger.error(f'rt_cd: {self.getBody().rt_cd}, msg_cd: {self.getErrorCode()}, msg1: {self.getErrorMessage()}')


def _is_http_reuse_enabled() -> bool:
    """env KIS_HTTP_REUSE — off(기본·미지값) | paper(실전 인스턴스 = KIS_INSTANCE_DIR 있으면 off) | on. 호출 시점에 읽는다."""
    mode = os.environ.get("KIS_HTTP_REUSE", "off").strip().lower()
    return mode == "on" or (mode == "paper" and not os.environ.get("KIS_INSTANCE_DIR", "").strip())


def _get_http_session() -> requests.Session:
    """이 스레드의 조회용 세션(접속 1개 · 재시도 0). 쿠키는 저장하지 않는다(호출마다 새 접속일 때와 같게)."""
    session = getattr(_http_local, 'session', None)
    if session is None:
        session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=1, pool_maxsize=1, max_retries=0)
        session.mount('https://', adapter)
        session.mount('http://', adapter)
        session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
        _http_local.session = session
        _http_local.last_used = float('-inf')  # 아직 제대로 받은 답 없음 → 남은 접속이 있어도 새로 연다
    return session


def _get_idle_connection(session: requests.Session):
    """세션이 쥐고 쉬는 접속(urllib3 연결 객체), 없으면 None."""
    pools = session.get_adapter('https://').poolmanager.pools
    return next((conn for key in pools.keys() for conn in list(pools[key].pool.queue) if conn is not None), None)


def _http_get(url: str, headers: Dict, params: Dict) -> requests.Response:
    """조회(GET) 전용 — 꺼져 있으면(기본) 지금까지처럼 호출마다 새 접속, 켜져 있으면 스레드마다 접속 하나를 이어 쓴다.

    이어 쓰던 접속이 끊겼거나 HTTP_REUSE_READ_TIMEOUT 안에 답이 없으면 새 접속으로 그 자리에서 한 번만 다시 보낸다
    (차단기 실패로 세지 않음). 새 접속의 실패는 그대로 올려 보낸다 → _url_fetch 의 재시도 · 차단기.
    HTTP 5xx 답은 다시 보내지 않고 돌려주되, 다음 물음은 새 접속으로 한다(아픈 서버에 붙어 있지 않게).
    """
    started = time.monotonic()
    route = 'http_new'
    try:
        if not _is_http_reuse_enabled():
            return requests.get(url, headers=headers, params=params, timeout=API_REQUEST_TIMEOUT)

        try:
            from urllib3.util import is_connection_dropped  # 꺼진 봇의 시작을 막지 않게 켜진 길에서만
            session = _get_http_session()
            conn = _get_idle_connection(session)
            if conn is not None and (is_connection_dropped(conn)
                                     or started - _http_local.last_used > HTTP_REUSE_MAX_IDLE):
                # 서버가 이미 끊었거나 오래 쉰 접속 → 닫고 아래에서 새로 연다
                # (session.close() 로는 모자란다 — 앞 응답 객체가 남아 있으면 소켓이 열린 채로 있다)
                conn.close()
                conn = None
        except Exception as e:  # 라이브러리 안쪽이 달라짐 등 — 아직 아무것도 안 보냈으므로 지금 방식으로 물러난다
            logger.debug(f"접속 이어 쓰기 준비 실패 → 새 접속으로: {e}")
            return requests.get(url, headers=headers, params=params, timeout=API_REQUEST_TIMEOUT)

        res = None
        if conn is not None:
            route = 'http_reused'
            try:
                res = session.get(url, headers=headers, params=params,
                                  timeout=(API_CONNECT_TIMEOUT, HTTP_REUSE_READ_TIMEOUT))
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                route = 'http_reconnected'
                logger.debug(f"이어 쓰던 접속 실패 → 새 접속으로 다시: {e}")
                _wait_for_api_limit()
        if res is None:
            res = session.get(url, headers=headers, params=params, timeout=API_REQUEST_TIMEOUT)
        _http_local.last_used = time.monotonic() if res.status_code < 500 else float('-inf')
        return res
    finally:
        elapsed = time.monotonic() - started
        with _http_stats_lock:
            _api_stats[route] += 1
            if elapsed > 1:
                _api_stats['http_over_1s'] += 1
            if elapsed > 5:
                _api_stats['http_over_5s'] += 1


def _url_fetch(api_url: str, ptr_id: str, tr_cont: str, params: Dict,
               appendHeaders: Optional[Dict] = None, postFlag: bool = False,
               hashFlag: bool = True) -> Optional[APIResp]:
    """API 호출 공통 함수 (속도 제한, 재시도, Circuit Breaker 포함)"""
    global _api_stats
    
    # Circuit Breaker 체크
    # H8 fix: 주문 취소/정정취소 관련 TR은 CB 상태와 무관하게 허용
    # 2026-09-15(P1-8 입구): 현금 «매도»(TTTC0011U)도 우회 대상에 넣는다. CB 가 OPEN
    #   이면 손절·장마감 청산까지 막혀 보유분을 못 던지는데, 그 상태에서 시장이
    #   빠지면 손실이 무한정 열린다 — 「아무것도 못 한다」가 「팔지도 못한다」가 되면
    #   보호장치가 아니라 위험원이다.
    #   ⚠️ 매수(TTTC0012U)는 «절대» 추가하지 않는다. 막힌 채로 두는 쪽이 안전한 방향이고,
    #      CB OPEN 은 API 가 불안정하다는 뜻이라 신규 진입은 미루면 그만이다.
    _CB_BYPASS_TR_IDS = {"TTTC0013U", "TTTC8036R", "TTTC0011U"}  # 정정취소, 정정취소가능조회, 현금매도
    from api.circuit_breaker import get_circuit_breaker
    cb = get_circuit_breaker()
    # 우회 검사를 먼저 — 우회 TR(매도 등)이 HALF_OPEN 시험 횟수를 소모하지 않게
    if ptr_id not in _CB_BYPASS_TR_IDS and not cb.can_execute():
        cb.record_blocked()
        # 문구는 기존 로그 grep 호환을 위해 유지 — 실제 상태(OPEN/HALF_OPEN)를 뒤에 덧붙인다
        logger.warning(f"🔌 Circuit Breaker OPEN - API 호출 차단: {ptr_id} (state={cb.state.value})")
        return None
    
    if not _TRENV:
        logger.warning("토큰이 없습니다. 자동 인증 시도...")
        if not auth():
            logger.error("자동 인증 실패. auth() 호출 필요")
            return None

    url = f"{_TRENV.my_url}{api_url}"

    # TR ID 설정
    tr_id = ptr_id

    # H11 fix: 비멱등 POST 주문(매수/매도)은 재시도하지 않음 (중복 주문 방지)
    _NON_IDEMPOTENT_TR_IDS = {"TTTC0012U", "TTTC0011U", "VTTC0802U", "VTTC0801U"}
    effective_max_retries = 0 if (postFlag and tr_id in _NON_IDEMPOTENT_TR_IDS) else _max_retries

    # 재시도 로직
    for attempt in range(effective_max_retries + 1):
        try:
            # API 호출 속도 제한 적용
            _wait_for_api_limit()

            # 헤더 설정
            headers = _getBaseHeader()
            headers["tr_id"] = tr_id
            headers["custtype"] = "P"  # 개인
            headers["tr_cont"] = tr_cont

            # 추가 헤더
            if appendHeaders:
                headers.update(appendHeaders)

            if _DEBUG:
                logger.debug(f"API 호출 ({attempt + 1}/{_max_retries + 1}): {url}, TR: {tr_id}")

            # API 호출
            if postFlag:
                if hashFlag:
                    set_order_hash_key(headers, params)
                res = requests.post(url, headers=headers, data=json.dumps(params), timeout=API_REQUEST_TIMEOUT)
            else:
                res = _http_get(url, headers, params)

            # 응답 처리
            # 차단기 기록 기준: 200+rt_cd=0 → success · 200+비즈니스 오류(OPSQ1002 SESSION FULL·HTML 본문 포함)·
            # rate-limit·404·토큰 재발급 실패 = 판정 보류(기록 없음 · HALF_OPEN 은 차단기 자동 재개방) · 그 밖의 비-200 → failure
            if res.status_code == 200:
                ar = APIResp(res)
                if ar.isOK():
                    _api_stats['success_calls'] += 1
                    cb.record_success()
                    if _DEBUG:
                        logger.debug(f"API 응답 성공: {tr_id}")
                    return ar
                else:
                    # API 응답은 200이지만 비즈니스 오류
                    if ar.getErrorCode() == 'EGW00201':  # 속도 제한 오류
                        # 속도 제한 오류 통계 수집
                        _api_stats['rate_limit_errors'] += 1
                        _api_stats['last_rate_limit_time'] = now_kst()
                        
                        if attempt < _max_retries:
                            # 동적 재시도 지연: 연속 오류 시 지연 시간 증가
                            base_delay = _retry_delay_base
                            if _api_stats['rate_limit_errors'] > 10:
                                base_delay = _retry_delay_base * 1.5
                            
                            wait_time = base_delay * (2 ** attempt)  # 지수 백오프
                            _api_stats['total_wait_time'] += wait_time
                            logger.warning(f"속도 제한 오류 발생 (누적 {_api_stats['rate_limit_errors']}회). {wait_time:.1f}초 후 재시도 ({attempt + 1}/{_max_retries + 1})")
                            time.sleep(wait_time)
                            continue
                        else:
                            logger.error(f"API 오류: {res.status_code} - {ar.getErrorMessage()}")
                            _api_stats['other_errors'] += 1
                            return ar
                    # 🆕 토큰 만료 오류 처리
                    elif ar.getErrorCode() == 'EGW00123':  # 토큰 만료 오류
                        logger.warning("🔑 토큰이 만료되었습니다. 자동 재발급을 시도합니다...")
                        try:
                            # 토큰 재발급 시도
                            if _auto_reauth():
                                # 비멱등 주문(매수/매도)은 재시도하지 않음 (중복 주문 방지)
                                if tr_id in _NON_IDEMPOTENT_TR_IDS:
                                    logger.warning(f"⚠️ 비멱등 TR({tr_id}) - 토큰 재발급 후 재시도 안함 (중복 주문 방지)")
                                    return ar

                                logger.info("✅ 토큰 재발급 성공. API 호출을 재시도합니다.")
                                # 헤더 업데이트 (새로운 토큰 적용)
                                headers = _getBaseHeader()
                                headers["tr_id"] = tr_id
                                headers["custtype"] = "P"
                                headers["tr_cont"] = tr_cont
                                if appendHeaders:
                                    headers.update(appendHeaders)

                                # API 재호출
                                if postFlag:
                                    if hashFlag:
                                        set_order_hash_key(headers, params)
                                    res = requests.post(url, headers=headers, data=json.dumps(params), timeout=API_REQUEST_TIMEOUT)
                                else:
                                    res = _http_get(url, headers, params)

                                # 재호출 결과 처리
                                if res.status_code == 200:
                                    ar_retry = APIResp(res)
                                    if ar_retry.isOK():
                                        cb.record_success()
                                        logger.info(f"✅ 토큰 재발급 후 API 호출 성공: {tr_id}")
                                        return ar_retry
                                    else:
                                        logger.error(f"❌ 토큰 재발급 후 API 호출 실패: {ar_retry.getErrorMessage()}")
                                        return ar_retry
                                else:
                                    logger.error(f"❌ 토큰 재발급 후 HTTP 오류: {res.status_code}")
                                    if res.status_code != 404 and not _is_rate_limit_error(res.text):
                                        cb.record_failure()
                                    return None
                            else:
                                logger.error("❌ 토큰 재발급 실패")
                                return ar
                        except Exception as e:
                            logger.error(f"❌ 토큰 재발급 중 오류 발생: {e}")
                            return ar
                    else:
                        # 다른 비즈니스 오류는 즉시 반환
                        logger.error(f"API 비즈니스 오류: {ar.getErrorCode()} - {ar.getErrorMessage()}")
                        return ar
            else:
                # HTTP 오류
                if res.status_code == 500:
                    # 🆕 500 오류에서 토큰 만료 메시지 확인
                    try:
                        response_data = json.loads(res.text)
                        if (response_data.get('msg_cd') == 'EGW00123' or
                            '기간이 만료된 token' in response_data.get('msg1', '')):
                            logger.warning("🔑 HTTP 500 토큰 만료 오류 감지. 자동 재발급을 시도합니다...")
                            try:
                                if _auto_reauth():
                                    logger.info("✅ 토큰 재발급 성공. API 호출을 재시도합니다.")
                                    continue  # 다음 루프에서 재시도
                                else:
                                    logger.error("❌ 토큰 재발급 실패")
                                    return None
                            except Exception as e:
                                logger.error(f"❌ 토큰 재발급 중 오류 발생: {e}")
                                return None
                        elif _is_rate_limit_error(res.text):
                            # 속도 제한 오류 통계 수집
                            _api_stats['rate_limit_errors'] += 1
                            _api_stats['last_rate_limit_time'] = now_kst()
                            
                            if attempt < _max_retries:
                                # 동적 재시도 지연: 연속 오류 시 지연 시간 증가
                                base_delay = _retry_delay_base
                                if _api_stats['rate_limit_errors'] > 10:
                                    # 속도 제한 오류가 10회 이상 발생하면 더 긴 대기
                                    base_delay = _retry_delay_base * 1.5
                                
                                wait_time = base_delay * (2 ** attempt)  # 지수 백오프
                                _api_stats['total_wait_time'] += wait_time
                                logger.warning(f"HTTP 500 속도 제한 오류 (누적 {_api_stats['rate_limit_errors']}회). {wait_time:.1f}초 후 재시도 ({attempt + 1}/{_max_retries + 1})")
                                time.sleep(wait_time)
                                continue
                            else:
                                logger.error(f"API 오류: {res.status_code} - {res.text}")
                                _api_stats['other_errors'] += 1
                                return None
                        else:
                            logger.error(f"API 오류: {res.status_code} - {res.text}")
                            cb.record_failure()  # 500 EGW00302/EGW00300 등 서버 장애성 응답
                            return None
                    except json.JSONDecodeError:
                        logger.error(f"API 오류: {res.status_code} - {res.text}")
                        cb.record_failure()
                        return None
                else:
                    if res.status_code == 404:
                        logger.debug(f"API 404 (엔드포인트 미지원 가능): {url} tr_id={tr_id}")
                    else:
                        logger.error(f"API 오류: {res.status_code} - {res.text}")
                        cb.record_failure()
                    return None

        except requests.exceptions.Timeout as e:
            cb.record_failure()
            if attempt < _max_retries:
                wait_time = _retry_delay_base * (2 ** attempt)
                logger.warning(f"⏱️ API 타임아웃. {wait_time}초 후 재시도 ({attempt + 1}/{_max_retries + 1}): {e}")
                time.sleep(wait_time)
                continue
            else:
                logger.error(f"⏱️ API 타임아웃 최대 재시도 초과: {tr_id} - {e}")
                _notify_api_failure("TIMEOUT", tr_id, str(e))
                return None

        except requests.exceptions.ConnectionError as e:
            cb.record_failure()
            if attempt < _max_retries:
                wait_time = _retry_delay_base * (2 ** (attempt + 1))  # 더 긴 백오프
                logger.warning(f"🔌 네트워크 연결 오류. {wait_time}초 후 재시도 ({attempt + 1}/{_max_retries + 1}): {e}")
                time.sleep(wait_time)
                continue
            else:
                logger.error(f"🔌 네트워크 연결 실패 최대 재시도 초과: {tr_id} - {e}")
                _notify_api_failure("CONNECTION", tr_id, str(e))
                return None

        except requests.exceptions.SSLError as e:
            cb.record_failure()
            logger.error(f"🔒 SSL 인증서 오류 (재시도 없이 실패): {tr_id} - {e}")
            _notify_api_failure("SSL", tr_id, str(e))
            return None

        except Exception as e:
            cb.record_failure()
            if attempt < _max_retries:
                wait_time = _retry_delay_base * (2 ** attempt)
                logger.warning(f"API 호출 예외 발생. {wait_time}초 후 재시도 ({attempt + 1}/{_max_retries + 1}): {e}")
                time.sleep(wait_time)
                continue
            else:
                logger.error(f"API 호출 오류: {e}")
                _notify_api_failure("UNKNOWN", tr_id, str(e))
                return None

    logger.error(f"API 호출 최대 재시도 횟수 초과: {tr_id}")
    return None


# =============================================================================
# 장애 알림 함수
# =============================================================================
_failure_notification_lock = threading.Lock()
_last_failure_notification_time: float = 0
_FAILURE_NOTIFICATION_COOLDOWN = 60  # 동일 장애 알림 최소 간격 (초)


def _notify_api_failure(failure_type: str, tr_id: str, error_msg: str):
    """API 장애 시 텔레그램 알림 발송 (쿨다운 적용)"""
    global _last_failure_notification_time
    
    with _failure_notification_lock:
        now = time.time()
        if now - _last_failure_notification_time < _FAILURE_NOTIFICATION_COOLDOWN:
            return  # 쿨다운 중
        _last_failure_notification_time = now
    
    try:
        from api.circuit_breaker import get_circuit_breaker
        cb = get_circuit_breaker()
        cb_state = cb.state.value
        
        message = (
            f"🚨 KIS API 장애 감지\n"
            f"유형: {failure_type}\n"
            f"TR: {tr_id}\n"
            f"Circuit Breaker: {cb_state}\n"
            f"오류: {error_msg[:200]}"
        )
        
        # 텔레그램 알림 비동기 발송 시도
        _send_failure_telegram(message)
        
    except Exception as e:
        logger.error(f"장애 알림 발송 실패: {e}")


def _send_failure_telegram(message: str):
    """텔레그램 장애 알림 발송"""
    try:
        import configparser
        from pathlib import Path
        from config import settings as _settings

        # 🔴 A1 과 동일 사유(P1-1): 인스턴스 모드에서 장애 알림이 페이퍼 봇의
        # key.ini 를 읽어 다른 계좌의 채팅방으로 갔다. 상대경로 cwd 의존도 제거.
        config_file = Path(_settings.CONFIG_FILE)
        if not config_file.exists():
            return
        
        parser = configparser.ConfigParser()
        parser.read(config_file, encoding='utf-8')
        
        if 'TELEGRAM' not in parser:
            return
        
        telegram_section = parser['TELEGRAM']
        enabled = telegram_section.getboolean('enabled', False)
        bot_token = telegram_section.get('token', '').strip()
        chat_id = telegram_section.get('chat_id', '').strip()
        
        if not enabled or not bot_token or not chat_id:
            return
        
        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        payload = {"chat_id": chat_id, "text": message}
        
        # 별도 타임아웃으로 빠르게 시도 (실패해도 무시)
        requests.post(url, json=payload, timeout=(3, 5))
        logger.info("📱 API 장애 텔레그램 알림 발송 완료")
        
    except Exception as e:
        logger.debug(f"텔레그램 알림 발송 실패 (무시): {e}")


def _wait_for_api_limit():
    """API 호출 속도 제한을 위한 대기 (스레드 안전)"""
    global _last_api_call_time, _api_stats
    
    # 🆕 락을 사용하여 동시 호출 방지
    with _api_lock:
        current_time = now_kst().timestamp()

        if _last_api_call_time is not None:
            elapsed = current_time - _last_api_call_time
            if elapsed < _min_api_interval:
                wait_time = _min_api_interval - elapsed
                _api_stats['total_wait_time'] += wait_time
                if _DEBUG:
                    logger.debug(f"API 속도 제한: {wait_time:.3f}초 대기 (이전 호출로부터 {elapsed:.3f}초 경과)")
                time.sleep(wait_time)

        _last_api_call_time = now_kst().timestamp()
        _api_stats['total_calls'] += 1


def _is_rate_limit_error(response_text: str) -> bool:
    """응답이 속도 제한 오류인지 확인"""
    try:
        response_data = json.loads(response_text)
        return (response_data.get('msg_cd') == 'EGW00201' or
                '초당 거래건수를 초과' in response_data.get('msg1', ''))
    except (json.JSONDecodeError, ValueError, KeyError) as e:
        logger.debug(f"rate limit 응답 파싱 실패: {e}")
        return False


def set_api_rate_limit(interval_seconds: float = 0.35, max_retries: int = 3, retry_delay: float = 2.0):
    """API 호출 속도 제한 설정을 동적으로 변경"""
    global _min_api_interval, _max_retries, _retry_delay_base

    _min_api_interval = interval_seconds
    _max_retries = max_retries
    _retry_delay_base = retry_delay

    logger.info(f"API 속도 제한 설정 변경: 간격={interval_seconds}초, 최대재시도={max_retries}회, 재시도지연={retry_delay}초")


def get_api_rate_limit_info():
    """현재 API 속도 제한 설정 정보 반환"""
    return {
        'min_interval': _min_api_interval,
        'max_retries': _max_retries,
        'retry_delay_base': _retry_delay_base
    }


def get_api_statistics():
    """API 호출 통계 정보 반환"""
    global _api_stats
    total_calls = _api_stats['total_calls']
    success_rate = (_api_stats['success_calls'] / max(total_calls, 1)) * 100
    rate_limit_rate = (_api_stats['rate_limit_errors'] / max(total_calls, 1)) * 100
    
    return {
        'total_calls': total_calls,
        'success_calls': _api_stats['success_calls'],
        'rate_limit_errors': _api_stats['rate_limit_errors'],
        'other_errors': _api_stats['other_errors'],
        'success_rate': round(success_rate, 2),
        'rate_limit_rate': round(rate_limit_rate, 2),
        'total_wait_time': round(_api_stats['total_wait_time'], 2),
        'last_rate_limit_time': _api_stats['last_rate_limit_time'].isoformat() if _api_stats['last_rate_limit_time'] else None,
        'http_reused': _api_stats['http_reused'],
        'http_new': _api_stats['http_new'],
        'http_reconnected': _api_stats['http_reconnected'],
        'http_over_1s': _api_stats['http_over_1s'],
        'http_over_5s': _api_stats['http_over_5s']
    }


def reset_api_statistics():
    """API 통계 초기화"""
    global _api_stats
    _api_stats = {
        'total_calls': 0,
        'success_calls': 0,
        'rate_limit_errors': 0,
        'other_errors': 0,
        'total_wait_time': 0.0,
        'last_rate_limit_time': None,
        'http_reused': 0,
        'http_new': 0,
        'http_reconnected': 0,
        'http_over_1s': 0,
        'http_over_5s': 0
    }


# 🆕 웹소켓 연결을 위한 helper 함수들
def get_base_url() -> str:
    """기본 URL 반환"""
    if _TRENV:
        return _TRENV.my_url
    return KIS_BASE_URL


def get_access_token() -> str:
    """액세스 토큰 반환 (Bearer 제외)"""
    if _TRENV and _TRENV.my_token:
        # Bearer 제거하고 토큰만 반환
        return _TRENV.my_token.replace('Bearer ', '')
    return ''


def get_app_key() -> str:
    """앱 키 반환"""
    if _TRENV:
        return _TRENV.my_app
    return APP_KEY


def get_app_secret() -> str:
    """앱 시크릿 반환"""
    if _TRENV:
        return _TRENV.my_sec
    return SECRET_KEY


def get_account_number() -> str:
    """계좌번호 반환 (8자리)"""
    if _TRENV:
        return _TRENV.my_acct
    return ACCOUNT_NUMBER[:8] if ACCOUNT_NUMBER and len(ACCOUNT_NUMBER) >= 8 else ''


def get_hts_id() -> str:
    """HTS ID 반환 (12자리)"""
    # settings.py에서 정의된 HTS_ID 사용
    return HTS_ID or ''


def get_product_code() -> str:
    """상품코드 반환 (2자리)"""
    if _TRENV:
        return _TRENV.my_prod
    return ACCOUNT_NUMBER[8:10] if ACCOUNT_NUMBER and len(ACCOUNT_NUMBER) >= 10 else '01'


def is_initialized() -> bool:
    """인증 초기화 여부 확인"""
    return _TRENV is not None and _TRENV.my_token != ''


def is_authenticated() -> bool:
    """인증 상태 확인"""
    return is_initialized() and _TRENV is not None and _TRENV.my_token != ''


def _auto_reauth() -> bool:
    """🆕 자동 토큰 재발급 함수"""
    try:
        logger.info("🔑 토큰 자동 재발급 시작...")

        # 현재 환경 정보 저장
        current_env = getTREnv()
        if not current_env:
            logger.error("❌ 현재 환경 정보가 없습니다")
            return False

        # 기존 토큰 파일 삭제 (stale 토큰 방지)
        try:
            if os.path.exists(TOKEN_FILE_PATH):
                os.remove(TOKEN_FILE_PATH)
                logger.debug(f"기존 토큰 파일 삭제: {TOKEN_FILE_PATH}")
        except OSError as e:
            logger.warning(f"토큰 파일 삭제 실패 (무시): {e}")

        # 기존 auth() 함수 호출하여 토큰 재발급
        # URL에서 서버 타입 판단
        svr = 'demo' if 'openapivts' in current_env.my_url else 'prod'

        success = auth(svr=svr, product=current_env.my_prod)

        if success:
            logger.info("✅ 토큰 자동 재발급 성공")
            return True
        else:
            logger.error("❌ 토큰 자동 재발급 실패")
            return False

    except Exception as e:
        logger.error(f"❌ 토큰 자동 재발급 중 오류: {e}")
        return False


class KisAuth:
    """KIS API 인증 관리 클래스"""
    
    def __init__(self):
        """인증 관리자 초기화"""
        self.logger = setup_logger(__name__)
        self._initialized = False
    
    def initialize(self, svr: str = 'prod', product: str = '01') -> bool:
        """인증 초기화"""
        try:
            self.logger.info("🔑 KIS API 인증 초기화 시작...")
            
            # 토큰 발급/로드
            if auth(svr, product):
                self._initialized = True
                self.logger.info("✅ KIS API 인증 초기화 완료")
                return True
            else:
                self.logger.error("❌ KIS API 인증 초기화 실패")
                return False
                
        except Exception as e:
            self.logger.error(f"❌ KIS API 인증 초기화 오류: {e}")
            return False
    
    def is_authenticated(self) -> bool:
        """인증 상태 확인"""
        return self._initialized and is_authenticated()
    
    def get_access_token(self) -> str:
        """액세스 토큰 반환"""
        return get_access_token()
    
    def get_app_key(self) -> str:
        """앱 키 반환"""
        return get_app_key()
    
    def get_app_secret(self) -> str:
        """앱 시크릿 반환"""
        return get_app_secret()
    
    def get_account_number(self) -> str:
        """계좌번호 반환"""
        return get_account_number()
    
    def get_hts_id(self) -> str:
        """HTS ID 반환"""
        return get_hts_id()
    
    def get_product_code(self) -> str:
        """상품코드 반환"""
        return get_product_code()
    
    def reauth(self) -> bool:
        """토큰 재발급"""
        try:
            return _auto_reauth()
        except Exception as e:
            self.logger.error(f"❌ 토큰 재발급 오류: {e}")
            return False
