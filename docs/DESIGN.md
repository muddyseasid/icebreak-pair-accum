# 系统架构设计 (`DESIGN.md`)

## 1. 业务背景与数值挑战

极地科考破冰补给船期拼配任务需要把多条冰区航段、多艘破冰护航船与科考补给船的实时海冰遥测数据聚合为统一的编队排序得分，并基于候选批持续更新排序特征权重。实际调度链路中存在以下典型数值与一致性风险：

1. **批切分与分片顺序漂移**：同一批船期候选在不同调度节点上可能以逐条流式、小微批、全量合批、乱序到达或按航道多路分片方式进入计算，普通浮点左折叠会因结合律失效导致均值、方差与排序权重出现分叉。
2. **高基线冰厚阻力灾难性抵消**：深海极区连续冰脊阻力观测值常带有 `1e9` 量级背景偏置而有效变化仅在 `1e-3 ~ 1e1` 区间，直接平方求差会产生严重有效数字丢失甚至负方差。
3. **空航段与封冻填充污染**：封冻禁航航段、零可用舱位船期或微批对齐填充位若参与均值、方差、指数权重或梯度分母统计，会拉偏正常航段排序。
4. **极端浮冰风险分溢出与下溢**：强风压冰槽或冰坝告警会产生绝对值超过 `1000` 的原始排序 logits，直接指数运算会触发浮点溢出或全零下溢。
5. **未来遥测穿越**：晚于当前裁决水位的未来冰情观测若混入历史批次统计，会破坏排序训练与回放的因果边界。
6. **并发改版、重复投递与换版脏累积**：规则库并发更新、网络重试导致批次重复计入、迟到分片需要撤回，以及规则回滚后旧版本残余微批梯度混入新版本，都会破坏检查点可追溯性。

## 2. 模块边界与 DAG 依赖图

系统由 `src/icebreak_pair_accum/` 下 8 个物理独立子包与顶层编排层构成，严格遵守单向有向无环图（DAG）：

```text
packice_leg_intake (Level 0)           polar_epoch_store (Level 0)
        |                                          |
        +-------------------+                      |
        |                   |                      |
        v                   v                      |
hull_escort_align     floe_drift_arbiter           |
    (Level 1)             (Level 1)                 |
        |                   |                      |
        +---------+---------+                      |
                  |                                |
                  v                                |
          convoy_rank_merge (Level 2)              |
                  |                                |
                  +----------------+---------------+
                                   |
                                   v
                          cargo_weight_step (Level 3)
                                   |
                                   v
                         convoy_order_bench (Level 4)

escort_rank (read-only projection, consumes packice_leg_intake +
             floe_drift_arbiter verdicts + active PolarEpochRule;
             ranking snapshots persist via polar_epoch_store)
```

顶层 `workflow.py` 串联运行期 6 个业务子包，并将 `polar_epoch_store` 中当前生效的 `PolarEpochRule` 显式下发至 `packice_leg_intake`、`hull_escort_align`、`floe_drift_arbiter` 与 `cargo_weight_step` 四个下游模块，确保规则切换或回滚在全链路同步生效。

## 3. 核心算法与状态一致性设计

### 3.1 规范排序与因果水位过滤 (`packice_leg_intake`)
- 候选航段按规范主键 `(voyage_id, leg_seq, vessel_id)` 确定性排序。
- 严格拦截 `observed_ts > watermark_ts` 的超前观测，仅记入水位拦截计数，不进入任何下游统计。
- 对封冻禁航、可用舱位非正、负阻力哨兵及显式填充标记统一打上 `is_masked=True` 掩码，确保其在后续模块中零贡献。

### 3.2 锚点平移中心化与退化保护 (`hull_escort_align`)
- 以规则下发的 `baseline_resistance_kpa`（或桶内首个有效样本规范锚点）作为平移原点计算偏移量 `d = x - anchor`，再通过平行轴定理精确换算至组内均值与二阶中心矩，避免大基线平方相减导致的精度崩塌。
- 对空桶或全掩码桶直接返回零状态；对零方差常量桶将标准化结果安全归零，避免除零或 `NaN`。

### 3.3 规范键成对补偿折叠与定标累加 (`convoy_rank_merge`)
- 每个有效航段贡献先映射为规范键有序项，通过误差补偿二元求和二叉树执行成对折叠，并在 `ShardAccumulator` 内维护基于固定锚点与定标高精度整数（`10^12` 尺度）的一阶、二阶及梯度累加槽位。
- 由于定标整数加法同时满足精确结合律与交换律，逐条、微批、合批、乱序与任意分片合并均得到完全一致的统计矩与梯度和；同时支持对迟到船期贡献执行精确减法撤回。
- 累加器仅按航道桶维护常数级状态，整体流式处理内存严格保持 O(N) 线性增长，不保留二次方历史缓存。

