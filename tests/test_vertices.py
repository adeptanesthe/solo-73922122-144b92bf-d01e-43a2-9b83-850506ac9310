"""持久化顶点规格测试：精确复用、旧库补算、并发、换批与失败回滚、重启。

计数口径：lp.vertices() 每被调用一次（完成一次顶点枚举）计一次。
"""

import json
import sqlite3
import threading
import time
from fractions import Fraction
from pathlib import Path

import pytest

import lp
import server
from server import create_app

SAMPLES_DIR = Path(__file__).resolve().parents[1] / "samples"
SAMPLE_V1 = json.loads((SAMPLES_DIR / "quotes_sample.json").read_text(encoding="utf-8"))
SAMPLE_V2 = json.loads((SAMPLES_DIR / "quotes_sample_v2.json").read_text(encoding="utf-8"))
FLOWS = [10000, -5000, 2000, 8000]

OLD_SCHEMA = """
CREATE TABLE batches (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    status     TEXT NOT NULL CHECK (status IN ('active', 'superseded'))
);
CREATE TABLE bonds (
    batch_id INTEGER NOT NULL REFERENCES batches(id),
    idx      INTEGER NOT NULL,
    name     TEXT NOT NULL,
    c1 INTEGER NOT NULL, c2 INTEGER NOT NULL,
    c3 INTEGER NOT NULL, c4 INTEGER NOT NULL,
    bid INTEGER NOT NULL, ask INTEGER NOT NULL,
    PRIMARY KEY (batch_id, idx)
);
"""


@pytest.fixture(autouse=True)
def _reset_counter():
    lp.reset_enum_count()
    yield
    lp.reset_enum_count()


@pytest.fixture()
def client(tmp_path):
    return make_client(tmp_path / "quotes.db")


def make_client(db_path, **kwargs):
    app = create_app(db_path=db_path, samples_dir=SAMPLES_DIR, **kwargs)
    app.config.update(TESTING=True)
    return app.test_client()


def write_legacy_db(path, payload, batch_id=7):
    """按旧版表结构建库，只写报价不写顶点。"""
    conn = sqlite3.connect(path)
    conn.executescript(OLD_SCHEMA)
    conn.execute(
        "INSERT INTO batches (id, created_at, status) VALUES (?,?,?)",
        (batch_id, "2026-01-01T00:00:00+00:00", "active"),
    )
    conn.executemany(
        "INSERT INTO bonds (batch_id, idx, name, c1, c2, c3, c4, bid, ask)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        [
            (batch_id, i, b["name"], *b["cfs"], b["bid"], b["ask"])
            for i, b in enumerate(payload["bonds"])
        ],
    )
    conn.commit()
    conn.close()


def vertex_rows(path, batch_id):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM vertices WHERE batch_id = ?", (batch_id,)
        ).fetchone()[0]
    finally:
        conn.close()


def test_validation_vertices_saved_with_new_batch(client, tmp_path):
    r = client.post("/api/batches", json=SAMPLE_V2)
    assert r.status_code == 200
    data = r.get_json()
    assert data["vertex_count"] > 0
    assert vertex_rows(tmp_path / "quotes.db", data["batch_id"]) == data["vertex_count"]
    listed = client.get("/api/batch").get_json()["batch"]
    assert listed["vertex_count"] == data["vertex_count"]
    # 校验阶段枚举一次（另一次为首次启动灌样例）；估值不再枚举
    assert lp.enum_count() == 2
    v = client.post("/api/valuation", json={"flows": FLOWS}).get_json()
    assert v["batch_id"] == data["batch_id"]
    assert lp.enum_count() == 2


def test_valuation_reuses_stored_vertices_exactly(client):
    first = client.post("/api/valuation", json={"flows": FLOWS}).get_json()
    calls_after_seed = lp.enum_count()  # 仅首次灌样例时枚举过
    second = client.post("/api/valuation", json={"flows": [-1, 2, -3, 4000]}).get_json()
    assert lp.enum_count() == calls_after_seed
    again = client.post("/api/valuation", json={"flows": FLOWS}).get_json()
    assert lp.enum_count() == calls_after_seed
    assert first["lower"] == again["lower"] and first["upper"] == again["upper"]


