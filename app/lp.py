"""可行贴现曲线上的精确线性规划（顶点枚举法）。

模型：贴现因子 d = (d1, d2, d3, d4)，满足
  * 0 <= d4 <= d3 <= d2 <= d1 <= 1   （0~1 之间、随期限不增）
  * 对每只债券 b： bid_b <= C_b · d <= ask_b   （金额单位：整数分）

组合现值 = p · d（p 为逐年净现金流，整数分，可正可负）。
由于可行域是 [0,1]^4 内的有界多面体，非空时必有顶点；
枚举全部顶点取目标最小/最大即得精确上下界。

所有金额都是整数分，贴现因子为有理数，全程用 fractions.Fraction
精确运算，不存在浮点误差。
"""

import threading
from fractions import Fraction
from itertools import combinations

N_YEARS = 4

_enum_calls = 0
_enum_guard = threading.Lock()


def enum_count():
    """累计顶点枚举次数（自测/运维观测用）。"""
    return _enum_calls


def reset_enum_count():
    global _enum_calls
    with _enum_guard:
        _enum_calls = 0


def _solve_square(A, b):
    """解 n×n 线性方程组 A x = b（Fraction 精确高斯消元）。

    返回解的列表；系数矩阵奇异时返回 None。
    """
    n = len(b)
    M = [list(A[i]) + [b[i]] for i in range(n)]
    for col in range(n):
        piv = next((r for r in range(col, n) if M[r][col] != 0), None)
        if piv is None:
            return None
        M[col], M[piv] = M[piv], M[col]
        inv = 1 / M[col][col]
        M[col] = [v * inv for v in M[col]]
        for r in range(n):
            if r != col and M[r][col] != 0:
                f = M[r][col]
                M[r] = [a - f * c for a, c in zip(M[r], M[col])]
    return [M[i][n] for i in range(n)]


def build_constraints(bonds):
    """把债券报价转成不等式组。

    bonds: 可迭代的 (cfs, bid, ask)，cfs 为 4 个整数分现金流。
    返回 [(coeffs, rhs), ...]，含义为 coeffs · d <= rhs。
    """
    F = Fraction
    cons = [
        ((F(1), F(0), F(0), F(0)), F(1)),    # d1 <= 1
        ((F(-1), F(1), F(0), F(0)), F(0)),   # d2 <= d1
        ((F(0), F(-1), F(1), F(0)), F(0)),   # d3 <= d2
        ((F(0), F(0), F(-1), F(1)), F(0)),   # d4 <= d3
        ((F(0), F(0), F(0), F(-1)), F(0)),   # d4 >= 0
    ]
    for cfs, bid, ask in bonds:
        a = tuple(F(c) for c in cfs)
        cons.append((a, F(ask)))                       #  C·d <= ask
        cons.append((tuple(-x for x in a), F(-bid)))   # -C·d <= -bid
    return cons


def vertices(cons, n=N_YEARS):
    """枚举多面体 {x : a·x <= b} 的全部可行顶点。"""
    global _enum_calls
    with _enum_guard:
        _enum_calls += 1
    found = {}
    for combo in combinations(cons, n):
        A = [c[0] for c in combo]
        b = [c[1] for c in combo]
        x = _solve_square(A, b)
        if x is None:
            continue
        if all(sum(ai * xi for ai, xi in zip(a, x)) <= bb for a, bb in cons):
            found.setdefault(tuple(x), x)
    return list(found.values())


def feasible(bonds):
    """是否存在满足全部报价区间的可行贴现曲线。"""
    return bool(vertices(build_constraints(bonds)))


def bounds_from_vertices(verts, portfolio):
    """在给定顶点集上求组合现值的精确上下界。

    顶点须来自同一批报价。返回 ((下界值, 达到下界的曲线),
    (上界值, 达到上界的曲线))；顶点集为空时返回 None。
    """
    if not verts:
        return None
    p = [Fraction(v) for v in portfolio]
    scored = [(sum(pi * di for pi, di in zip(p, v)), v) for v in verts]
    lo = min(scored, key=lambda t: t[0])
    hi = max(scored, key=lambda t: t[0])
    return lo, hi


def pv_bounds(bonds, portfolio):
    """组合现值的精确上下界。

    返回 ((下界值, 达到下界的曲线), (上界值, 达到上界的曲线))；
    无可行曲线时返回 None。值与曲线分量均为 Fraction（单位：分）。
    """
    return bounds_from_vertices(vertices(build_constraints(bonds)), portfolio)
