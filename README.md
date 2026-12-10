> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 极地科考破冰补给船期拼配微批梯度累积与批不变服务 (`icebreak_pair_accum`)

面向极地科考破冰护航与补给船期拼配排序场景的纯 Python 3.11 标准库后端工程。系统围绕多护航编队候选船期的接入过滤、高基线冰厚阻力中心化归一、五态批不变分片归约、浮冰漂移异常隔离、微批梯度累积、**改道感知的可执行护航名次分层（主榜/备选/退出）与封航—绕航处置说明**，以及 SQLite WAL 冰级规则版本持久化，确保逐条流式、微批、合批、乱序与多分片执行结果保持数值一致，且同一批次的护航名次在任何执行/重放/重启路径下完全一致。

## 本地运行与测试

项目仅使用 Python 3.11 标准库，无需安装任何第三方依赖，可直接运行单元测试与命令行工具：

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
pytest -q
```

常用 CLI 子命令：

```bash
# 运行极地科考船期拼配演示流程，输出结构化 JSON 诊断摘要
PYTHONPATH=src python3 -m icebreak_pair_accum.cli demo

# 运行吞吐、P95 延迟与 tracemalloc 线性内存基准测试
PYTHONPATH=src python3 -m icebreak_pair_accum.cli bench --items 600 --batches 6

# 运行五态批不变对拍与并发版本冲突、迟到船期撤回、回滚隔离演练
PYTHONPATH=src python3 -m icebreak_pair_accum.cli fault-replay

# 输出改道感知的可执行护航名次与封航/绕航处置（mixed/detour/closure/clear 场景）
PYTHONPATH=src python3 -m icebreak_pair_accum.cli rank --scenario mixed