### 3.4 最大值平移权重与离群隔离 (`floe_drift_arbiter`)
- 先过滤掩码航段、非有限值以及漂移压力超过 `max_drift_kpa` 的离群航段，强制其排序权重为 `0.0`。
- 对剩余有效航段减去组内最大原始得分并按温度缩放，屏蔽低于 `-700.0` 的下溢项后进行成对补偿求和归一，确保极端量级下无溢出、无下溢且有效权重和恒为 `1.0`。

### 3.5 微批梯度累积与版本隔离 (`cargo_weight_step`)
- 微批提交仅把规范归约后的梯度和与有效计数累加至当前绑定 `epoch_id` 的待提交槽位；执行 `flush_step` 时基于总有效样本数求均、做 L2 范数限幅并按衰减学习率更新四维排序权重。
- 任意跨版本微批写入都会触发 `VersionGuardError`；当规则切换或回滚发生时，旧版本尚未刷盘的待提交累积器会被原子清空隔离。

### 3.6 SQLite WAL 事务与检查点 (`polar_epoch_store`)
- 开启 `PRAGMA journal_mode=WAL` 与 `busy_timeout`，所有写入操作包裹在 `BEGIN IMMEDIATE` 事务内。
- 规则发布与检查点保存均执行 `expected_version` / `expected_revision` 乐观锁比对，冲突时抛出 `VersionConflictError`。
- 批次提交以 `batch_key` 作为唯一幂等键，重复重放不重复记账；支持幂等撤回与原子回滚至历史规则版本。
- `escort_rankings` 表以 `batch_key` 为主键不可变保存护航名次 JSON 与 `ranking_digest`；重放只读取原快照，保证“重放不得二次改榜”，文件库重启后仍可原样取回。

### 3.7 改道感知护航名次投影 (`escort_rank`)
- 名次层是 intake/arbiter 之上的**纯函数只读投影**：输入仅为规范排序后的 `FilteredLegBatch`、逐航段 `FloeWeightDecision` 与生效 `PolarEpochRule`，不读取也不修改权重、累加器或检查点，因此“其余排序与统计不变”由构造保证，五态数值 parity 不受影响。
- 层级裁决严格复用既有阈值语义：禁航上限 `max_drift_kpa`（arbiter 对 `floe_drift_kpa > max_drift_kpa` 判 `extreme_floe_pressure` 隔离）与警戒线 `max_drift_kpa * drift_warn_ratio`（默认 0.85，arbiter 对合格航段置 `reroute_recommended`）。越限航段入 `exited` 退出船期；警戒区合格航段入 `alternative` 并整体置于 `primary` 之后降级为备选；掩码航段入 `blocked`。
- 层内排序使用既有 `raw_rank_logit` 降序加规范键升序的全序键，浮点极端值已在 arbiter 侧保证有限；名次分配、层级计数、航道处置与中文指令均无随机数、无时钟、无外部状态，故逐条/微批/乱序/分片/重启重算得到同一 `ranking_digest`。分片路径通过 `plan_pairs` 重规范合并逐块裁决，结构签名与全量投影一致（块内走廊 softmax `group_weight` 属辅助统计，不进入名次摘要）。
- `EscortDisposition` 以数据驱动方式在“主榜护航 / 受控绕航保供（提示冰困风险与护航预案）/ 越限航道封航（提示极昼补给延误并启动应急）”之间给出明确处置，避免系统把临界航道排在主榜前列而迫使船队硬闯或整线封航。

## 4. Phase-2 演进预留

1. **动态混合微批拼装对齐**：在 `packice_leg_intake` 与 `convoy_rank_merge` 之间预留 `bucket_packing_hint` 扩展字段，后续可支持多航道动态变长拼批与异构填充对齐。
2. **双版本影子回滚隔离**：`polar_epoch_store` 的 `polar_epochs` 表已保留 `mode` 与 `parent_epoch_id` 字段，后续可接入主备双版本并行影子打分与独立累积器隔离评估。
3. **自适应离群分片降权与增量对账快照**：`floe_drift_arbiter` 与 `escort_checkpoints` 已预留 `corridor_digest` 与漂移审计统计结构，后续可扩展连续滑窗分片可信度降权与增量摘要对账。
