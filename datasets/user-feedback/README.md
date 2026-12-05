# datasets/user-feedback —— 负反馈钩子（只读，无 UI）

`feedback.jsonl` 一行一条 JSON，人工追加即可：

```json
{"sha256": "…", "verdict": "down", "tags": ["logo"], "note": "右上角图标串位", "profile_id": "default", "ts": "2026-12-05T10:00:00+08:00"}
```

- `sha256`（必填）：原图字节的 sha256，与 `datasets/index.json` 的键一致。
- `verdict`（必填）：`up` / `down`。其它值忽略。
- 其余字段全部可选、不参与计算。

## 它影响什么

`src/tuning/feedback.py` 把它读成 `{sha256: 权重}`：`down` → **1.5**，`up` → **0.5**，
无反馈 → 1.0。离线寻优（`scripts/tune_replay.py --feedback …`）按这个权重做加权均值，
**不改任何门槛、不进门禁**。同一 sha 有多条时取最后一条（人的判断会变）。

## 它不影响什么

- 不做 UI，不做后端接口，不写回产物目录。
- 不改 `default` 档案行为：不传 `--feedback` 时权重一律 1.0。
