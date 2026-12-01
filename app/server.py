"""债券组合估值离线网页：可行贴现曲线上的组合现值上下界。

运行：python server.py  （默认监听 0.0.0.0:8000）
"""

import json
import os
from decimal import Decimal, localcontext
from pathlib import Path

from flask import Flask, jsonify, render_template, request

import lp
from db import Store
from lp import N_YEARS, bounds_from_vertices, build_constraints, vertices

BASE_DIR = Path(__file__).resolve().parent
SAMPLES_DIR = Path(os.environ.get("SAMPLES_DIR", BASE_DIR.parent / "samples"))
MAX_BONDS = 8
MAX_AMOUNT = 10**15  # 分，输入健全性上限


def _is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def parse_bonds(payload):
    """校验并规范化一批报价；不合法时抛 ValueError(中文说明)。"""
    if not isinstance(payload, dict):
        raise ValueError("请求体须为 JSON 对象")
    raw = payload.get("bonds")
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_BONDS:
        raise ValueError(f"bonds 须为 1~{MAX_BONDS} 只债券的数组")
    bonds = []
    for i, b in enumerate(raw, 1):
        if not isinstance(b, dict):
            raise ValueError(f"第 {i} 只债券须为对象")
        name = str(b.get("name") or f"bond-{i}")[:40]
        cfs = b.get("cfs")
        if (
            not isinstance(cfs, list)
            or len(cfs) != N_YEARS
            or not all(_is_int(c) for c in cfs)
        ):
            raise ValueError(f"第 {i} 只债券 cfs 须为 {N_YEARS} 个整数（分）")
        bid, ask = b.get("bid"), b.get("ask")
        if not _is_int(bid) or not _is_int(ask):
            raise ValueError(f"第 {i} 只债券 bid/ask 须为整数（分）")
        if not 0 <= bid <= ask:
            raise ValueError(f"第 {i} 只债券须满足 0 <= bid <= ask")
        if any(abs(c) > MAX_AMOUNT for c in cfs) or ask > MAX_AMOUNT:
            raise ValueError(f"第 {i} 只债券金额超出范围")
        bonds.append({"name": name, "cfs": cfs, "bid": bid, "ask": ask})
    return bonds


def parse_portfolio(payload):
    """校验组合逐年净现金流（4 个整数分，可正可负）。"""
    if not isinstance(payload, dict):
        raise ValueError("请求体须为 JSON 对象")
    flows = payload.get("flows")
    if (
        not isinstance(flows, list)
        or len(flows) != N_YEARS
        or not all(_is_int(f) for f in flows)
    ):
        raise ValueError(f"flows 须为 {N_YEARS} 个整数（分，可正可负）")
    if any(abs(f) > MAX_AMOUNT for f in flows):
        raise ValueError("组合现金流金额超出范围")
    return flows


def _dec(fr, places):
    """Fraction -> 定点小数字符串（仅用于展示；精确值另附分数）。"""
    with localcontext() as ctx:
        ctx.prec = 60
        d = Decimal(fr.numerator) / Decimal(fr.denominator)
        return format(d.quantize(Decimal(1).scaleb(-places)), "f")


def _bound_json(value, curve):
    return {
        "value_cents": _dec(value, 4),
        "value_exact": f"{value.numerator}/{value.denominator}",
        "factors": [_dec(d, 6) for d in curve],
        "factors_exact": [f"{d.numerator}/{d.denominator}" for d in curve],
    }


def create_app(db_path=None, samples_dir=None, seed=True):
    app = Flask(__name__)
    db_path = db_path or os.environ.get(
        "DB_PATH", str(BASE_DIR.parent / "data" / "quotes.db")
    )
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    store = Store(db_path)
    samples_dir = Path(samples_dir) if samples_dir else SAMPLES_DIR

    def load_sample(fname):
        p = samples_dir / fname
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None

    def curves(bonds):
        """一批债券（dict 或 (cfs, bid, ask) 元组）的全部可行贴现曲线顶点。"""
        cons = build_constraints(
            b if isinstance(b, tuple) else (b["cfs"], b["bid"], b["ask"])
            for b in bonds
        )
        return vertices(cons)

    # 首次启动（库中无生效批）时载入合成样例，便于直接体验。
    # 报价与顶点同事务写入；老库已有生效批则原样使用，不重新枚举。
    if seed and store.active_batch() is None:
        sample = load_sample("quotes_sample.json")
        if sample:
            try:
                bonds = parse_bonds(sample)
            except ValueError:
                verts = []
            else:
                verts = curves(bonds)
            if verts:
                store.activate(bonds, verts)

    @app.get("/")
    def index():
        return render_template(
            "index.html",
            sample_json=json.dumps(
                load_sample("quotes_sample.json"), ensure_ascii=False, indent=2
            ),
            sample_v2_json=json.dumps(
                load_sample("quotes_sample_v2.json"), ensure_ascii=False, indent=2
            ),
            conflict_json=json.dumps(
                load_sample("quotes_conflict.json"), ensure_ascii=False, indent=2
            ),
        )

    @app.get("/api/batch")
    def api_batch():
        return jsonify({"batch": store.active_batch()})

    @app.get("/healthz")
    def healthz():
        """存活探针 + 观测：累计枚举次数（供 Docker HEALTHCHECK 使用）。"""
        return jsonify({"ok": True, "enum_count": lp.enum_count()})

    @app.post("/api/batches")
    def api_post_batch():
        try:
            bonds = parse_bonds(request.get_json(force=True, silent=True))
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        # 校验期间不动数据库，上批报价照常可用于估值；校验同时得到精确顶点。
        verts = curves(bonds)
        if not verts:
            return jsonify({
                "ok": False,
                "error": "报价冲突：不存在同时满足全部买卖价区间的可行贴现曲线，"
                         "新批未启用，仍保留上一批报价。",
            }), 409
        # 报价与顶点在同一事务里换入；失败则整体回滚，上批及顶点原样保留。
        try:
            batch_id = store.activate(bonds, verts)
        except Exception:
            app.logger.exception("启用新批失败")
            return jsonify({
                "ok": False,
                "error": "保存新批失败，本次未启用；上一批报价及其曲线仍可用。",
            }), 500
        return jsonify({
            "ok": True,
            "batch_id": batch_id,
            "vertex_count": len(verts),
        })

    @app.post("/api/valuation")
    def api_valuation():
        try:
            flows = parse_portfolio(request.get_json(force=True, silent=True))
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        snap = store.active_batch()  # 同一读事务快照：上下界必属同一批
        if snap is None:
            return jsonify({"ok": False, "error": "当前无生效报价，请先载入一批报价。"}), 409
        bonds = [(b["cfs"], b["bid"], b["ask"]) for b in snap["bonds"]]
        # 正常路径直接读已保存的顶点；只有老库缺顶点时才补算一次并写回。
        verts, backfilled = store.ensure_vertices(snap["id"], bonds, curves)
        res = bounds_from_vertices(verts, flows)
        if res is None:  # 启用前已校验可行性，正常不会走到这里
            return jsonify({"ok": False, "error": "生效报价无可行曲线"}), 500
        (lo_v, lo_c), (hi_v, hi_c) = res
        payload = {
            "ok": True,
            "batch_id": snap["id"],
            "lower": _bound_json(lo_v, lo_c),
            "upper": _bound_json(hi_v, hi_c),
        }
        if backfilled:
            # 仅用于说明本次估值走了补算路径；不改变估值语义。
            payload["backfilled"] = True
        return jsonify(payload)

    return app


if __name__ == "__main__":
    create_app().run(
        host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), threaded=True
    )
