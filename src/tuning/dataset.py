# -*- coding: utf-8 -*-
"""分层数据集：`dev` / `blind` 确定性分桶 + 硬锚点回归集（零 Token）。

铁律只有一条：**一个 sha256 的归属，第一次入库时定下，永久不再变**。
500 张图分十批攒进来时，前面 50 张不能因为后来者而换边 —— 否则 Blind Holdout
就不是盲测，而是"事后挑出来的留出集"，所有寻优结论都会虚高。

`split` 用哈希取模而不是随机：同一张图在任何机器、任何时间都算出同一个桶，
连 `random.seed` 都不用存。80/20 是刻意偏斜的 —— 500 张里留 100 张盲测够用，
剩下 400 张全给搜索，样本效率最高。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

DATASET_SCHEMA_VERSION = "tuning-dataset/1.0"

#: `sha256` 取模分母。`slot == 0` 进 blind（20%），其余进 dev。
SPLIT_MODULUS = 5
#: 两类风格桶：结构化页（表单/表格/后台）与富媒体页（门户/图标场/照片墙）。
STYLE_BUCKETS = ("structured", "media")

#: 七页冻结红线：硬锚点，**不参与** dev/blind 随机分桶。
REGRESSION_REDLINE = (
    "AtomGit",
    "FluxWeaver",
    "inventory",
    "inventory2",
    "marketplace",
    "review",
    "wecom-modal",
)
#: 陌生页 OOD 三页（v2.2/v2.3 的验收靶子）。
REGRESSION_OOD = ("p4", "p5", "p6")

_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")
#: 扫描时忽略的东西：模型权重、隐藏目录、报告产物。
_SKIP_PREFIXES = (".", "_", "__")


def image_sha256(path: str | Path) -> str:
    """按字节算 sha256（与 `sample_sources` 的口径一致）。"""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def split_for(sha256: str) -> str:
    """确定性分桶：同一 sha 永远同一个桶。"""
    digest = str(sha256 or "").strip().lower()
    if len(digest) < 8:
        return "dev"
    slot = int(digest[:8], 16) % SPLIT_MODULUS
    return "blind" if slot == 0 else "dev"


@dataclass(frozen=True)
class ScanEntry:
    """扫描到的一张图（还没入库）。"""

    sha256: str
    path: str
    category: str
    width: int
    height: int
    size_bytes: int


def iter_images(source_dir: str | Path) -> Iterable[Path]:
    """递归列出图片（跳过隐藏目录与 `_` 前缀的中间产物）。"""
    root = Path(source_dir)
    if not root.is_dir():
        return
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in _IMAGE_SUFFIXES:
            continue
        if any(part.startswith(_SKIP_PREFIXES) for part in path.relative_to(root).parts[:-1]):
            continue
        yield path


def scan_source(source_dir: str | Path) -> list[ScanEntry]:
    """把目录扫成条目。`category` 取图片上一级目录名（原始业务分类）。"""
    from src.app.utils.unicode_image import imread_unicode  # 惰性：dataset_audit 之外不依赖 cv2

    root = Path(source_dir)
    entries: list[ScanEntry] = []
    for path in iter_images(root):
        try:
            relative = path.relative_to(root)
        except ValueError:  # pragma: no cover - rglob 的结果一定在 root 下
            continue
        category = relative.parts[0] if len(relative.parts) > 1 else "_root"
        image = imread_unicode(path)
        if image is None:
            entries.append(ScanEntry("", str(path), category, 0, 0, path.stat().st_size))
            continue
        height, width = image.shape[:2]
        entries.append(
            ScanEntry(
                image_sha256(path),
                str(path),
                category,
                int(width),
                int(height),
                path.stat().st_size,
            )
        )
    return entries


@dataclass
class DatasetIndex:
    """`index.json` 的读写封装。**只追加、不重算**。"""

    path: Path
    entries: dict[str, dict[str, Any]]
    quarantine: dict[str, dict[str, Any]]

    @classmethod
    def load(cls, path: str | Path) -> "DatasetIndex":
        target = Path(path)
        if not target.is_file():
            return cls(target, {}, {})
        data = json.loads(target.read_text(encoding="utf-8")) or {}
        return cls(
            target,
            dict(data.get("entries") or {}),
            dict(data.get("quarantine") or {}),
        )

    def save(self) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": DATASET_SCHEMA_VERSION,
            "entries": self.entries,
            "quarantine": self.quarantine,
        }
        self.path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return self.path

    # ── 入库（幂等）──────────────────────────────────────────────────
    def add(self, entry: ScanEntry, *, style_bucket: str | None = None) -> str:
        """登记一张图，返回 `added | kept | quarantined`。

        **`kept` 分支一个字段都不改** —— 那是"老样本归属永久锁定"的实现本身。
        """
        if not entry.sha256:
            self.quarantine[entry.path] = {"reason": "unreadable", "category": entry.category}
            return "quarantined"
        if entry.width <= 0 or entry.height <= 0:
            self.quarantine[entry.path] = {"reason": "bad-size", "category": entry.category}
            return "quarantined"
        if entry.sha256 in self.entries:
            return "kept"
        record: dict[str, Any] = {
            "path": entry.path,
            "category": entry.category,
            "width": entry.width,
            "height": entry.height,
            "size_bytes": entry.size_bytes,
            "split": split_for(entry.sha256),
        }
        if style_bucket:
            record["style_bucket"] = style_bucket
        self.entries[entry.sha256] = record
        return "added"

    def sync(
        self,
        source_dir: str | Path,
        *,
        style_of=None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """扫描目录并增量入库；`style_of(path)` 可选，用来补 `style_bucket`。"""
        entries = scan_source(source_dir)
        stats = {"scanned": len(entries), "added": 0, "kept": 0, "quarantined": 0}
        for entry in entries:
            style = style_of(entry.path) if style_of else None
            outcome = self.add(entry, style_bucket=style)
            stats[outcome] = stats.get(outcome, 0) + 1
        if not dry_run:
            self.save()
        return stats

    # ── 查询 ─────────────────────────────────────────────────────────
    def by_split(self, split: str) -> list[tuple[str, dict[str, Any]]]:
        return [(sha, rec) for sha, rec in sorted(self.entries.items()) if rec.get("split") == split]

    def by_category(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for rec in self.entries.values():
            key = str(rec.get("category") or "?")
            counts[key] = counts.get(key, 0) + 1
        return dict(sorted(counts.items()))

    def by_style(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for rec in self.entries.values():
            key = str(rec.get("style_bucket") or "unknown")
            counts[key] = counts.get(key, 0) + 1
        return dict(sorted(counts.items()))

    def summary(self) -> dict[str, Any]:
        dev, blind = self.by_split("dev"), self.by_split("blind")
        return {
            "schema_version": DATASET_SCHEMA_VERSION,
            "total": len(self.entries),
            "dev": len(dev),
            "blind": len(blind),
            "quarantined": len(self.quarantine),
            "by_category": self.by_category(),
            "by_style": self.by_style(),
        }


def resolve_regression(samples_root: str | Path = "samples") -> dict[str, dict[str, str | None]]:
    """硬锚点集的解析清单。

    `regression-redline` 的七页原图随仓库走（`samples/image_screenshots` 优先，
    回退 `samples/base`）；`regression-ood` 三页是外部截图，解析不到就如实标 None
    —— 审计报告要能看出"这页这次没跑"，而不是假装它通过了。
    """
    root = Path(samples_root)
    corpora = (root / "image_screenshots", root / "base", root / "holdout")
    sets: dict[str, dict[str, str | None]] = {"regression-redline": {}, "regression-ood": {}}
    for tag in REGRESSION_REDLINE:
        found = None
        for folder in corpora:
            for suffix in _IMAGE_SUFFIXES:
                candidate = folder / f"{tag}{suffix}"
                if candidate.is_file():
                    found = str(candidate)
                    break
            if found:
                break
        sets["regression-redline"][tag] = found
    for tag in REGRESSION_OOD:
        found = None
        for folder in corpora:
            for suffix in _IMAGE_SUFFIXES:
                candidate = folder / f"{tag}{suffix}"
                if candidate.is_file():
                    found = str(candidate)
                    break
            if found:
                break
        sets["regression-ood"][tag] = found
    return sets


def bucket_report(index: DatasetIndex, samples_root: str | Path = "samples") -> dict[str, Any]:
    """给审计 CLI 用的一份合并报表。"""
    return {
        "index": index.summary(),
        "regression": resolve_regression(samples_root),
        "buckets": {
            "dev": [rec.get("path") for _sha, rec in index.by_split("dev")],
            "blind": [rec.get("path") for _sha, rec in index.by_split("blind")],
        },
    }


__all__ = [
    "DATASET_SCHEMA_VERSION",
    "REGRESSION_OOD",
    "REGRESSION_REDLINE",
    "SPLIT_MODULUS",
    "STYLE_BUCKETS",
    "DatasetIndex",
    "ScanEntry",
    "bucket_report",
    "image_sha256",
    "iter_images",
    "resolve_regression",
    "scan_source",
    "split_for",
]
