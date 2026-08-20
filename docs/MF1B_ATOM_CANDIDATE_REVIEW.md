# MF-1B 原子候选生成、逐字绑定与人工审核

## 目标与边界

MF-1B 把 MF-1A 的权威中文小说 chunk 转换为可审核、可修订、可双向回查的
`book-atom-candidate/v1` 候选。当前只接入人工原始输出和 `single_teacher_stub`；多教师调用、
交叉筛选与预算收据属于 MF-3，不能把 stub 表述为正式模型生成矩阵。

## 权威数据流

```text
source chunk
  -> raw response CAS
  -> strict schema parse / durable parse_failed diagnostics
  -> parsed response CAS
  -> item payload CAS
  -> closed-world exact binding
  -> immutable candidate revision
  -> human-local accept / reject / revoke
```

- 模型或人工输入只提供候选语义与逐字 `model_quote`；
- 程序只在本次正式 chunk 的可见 code-point 区间内绑定，不跨 chunk 搜索；
- `exact_unique` 可进入接受审核，`exact_ambiguous` 必须先人工消歧，`not_found` 只能诊断或拒绝；
- 不 trim 引文，不以 fuzzy 结果冒充逐字命中；
- raw、parsed、payload 都使用 nonreplace CAS，读取时复验 byte count 与 SHA-256；
- 修订创建新的 immutable revision，旧版本、旧绑定和旧决定均保留；
- 只有具名 `human_local` 审核人可接受、拒绝和撤销，审核更新以 review revision CAS 防陈旧写入；
- SQLite trigger 固定 attempt/candidate/binding/decision 的 ownership、lineage、不可变性和审核投影。

## 双链回查

1. 候选页可打开已复验的正式来源段落并按 Unicode code-point 坐标高亮；
2. 正式来源段落可列出引用它的当前候选，并可选择包含历史 revision；
3. 来源页的候选反向入口会切换到候选审核页并打开对应候选；
4. 每次回查都从正式 canonical asset 重新切片并核对 hash 与逐字内容。

## 人工界面

- authority document/chunk 下拉，不接受手工伪造 ID；
- raw / parsed / bound 三层并排审核；
- parse failure 原始输出和 schema diagnostics 保留；
- 多处命中可选择 binding 并生成 manual revision；
- payload 局部修订会重新逐字绑定，不继承父 revision 证据；
- 接受、拒绝和两者的撤销均由后端状态机与前端门禁共同约束；
- lineage、decision history、EvidencePopover 与双链入口均可见。

## 最终验证证据

- Ruff：PASS；
- Backend Pytest：271 passed；其中 MF-1B 候选闭环 12 passed；
- TypeScript/ESLint：PASS；
- Frontend Vitest：19 files / 97 tests passed；
- Vite production build：PASS；
- Fresh read-only review：初审 `P0=0 / P1=2`，两项定向修复复核均 CLOSED，最终
  `P0=0 / P1=0`；
- Windows 安装产物：按全局规则延后到整个项目最终交付，本阶段未构建。

前端测试的未注册 Naive UI stub 警告和 Vite 大 chunk warning 不影响本阶段功能；不为清除非阻塞
warning 扩大工作量。

## 下一阶段

按冻结顺序进入 MF-3：多教师生成、交叉复核、原始响应与预算收据；随后 MF-2 将人工批准的原子
候选发布为不可变 Training Dataset。MF-0 的正式 Gold、真实 AutoDL 推理与训练缺口仍未闭环。
