"""事件落盘（SQLite + events.jsonl）与 SSE 格式化。"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from .db import WorkbenchDB

_EVENT_FILE_LOCK = threading.Lock()

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
}


def _append_jsonl(job_dir: Path, event: dict[str, Any]) -> None:
    job_dir.mkdir(parents=True, exist_ok=True)
    line = json.dumps(
        {
            "id": event["id"],
            "type": event["type"],
            "ts": event["ts"],
            "data": event["data"],
        },
        ensure_ascii=False,
    )
    with _EVENT_FILE_LOCK:
        with (Path(job_dir) / "events.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")


class EventLog:
    """所有事件统一写 DB（供 SSE 断点重放）并追加到任务目录 events.jsonl。"""

    def __init__(self, db: WorkbenchDB) -> None:
        self.db = db

    def emit(self, job: dict[str, Any], event_type: str, data: dict[str, Any]) -> dict[str, Any]:
        event = self.db.add_event(job["id"], event_type, data, ts=time.time())
        try:
            _append_jsonl(Path(job["job_dir"]), event)
        except OSError:
            pass
        return event

    def finish(
        self,
        job_id: str,
        *,
        job_dir: str | Path | None = None,
        status: str,
        stage: str = "done",
        exit_code: int | None = None,
        error: str | None = None,
        result_summary: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        job, event = self.db.finish_job_with_event(
            job_id,
            status=status,
            stage=stage,
            exit_code=exit_code,
            error=error,
            result_summary=result_summary,
        )
        if event is not None:
            resolved_dir = job_dir or (job or {}).get("job_dir")
            if resolved_dir:
                try:
                    _append_jsonl(Path(resolved_dir), event)
                except OSError:
                    pass
        return job, event

    def cancel_queued(self, job_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        job, event = self.db.cancel_queued_with_event(job_id)
        if event is not None and job is not None:
            try:
                _append_jsonl(Path(job["job_dir"]), event)
            except OSError:
                pass
        return job, event

    def recover_interrupted(self) -> list[dict[str, Any]]:
        recovered = self.db.recover_interrupted()
        for job, event in recovered:
            try:
                _append_jsonl(Path(job["job_dir"]), event)
            except OSError:
                pass
        return [job for job, _ in recovered]


def format_sse(event: dict[str, Any]) -> str:
    payload = json.dumps(event.get("data") or {}, ensure_ascii=False, separators=(",", ":"))
    return f"id: {event['id']}\nevent: {event['type']}\ndata: {payload}\n\n"


def parse_last_event_id(value: Any) -> int:
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return 0
    return max(0, parsed)
