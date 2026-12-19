# -*- coding: utf-8 -*-
"""NW1 DB 읽기(SELECT 만) · 입력 고정(개정문 §2-1).

🔴 `daily_prices` 의 가격 열(open·high·low·close·volume·returns_*·adj_factor)을 읽는 함수는 `fetch_price_slice` 하나뿐이고,
   2a 단계 잠금(PriceUnlock)이 있어야 돈다(개정문 §4-1 ⑪). 그 밖은 KOSPI 날짜 · max(date) · 행 존재만 읽는다.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
from typing import Dict, List, Sequence, Tuple

import psycopg2

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..', '..'))          # RoboTrader_template/
DART_CLS = os.path.join(ROOT, 'backtest', 'concept_axes', '_defs', 'dart_cls.sql')
DART_CLS_SHA = '259d7bd9099d99aedd31b5041432f68e76a5d7271d284e71e74df67bbbf5636d'
CUTOFF = '2026-12-19 00:00:00'                  # news.created_at 자름(§2-1 · A12)
W0, W1 = dt.date(2026, 6, 5), dt.date(2026, 11, 19)
NEWS_D0, NEWS_D1 = dt.date(2026, 4, 3), dt.date(2026, 11, 18)
CAL_D0, CAL_D1 = dt.date(2026, 5, 1), dt.date(2026, 11, 30)
NAVER_FROM = '2026-08-17'
STRATS = ('book_pullback_ma20', 'daytrading_3methods_breakout', 'minervini_volume_dryup')


def connect():
    """db/connection.py 와 같은 환경변수·기본값. 읽기 전용 세션."""
    conn = psycopg2.connect(host=os.getenv('TIMESCALE_HOST', 'localhost'),
                            port=int(os.getenv('TIMESCALE_PORT', 5433)),
                            dbname=os.getenv('TIMESCALE_DB', 'kis_template'),
                            user=os.getenv('TIMESCALE_USER', 'robotrader'),
                            password=os.getenv('TIMESCALE_PASSWORD', '1234'))
    conn.set_session(readonly=True, autocommit=True)
    return conn


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def dart_case() -> str:
    raw = open(DART_CLS, 'rb').read()
    if sha256_bytes(raw) != DART_CLS_SHA:
        raise SystemExit(f'dart_cls.sql sha256 불일치 — 멈춤 ({sha256_bytes(raw)})')
    sql = raw.decode('utf-8')
    return sql[sql.index('CASE'):sql.index('END AS dtype') + 3]


# ── 입력(1부 · 2a · 2b 공통) ───────────────────────────────────────────────
def load_calendar(cur) -> List[dt.date]:
    cur.execute("select distinct date from daily_prices where stock_code='KOSPI' and date between %s and %s order by 1",
                (CAL_D0.isoformat(), CAL_D1.isoformat()))
    return [dt.date.fromisoformat(r[0][:10]) for r in cur.fetchall()]


def calendar_bytes(cal: Sequence[dt.date]) -> bytes:
    return ''.join(f'{d.isoformat()}\n' for d in cal).encode('utf-8')


def load_snapshot_days(cur) -> List[dt.date]:
    """3전략 스냅샷 scan_date 전부(06-05~ · A1 · 합집합 달력용)."""
    cur.execute("select distinct scan_date from screener_snapshots where strategy = any(%s) and scan_date >= %s order by 1",
                (list(STRATS), W0))
    return [r[0] for r in cur.fetchall()]


def load_ledger(cur, end: dt.date = W1) -> List[Tuple[int, dt.date, str, int]]:
    cur.execute("""select strategy, scan_date, stock_code, rank_in_snapshot from screener_snapshots
                   where strategy = any(%s) and scan_date between %s and %s and rank_in_snapshot <= 20""",
                (list(STRATS), W0, end))
    rows = [(STRATS.index(s), d, c.strip(), int(r)) for s, d, c, r in cur.fetchall()]
    rows.sort(key=lambda x: (x[0], x[1], x[3]))
    return rows


def ledger_bytes(ledger) -> bytes:
    return ''.join(f'{STRATS[s]},{d.isoformat()},{c},{r}\n' for s, d, c, r in ledger).encode('utf-8')


def load_news_rows(cur, case: str, d0: dt.date = NEWS_D0, d1: dt.date = NEWS_D1):
    cur.execute(f"""select ns.stock_code, n.published_at::date, n.source,
                           case when n.source='dart' then {case} end
                    from news n join news_stock ns on ns.news_id = n.id
                    where n.created_at < %s and n.published_at >= %s and n.published_at < %s""",
                (CUTOFF, d0, d1 + dt.timedelta(days=1)))
    return [(c.strip(), pd, src, dtype) for c, pd, src, dtype in cur.fetchall()]


def news_bytes(v1: Dict[Tuple[str, dt.date], int]) -> bytes:
    keys = sorted(k for k, c in v1.items() if c > 0 and NEWS_D0 <= k[1] <= NEWS_D1)
    return ''.join(f'{c},{d.isoformat()},{v1[(c, d)]}\n' for c, d in keys).encode('utf-8')


def naver_gap(cur):
    cur.execute("""select published_at from news where source='naver_finance' and published_at >= %s and created_at < %s""",
                (NAVER_FROM, CUTOFF))
    return [r[0] for r in cur.fetchall()]


def load_dart_d1(cur, case: str, d0: dt.date, d1: dt.date):
    """dtype D1 인 dart 연결 행(종목, pub_date, 제목에 정리매매 여부) — C1 · A9 까닭용."""
    cur.execute(f"""select ns.stock_code, n.published_at::date, (n.title like '%%정리매매%%')
                    from news n join news_stock ns on ns.news_id = n.id
                    where n.source='dart' and n.created_at < %s and n.published_at >= %s and n.published_at < %s
                      and ({case}) = 'D1_거래정지_상폐'""",
                (CUTOFF, d0, d1 + dt.timedelta(days=1)))
    return [(c.strip(), pd, bool(j)) for c, pd, j in cur.fetchall()]


def load_corp_events(cur, d0: dt.date, d1: dt.date):
    cur.execute("select stock_code, event_date from corp_events where event_date between %s and %s", (d0, d1))
    return [(c.strip(), d) for c, d in cur.fetchall()]


def g5_g6_db(cur, case: str) -> dict:
    cur.execute("""select count(*), count(*) filter (where not exists (select 1 from news_stock ns where ns.news_id = n.id))
                   from news n where n.source='dart' and n.created_at < %s and n.published_at >= %s and n.published_at < %s""",
                (CUTOFF, NEWS_D0, NEWS_D1 + dt.timedelta(days=1)))
    tot, unl = cur.fetchone()
    cur.execute(f"""select count(*), count(*) filter (where n.title like '%%[기재정정]%%' or n.title like '%%[정정]%%')
                    from news n join news_stock ns on ns.news_id = n.id
                    where n.source='dart' and n.created_at < %s and n.published_at >= %s and n.published_at < %s
                      and ({case}) <> 'R4_증권신고_발행'""",
                (CUTOFF, NEWS_D0, NEWS_D1 + dt.timedelta(days=1)))
    lk, am = cur.fetchone()
    return dict(dart_rows=tot, dart_unlinked=unl, dart_linked_exR4=lk, dart_amend=am)


def fingerprint(cur) -> dict:
    cur.execute("select count(*), max(published_at) from news")
    n, mx = cur.fetchone()
    cur.execute("select count(*) from news_stock")
    ns = cur.fetchone()[0]
    cur.execute("select strategy, count(*) from screener_snapshots where strategy = any(%s) group by 1 order by 1",
                (list(STRATS),))
    ss = {s: c for s, c in cur.fetchall()}
    cur.execute("select max(date) from daily_prices")
    mxd = cur.fetchone()[0]
    return dict(news_rows=n, news_max_published_at=str(mx), news_stock_rows=ns, snapshots=ss, daily_prices_max_date=mxd)


# ── 가격 조각(2a 만) ──────────────────────────────────────────────────────
class PriceUnlock:
    """2a 단계에서 1부 커밋 sha 와 입력 sha256 대조를 마친 뒤에만 만든다(run_nw1.stage_2a)."""

    def __init__(self, gate_commit: str, inputs_verified: bool):
        if not gate_commit or not inputs_verified:
            raise PermissionError('가격 잠금: 1부 커밋 sha 와 입력 대조가 없으면 열 수 없다')
        self.gate_commit = gate_commit


def fetch_price_slice(cur, pairs: Sequence[Tuple[str, dt.date]], unlock: 'PriceUnlock'):
    if not isinstance(unlock, PriceUnlock):
        raise PermissionError('가격 잠금: 2a 단계 밖에서 daily_prices 가격 열을 읽을 수 없다')
    codes = sorted({c for c, _ in pairs})
    d0, d1 = min(d for _, d in pairs), max(d for _, d in pairs)
    cur.execute("""select stock_code, date, open, close, volume from daily_prices
                   where stock_code = any(%s) and date between %s and %s""",
                (codes, d0.isoformat(), d1.isoformat()))
    want = set(pairs)
    out = {}
    for c, d, o, cl, v in cur.fetchall():
        k = (c.strip(), dt.date.fromisoformat(d[:10]))
        if k in want:
            out[k] = (o, cl, v)
    return out


def price_bytes(price: Dict[Tuple[str, dt.date], tuple]) -> bytes:
    def f(x):
        return '' if x is None else repr(float(x))

    lines = ['stock_code,date,open,close,volume\n']
    for (c, d) in sorted(price):
        o, cl, v = price[(c, d)]
        lines.append(f'{c},{d.isoformat()},{f(o)},{f(cl)},{"" if v is None else int(v)}\n')
    return ''.join(lines).encode('utf-8')


def parse_price_bytes(b: bytes):
    out = {}
    for line in b.decode('utf-8').splitlines()[1:]:
        c, d, o, cl, v = line.split(',')
        out[(c, dt.date.fromisoformat(d))] = (float(o) if o else None, float(cl) if cl else None,
                                               int(v) if v else None)
    return out
