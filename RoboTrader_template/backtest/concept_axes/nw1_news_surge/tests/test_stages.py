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
    # G3 병기가 없으면 (가-N) → L2 길 → 구현하지 않았으므로 멈춘다(리뷰 m2 방어)
    with pytest.raises(SystemExit, match='L2 계산 길'):
        R.compute_2b(inp, price, a2, a2o['r'], [], _gate_for(inp, g3=False))
    out2 = R.compute_2b(inp, price, a2, a2o['r'], [], _gate_for(inp, g3=True))
    assert out2['delta_obs'] > 3.0 and out2['r']['passed'] is True and out2['k2_pass'] is True
    assert out2['label']['label'] == '다-N' and out2['l2_open'] is False and out2['branch'] == '④ G2·G3 병기'
    assert out2['c1']['passed'] is True and set(out2['c3']) == {'le_0903', '0904_1119'}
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


# ── 커밋 ③(2a 전 코드 정리) 시험 ────────────────────────────────────────
def _null_2b(seed=5):
    inp, price = make_synth(seed=seed, n_days=60, per_day=18)
    a2o = R.compute_2a(inp, price, [], [], with_c2=False)
    a2 = dict(listing=a2o['listing'], mde=a2o['mde'], c2=dict(passed=True, per_kind={}))
    out = R.compute_2b(inp, price, a2, a2o['r'], [], _gate_for(inp, g3=True))
    return inp, out


def test_predictions_are_point_estimates_only():
    """리뷰 M1 — L2 가 닫혀 있으면 P2·P3·P5 에 «맞음/반증» 판정어가 없다."""
    _, res = _null_2b()
    p = res['predictions_print']
    assert set(p) == {'P2_daytrading', 'P3_minervini', 'P5_daytrading', 'P5_minervini'}
    assert all(v['note'] == '점추정 인쇄 · 판정 아님' for v in p.values())
    txt = json.dumps(p, ensure_ascii=False, default=str)
    assert '맞음' not in txt and '반증' not in txt and '어느 쪽도' not in txt


def test_b2_md_format_sentences_and_records():
    """리뷰 m7·m3 — np.float64 꼴 없음 · 필수 문장·실행 기록·열람 신고가 찍힘 · 판정어 없음."""
    inp, res = _null_2b()
    out = dict(meta=dict(run_at='2026-12-19T00:00:00', head='h', gate_commit='g', a2_commit='a', versions=R.versions(),
                         code_commits_after_runner=['c3 fix'], run_log=[dict(stage='2b', event='y_read', at='t')]),
               result=res)
    md = R.b2_md(out, _gate_for(inp, g3=True))
    assert 'np.float64' not in md and 'np.' not in md
    assert '맞음' not in md and '반증' not in md
    for s in R.REQUIRED_SENTENCES + R.RUN_NOTES + R.DECLARATIONS:
        assert s in md
    assert '판정문 첫 줄' in md and '정해진 갈래' in md and '8b4c044b14586ab7' in md


def test_a2_md_has_price_format_note(monkeypatch):
    """리뷰 m4 — 2a md 에 가격 조각 표기(volume 정수 등)."""
    inp, price = make_synth(seed=6)
    out = R.compute_2a(inp, price, [], [], with_c2=False)
    a2 = dict(meta=dict(run_at='t', gate_commit='g', head='h', versions=R.versions(), price_slice_sha256='p',
                        r_null_sha256='r'), per_strategy=out['per_strategy'], stop=out['stop'], listing=out['listing'],
              sigma=out['sigma'], n1=out['n1'], n0=out['n0'], se0=out['se0'], mde=out['mde'], c2=None)
    md = R.a2_md(a2)
    assert 'volume = 정수 표기' in md and 'repr(float(x))' in md and 'Δ_s·Δ_obs·Δ_K2·Σψ_g 는 계산하지 않았다' in md


