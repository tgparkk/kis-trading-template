# -*- coding: utf-8 -*-
"""단계 잠금 · 2a 가 S1 의 Δ 를 만들지 않음 · 2b 합성 전 과정 · 실행 기록(합성 자료만 · DB 0)."""
import datetime as dt
import json

import numpy as np
import pytest

import nw1_core as C
import nw1_data as D
import run_nw1 as R
from conftest import make_synth


def test_price_lock_blocks_without_unlock():
    with pytest.raises(PermissionError):
        D.fetch_price_slice(None, [('000001', dt.date(2026, 6, 1))], None)
    with pytest.raises(PermissionError):
        D.PriceUnlock('', inputs_verified=True)
    with pytest.raises(PermissionError):
        D.PriceUnlock('abc', inputs_verified=False)


def test_price_bytes_roundtrip():
    pr = {('000001', dt.date(2026, 6, 2)): (101.5, 99.25, 0), ('000001', dt.date(2026, 6, 1)): (100.0, None, None)}
    b = D.price_bytes(pr)
    assert b.decode('utf-8').splitlines()[1].startswith('000001,2026-06-01,100.0,,')
    assert D.parse_price_bytes(b) == pr


def test_verify_inputs_stops_on_mismatch(monkeypatch):
    inp, _ = make_synth()
    gate = dict(meta=dict(input_sha256=dict(inp['shas']), versions=R.versions()),
                result=dict(a1=dict(last_clean_scan_date='2026-11-19')))
    R.verify_inputs(inp, gate)                                  # 같으면 지나간다
    bad = json.loads(json.dumps(gate))
    bad['meta']['input_sha256']['news_v1'] = 'x'
    with pytest.raises(SystemExit):
        R.verify_inputs(inp, bad)
    badv = json.loads(json.dumps(gate))
    badv['meta']['versions'] = dict(numpy='1.0', python='3.9.13')
    with pytest.raises(SystemExit):
        R.verify_inputs(inp, badv)


def test_compute_2a_never_builds_s1_delta(monkeypatch):
    inp, price = make_synth(seed=2)
    s1 = inp['s1']
    real_delta, real_fit = C.delta_by_strategy, C.k2_fit

    def guard_delta(y, lab, strat):
        if len(lab) == len(s1) and np.array_equal(lab, s1):
            raise AssertionError('2a 가 S1 의 Δ 를 계산함')
        return real_delta(y, lab, strat)

    def guard_fit(rows, lab, *a, **k):
        if np.array_equal(lab, s1):
            raise AssertionError('2a 가 S1 의 K2 적합(Δ_K2)을 계산함')
        return real_fit(rows, lab, *a, **k)

    monkeypatch.setattr(C, 'delta_by_strategy', guard_delta)
    monkeypatch.setattr(C, 'k2_fit', guard_fit)
    monkeypatch.setattr(C, 'N_FAKE', 5)
    out = R.compute_2a(inp, price, [], [], with_c2=True)
    assert out['mde']['mde'] > 0 and out['r'].shape == (100,)
    assert out['c2'] is not None and set(out['c2']['per_kind']) == set(C.C2_KINDS)
    assert out['stop'] == []                                    # 합성 가격엔 이상 봉 없음


def test_compute_2a_stop_condition_exclusions():
    inp, price = make_synth(seed=3)
    # daytrading 후보 종목 몇 개의 결과 창에 +50% 봉을 넣어 A9 제외를 5% 넘게 만든다
    cal = inp['cal']
    hit = 0
    for s, d, c in zip(inp['strat'], inp['dates'], inp['codes']):
        if s == 1 and hit < 60:
            t = cal[inp['cal_i'][d] + 3]
            o, cl, v = price[(c, t)]
            price[(c, t)] = (o * 1.5, cl * 1.5, v)
            hit += 1
    out = R.compute_2a(inp, price, [], [], with_c2=False)
    assert any('제외 5% 초과(daytrading' in x for x in out['stop'])
    assert all(r['rule'] in (1, 2, 3, 4) for r in out['listing'])
    assert any(r['rule'] == 4 and r['a9_reason'] == '모름' for r in out['listing'])


