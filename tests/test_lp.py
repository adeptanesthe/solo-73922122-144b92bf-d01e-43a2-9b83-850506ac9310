"""LP 核心（顶点枚举 + 精确分数运算）的单元测试。"""

import random
from fractions import Fraction

from lp import build_constraints, feasible, pv_bounds, vertices

SAMPLE_BONDS = [
    ([10000, 0, 0, 0], 9720, 9880),
    ([200, 10200, 0, 0], 9800, 9980),
    ([300, 300, 10300, 0], 9850, 10050),
    ([500, 500, 10500, 0], 10400, 10650),
    ([400, 400, 400, 10400], 9980, 10180),
    ([0, 0, 0, 10000], 8450, 8750),
]


def check_curve(curve, bonds):
    """曲线须满足：0<=d4<=d3<=d2<=d1<=1 且每只债券 PV 落在 [bid, ask]。"""
    assert len(curve) == 4
    assert all(Fraction(0) <= d <= Fraction(1) for d in curve)
    assert curve[0] >= curve[1] >= curve[2] >= curve[3]
    for cfs, bid, ask in bonds:
        pv = sum(Fraction(c) * d for c, d in zip(cfs, curve))
        assert Fraction(bid) <= pv <= Fraction(ask)


def test_hand_case_single_zero_coupon():
    # 单只 4 年零息债：d4 ∈ [0.90, 0.95]，组合即该债本身
    bonds = [([0, 0, 0, 10000], 9000, 9500)]
    (lo_v, lo_c), (hi_v, hi_c) = pv_bounds(bonds, [0, 0, 0, 10000])
    assert lo_v == Fraction(9000) and hi_v == Fraction(9500)
    assert lo_c[3] == Fraction(9, 10) and hi_c[3] == Fraction(19, 20)
    check_curve(lo_c, bonds)
    check_curve(hi_c, bonds)


def test_monotonicity_conflict_detected():
    # d1 <= 0.8 与 d4 >= 0.9 在“随期限不增”下矛盾
    bonds = [
        ([10000, 0, 0, 0], 1000, 8000),
        ([0, 0, 0, 10000], 9000, 11000),
    ]
    assert not feasible(bonds)
    assert pv_bounds(bonds, [1, 1, 1, 1]) is None


def test_known_curve_inside_sample():
    # 构造样例时用的曲线 d=(0.98,0.95,0.91,0.86) 必须可行
    d = [Fraction(98, 100), Fraction(95, 100), Fraction(91, 100), Fraction(86, 100)]
    check_curve(d, SAMPLE_BONDS)
    assert feasible(SAMPLE_BONDS)


def test_bounds_and_achieving_curves_exact():
    rng = random.Random(20261201)
    for _ in range(30):
        portfolio = [rng.randint(-20000, 20000) for _ in range(4)]
        (lo_v, lo_c), (hi_v, hi_c) = pv_bounds(SAMPLE_BONDS, portfolio)
        assert lo_v <= hi_v
        check_curve(lo_c, SAMPLE_BONDS)
        check_curve(hi_c, SAMPLE_BONDS)
        # 达到曲线的目标值须精确等于界值
        assert sum(Fraction(p) * d for p, d in zip(portfolio, lo_c)) == lo_v
        assert sum(Fraction(p) * d for p, d in zip(portfolio, hi_c)) == hi_v


def test_random_feasible_points_bracketed():
    # 可行域是凸多面体：顶点的随机凸组合必可行，其组合现值须落在 [下界, 上界] 内
    rng = random.Random(7)
    portfolio = [10000, -5000, 2000, 8000]
    (lo_v, _), (hi_v, _) = pv_bounds(SAMPLE_BONDS, portfolio)
    verts = vertices(build_constraints(SAMPLE_BONDS))
    for _ in range(200):
        weights = [rng.random() for _ in verts]
        total = sum(weights)
        d = [sum(Fraction(w) * v[k] for w, v in zip(weights, verts)) / total
             for k in range(4)]
        check_curve(d, SAMPLE_BONDS)
        pv = sum(Fraction(p) * x for p, x in zip(portfolio, d))
        assert lo_v <= pv <= hi_v


def test_vertex_count_reasonable():
    verts = vertices(build_constraints(SAMPLE_BONDS))
    assert len(verts) > 0
    for v in verts:
        check_curve(v, SAMPLE_BONDS)