def test_conflict_keeps_old_batch_and_vertices(client, tmp_path):
    before = client.post("/api/valuation", json={"flows": FLOWS}).get_json()
    r = client.post("/api/batches", json=json.loads(
        (SAMPLES_DIR / "quotes_conflict.json").read_text(encoding="utf-8")))
    assert r.status_code == 409
    after = client.post("/api/valuation", json={"flows": FLOWS}).get_json()
    assert after["batch_id"] == before["batch_id"]
    assert after["lower"] == before["lower"] and after["upper"] == before["upper"]
    assert vertex_rows(tmp_path / "quotes.db", 1) > 0


class _Boom(RuntimeError):
    pass


def test_save_failure_reports_and_keeps_old_batch(client, monkeypatch):
    before = client.post("/api/valuation", json={"flows": FLOWS}).get_json()

    def explode(self, *a, **k):
        raise _Boom("disk full")

    monkeypatch.setattr("db.Store._insert_vertices", explode)
    r = client.post("/api/batches", json=SAMPLE_V2)
    assert r.status_code == 500
    assert "失败" in r.get_json()["error"]
    monkeypatch.undo()

    after = client.post("/api/valuation", json={"flows": FLOWS}).get_json()
    assert after["batch_id"] == before["batch_id"] == 1
    assert after["lower"] == before["lower"] and after["upper"] == before["upper"]
    # 事务回滚：未留下半个新批，也无残留顶点
    batch = client.get("/api/batch").get_json()["batch"]
    assert batch["id"] == 1 and batch["bonds"][0]["bid"] == SAMPLE_V1["bonds"][0]["bid"]


def test_legacy_db_backfill_once_and_reuse_after_restart(tmp_path):
    db = tmp_path / "legacy.db"
    write_legacy_db(db, SAMPLE_V1)

    c1 = make_client(db, seed=False)
    # 旧库启动：库可直接打开，批可见，但顶点状态为“未存”
    legacy_listed = c1.get("/api/batch").get_json()["batch"]
    assert legacy_listed["id"] == 7 and legacy_listed["vertex_count"] is None
    r1 = c1.post("/api/valuation", json={"flows": FLOWS})
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1["batch_id"] == 7 and d1.get("backfilled") is True
    assert lp.enum_count() == 1

    r2 = c1.post("/api/valuation", json={"flows": [1, -2, 3, -4]})
    assert r2.get_json().get("backfilled") is None
    assert lp.enum_count() == 1
    assert vertex_rows(db, 7) > 0

    # 重启（新 app、新 Store）后同批直接复用已补算的顶点，不重新枚举
    lp.reset_enum_count()
    c2 = make_client(db, seed=False)
    d3 = c2.post("/api/valuation", json={"flows": FLOWS}).get_json()
    assert d3["batch_id"] == 7
    assert d3.get("backfilled") is None
    assert d3["lower"] == d1["lower"] and d3["upper"] == d1["upper"]
    assert lp.enum_count() == 0


