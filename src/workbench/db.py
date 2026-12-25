"""SQLite (WAL) 持久化：任务表 + 事件表（进程内单连接 + RLock 串行化）。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

JOB_STATUSES = ("queued", "running", "succeeded", "failed", "cancelled", "interrupted")
TERMINAL_STATUSES = ("succeeded", "failed", "cancelled", "interrupted")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    route TEXT NOT NULL,
    tool TEXT NOT NULL,
    preset TEXT,
    tier TEXT,
    submitted_by TEXT NOT NULL DEFAULT 'anonymous',
    source_ip_hash TEXT,
    status TEXT NOT NULL,
    stage TEXT NOT NULL,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    request_json TEXT NOT NULL,
    job_dir TEXT NOT NULL,
    upload_path TEXT,
    parent_job_id TEXT,
    reuse_of TEXT,
    exit_code INTEGER,
    error TEXT,
    result_summary_json TEXT,
    pid INTEGER,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON jobs(status, created_at, id);
CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at, id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    type TEXT NOT NULL,
    data_json TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_job_id ON events(job_id, id);
CREATE TABLE IF NOT EXISTS job_feedback (
    job_id TEXT PRIMARY KEY,
    verdict TEXT NOT NULL,
    tags_json TEXT NOT NULL DEFAULT '[]',
    note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_job_feedback_updated ON job_feedback(updated_at DESC);
"""

_UPDATABLE_FIELDS = {
    "status",
    "stage",
    "cancel_requested",
    "exit_code",
    "error",
    "result_summary_json",
    "pid",
    "started_at",
    "finished_at",
    "request_json",
    "upload_path",
}


