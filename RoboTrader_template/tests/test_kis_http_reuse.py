"""
KIS 조회(GET) 접속 이어 쓰기 — env KIS_HTTP_REUSE (2026-12-30)

이 PC 안의 작은 가짜 HTTP 서버(127.0.0.1 · 빈 포트)로 «접속 수» 를 직접 센다.
KIS · 외부 주소 · DB · key.ini · 텔레그램 경로는 쓰지 않는다(127.0.0.1 밖으로 나가는 접속은 시험이 막는다).
"""
import tests._mock_modules  # noqa: F401

import importlib.util
import json
import socket
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock

import pytest
import requests
import urllib3.util
from urllib3.util import is_connection_dropped

OK_BODY = {"rt_cd": "0", "msg_cd": "MCA00000", "msg1": "정상", "output": {}}
TOKEN_EXPIRED_BODY = {"rt_cd": "1", "msg_cd": "EGW00123", "msg1": "기간이 만료된 token 입니다."}
SERVER_ERROR_BODIES = {"EGW00300": {"rt_cd": "1", "msg_cd": "EGW00300", "msg1": "Gateway 라우팅 오류가 발생했습니다."},
                       "EGW00201": {"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "초당 거래건수를 초과하였습니다."}}


# =============================================================================
# 가짜 서버
# =============================================================================
class _Handler(BaseHTTPRequestHandler):
    """접속마다 번호를 매기고, 요청마다 server.script 에서 할 일을 하나씩 꺼내 한다(비면 'ok').

    ok         200 응답 · 접속 유지            ok_close   200 응답 뒤 말없이 끊음(Connection 머리글 없음)
    close_hdr  200 + Connection: close         drop       답 없이 끊음
    hang       시험이 끝날 때까지 답 없음      cookie     200 + Set-Cookie
    slow:<초>  가짜 시계를 민 뒤 200           <dict>     그 본문으로 200
    500:<코드> HTTP 500(접속은 유지)           cut        본문을 덜 보내고 끊음
    bad_gzip   압축이 깨진 200(예외로 끝나지만 접속은 살아 있다)
    """
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        with self.server.lock:
            self.server.connections += 1
            self.conn_no = self.server.connections
            self.server.closed[self.conn_no] = threading.Event()

    def finish(self):
        super().finish()
        self.server.closed[self.conn_no].set()

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        with self.server.lock:
            self.server.requests.append({"conn": self.conn_no, "method": self.command, "path": self.path,
                                         "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
            action = self.server.script.popleft() if self.server.script else "ok"
        if action == "drop":
            self.close_connection = True
            return
        if action == "hang":
            self.server.release.wait(20)
            self.close_connection = True
            return
        status, extra, payload = 200, "", OK_BODY
        if isinstance(action, dict):
            payload = action
        elif action.startswith("500:"):
            status, payload = 500, SERVER_ERROR_BODIES[action[4:]]
        elif action == "bad_gzip":
            extra = "content-encoding: gzip\r\n"
        elif action == "cookie":
            extra = "set-cookie: sid=abc123; Path=/\r\n"
        elif action == "close_hdr":
            extra = "connection: close\r\n"
        elif action.startswith("slow:"):
            self.server.clock.advance(float(action[5:]))
        raw = json.dumps(payload).encode()
        self.wfile.write(f"HTTP/1.1 {status} X\r\ncontent-type: application/json\r\n{extra}"
                         f"content-length: {len(raw)}\r\n\r\n".encode() + (raw[:-9] if action == "cut" else raw))
        if action in ("ok_close", "close_hdr", "cut"):
            self.close_connection = True

    do_GET = do_POST = _handle

    def log_message(self, *args):
        pass


class _Clock:
    """kis_auth 안에서만 보이는 시계 — sleep 은 기다리지 않고 시간을 밀며 기록한다."""

    def __init__(self):
        self.t = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.t

    time = monotonic

    def advance(self, seconds):
        self.t += seconds

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.advance(seconds)


class _Kis:
    """시험 손잡이 — ka(kis_auth 모듈) · server · cb(차단기) · clock · alerts(장애 알림 기록)."""

    def __init__(self, ka, server, cb, clock, alerts):
        self.ka, self.server, self.cb, self.clock, self.alerts = ka, server, cb, clock, alerts
        self.read_timeout = ka.HTTP_REUSE_READ_TIMEOUT   # 줄이기 전 진짜 값

    def get(self):
        return self.ka._url_fetch("/uapi/quote", "FHKST01010100", "", {"FID_INPUT_ISCD": "005930"})

    def order(self):
        return self.ka._url_fetch("/uapi/order", "TTTC0012U", "", {"PDNO": "005930"}, postFlag=True)

    def stats(self):
        s = self.ka.get_api_statistics()
        return {"reused": s["http_reused"], "new": s["http_new"], "reconnected": s["http_reconnected"]}

    def wait_until_server_close_is_visible(self):
        """서버가 끊은 것이 이쪽 소켓에 보일 때까지 기다린다(시간에 기대지 않게)."""
        conn = self.ka._get_idle_connection(self.ka._http_local.session)
        deadline = time.monotonic() + 5
        while not is_connection_dropped(conn):
            assert time.monotonic() < deadline, "서버의 끊김이 보이지 않는다"
            time.sleep(0.01)


@pytest.fixture
def kis(monkeypatch):
    import api.circuit_breaker  # noqa: F401
    import api.kis_auth  # noqa: F401
    # sys.modules 의 교체본을 쓴다(tests/dryrun 누수 대응 — test_circuit_breaker.py `_modules` 와 같은 까닭)
    cb_mod, ka = sys.modules["api.circuit_breaker"], sys.modules["api.kis_auth"]

    real_connect = socket.socket.connect

    def loopback_only(sock, address):
        assert address[0] == "127.0.0.1", f"외부 접속 시도: {address}"
        return real_connect(sock, address)

    clock = _Clock()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.lock, server.release, server.clock = threading.Lock(), threading.Event(), clock
    server.connections, server.requests, server.closed, server.script = 0, [], {}, deque()
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()

    cb = cb_mod.CircuitBreaker("test", cb_mod.CircuitBreakerConfig(failure_threshold=100))
    alerts = []
    handle = _Kis(ka, server, cb, clock, alerts)
    monkeypatch.setattr(socket.socket, "connect", loopback_only)
    monkeypatch.setattr(cb_mod, "get_circuit_breaker", lambda *a, **k: cb)
    monkeypatch.setattr(ka, "_notify_api_failure", lambda *a: alerts.append(a))   # key.ini · 텔레그램 경로 차단
    monkeypatch.setattr(ka, "_autoReAuth", False)
    monkeypatch.setattr(ka, "_TRENV", ka.KISEnv("app", "sec", "12345678", "01", "Bearer tok-1",
                                                f"http://127.0.0.1:{server.server_port}"))
    monkeypatch.setattr(ka, "_base_headers", {"Content-Type": "application/json", "authorization": "Bearer tok-1"})
    monkeypatch.setattr(ka, "_api_stats", ka._api_stats)   # 끝나면 원래 통계로
    ka.reset_api_statistics()
    monkeypatch.setattr(ka, "_http_local", type(ka._http_local)())   # 같은 종류로 새것(스레드 분리도 시험 대상)
    monkeypatch.setattr(ka, "HTTP_REUSE_READ_TIMEOUT", 0.3)
    monkeypatch.setattr(ka, "_min_api_interval", 0)
    monkeypatch.setattr(ka, "_max_retries", 1)
    monkeypatch.setattr(ka, "time", clock)
    monkeypatch.delenv("KIS_HTTP_REUSE", raising=False)
    monkeypatch.delenv("KIS_INSTANCE_DIR", raising=False)
    try:
        yield handle
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()
        thread.join(5)


# =============================================================================
# 꺼짐(기본) = 지금과 같다
# =============================================================================
class TestOff:

    @pytest.mark.parametrize("value", [None, "", "off", "OFF", "0", "papr", "on  # 주석"])
    def test_one_connection_per_call(self, kis, monkeypatch, value):
        """미설정 · off · 오타 · 인라인 주석 = 호출 수만큼 접속."""
        if value is not None:
            monkeypatch.setenv("KIS_HTTP_REUSE", value)
        for _ in range(3):
            assert kis.get().isOK()
        assert kis.server.connections == 3
        assert kis.stats() == {"reused": 0, "new": 3, "reconnected": 0}

    def test_call_shape_is_unchanged(self, kis, monkeypatch):
        """`requests.get(url, headers=, params=, timeout=API_REQUEST_TIMEOUT)` 그대로 · Session 은 만들지 않는다."""
        response = requests.Response()
        response.status_code, response._content = 200, json.dumps(OK_BODY).encode()
        get, session = MagicMock(return_value=response), MagicMock()
        monkeypatch.setattr(kis.ka.requests, "get", get)
        monkeypatch.setattr(kis.ka.requests, "Session", session)
        assert kis.get().isOK()
        session.assert_not_called()
        get.assert_called_once_with(
            f"{kis.ka._TRENV.my_url}/uapi/quote",
            headers={"Content-Type": "application/json", "authorization": "Bearer tok-1",
                     "tr_id": "FHKST01010100", "custtype": "P", "tr_cont": ""},
            params={"FID_INPUT_ISCD": "005930"},
            timeout=(5, 30))

    def test_module_loads_even_if_urllib3_helper_is_gone(self, kis, monkeypatch):
        """이어 쓰기에만 쓰는 urllib3 이름이 없어져도 꺼진 봇은 시작된다(그 import 는 켜진 길 안에만 있다)."""
        monkeypatch.delattr(urllib3.util, "is_connection_dropped")
        spec = importlib.util.spec_from_file_location("kis_auth_fresh_copy", kis.ka.__file__)
        spec.loader.exec_module(importlib.util.module_from_spec(spec))
        assert kis.get().isOK()


# =============================================================================
# 켜짐 = 접속 하나를 이어 쓴다
# =============================================================================
class TestOn:

    @pytest.fixture(autouse=True)
    def _on(self, monkeypatch, kis):
        monkeypatch.setenv("KIS_HTTP_REUSE", "on")

    def test_one_connection_for_many_calls(self, kis):
        for _ in range(5):
            assert kis.get().isOK()
        assert kis.server.connections == 1
        assert kis.stats() == {"reused": 4, "new": 1, "reconnected": 0}

    def test_server_closed_quietly_then_new_connection(self, kis):
        """서버가 응답 뒤 말없이 끊음 → 다음 호출은 처음부터 새 접속(다시 보내기 · 차단기 실패 0)."""
        kis.server.script.append("ok_close")
        kis.get()
        kis.wait_until_server_close_is_visible()
        assert kis.get().isOK()
        assert [r["conn"] for r in kis.server.requests] == [1, 2]
        assert kis.stats() == {"reused": 0, "new": 2, "reconnected": 0}
        assert kis.cb.stats["total_failures"] == 0

    def test_connection_close_header_means_new_connection_each_time(self, kis):
        """서버가 이어 쓰기를 받아 주지 않으면(Connection: close) 지금처럼 매번 새 접속 — 셈도 «새 접속»."""
        kis.server.script.extend(["close_hdr"] * 3)
        for _ in range(3):
            assert kis.get().isOK()
        assert kis.server.connections == 3
        assert kis.stats() == {"reused": 0, "new": 3, "reconnected": 0}

    @pytest.mark.parametrize("failure", ["drop", "hang"])
    def test_broken_or_silent_reused_connection_is_resent_once(self, kis, monkeypatch, failure):
        """이어 쓰던 접속이 끊기거나(drop) 답이 없으면(hang) 새 접속으로 바로 한 번 다시 → 성공.
        호출 간격 잠금은 다시 거치고, 차단기 실패 · 백오프 잠은 없다."""
        gate = MagicMock(side_effect=kis.ka._wait_for_api_limit)
        monkeypatch.setattr(kis.ka, "_wait_for_api_limit", gate)
        kis.get()
        kis.server.script.append(failure)
        started = time.monotonic()
        assert kis.get().isOK()
        assert time.monotonic() - started < 3
        assert [r["conn"] for r in kis.server.requests] == [1, 1, 2]
        assert gate.call_count == 3
        assert kis.stats() == {"reused": 0, "new": 1, "reconnected": 1}
        assert kis.cb.stats["total_failures"] == 0
        assert kis.clock.sleeps == []
        assert kis.get().isOK()                       # 새로 연 접속을 그다음부터 이어 쓴다
        assert kis.server.connections == 2

    def test_timeouts_short_only_on_reused_connection(self, kis, monkeypatch):
        """답 기다림 = 새 접속 30초(지금 값) · 이어 쓰는 접속만 5초 · 다시 보낼 때는 도로 30초."""
        monkeypatch.setattr(kis.ka, "HTTP_REUSE_READ_TIMEOUT", kis.read_timeout)
        seen = []
        real_get = requests.Session.get

        def spy(session, url, **kwargs):
            seen.append(kwargs["timeout"])
            return real_get(session, url, **kwargs)

        monkeypatch.setattr(requests.Session, "get", spy)
        kis.get()
        kis.server.script.append("drop")
        kis.get()
        assert seen == [(5, 30), (5, 5), (5, 30)]

    @pytest.mark.parametrize("failure,alert", [("drop", "CONNECTION"), ("hang", "TIMEOUT")])
    def test_new_connection_failure_goes_to_existing_retry_path(self, kis, monkeypatch, failure, alert):
        """새 접속도 실패하면 지금의 재시도 · 차단기 길 그대로. 이어 쓰던 접속의 실패만 차단기에서 빠진다."""
        monkeypatch.setattr(kis.ka, "API_REQUEST_TIMEOUT", (5, 0.3))
        kis.get()
        kis.server.script.extend([failure] * 3)       # 이어 쓴 것 · 바로 다시 · 재시도 1회(_max_retries=1)
        assert kis.get() is None
        assert [r["conn"] for r in kis.server.requests] == [1, 1, 2, 3]
        assert kis.cb.stats["total_failures"] == 2
        assert [a[0] for a in kis.alerts] == [alert]
        base = kis.ka._retry_delay_base
        assert kis.clock.sleeps == [base * 2 if failure == "drop" else base]
        assert kis.stats() == {"reused": 0, "new": 2, "reconnected": 1}

    def test_cut_answer_is_not_resent_on_the_spot(self, kis):
        """답이 중간에 잘린 것은 «끊긴 접속» 이 아니다 — 지금 길 그대로(차단기 1 · 쉬었다가 재시도)."""
        kis.get()
        kis.server.script.append("cut")
        assert kis.get().isOK()
        assert [r["conn"] for r in kis.server.requests] == [1, 1, 2]
        assert kis.cb.stats["total_failures"] == 1
        assert kis.clock.sleeps == [kis.ka._retry_delay_base]
        assert kis.stats() == {"reused": 1, "new": 2, "reconnected": 0}

    @pytest.mark.parametrize("code", ["EGW00300", "EGW00201"])
    def test_server_error_is_not_resent_and_next_call_opens_new_connection(self, kis, code):
        """HTTP 500 = 그 자리에서 또 보내지 않고, 다음 물음은 새 접속(아픈 서버에 붙어 있지 않게 · 속도제한도 같게).
        속도제한(EGW00201)의 «다음 물음» 은 지금 있는 재시도(쉬었다가)다."""
        kis.get()
        kis.server.script.append(f"500:{code}")
        answer = kis.get()
        if code == "EGW00300":
            assert answer is None
            assert [r["conn"] for r in kis.server.requests] == [1, 1]
            assert kis.clock.sleeps == []
            answer = kis.get()
        else:
            assert kis.clock.sleeps == [kis.ka._retry_delay_base]
        assert answer.isOK()
        assert [r["conn"] for r in kis.server.requests] == [1, 1, 2]
        assert kis.server.closed[1].wait(5), "500 을 준 접속이 닫히지 않았다"
        assert kis.cb.stats["total_failures"] == (1 if code == "EGW00300" else 0)
        assert kis.get().isOK()                       # 새 접속은 다시 이어 쓴다
        assert kis.server.connections == 2

    def test_broken_first_answer_does_not_block_the_thread(self, kis):
        """스레드의 첫 물음이 예외로 끝났는데 접속은 살아 있어도(깨진 압축) 그다음 물음은 새 접속으로 된다."""
        kis.server.script.append("bad_gzip")
        for _ in range(3):
            assert kis.get().isOK()
        assert [r["conn"] for r in kis.server.requests] == [1, 2, 2, 2]
        assert kis.cb.stats["total_failures"] == 1

    @pytest.mark.parametrize("broken", ["pool_structure", "missing_name"])
    def test_falls_back_to_plain_get_when_preparation_breaks(self, kis, monkeypatch, broken):
        """라이브러리 안쪽이 달라져 «준비» 가 깨지면 지금 방식(호출마다 새 접속 · 한 번만 보냄)으로 물러난다."""
        if broken == "pool_structure":
            monkeypatch.setattr(kis.ka, "_get_idle_connection", MagicMock(side_effect=AttributeError("no pools")))
        else:
            monkeypatch.delattr(urllib3.util, "is_connection_dropped")
        for _ in range(3):
            assert kis.get().isOK()
        assert [r["conn"] for r in kis.server.requests] == [1, 2, 3]
        assert kis.stats() == {"reused": 0, "new": 3, "reconnected": 0}
        assert kis.cb.stats["total_failures"] == 0

    def test_idle_connection_is_closed_and_reopened(self, kis):
        """«마지막으로 쓴» 지 15초까지는 이어 쓰고, 넘으면 «닫고» 새로 연다(응답 객체를 쥐고 있어도 닫힌다)."""
        held = kis.get()
        for idle in (10, 10, 15):
            kis.clock.advance(idle)
            assert kis.get().isOK()
        assert kis.server.connections == 1
        kis.clock.advance(15.1)
        assert kis.get().isOK()
        assert kis.server.connections == 2
        assert kis.server.closed[1].wait(5), "오래 쉰 접속이 닫히지 않았다"
        assert held.isOK()
        assert kis.stats() == {"reused": 3, "new": 2, "reconnected": 0}

    def test_each_thread_has_its_own_connection(self, kis):
        barrier = threading.Barrier(4)
        conns = {}

        def worker(name):
            barrier.wait(5)
            mine = []
            for _ in range(3):
                assert kis.get().isOK()
                mine.append(kis.ka._http_local.session)
                barrier.wait(5)
            conns[name] = mine

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert kis.server.connections == 4
        assert len(kis.server.requests) == 12
        assert len({id(s) for mine in conns.values() for s in mine}) == 4
        assert kis.stats() == {"reused": 8, "new": 4, "reconnected": 0}

    def test_post_always_opens_new_connection(self, kis):
        """주문 · 해시키(POST)는 켜져 있어도 매번 새 접속 · 조회 접속과 섞이지 않는다 · 셈에도 안 들어간다."""
        kis.get()
        for _ in range(2):
            assert kis.order().isOK()
        assert kis.get().isOK()
        assert [(r["method"], r["path"].split("?")[0], r["conn"]) for r in kis.server.requests] == [
            ("GET", "/uapi/quote", 1),
            ("POST", "/uapi/hashkey", 2), ("POST", "/uapi/order", 3),
            ("POST", "/uapi/hashkey", 4), ("POST", "/uapi/order", 5),
            ("GET", "/uapi/quote", 1)]
        assert kis.stats() == {"reused": 1, "new": 1, "reconnected": 0}

    def test_failed_order_is_not_resent(self, kis):
        """주문(POST)이 끊기면 지금처럼 한 번도 다시 보내지 않는다(중복 주문 방지)."""
        kis.get()
        kis.server.script.extend(["ok", "drop"])      # 해시키 · 주문
        assert kis.order() is None
        assert [r["path"] for r in kis.server.requests if r["method"] == "POST"] == ["/uapi/hashkey", "/uapi/order"]
        assert kis.cb.stats["total_failures"] == 1

    def test_cancel_resent_after_token_reissue_does_not_use_session(self, kis, monkeypatch):
        """정정취소(TTTC0013U)는 토큰 재발급 뒤 다시 보낸다 — 그 두 번째 POST 도 새 접속이다."""
        monkeypatch.setattr(kis.ka, "_auto_reauth", lambda: True)
        kis.get()
        kis.server.script.extend(["ok", TOKEN_EXPIRED_BODY])      # 해시키 · 정정취소
        assert kis.ka._url_fetch("/uapi/cancel", "TTTC0013U", "", {"PDNO": "005930"}, postFlag=True).isOK()
        kis.get()
        assert [(r["method"], r["path"].split("?")[0], r["conn"]) for r in kis.server.requests] == [
            ("GET", "/uapi/quote", 1),
            ("POST", "/uapi/hashkey", 2), ("POST", "/uapi/cancel", 3),
            ("POST", "/uapi/hashkey", 4), ("POST", "/uapi/cancel", 5),
            ("GET", "/uapi/quote", 1)]

    def test_cookies_are_not_kept(self, kis):
        kis.server.script.append("cookie")
        kis.get()
        kis.get()
        assert kis.server.connections == 1
        assert "cookie" not in kis.server.requests[1]["headers"]
        assert len(kis.ka._http_local.session.cookies) == 0

    def test_new_token_goes_out_on_next_request(self, kis):
        """머리글은 세션에 남지 않는다 — 토큰이 바뀌면 같은 접속이라도 다음 요청부터 새 토큰."""
        kis.get()
        kis.ka._base_headers["authorization"] = "Bearer tok-2"
        kis.get()
        assert [(r["conn"], r["headers"]["authorization"]) for r in kis.server.requests] == [
            (1, "Bearer tok-1"), (1, "Bearer tok-2")]

    def test_token_reissue_recall_uses_new_token_and_same_helper(self, kis, monkeypatch):
        """토큰 만료 응답 → 재발급 → 재호출 길(두 번째 GET 자리)도 새 토큰으로 접속을 이어 쓴다."""
        def reissue():
            kis.ka._base_headers["authorization"] = "Bearer tok-2"
            return True

        monkeypatch.setattr(kis.ka, "_auto_reauth", reissue)
        kis.server.script.append(TOKEN_EXPIRED_BODY)
        assert kis.get().isOK()
        assert [(r["conn"], r["headers"]["authorization"]) for r in kis.server.requests] == [
            (1, "Bearer tok-1"), (1, "Bearer tok-2")]
        assert kis.stats() == {"reused": 1, "new": 1, "reconnected": 0}


# =============================================================================
# paper = 실전 인스턴스가 아닐 때만
# =============================================================================
@pytest.mark.parametrize("instance_dir,expected_connections", [
    (None, 1), ("", 1), ("  ", 1), ("instances\\daytrading", 3)])
def test_paper_mode_is_off_in_real_instance(kis, monkeypatch, instance_dir, expected_connections):
    monkeypatch.setenv("KIS_HTTP_REUSE", "paper")
    if instance_dir is not None:
        monkeypatch.setenv("KIS_INSTANCE_DIR", instance_dir)
    for _ in range(3):
        assert kis.get().isOK()
    assert kis.server.connections == expected_connections


# =============================================================================
# 통계
# =============================================================================
class TestStatistics:

    @pytest.mark.parametrize("mode", ["off", "on"])
    def test_slow_calls_counted_in_both_modes(self, kis, monkeypatch, mode):
        """1초 · 5초 «넘은» GET 수 — off 여도 센다. 5초 넘은 것은 1초 넘은 것에도 든다."""
        monkeypatch.setenv("KIS_HTTP_REUSE", mode)
        kis.server.script.extend(["slow:1.0", "slow:1.1", "slow:5.0", "slow:5.1", "ok"])
        for _ in range(5):
            kis.get()
        stats = kis.ka.get_api_statistics()
        assert (stats["http_over_1s"], stats["http_over_5s"]) == (3, 1)

    def test_failed_slow_call_is_counted(self, kis, monkeypatch):
        """실패로 끝난 GET 도 걸린 시간대로 센다(타임아웃이 빠지면 느린 수가 거꾸로 작아진다)."""
        monkeypatch.setattr(kis.ka, "_max_retries", 0)

        def slow_failure(*args, **kwargs):
            kis.clock.advance(6)
            raise requests.exceptions.ReadTimeout("read timed out")

        monkeypatch.setattr(kis.ka.requests, "get", slow_failure)
        assert kis.get() is None
        stats = kis.ka.get_api_statistics()
        assert (stats["http_new"], stats["http_over_1s"], stats["http_over_5s"]) == (1, 1, 1)

    async def test_status_line_keeps_prefix_and_appends_numbers(self, monkeypatch):
        """«API 통계» 줄 — 앞부분은 글자까지 그대로, 뒤에 숫자만."""
        from api import kis_auth
        from bot.system_monitor import SystemMonitor

        monkeypatch.setattr(kis_auth, "_api_stats", {
            "total_calls": 1000, "success_calls": 990, "rate_limit_errors": 5, "other_errors": 0,
            "total_wait_time": 0.0, "last_rate_limit_time": None,
            "http_reused": 900, "http_new": 80, "http_reconnected": 7, "http_over_1s": 6, "http_over_5s": 2})
        monkeypatch.setattr(SystemMonitor, "_init_dashboard", lambda self: setattr(self, "_dashboard", None))
        monitor = SystemMonitor(MagicMock())
        monitor.logger = MagicMock()
        monitor.bot.data_collector.get_candidate_stocks.return_value = []
        await monitor._log_system_status()

        monitor.logger.error.assert_not_called()
        line = [x for x in monitor.logger.info.call_args[0][0].splitlines() if "API 통계" in x]
        assert line == ["  - API 통계: 총 1000회 호출, 성공률 99.0%, 속도제한 5회 (0.5%), "
                        "이어 씀 900 / 새 접속 80 / 다시 접속 7 / 1초 넘은 호출 6 / 5초 넘은 호출 2"]