def test_concurrent_valuations_on_legacy_batch_enumerate_once(tmp_path):
    db = tmp_path / "legacy.db"
    write_legacy_db(db, SAMPLE_V1)
    c = make_client(db, seed=False)

    results, errors = [], []
    barrier = threading.Barrier(4)

    def worker(flows):
        try:
            barrier.wait()
            r = c.post("/api/valuation", json={"flows": flows})
            results.append(r.get_json())
        except Exception as e:  # pragma: no cover
            errors.append(e)

    threads = [
        threading.Thread(target=worker, args=(flows,))
        for flows in ([10000, -5000, 2000, 8000], [0, 0, 0, 10000],
                      [-3000, -3000, -3000, -3000], [1, 2, 3, 4])
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert len(results) == 4
    assert all(r["ok"] and r["batch_id"] == 7 for r in results)
    assert lp.enum_count() == 1
    assert sum(1 for r in results if r.get("backfilled")) == 1


def test_new_batch_activates_while_legacy_backfill_runs(tmp_path):
    db = tmp_path / "legacy.db"
    write_legacy_db(db, SAMPLE_V1)
    c = make_client(db, seed=False)

    orig = lp.vertices
    started, release = threading.Event(), threading.Event()
    # 只拦住旧批补算那一次枚举：新批校验所需的枚举照常进行。
    calls = {"n": 0}
    calls_lock = threading.Lock()

    def slow(cons, *a, **k):
        with calls_lock:
            calls["n"] += 1
            first = calls["n"] == 1
        if first:
            started.set()
            release.wait(30)
        return orig(cons, *a, **k)

    server.vertices = slow
    out = {}

    def old_valuation():
        out["old"] = c.post("/api/valuation", json={"flows": FLOWS}).get_json()

    def new_batch():
        out["new"] = c.post("/api/batches", json=SAMPLE_V2)

    t = threading.Thread(target=old_valuation)
    t.start()
    assert started.wait(10)

    # 补算卡在枚举中：此时启用新批应立刻完成（换批不持补算的锁、不重复枚举旧批）
    t2 = threading.Thread(target=new_batch)
    t2.start()
    deadline = time.monotonic() + 5
    while "new" not in out and time.monotonic() < deadline:
        time.sleep(0.05)
    assert "new" in out, "新批启用被旧批补算阻塞"
    r = out["new"]
    assert r.status_code == 200, r.get_data(as_text=True)
    new_id = r.get_json()["batch_id"]

    # 新批已生效后发起的估值立即用新批，无需等旧批补算
    fresh = c.post("/api/valuation", json={"flows": FLOWS}).get_json()
    assert fresh["batch_id"] == new_id and fresh.get("backfilled") is None

    release.set()
    t.join(30)
    t2.join(5)
    assert out["old"]["ok"] and out["old"]["batch_id"] == 7  # 旧批按旧批办完
    server.vertices = orig

    # 旧批顶点仍被写回（供审计/重启），新批估值不受影响
    assert vertex_rows(db, 7) > 0
    after = c.post("/api/valuation", json={"flows": FLOWS}).get_json()
    assert after["batch_id"] == new_id
    assert after["lower"] == fresh["lower"] and after["upper"] == fresh["upper"]


def test_bounds_identical_with_and_without_stored_vertices(client, tmp_path):
    """存顶点前后估值必须逐位一致（精确分数与曲线均相同）。"""
    stored = client.post("/api/valuation", json={"flows": FLOWS}).get_json()
    bonds = client.get("/api/batch").get_json()["batch"]["bonds"]
    (lo_v, lo_c), (hi_v, hi_c) = lp.pv_bounds(
        [(b["cfs"], b["bid"], b["ask"]) for b in bonds], FLOWS)
    assert Fraction(stored["lower"]["value_exact"]) == lo_v
    assert Fraction(stored["upper"]["value_exact"]) == hi_v
    assert [Fraction(s) for s in stored["lower"]["factors_exact"]] == list(lo_c)
    assert [Fraction(s) for s in stored["upper"]["factors_exact"]] == list(hi_c)


def test_infeasible_legacy_batch_not_recomputed_every_time(tmp_path):
    """老库生效批本身不可行：补算一次记下空顶点，之后不再重复枚举。"""
    db = tmp_path / "legacy.db"
    write_legacy_db(db, json.loads(
        (SAMPLES_DIR / "quotes_conflict.json").read_text(encoding="utf-8")))
    c = make_client(db, seed=False)
    assert c.post("/api/valuation", json={"flows": FLOWS}).status_code == 500
    assert lp.enum_count() == 1
    assert c.post("/api/valuation", json={"flows": FLOWS}).status_code == 500
    assert lp.enum_count() == 1  # 空顶点集也已持久化，不再补算
