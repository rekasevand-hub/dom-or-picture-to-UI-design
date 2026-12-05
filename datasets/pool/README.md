# datasets/pool —— 原始业务分类攒图目录

把截图按业务分类丢进子目录即可，**子目录名就是 `category`**（例如
`01_admin_form_table/`、`02_data_table/` … `08_marketing_hero/`）。
不要求分类名统一，`scripts/dataset_audit.py` 会把目录名原样记进 `index.json`。

```
datasets/pool/
  01_admin_form_table/  *.png|jpg
  02_data_table/        *.png|jpg
  ...                   按你攒图时的习惯建目录
```

## 三条规则

1. **只加不改**：新图丢进来跑一次 `dataset_audit.py` 就入库；
   已有图**不要**改名、不要原地覆盖 —— 归属是按 `image_sha256` 锁的，
   换一张字节不同的同尺寸图会被当成"新样本"。
2. **归属永久锁定**：首次入库时按 `sha256` 算 `dev`(80%) / `blind`(20%)，
   之后只追加、不重算。这样 500 张分十批加进来，前面 50 张不会换边。
3. **异常进 quarantine**：读不出来、尺寸为 0 的会记进 `index.json.quarantine`，
   不会污染 `dev/blind` 统计。

## 不要放这里的东西

- 七页冻结红线与 OOD 三页：它们是**硬锚点**，由 `samples/` + `regression.json`
  清单管，不进 `dev/blind` 随机分桶。
- 产物目录（`output/…`）：那是"跑出来的稿"，不是"待跑的图"。

跑一次体检：

```bash
python scripts/dataset_audit.py --source-dir datasets/pool --with-style --out output/audit.json
```
