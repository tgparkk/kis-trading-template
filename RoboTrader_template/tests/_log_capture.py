"""propagate=False 로거를 caplog 로 캡처하는 헬퍼.

배경: ``utils.logger.setup_logger`` 는 ``propagate=False`` 를 건다. 예전 관례는
로거의 propagate 를 한시적으로 켜서 root 의 caplog 핸들러로 레코드를 흘려보냈다.

그런데 pytest 9 부터는 각 테스트 단계 시작 시점에 «이미 존재하는» non-propagating
로거에도 caplog 핸들러를 직접 붙인다(``_pytest.logging.catching_logs``). 그러면
propagate 우회와 겹쳐 같은 레코드가 두 번 잡힌다 — 로거가 이전 테스트에서 이미
만들어졌는지에 따라 달라지므로 «단독 통과 · 전체 실패» 순서 의존으로 보인다.

``caplog_attached`` 는 caplog 핸들러가 대상 로거에 «정확히 한 번» 붙어 있게 만든다
(pytest 8·9 모두 동일 동작). propagate 는 건드리지 않는다.
"""
import logging
from contextlib import contextmanager
from typing import Iterator, Union

import pytest


@contextmanager
def caplog_attached(
    caplog: pytest.LogCaptureFixture,
    logger: Union[logging.Logger, str],
    level: int = logging.DEBUG,
) -> Iterator[None]:
    """``with caplog_attached(caplog, logger, level):`` 블록 안의 로그를 caplog 에 한 번씩 담는다."""
    target = logging.getLogger(logger) if isinstance(logger, str) else logger
    already_attached = caplog.handler in target.handlers
    if not already_attached:
        target.addHandler(caplog.handler)
    try:
        with caplog.at_level(level, logger=target.name):
            yield
    finally:
        if not already_attached:
            target.removeHandler(caplog.handler)
