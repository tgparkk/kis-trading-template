# -*- coding: utf-8 -*-
"""NW1 러너 시험 — 합성 자료만(DB·실제 가격 0)."""
import datetime as dt
import os
import sys

import numpy as np
import pytest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import nw1_core as C  # noqa: E402


def biz_days(d0: dt.date, n: int):
    out, d = [], d0
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def make_synth(seed: int = 1, n_days: int = 45, n_codes: int = 70, per_day: int = 14, p_true: float = 0.2):
    """합성 원장·S1·가격(난수 · 실제 가격 복사 0)."""
    rng = np.random.default_rng([4242, seed])
    cal = biz_days(dt.date(2026, 5, 1), n_days + 20)
    scan = cal[8:8 + n_days]
    codes_all = [f'{100000 + k:06d}' for k in range(n_codes)]
    ledger = []
    for s in range(3):
        for d in scan:
            pick = rng.choice(n_codes, size=per_day, replace=False)
            for r, k in enumerate(sorted(pick)):
                ledger.append((s, d, codes_all[k], r + 1))
    ledger.sort(key=lambda x: (x[0], x[1], x[3]))
    strat = np.array([x[0] for x in ledger])
    dates = [x[1] for x in ledger]
    codes = [x[2] for x in ledger]
    s1 = rng.random(len(ledger)) < p_true
    union_days = sorted(set(dates))
    upos = {d: k for k, d in enumerate(union_days)}
    first = C.episodes(strat, codes, np.array([upos[d] for d in dates]))
    code_list = sorted(set(codes))
    cpos = {c: k for k, c in enumerate(code_list)}
    price = {}
    for c in codes_all:
        p = 10000.0
        for d in cal:
            o = p * (1 + rng.normal(0, 0.01))
            cl = o * (1 + rng.normal(0, 0.02))
            price[(c, d)] = (o, cl, int(rng.integers(1000, 100000)))
            p = cl
    inp = dict(cal=cal, cal_i={d: k for k, d in enumerate(cal)}, ledger=ledger, strat=strat, dates=dates, codes=codes,
               s1=s1, first=first, union_days=union_days, code_list=code_list,
               code_id=np.array([cpos[c] for c in codes], dtype=np.int64),
               shas=dict(calendar='a', ledger='b', news_v1='c'), a1_end=dt.date(2026, 11, 19))
    return inp, price


@pytest.fixture
def synth():
    return make_synth()