class WorkbenchDB:
    """单连接 + RLock。

    为什么不用每操作新建连接：Windows 上高频 open/close WAL 数据库并发写会间歇
    触发 `attempt to write a readonly database`；工作台写入量很小，单连接串行
    既彻底消除该竞态，也简化事务原子性。
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(
            str(self.path),
            timeout=30.0,
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA journal_mode=WAL").fetchone()
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._conn.close()
            except Exception:
                pass

    @staticmethod
    def _row_to_job(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return dict(row)

    # ── 任务 CRUD ─────────────────────────────────────────────────────────
    def insert_job(self, job: dict[str, Any]) -> dict[str, Any]:
        now = float(job.get("created_at") or time.time())
        record = {
            "id": job["id"],
            "kind": job["kind"],
            "route": job["route"],
            "tool": job["tool"],
            "preset": job.get("preset"),
            "tier": job.get("tier"),
            "submitted_by": job.get("submitted_by") or "anonymous",
            "source_ip_hash": job.get("source_ip_hash"),
            "status": job.get("status") or "queued",
            "stage": job.get("stage") or "queued",
            "cancel_requested": int(job.get("cancel_requested") or 0),
            "request_json": (
                job["request_json"]
                if isinstance(job.get("request_json"), str)
                else json.dumps(job.get("request") or {}, ensure_ascii=False)
            ),
            "job_dir": str(job["job_dir"]),
            "upload_path": job.get("upload_path"),
            "parent_job_id": job.get("parent_job_id"),
            "reuse_of": job.get("reuse_of"),
            "exit_code": job.get("exit_code"),
            "error": job.get("error"),
            "result_summary_json": job.get("result_summary_json"),
            "pid": job.get("pid"),
            "created_at": now,
            "started_at": job.get("started_at"),
            "finished_at": job.get("finished_at"),
            "updated_at": now,
        }
        columns = ", ".join(record.keys())
        placeholders = ", ".join("?" for _ in record)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    f"INSERT INTO jobs ({columns}) VALUES ({placeholders})",
                    tuple(record.values()),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE id = ?", (record["id"],)
            ).fetchone()
            return self._row_to_job(row) or record

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE id = ?", (str(job_id),)
            ).fetchone()
            return self._row_to_job(row)

    def list_jobs(
        self,
        *,
        status: str | None = None,
        submitted_by: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(str(status))
        if submitted_by:
            clauses.append("submitted_by = ?")
            params.append(str(submitted_by))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            total = int(
                self._conn.execute(
                    f"SELECT COUNT(*) AS n FROM jobs{where}", tuple(params)
                ).fetchone()["n"]
            )
            rows = self._conn.execute(
                f"SELECT * FROM jobs{where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                tuple(params) + (int(limit), int(offset)),
            ).fetchall()
            return [self._row_to_job(row) for row in rows if row is not None], total

    def count_by_status(self, status: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE status = ?", (str(status),)
            ).fetchone()
            return int(row["n"])

    def get_running_job(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE status = 'running' ORDER BY started_at ASC, id ASC LIMIT 1"
            ).fetchone()
            return self._row_to_job(row)

    def queue_position(self, job: dict[str, Any] | None) -> int | None:
        if not job or job.get("status") != "queued":
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS n FROM jobs
                WHERE status = 'queued'
                  AND (created_at < ? OR (created_at = ? AND id <= ?))
                """,
                (job["created_at"], job["created_at"], job["id"]),
            ).fetchone()
            return int(row["n"])

    def update_job(self, job_id: str, **fields: Any) -> dict[str, Any] | None:
        updates = {k: v for k, v in fields.items() if k in _UPDATABLE_FIELDS}
        if not updates:
            return self.get_job(job_id)
        updates["updated_at"] = time.time()
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    f"UPDATE jobs SET {assignments} WHERE id = ?",
                    tuple(updates.values()) + (str(job_id),),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE id = ?", (str(job_id),)
            ).fetchone()
            return self._row_to_job(row)

    def claim_next_queued(self) -> dict[str, Any] | None:
        """原子取队首 queued 任务并置为 running/preparing（事件由 worker 统一发）。"""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM jobs WHERE status = 'queued' ORDER BY created_at ASC, id ASC LIMIT 1"
                ).fetchone()
                if row is None:
                    self._conn.commit()
                    return None
                now = time.time()
                job_id = row["id"]
                self._conn.execute(
                    "UPDATE jobs SET status = 'running', stage = 'preparing', started_at = ?, updated_at = ? "
                    "WHERE id = ? AND status = 'queued'",
                    (now, now, job_id),
                )
                self._conn.commit()
                claimed = self._conn.execute(
                    "SELECT * FROM jobs WHERE id = ?", (job_id,)
                ).fetchone()
                return self._row_to_job(claimed)
            except Exception:
                self._conn.rollback()
                raise

    def request_cancel_running(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "UPDATE jobs SET cancel_requested = 1, updated_at = ? WHERE id = ? AND status = 'running'",
                    (time.time(), str(job_id)),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE id = ?", (str(job_id),)
            ).fetchone()
            return self._row_to_job(row)

    def cancel_queued_with_event(
        self, job_id: str, *, error: str = "任务在排队阶段被取消"
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """仅当任务仍为 queued 时原子取消并写 done 事件。返回 (job, event) 或 (None, None)。"""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM jobs WHERE id = ?", (str(job_id),)
                ).fetchone()
                if row is None or row["status"] != "queued":
                    self._conn.commit()
                    return None, None
                now = time.time()
                self._conn.execute(
                    "UPDATE jobs SET status = 'cancelled', stage = 'done', finished_at = ?, updated_at = ?, error = ? "
                    "WHERE id = ? AND status = 'queued'",
                    (now, now, error, str(job_id)),
                )
                event_data = {
                    "status": "cancelled",
                    "stage": "done",
                    "exit_code": None,
                    "error": error,
                    "summary": None,
                }
                cur = self._conn.execute(
                    "INSERT INTO events (job_id, type, data_json, ts) VALUES (?, 'done', ?, ?)",
                    (str(job_id), json.dumps(event_data, ensure_ascii=False), now),
                )
                event_id = int(cur.lastrowid)
                self._conn.commit()
                updated = self._conn.execute(
                    "SELECT * FROM jobs WHERE id = ?", (str(job_id),)
                ).fetchone()
                event = {
                    "id": event_id,
                    "job_id": str(job_id),
                    "type": "done",
                    "data": event_data,
                    "ts": now,
                }
                return self._row_to_job(updated), event
            except Exception:
                self._conn.rollback()
                raise

    def finish_job_with_event(
        self,
        job_id: str,
        *,
        status: str,
        stage: str = "done",
        exit_code: int | None = None,
        error: str | None = None,
        result_summary: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """终态落库 + done 事件（原子）。返回 (job, event)。"""
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"not a terminal status: {status}")
        summary_json = (
            json.dumps(result_summary, ensure_ascii=False)
            if result_summary is not None
            else None
        )
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "UPDATE jobs SET status = ?, stage = ?, exit_code = ?, error = ?, "
                    "result_summary_json = ?, finished_at = ?, updated_at = ? WHERE id = ?",
                    (
                        status,
                        stage,
                        exit_code,
                        error,
                        summary_json,
                        now,
                        now,
                        str(job_id),
                    ),
                )
                event_data = {
                    "status": status,
                    "stage": stage,
                    "exit_code": exit_code,
                    "error": error,
                    "summary": result_summary,
                }
                cur = self._conn.execute(
                    "INSERT INTO events (job_id, type, data_json, ts) VALUES (?, 'done', ?, ?)",
                    (str(job_id), json.dumps(event_data, ensure_ascii=False), now),
                )
                event_id = int(cur.lastrowid)
                self._conn.commit()
                updated = self._conn.execute(
                    "SELECT * FROM jobs WHERE id = ?", (str(job_id),)
                ).fetchone()
                event = {
                    "id": event_id,
                    "job_id": str(job_id),
                    "type": "done",
                    "data": event_data,
                    "ts": now,
                }
                return self._row_to_job(updated), event
            except Exception:
                self._conn.rollback()
                raise

    def recover_interrupted(self) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """启动恢复：残留 running -> interrupted，写 done 事件。不自动重跑。"""
        recovered: list[tuple[dict[str, Any], dict[str, Any]]] = []
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    "SELECT * FROM jobs WHERE status = 'running' ORDER BY created_at ASC"
                ).fetchall()
                now = time.time()
                for row in rows:
                    error = "服务重启导致任务中断（不会自动重跑）"
                    self._conn.execute(
                        "UPDATE jobs SET status = 'interrupted', stage = 'done', finished_at = ?, "
                        "updated_at = ?, error = ? WHERE id = ? AND status = 'running'",
                        (now, now, error, row["id"]),
                    )
                    event_data = {
                        "status": "interrupted",
                        "stage": "done",
                        "exit_code": None,
                        "error": error,
                        "summary": None,
                    }
                    cur = self._conn.execute(
                        "INSERT INTO events (job_id, type, data_json, ts) VALUES (?, 'done', ?, ?)",
                        (row["id"], json.dumps(event_data, ensure_ascii=False), now),
                    )
                    job_dict = dict(row)
                    job_dict.update(
                        status="interrupted",
                        stage="done",
                        error=error,
                        finished_at=now,
                        updated_at=now,
                    )
                    recovered.append(
                        (
                            job_dict,
                            {
                                "id": int(cur.lastrowid),
                                "job_id": row["id"],
                                "type": "done",
                                "data": event_data,
                                "ts": now,
                            },
                        )
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return recovered

    # ── 事件 ──────────────────────────────────────────────────────────────
    def add_event(
        self, job_id: str, event_type: str, data: dict[str, Any], ts: float | None = None
    ) -> dict[str, Any]:
        now = float(ts if ts is not None else time.time())
        payload = json.dumps(data, ensure_ascii=False)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "INSERT INTO events (job_id, type, data_json, ts) VALUES (?, ?, ?, ?)",
                    (str(job_id), str(event_type), payload, now),
                )
                event_id = int(cur.lastrowid)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return {
            "id": event_id,
            "job_id": str(job_id),
            "type": str(event_type),
            "data": data,
            "ts": now,
        }

    def list_events(
        self, job_id: str, *, after_id: int = 0, limit: int = 200
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, job_id, type, data_json, ts FROM events "
                "WHERE job_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
                (str(job_id), int(after_id), int(limit)),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            try:
                data = json.loads(row["data_json"])
            except (TypeError, ValueError):
                data = {}
            result.append(
                {
                    "id": int(row["id"]),
                    "job_id": row["job_id"],
                    "type": row["type"],
                    "data": data,
                    "ts": float(row["ts"]),
                }
            )
        return result

    def max_event_id(self, job_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS n FROM events WHERE job_id = ?",
                (str(job_id),),
            ).fetchone()
            return int(row["n"])

    # ── 用户反馈（赞 / 踩） ─────────────────────────────────────────────────
    @staticmethod
    def _row_to_feedback(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        try:
            tags = json.loads(row["tags_json"] or "[]")
        except (TypeError, ValueError):
            tags = []
        return {
            "verdict": str(row["verdict"]),
            "tags": [str(tag) for tag in tags] if isinstance(tags, list) else [],
            "note": str(row["note"] or ""),
            "updated_at": float(row["updated_at"]),
        }

    def get_feedback(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT job_id, verdict, tags_json, note, created_at, updated_at "
                "FROM job_feedback WHERE job_id = ?",
                (str(job_id),),
            ).fetchone()
            return self._row_to_feedback(row)

    def upsert_feedback(
        self,
        job_id: str,
        *,
        verdict: str,
        tags: list[str] | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        if verdict not in {"up", "down"}:
            raise ValueError(f"not a feedback verdict: {verdict}")
        now = time.time()
        tags_json = json.dumps([str(tag) for tag in (tags or [])], ensure_ascii=False)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "INSERT INTO job_feedback (job_id, verdict, tags_json, note, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(job_id) DO UPDATE SET "
                    "verdict = excluded.verdict, tags_json = excluded.tags_json, "
                    "note = excluded.note, updated_at = excluded.updated_at",
                    (str(job_id), verdict, tags_json, str(note or ""), now, now),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            row = self._conn.execute(
                "SELECT job_id, verdict, tags_json, note, created_at, updated_at "
                "FROM job_feedback WHERE job_id = ?",
                (str(job_id),),
            ).fetchone()
            return self._row_to_feedback(row) or {
                "verdict": verdict,
                "tags": [str(tag) for tag in (tags or [])],
                "note": str(note or ""),
                "updated_at": now,
            }

    def list_feedback(self, *, limit: int = 100) -> tuple[list[dict[str, Any]], int]:
        with self._lock:
            total = int(
                self._conn.execute("SELECT COUNT(*) AS n FROM job_feedback").fetchone()["n"]
            )
            rows = self._conn.execute(
                "SELECT f.job_id, f.verdict, f.tags_json, f.note, f.created_at, f.updated_at, "
                "j.route, j.tool, j.preset, j.tier, j.submitted_by, j.kind, j.status "
                "FROM job_feedback f LEFT JOIN jobs j ON j.id = f.job_id "
                "ORDER BY f.updated_at DESC, f.job_id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            record = self._row_to_feedback(row) or {}
            items.append(
                {
                    "job_id": str(row["job_id"]),
                    "verdict": record.get("verdict"),
                    "tags": record.get("tags") or [],
                    "note": record.get("note") or "",
                    "created_at": float(row["created_at"]),
                    "updated_at": record.get("updated_at"),
                    "route": row["route"],
                    "tool": row["tool"],
                    "preset": row["preset"],
                    "tier": row["tier"],
                    "submitted_by": row["submitted_by"],
                    "kind": row["kind"],
                    "status": row["status"],
                }
            )
        return items, total
