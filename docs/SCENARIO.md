# 受烧成阶段和窑温带约束的瓷釉缺陷工单短词的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`check-firing-clause-overlaps` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-kiln-fault-sheet` | `accepted`、`rejected` |
| 2 | `source-rejections` | `rejected` |
| 3 | `publish-kiln-vocabulary` | `generation`、`applied` |
| 4 | `resolve-kiln-fault` | `outcome`、`scope`、`generation` |
| 5 | `check-firing-clause-overlaps` | `status`、`violations`、`generation` |
| 6 | `record-kiln-rewrite` | `outcome` |
| 7 | `open-repair-case` | `created` |
| 8 | `resolve-repair-case` | HTTP 409 |
| 9 | `stage-kiln-fault-sheet` | `accepted`、`rejected` |
| 10 | `preview-source-correction` | `cleared_locations` |
| 11 | `publish-kiln-vocabulary` | `generation`、`applied` |
| 12 | `check-firing-clause-overlaps` | `status`、`violations`、`generation` |
| 13 | `resolve-kiln-fault` | `outcome`、`scope`、`generation` |
| 14 | `replay-reading-trace` | `changed`、`outcome` |
| 15 | `resolve-repair-case` | `status`、`report` |
| 16 | `review-reading-trace` | `review_sequence` |

## 1060 ℃ 分写与出处卡结案

`fixtures/north-kiln-closure.json` 是独立的 22 步端到端场景，覆盖：1060 ℃ 分写后冲突仍为一段（`check-firing-clause-overlaps` 的 `violations=1`，段为 `white pepper/soak/oxidation/1020`–`1100`）、华氏等值查询、调阅单冻结领盘动作、`plan-repair-closure` 的卡集选择与覆盖/叫回回读、缺返查单时 `close-repair-order` 返回 409、返查单幂等开具、结案回读与单号回查。运行：

```sh
python3 -m service --db state/north-closure.sqlite3 demo --scenario fixtures/north-kiln-closure.json
```

对应回归见 `tests/test_north_kiln_closure.py`。