@pytest.mark.parametrize('args,expect', [
    (dict(dobs=0.3), '② |Δ_obs| < ε'),
    (dict(rbar=0.7), '③ S1 몫 |Δ_obs − R̄| < ε'),
    (dict(r_pass=False, k2_ok=False), '③ 귀무 R 불통과(개수 > 0) · K2 불통과'),
    (dict(), '④ G2·G3 병기'),
    (dict(g3=False), '⑤'),
    (dict(c1_pass=False), '④ G2·G3 병기 → ⑥ C1 불통과'),
    (dict(c2=False), '④ G2·G3 병기 → ⑦ C2 실패'),
])
def test_label_branch(args, expect):
    a = dict(dobs=1.0, rbar=0.0, r_pass=True, k2_ok=True, g3=True, c1_pass=True, c2=True)
    a.update(args)
    br = R.label_branch(a['dobs'], dict(rbar=a['rbar'], passed=a['r_pass']), a['k2_ok'],
                        dict(g2_flag_any=False, g3_flag_any=a['g3']), dict(passed=a['c1_pass']), a['c2'])
    assert br == expect


def test_c2_fail_first_line_format():
    """리뷰 m6 — 원래 라벨은 괄호로."""
    out = C.decide_label(True, 1.0, 0.0, True, True, False, True, 1.2, c2_pass=False)
    assert out['first'] == '모른다(도구)(다-N)'


def test_check_clean_tree(monkeypatch):
    """리뷰 m3 방어 — results/ 밖 러너 코드가 커밋 안 됐으면 멈춘다."""
    base = R.REL.rsplit('/', 1)[0]
    monkeypatch.setattr(R, 'git', lambda *a: f'?? {R.REL}/stage_2a.json\n M {R.REL}/run_log.jsonl')
    R.check_clean_tree()
    monkeypatch.setattr(R, 'git', lambda *a: f' M {base}/run_nw1.py\n?? {R.REL}/x.md')
    with pytest.raises(SystemExit, match='커밋되지 않았다'):
        R.check_clean_tree()


def test_stage_2b_refuses_stop_and_gate_mismatch(tmp_path, monkeypatch):
    """2b 는 2a 실패 조건이 있거나 2a 의 1부 커밋이 다르면 Y 를 읽기 전에 멈춘다."""
    monkeypatch.setattr(R, 'RES', str(tmp_path))
    monkeypatch.setattr(R, 'check_clean_tree', lambda: None)
    monkeypatch.setattr(R, 'gate_from_commit', lambda sha: {})
    args = type('A', (), dict(gate_commit='G', a2_commit='A', rerun_reason=None))()
    for a2, msg in ((dict(meta=dict(gate_commit='X'), stop=[]), '1부 커밋이 다르다'),
                    (dict(meta=dict(gate_commit='G'), stop=['제외 5% 초과(ma20 1/2)']), '실패 조건')):
        monkeypatch.setattr(R, 'git', lambda *a, _a2=a2: json.dumps(_a2) if a[0] == 'show' else '')
        with pytest.raises(SystemExit, match=msg):
            R.stage_2b(args)
    assert R.prior_events('2b', 'y_read') == 0


def test_sha_byte_formats_fixed():
    """§2-1 sha256 바이트 꼴 4종(독립 검증이 맞출 표기)."""
    d = dt.date(2026, 6, 5)
    assert D.calendar_bytes([d, dt.date(2026, 6, 8)]) == b'2026-06-05\n2026-06-08\n'
    assert D.ledger_bytes([(0, d, '000001', 1), (2, d, '000002', 3)]) == \
        b'book_pullback_ma20,2026-06-05,000001,1\nminervini_volume_dryup,2026-06-05,000002,3\n'
    v1 = {('000002', d): 1, ('000001', d): 2, ('000001', dt.date(2026, 4, 2)): 5, ('000003', d): 0}
    assert D.news_bytes(v1) == b'000001,2026-06-05,2\n000002,2026-06-05,1\n'     # 범위 밖·0 건 빠짐
    assert D.price_bytes({('000001', d): (10.0, 10.5, 7)}) == \
        b'stock_code,date,open,close,volume\n000001,2026-06-05,10.0,10.5,7\n'
