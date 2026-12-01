"""Flask 端到端测试：批次管理、组合估值、冲突换批、输入校验。"""

import json
from fractions import Fraction
from pathlib import Path

import pytest

from server import create_app

SAMPLES_DIR = Path(__file__).resolve().parents[1] / "samples"


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=tmp_path / "quotes.db", samples_dir=SAMPLES_DIR)
    app.config.update(TESTING=True)
    return app.test_client()


def load_sample(name):
    return json.loads((SAMPLES_DIR / name).read_text(encoding="utf-8"))


def post_batch(client, payload):
    return client.post("/api/batches", json=payload)


def value(client, flows):
    return client.post("/api/valuation", json={"flows": flows})


def check_bound_exact(bound, bonds, flows):
    """用响应里的精确分数字段复核：曲线可行且目标值恰为界值。"""
    curve = [Fraction(s) for s in bound["factors_exact"]]
    value = Fraction(bound["value_exact"])
    assert all(Fraction(0) <= d <= Fraction(1) for d in curve)
    assert curve[0] >= curve[1] >= curve[2] >= curve[3]
    for b in bonds:
        pv = sum(Fraction(c) * d for c, d in zip(b["cfs"], curve))
        assert Fraction(b["bid"]) <= pv <= Fraction(b["ask"])
    assert sum(Fraction(p) * d for p, d in zip(flows, curve)) == value


def test_seed_batch_active_on_first_run(client):
    batch = client.get("/api/batch").get_json()["batch"]
    assert batch["id"] == 1
    assert len(batch["bonds"]) == 6


def test_valuation_both_endpoints_same_batch(client):
    flows = [10000, -5000, 2000, 8000]
    r = value(client, flows)
    assert r.status_code == 200
    data = r.get_json()
    assert data["batch_id"] == 1
    bonds = client.get("/api/batch").get_json()["batch"]["bonds"]
    lo, hi = Fraction(data["lower"]["value_exact"]), Fraction(data["upper"]["value_exact"])
    assert lo <= hi
    check_bound_exact(data["lower"], bonds, flows)
    check_bound_exact(data["upper"], bonds, flows)


def test_same_batch_reusable_for_many_portfolios(client):
    r1 = value(client, [10000, -5000, 2000, 8000]).get_json()
    r2 = value(client, [0, 0, 0, 10000]).get_json()
    r3 = value(client, [-3000, -3000, -3000, -3000]).get_json()
    assert r1["batch_id"] == r2["batch_id"] == r3["batch_id"] == 1


def test_conflict_batch_rejected_and_old_batch_kept(client):
    r = post_batch(client, load_sample("quotes_conflict.json"))
    assert r.status_code == 409
    assert "冲突" in r.get_json()["error"]
    # 上批仍在生效，估值照常且批号不变
    assert client.get("/api/batch").get_json()["batch"]["id"] == 1
    assert value(client, [10000, -5000, 2000, 8000]).get_json()["batch_id"] == 1


def test_feasible_new_batch_activated_atomically(client):
    r = post_batch(client, load_sample("quotes_sample_v2.json"))
    assert r.status_code == 200
    assert r.get_json()["batch_id"] == 2
    batch = client.get("/api/batch").get_json()["batch"]
    assert batch["id"] == 2
    assert batch["bonds"][0]["bid"] == 9600  # 已是 v2 报价
    data = value(client, [10000, -5000, 2000, 8000]).get_json()
    assert data["batch_id"] == 2
    check_bound_exact(data["lower"], batch["bonds"], [10000, -5000, 2000, 8000])
    check_bound_exact(data["upper"], batch["bonds"], [10000, -5000, 2000, 8000])


def test_valuation_reflects_new_batch_prices(client):
    # 同一组合在两批报价下的界应不同（v2 价格整体更低）
    flows = [10000, 10000, 10000, 10000]
    hi1 = Fraction(value(client, flows).get_json()["upper"]["value_exact"])
    post_batch(client, load_sample("quotes_sample_v2.json"))
    hi2 = Fraction(value(client, flows).get_json()["upper"]["value_exact"])
    assert hi2 < hi1


def test_input_validation(client):
    # 9 只债券超限
    too_many = {"bonds": [{"cfs": [1, 2, 3, 4], "bid": 1, "ask": 2}] * 9}
    assert post_batch(client, too_many).status_code == 400
    # 金额不是整数（浮点分）
    bad_cfs = {"bonds": [{"cfs": [100.5, 0, 0, 0], "bid": 1, "ask": 2}]}
    assert post_batch(client, bad_cfs).status_code == 400
    # bid > ask
    inverted = {"bonds": [{"cfs": [10000, 0, 0, 0], "bid": 9000, "ask": 8000}]}
    assert post_batch(client, inverted).status_code == 400
    # 组合现金流个数不对 / 非整数
    assert value(client, [1, 2, 3]).status_code == 400
    assert value(client, [1, 2, 3, 4.5]).status_code == 400
    # 非法 JSON
    assert client.post("/api/batches", data="not json").status_code == 400


def test_valuation_without_any_batch(tmp_path):
    app = create_app(db_path=tmp_path / "empty.db", samples_dir=tmp_path, seed=False)
    c = app.test_client()
    assert c.get("/api/batch").get_json()["batch"] is None
    r = c.post("/api/valuation", json={"flows": [1, 2, 3, 4]})
    assert r.status_code == 409


def test_homepage_renders(client):
    r = client.get("/")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "批号" in html and "组合估值" in html
