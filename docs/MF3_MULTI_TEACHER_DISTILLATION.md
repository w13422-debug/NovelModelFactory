# MF-3 多教师蒸馏、交叉复核与风险队列

## 目标与权威边界

MF-3 在 MF-1A 的正式中文小说 chunk 和 MF-1B 的 `mf_atom_*` 候选权威层之上，建立
可恢复的多教师生成与异构交叉复核工作流。教师、确定性 validator、复核教师和 Judge-C 都只能
产生候选、观察与风险解释，不能批准 Gold；Gold 仍只能由具名 `human_local` 审核决定。

本阶段只处理 `train` / `validation` 来源，不改变 MF-0 `model_selection/never-train` 保护，
也不自研训练引擎。Windows 最终产物按项目规则延后到整个 Model Factory 完成时统一构建。

## 权威数据流

```text
frozen work_partition_plan
  -> Provider/API Key 与模型目录刷新
  -> Teacher profile 与五类角色绑定
  -> generator × chunk 冻结 worklist
  -> candidate / difficult generator 请求
  -> raw / parsed / filtered / error CAS 与调用收据
  -> MF-1B mf_atom_* canonical candidate + exact quote binding
  -> deterministic validators
  -> quote verifier + classification reviewer
  -> 高风险或分歧时触发 Judge-C
  -> low / medium / high 风险评分
  -> ready_for_human 人工审核队列
  -> 批次确定性结算、对账、失败重试与 outcome_unknown 人工处置
```

## Provider、模型与教师角色

- API Key 只进入 Windows Credential Store；数据库仅保存 credential target，不保存明文密钥；
- 支持刷新 Provider `/v1/models` 目录，冻结 base URL、模型 revision/family 与目录 hash；
- 教师角色包括 `candidate_generator`、`quote_verifier`、`classification_reviewer`、
  `difficult_sample_generator` 和 `final_judge`；
- 普通候选与困难样本生成使用相同 canonical schema 和 MF-1B 候选权威层；困难样本生成器不能
  绕过逐字引用、绑定或人工审核；
- 批次启动时冻结 `batch × chunk × required generator binding` worklist；Service 与 SQLite trigger
  双层拒绝未在 worklist 中的生成组合，可选 generator 也不能借请求参数越权加入；
- 教师 profile、角色绑定、工作清单和调用收据均为不可变或 append-only 记录。

## 调用、CAS、预算与重试

每次尝试保存 request ID、角色、教师/profile/model revision、prompt/schema/参数、来源、chunk-plan
hash，以及 Provider request ID、token 用量、费用快照和延迟。raw、parsed、filtered、error 均写入
nonreplace CAS，并在读取时复验字节数与 SHA-256。

预算采用 reserve / settle / release 明细。重试创建新的 append-only attempt，并通过
`retry_of_attempt_id` 连接旧尝试；不会覆盖失败或未知结果。教师生成结果进入 MF-1B canonical
candidate 后，交叉复核只追加 reviewer receipt，不直接改写 atom 或 Gold 决定。

## 确定性校验、复核与风险

- 程序 validator 检查 strict schema、closed-world exact quote、来源身份和 canonical item 结构；
- quote verifier 只判断逐字证据支持度，classification reviewer 判断 atom kind 与语义分类；
- 缺失、分歧、不确定、`other` 等风险信号按冻结策略计算，不能由教师自行降级；
- Judge-C 只在确定性高风险或异构复核分歧时触发，用于解释与仲裁，不能降低程序认定的硬风险；
- 风险固定分为 `low`、`medium`、`high`，结果进入 `ready_for_human` 队列；
- 教师、validator、复核教师和 Judge-C 永远不能把记录批准为 Gold。

## 对账与 `outcome_unknown`

程序重启时，仍处于 `running` 的远端尝试转为 `outcome_unknown`，避免把“未看到响应”错误当成
“Provider 未执行”。未知结果会阻塞相关批次结算，且不会自动重发。

用户必须显式选择：

- `confirmed_succeeded`：只有提供可复验的 Provider 成功证据和完整 raw/parsed/filtered CAS 时才允许；
- `confirmed_failed`：记录人工确认与 error CAS，释放预算，并允许创建 append-only 重试；
- 继续等待/调查：保持 `outcome_unknown`，不释放阻塞。

结算逐项检查 worklist cells、review units、预算和未知结果，确定性地产生 `completed` 或
`completed_with_errors`；任何未处置的 `outcome_unknown` 都不能静默完成批次。

## 桌面工作台

- Provider 配置、模型刷新、Teacher profile 和角色绑定；
- 批次创建、freeze/start/pause/resume/cancel；
- 按冻结 worklist 展示普通与困难 generator，可选择并实际执行困难样本生成；
- 查看 raw/parsed/filtered/error、token/费用/延迟、validator、复核和 Judge 收据；
- 运行/重试/对账，并对 unknown attempt 显式“确认失败后允许重试”；
- 按风险和分歧筛选人工审核队列；
- MF-3 存在 dirty/busy 状态时阻止切换到后续页面。

## 最终验证证据

- Backend Ruff：PASS；
- Backend Pytest：303 passed；
- Frontend TypeScript/ESLint：PASS；
- Frontend Vitest：21 files / 121 tests passed；
- Vite production build：PASS；
- `git diff --check`：PASS；
- fresh hard-read-only review 初审：`P0=0 / P1=2 / P2=1`；
- 三项修复——`outcome_unknown` 显式处置、冻结 worklist 双层强制、困难 generator 前端执行——
  均经定向复核关闭；最终 `P0=0 / P1=0 / P2=0`；
- Windows 最终产物：按项目规则延后，本阶段未构建。

现有 Starlette/httpx2 deprecation、Naive UI test stub 和 Vite 大 chunk warning 均为非阻塞项，
没有为消除低收益 warning 扩大本阶段范围。

## WorkBuddy 机械证据

WorkBuddy 只完成路径定位、行号索引和结果归一化：

`开发审计交付物（未随公开快照发布）`

SHA-256：`81568D28C191264225C2AC44639CFD18235733E70A62AF8684B35A393C85DBE9`。
该清单是修复前机械快照，不构成完成或质量验收；最终结论以当前 Git 提交、项目证据、原始测试
结果和独立复核为准。

## 下一阶段

进入 MF-2：只把 current、完整、逐字证据可复验且由 `human_local` 批准的 sample record 发布为
不可变 Training Dataset generation；按 `work_id` 保持 train/validation 整书互斥，并冻结成员
manifest 与非自引用 root hash。MF-0 正式 Gold、真实 AutoDL 推理/训练、QLoRA、resume、export
和 GGUF smoke 仍未完成，不能由 MF-3 的通过状态替代。