# 启动内置 HTTP API 服务
PYTHONPATH=src python3 -m icebreak_pair_accum.cli serve --host 127.0.0.1 --port 8000
```

## 护航名次与改道处置契约（`escort_rank`）

批次提交后，响应中的 `escort_ranking`（别名 `ranking` / `escort_rank`）给出可直接执行的护航名次。名次是接入与浮冰裁决结果之上的**纯确定性只读投影**，不回写归一化、归约或梯度统计，因此既有排序信号与全部统计保持不变：

- **主榜 `primary`**：`floe_drift_kpa < max_drift_kpa * drift_warn_ratio`（默认警戒线 = 禁航上限 × 0.85）的有效航段，按既有 `raw_rank_logit` 降序、规范键 `(voyage_id, leg_seq, vessel_id)` 升序给出全局 `rank`（从 1 开始），可立即编入护航序列。
- **备选 `alternative`（改道航段降为备选）**：漂移触及警戒线但未越过禁航上限（`warn ≤ drift ≤ max_drift_kpa`，含边界）且仍合格的航段，整体排在**全部主榜航段之后**，层内仍按同一排序键排序，赋予 `tier_rank` 与延续的全局 `rank`；条目带 `standby_detour` 动作与中文启用条件。
- **退出 `exited`（越过禁航上限退出船期）**：`floe_drift_kpa > max_drift_kpa`（及其他被浮冰裁决隔离的航段）不进入可执行名次，`rank=null`，原因码 `floe_drift_over_ban_limit`，动作 `exit_schedule`，禁止硬闯。
- **不予排期 `blocked`**：接入掩码项（`ice_locked_corridor`、`zero_tonnage`、`padding_slot` 等）与未来水位观测（后者在接入阶段直接拦截，仅计数）。

`disposition` 字段给出结果处置说明：`standard_escort` / `tiered_escort` / `controlled_detour` / `closure_supply_emergency` / `no_executable_schedule` 五种模式，含航道级 `corridor_dispositions`（开放护航 / 受控绕航 / 越限封航）、具体 `instructions`，以及始终返回的 `supply_assessment`（全线封航会误极昼补给的权衡）与 `ice_trap_assessment`（绕航保供的冰困风险与护航/折返预案）。当且仅当本批无主榜、无备选且存在越限航段时建议 `full_line_closure_recommended=true`，并同步给出补给应急安排。

**一致性与幂等**：名次仅由 `(候选航段, 生效冰级规则)` 决定，内含 SHA-256 `ranking_digest`；同一批逐条、微批、乱序、分片或重启重算后名次与摘要一致（`ConvoyOrderBench.verify_ranking_mode_parity` 与 `fault-replay`/`demo` 均校验五态摘要相同）。每个 `batch_key` 的名次快照以不可变行存入 SQLite 表 `escort_rankings`；重复 `batch_key` 重放直接返回原快照（`idempotent_replay: true`），不重建、不二次改榜，也不新增提交或检查点。文件库重启后重放仍返回同一快照。

HTTP 额外提供：`GET /api/v1/polar/ranking?batch_key=...`（及别名 `/api/v1/polar/escort-ranking`）读取已持久化名次（不存在返回 404），`POST /api/v1/polar/ranking/preview` 仅按当前生效规则预览名次、不落库、不改变步进状态。

## 架构与核心模块

系统采用严格有向无环依赖（DAG）划分 8 个独立业务子包，所有跨模块调用仅通过各子包的 `schemas.py`、`facade.py` 与 `__init__.py` 公开门面进行，并由顶层 `workflow.py` 编排：

1. `packice_leg_intake`：极地冰区航段与破冰补给船期候选批接入、因果水位过滤、封冻禁航与空舱位掩码标记、规范排序。
2. `hull_escort_align`：高基线冰厚阻力与船体抗冰等级的锚点平移中心化归一、零方差与空航段桶保护、掩码记录零贡献隔离。
3. `convoy_rank_merge`：多护航编队候选拼配特征分片归约、基于规范键的成对补偿二叉树折叠与定标累加，保障逐条、微批、合批、乱序、分片五态精确一致，并支持迟到船期撤回。
4. `cargo_weight_step`：补给运力拼配排序权重的微批梯度累积、L2 范数限幅、衰减调度，以及冰级规则换版与回滚时的未提交累积器隔离。
5. `floe_drift_arbiter`：浮冰漂移封道异常监测、最大值平移防上下溢指数归一权重计算，以及离群航段零权重隔离。
6. `polar_epoch_store`：基于 SQLite WAL 模式的冰级拼配规则与检查点存储（`polar_epochs`、`convoy_commits`、`escort_checkpoints`），提供 `BEGIN IMMEDIATE` 乐观锁、幂等批次去重、迟到撤回与原子版本回滚。
7. `convoy_order_bench`：合成极地破冰船期生成器、五态批不变对拍验证器、故障回放器以及 `tracemalloc` O(N) 吞吐与内存基准。
8. `escort_rank`：改道感知的可执行护航名次纯投影器，按禁航上限/警戒线将航段分为主榜、备选、退出、掩码四层，生成规范名次、SHA-256 名次摘要与封航/绕航处置说明；名次快照经 `polar_epoch_store.escort_rankings` 不可变持久化，支持重放原样返回与重启重算一致。

## HTTP API 路由

内置 `http.server.ThreadingHTTPServer` 服务暴露以下接口（前缀 `/api/v1/polar/`）：

- `GET /healthz`：服务健康状态、当前生效冰级规则版本与检查点摘要。
- `GET /routes`：服务支持的所有 HTTP 路由清单。
- `POST /api/v1/polar/convoys`：提交极地科考破冰补给船期候选批，执行因果水位过滤、归一、裁决、归约与微批梯度累积提交，支持 `batch_key` 幂等重放；响应含 `escort_ranking` 分层护航名次与处置说明。
- `GET /api/v1/polar/ranking?batch_key=...`：读取该批次不可变护航名次快照（别名 `/api/v1/polar/escort-ranking`；不存在返回 `404`）。
- `POST /api/v1/polar/ranking/preview`：按当前生效规则预览分层名次与处置，不落库、不累积。
- `GET /api/v1/polar/state`：查询当前生效规则版本、各航道归约摘要、排序权重向量与最新检查点（含最新名次摘要）。
- `GET /api/v1/polar/audit`：查询批次提交日志、浮冰隔离统计、撤回记录与规则变更历史。
- `POST /api/v1/polar/rollback`：按目标规则版本执行原子回滚，并同步隔离清空旧版本未提交梯度累积器。

## 后续演进接口预留

当前 v1 实现已在 `docs/DESIGN.md` 与 `docs/SPEC.md` 中预留以下平滑演进扩展点：

- 动态混合微批拼装对齐：支持不同航段长度与可变填充率混合微批的无偏分片归约。
- 双版本影子回滚演练：支持在生产规则版本运行的同时以只读影子模式评估候选冰级权重并隔离回滚。
- 离群分片自适应降权与增量对账快照：支持按浮冰漂移波动动态调整分片可信度并定期生成紧凑对账摘要。

## 容器化运行（可选）

如需在容器环境中启动服务，可在项目根目录执行：

```bash
docker compose up -d --build
```

容器启动后会将服务映射至宿主机端口 `18472`（对应容器内 `8000` 端口）。