def _gate_for(inp, g1_pass=True, g3=True):
    return dict(meta=dict(input_sha256=inp['shas'], versions=R.versions()),
                result=dict(a1=dict(last_clean_scan_date='2026-11-19'), g1_v1={'pass': g1_pass},
                            g2g3_v1=dict(g2_flag_any=False, g3_flag_any=g3)))


def test_2b_end_to_end_synthetic_planted_effect(monkeypatch):
    inp, price = make_synth(seed=4, n_days=60, per_day=18)
    # 심은 효과: S1 TRUE 행의 D+6 종가를 +6% → Y 가 크게 양(+)
    for s1, d, c in zip(inp['s1'], inp['dates'], inp['codes']):
        if s1:
            t = inp['cal'][inp['cal_i'][d] + 6]
            o, cl, v = price[(c, t)]
            price[(c, t)] = (o, cl * 1.06, v)
    monkeypatch.setattr(C, 'N_FAKE', 3)
    a2o = R.compute_2a(inp, price, [], [], with_c2=True)
    a2 = dict(listing=a2o['listing'], mde=a2o['mde'], c2=dict(passed=True, per_kind=a2o['c2']['per_kind']))
    out = R.compute_2b(inp, price, a2, a2o['r'], [], _gate_for(inp, g3=False))
    assert out['delta_obs'] > 3.0 and out['r']['passed'] is True and out['k2_pass'] is True
    assert out['label']['label'] == '가-N' and out['l2_open'] is True
    assert out['c1']['passed'] is True and set(out['c3']) == {'le_0903', '0904_1119'}
    out2 = R.compute_2b(inp, price, a2, a2o['r'], [], _gate_for(inp, g3=True))
    assert out2['label']['label'] == '다-N' and out2['l2_open'] is False
    # 2a 제외 목록과 다르면 멈춘다
    bad = dict(a2, listing=a2['listing'] + [dict(strategy='ma20', stock_code='999999', scan_date='2026-06-01', rule=4)])
    with pytest.raises(SystemExit):
        R.compute_2b(inp, price, bad, a2o['r'], [], _gate_for(inp))


def test_2b_null_synthetic_is_not_info(monkeypatch):
    inp, price = make_synth(seed=5, n_days=60, per_day=18)
    monkeypatch.setattr(C, 'N_FAKE', 3)
    a2o = R.compute_2a(inp, price, [], [], with_c2=False)
    a2 = dict(listing=a2o['listing'], mde=a2o['mde'], c2=None)
    out = R.compute_2b(inp, price, a2, a2o['r'], [], _gate_for(inp, g3=False))
    assert out['label']['label'] in ('마-N', '나-N')
    assert out['label']['first'].startswith('모른다') or out['label']['first'].startswith('ε')


def test_run_log_counts_error_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(R, 'RES', str(tmp_path))
    with pytest.raises(SystemExit):
        R.main(['--stage', '2a'])                              # --gate-commit 없음 → 멈춤
    recs = [json.loads(x) for x in open(tmp_path / R.RUN_LOG, encoding='utf-8')]
    assert [r['event'] for r in recs] == ['start', 'error']
    assert R.prior_events('2a', 'start') == 1


def test_2a_refuses_second_y_read(tmp_path, monkeypatch):
    monkeypatch.setattr(R, 'RES', str(tmp_path))
    R.log_event('2a', 'y_read')
    with pytest.raises(SystemExit, match='이미 Y 를 읽었다'):
        R.stage_2a(type('A', (), dict(gate_commit='abc', rerun_reason=None))())


def test_versions_pinned():
    v = R.versions()
    assert v == dict(numpy='2.0.2', python='3.9.13')
