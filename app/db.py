"""报价批次与精确顶点的 SQLite 持久化。

任意时刻至多一个批次处于 active；换批在单个事务里原子完成，
新批的可行曲线顶点与报价同事务写入，估值读取在同一读事务内取快照，
保证一次估值的两个端点用同一批报价。

旧版数据库（仅有 batches / bonds 两表）可直接打开：启动时补建 vertices /
vertex_sets 表；老批次没有顶点时，由 ensure_vertices 首次估值补算一次并写回。
"""

import logging
import sqlite3
import threading
from datetime import datetime, timezone
from fractions import Fraction

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    status     TEXT NOT NULL CHECK (status IN ('active', 'superseded'))
);
CREATE TABLE IF NOT EXISTS bonds (
    batch_id INTEGER NOT NULL REFERENCES batches(id),
    idx      INTEGER NOT NULL,
    name     TEXT NOT NULL,
    c1 INTEGER NOT NULL, c2 INTEGER NOT NULL,
    c3 INTEGER NOT NULL, c4 INTEGER NOT NULL,
    bid INTEGER NOT NULL, ask INTEGER NOT NULL,
    PRIMARY KEY (batch_id, idx)
);
CREATE TABLE IF NOT EXISTS vertices (
    batch_id INTEGER NOT NULL REFERENCES batches(id),
    idx      INTEGER NOT NULL,
    d1 TEXT NOT NULL, d2 TEXT NOT NULL,
    d3 TEXT NOT NULL, d4 TEXT NOT NULL,
    PRIMARY KEY (batch_id, idx)
);
CREATE TABLE IF NOT EXISTS vertex_sets (
    batch_id   INTEGER PRIMARY KEY REFERENCES batches(id),
    count      INTEGER NOT NULL,
    computed_at TEXT NOT NULL
);
"""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _encode_vertex(vertex):
    """顶点 -> 4 个精确分数文本（"97/100" / "0"）。"""
    return tuple(str(Fraction(v)) for v in vertex)


def _decode_vertex(row):
    return tuple(Fraction(row[k]) for k in ("d1", "d2", "d3", "d4"))


class Store:
    def __init__(self, path):
        self.path = str(path)
        self._swap_lock = threading.Lock()
        self._vertex_locks = {}
        self._vertex_locks_guard = threading.Lock()
        conn = self._connect()
        try:
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _vertex_lock(self, batch_id):
        """每个批次一把进程内锁：并发补算同一批时只做一次枚举。"""
        with self._vertex_locks_guard:
            return self._vertex_locks.setdefault(batch_id, threading.Lock())

    def active_batch(self):
        """当前生效批的一致性快照（批号 + 债券），无生效批时返回 None。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT id, created_at FROM batches WHERE status = 'active'"
            ).fetchone()
            if row is None:
                conn.rollback()
                return None
            bonds = conn.execute(
                "SELECT name, c1, c2, c3, c4, bid, ask FROM bonds"
                " WHERE batch_id = ? ORDER BY idx",
                (row["id"],),
            ).fetchall()
            vset = conn.execute(
                "SELECT count FROM vertex_sets WHERE batch_id = ?", (row["id"],)
            ).fetchone()
            conn.commit()  # 读事务结束；快照内部必然一致
            return {
                "id": row["id"],
                "created_at": row["created_at"],
                # None 表示该批（老库）尚未保存顶点，首次估值时补算。
                "vertex_count": None if vset is None else vset["count"],
                "bonds": [
                    {
                        "name": b["name"],
                        "cfs": [b["c1"], b["c2"], b["c3"], b["c4"]],
                        "bid": b["bid"],
                        "ask": b["ask"],
                    }
                    for b in bonds
                ],
            }
        finally:
            conn.close()

    def activate(self, bonds, vertices):
        """原子地把新报价及其顶点置为生效（旧批转为 superseded），返回新批号。

        报价与顶点在同一个事务里写入：要么新批完整可用，要么全部回滚、
        旧批及其顶点保持不变。
        """
        if not vertices:
            raise ValueError("启用批次必须携带可行顶点")
        with self._swap_lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE batches SET status = 'superseded' WHERE status = 'active'"
                )
                cur = conn.execute(
                    "INSERT INTO batches (created_at, status) VALUES (?, 'active')",
                    (_now(),),
                )
                batch_id = cur.lastrowid
                conn.executemany(
                    "INSERT INTO bonds (batch_id, idx, name, c1, c2, c3, c4, bid, ask)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    [
                        (batch_id, i, b["name"], *b["cfs"], b["bid"], b["ask"])
                        for i, b in enumerate(bonds)
                    ],
                )
                self._insert_vertices(conn, batch_id, vertices)
                conn.commit()
                return batch_id
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _insert_vertices(self, conn, batch_id, vertices):
        conn.executemany(
            "INSERT OR IGNORE INTO vertices (batch_id, idx, d1, d2, d3, d4)"
            " VALUES (?,?,?,?,?,?)",
            [
                (batch_id, i, *_encode_vertex(v))
                for i, v in enumerate(vertices)
            ],
        )
        # 状态行标记“该批顶点已算过”，顶点数为 0 也记录，避免反复补算。
        conn.execute(
            "INSERT OR REPLACE INTO vertex_sets (batch_id, count, computed_at)"
            " VALUES (?,?,?)",
            (batch_id, len(vertices), _now()),
        )

    def vertices(self, batch_id):
        """已保存的顶点；该批从未算过顶点（老库）时返回 None。

        已算过但顶点为空（不可行）返回 []，与“未算过”区分开。
        """
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT count FROM vertex_sets WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if row is None:
                return None
            rows = conn.execute(
                "SELECT d1, d2, d3, d4 FROM vertices"
                " WHERE batch_id = ? ORDER BY idx",
                (batch_id,),
            ).fetchall()
        finally:
            conn.close()
        return [_decode_vertex(r) for r in rows]

    def save_vertices(self, batch_id, vertices):
        """补算结果写回（短写事务，不与换批的长校验/计算重叠）。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._insert_vertices(conn, batch_id, vertices)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def ensure_vertices(self, batch_id, bonds, compute):
        """取该批顶点；老批缺失时补算一次并持久化。

        compute(bonds) -> 顶点列表。返回 (顶点列表, 是否本次补算)。
        进程内按 batch_id 串行化，并发估值同一老批时只枚举一次；
        补算期间不持有数据库写锁，新批仍可正常启用。
        """
        cached = self.vertices(batch_id)
        if cached is not None:
            return cached, False
        with self._vertex_lock(batch_id):
            cached = self.vertices(batch_id)  # 等锁期间别的线程可能已补算
            if cached is not None:
                return cached, False
            computed = [tuple(Fraction(d) for d in v) for v in compute(bonds)]
            try:
                self.save_vertices(batch_id, computed)
            except Exception:
                # 写回失败不阻断本次估值；下次再补算。
                log.exception("批次 %s 的顶点写回失败", batch_id)
            return computed, True
