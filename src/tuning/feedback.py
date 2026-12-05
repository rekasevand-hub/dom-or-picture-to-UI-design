# -*- coding: utf-8 -*-
"""负反馈读取钩子：`feedback.jsonl` → 每张图的权重。

只做三件事：读、解析、加权。没有 UI、没有接口、没有写回 —— 这个文件由人手写、
外部脚本追加，或者将来接一个极简收集器，都不影响这里。

协议（一行一条 JSON）：

```json
{"sha256": "…", "verdict": "up" | "down", "tags": ["logo"], "note": "…",
 "profile_id": "default", "ts": "2026-12-05T10:00:00+08:00"}
```

`verdict` 之外的字段全部可选且不参与计算。同一 sha 有多条时**取最后一条**
（人的判断会变，最新的一条才算数）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Mapping

#: 默认位置（与数据集同根，便于整包拷贝）。
DEFAULT_FEEDBACK_PATH = Path("datasets") / "user-feedback" / "feedback.jsonl"

#: 踩过的样本在寻优目标里加权，赞过的降权。刻意不对称：漏掉一个"确实更差"的
#: 样本，代价远高于少用一个"看起来更好"的样本。
DOWN_WEIGHT = 1.5
UP_WEIGHT = 0.5
NEUTRAL_WEIGHT = 1.0


def read_feedback(path: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """读成 `{sha256: 最后一条记录}`；文件不存在返回空 dict（绝不抛错）。"""
    target = Path(path) if path is not None else DEFAULT_FEEDBACK_PATH
    if not target.is_file():
        return {}
    latest: dict[str, dict[str, Any]] = {}
    for line in target.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        try:
            item = json.loads(raw)
        except ValueError:
            continue  # 手工维护的文件，坏行跳过比整份作废合理
        if not isinstance(item, Mapping):
            continue
        sha = str(item.get("sha256") or "").strip().lower()
        verdict = str(item.get("verdict") or "").strip().lower()
        if not sha or verdict not in {"up", "down"}:
            continue
        latest[sha] = {
            "sha256": sha,
            "verdict": verdict,
            "tags": [str(tag) for tag in (item.get("tags") or [])],
            "note": str(item.get("note") or ""),
            "profile_id": str(item.get("profile_id") or ""),
            "ts": str(item.get("ts") or ""),
        }
    return latest


def sample_weights(
    shas: Iterable[str] | None = None,
    *,
    path: str | Path | None = None,
    feedback: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, float]:
    """`{sha256: 权重}`。没给 `shas` 时返回全部有反馈的样本。"""
    table = dict(feedback) if feedback is not None else read_feedback(path)
    keys = [str(sha).strip().lower() for sha in (shas or table.keys())]
    weights: dict[str, float] = {}
    for sha in keys:
        record = table.get(sha)
        verdict = str((record or {}).get("verdict") or "").strip().lower()
        if verdict == "down":
            weights[sha] = DOWN_WEIGHT
        elif verdict == "up":
            weights[sha] = UP_WEIGHT
        else:
            weights[sha] = NEUTRAL_WEIGHT
    return weights


def weights_by_sample(
    samples: Iterable[tuple[str, Any]] | None = None,
    *,
    path: str | Path | None = None,
) -> dict[str, float]:
    """给 `objective` 用的便捷入口：`[(sha, payload), …]` → `{sha: weight}`。

    `samples` 只用来限定范围，payload 本身不参与权重计算。
    """
    if samples is None:
        return sample_weights(path=path)
    return sample_weights([sha for sha, _payload in samples], path=path)


def upvote_shas(path: str | Path | None = None) -> set[str]:
    table = read_feedback(path)
    return {sha for sha, record in table.items() if record.get("verdict") == "up"}


def downvote_shas(path: str | Path | None = None) -> set[str]:
    table = read_feedback(path)
    return {sha for sha, record in table.items() if record.get("verdict") == "down"}


__all__ = [
    "DEFAULT_FEEDBACK_PATH",
    "DOWN_WEIGHT",
    "NEUTRAL_WEIGHT",
    "UP_WEIGHT",
    "downvote_shas",
    "read_feedback",
    "sample_weights",
    "upvote_shas",
    "weights_by_sample",
]
