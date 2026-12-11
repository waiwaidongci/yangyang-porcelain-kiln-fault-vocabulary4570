# 瓷器窑烧缺陷词表

北窑工坊的质量值班员收到托盘上的俗称及烧成记录，要找到相应的缺陷分类和复核动作。同一个俗称跨升温、保温或冷却时可能指不同现象，早晚班也会把两条温区口径拼接。词表编辑需要定位冲突落在哪段温区和气氛下，现场人员可查询修订前后发生的变化。

`stage-kiln-fault-sheet` 接收限定气氛、阶段、半开温区及出处的改写规则。`resolve-kiln-fault` 可按词、温标、阶段和气氛读取候选。`check-firing-clause-overlaps` 从已发布索引切分温区并检测同段内不同分类或复核动作。`preview-firing-contexts` 展示给定温度在不同气氛和阶段的候选，不改变线上状态。

新库运行 `python3 -m service demo`。词表把保温段的 `white pepper` 同时报为两种缺陷，位置为 1020 至 1100 ℃。修订限缩后，预览与正式报告均不再有重叠，原调阅单可重新核对。`fixtures/north-kiln-reference.json` 可按原编号重导。

## 边界与退化

- 摄氏与华氏输入按精确比例换算。
- 生效温区包含下界，排除上界。
- 倒置与空温区在导入阶段隔离。
- 无阶段时可返回不同阶段候选，等值温度不自动合并解释。
- 通用气氛规则会与对应的指定气氛规则比较。
- 相同缺陷配了相互竞争的复核动作时仍报告冲突。
- 规范化保留多词边界，防止使用子字符串命中。
- 预览只依据可接纳的来源修订，过期修订不清除已有问题。
- 同一俗称、阶段、实际气氛下，相连温区的候选缺陷/动作集合相同时，分写换行只算一个冲突段；交界点候选真有变化时分段保留。
- 华氏等值温度按精确分数换算，查词与查样盘领到同一动作；查词 P95（四班组各 20 次）不超过 80 ms。

## 1060 ℃ 分写修复与修订单结案

北窑把“白胡椒点”（`white pepper`）的保温词条在 1060 ℃ 分写成两行，两侧缺陷与复核动作不变，旧核查把 [1020,1060) 与 [1060,1100) 报成两段。修复后 `check-firing-clause-overlaps` 合并签名相同的相邻冲突单元格为一段（`location` 取段首 `white pepper/soak/oxidation/1020`，`until_c=1100`，`ids` 汇总，附 `cell_count`）；候选在交界变化时仍为两段。

结案需要现场可直接照用的词表。出处卡是来源行的 `reference`（如 `North kiln slab 31`，亦接受显式 `card` 字段）：一张卡的几行同进同退，只能整卡选，卡上没有的动作不能补写；选中卡集经同一冲突诊断校验，生效后每个温点至多一种缺陷和动作。`plan-repair-closure` 枚举可行卡集，按 `俗称/阶段/实际气氛` 分别以区间并集计覆盖温宽（同一处只计一次，输出 `coverage_by_context` 与带段的 `coverage`），并按已领调阅单计算原动作失效的盘。选择遵循占优规则：少叫回盘而不损失温宽、或多覆盖温区而不增加叫回，必取更优组；两目标真正冲突时由服务按“覆盖宽优先、叫回少次之、卡数与卡名兜底”的确定规则选定，候选与 Pareto 前沿一并回读。

样盘凭调阅单领出：`retrieve-sample-tray` 冻结领盘温度（原标签/单位与换算摄氏度）、代次、结局和已接动作，`read-retrieval-order` 按原单号永久回读，同号同内容重试幂等。结案事务以单调序号设栅栏，以结案生效前实际领出的盘为准。原动作仍适用的盘照旧交回（`return-sample-tray`）；失去原动作的盘须有对应返查单，`create-return-review-order`（别名 `recall-tray`）按调阅单幂等开单，重试不重复叫回同一盘；缺单时 `close-repair-order`/无 `report` 的 `resolve-repair-case` 返回 409 `return_review_required` 并回滚结案。补单后结案，`read-repair-closure` 回读留下的覆盖摄氏度、要回来的盘和返查单。完整流程见 `fixtures/north-kiln-closure.json`（`python3 -m service demo --scenario fixtures/north-kiln-closure.json`），回归见 `tests/test_north_kiln_closure.py`。
