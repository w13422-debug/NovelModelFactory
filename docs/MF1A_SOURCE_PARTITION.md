# MF-1A 来源导入与作品分区

## 目标与边界

MF-1A 为后续原子提取建立可复验的中文小说来源权威层，不包含模型生成、候选审批或训练。
本阶段永久只接受中文小说，来源格式限定为 TXT 与 EPUB。

## 已完成能力

- 项目、作品、别名与多 document/多卷归组；
- TXT 原始字节编码识别及 EPUB OPF/spine 顺序解析；
- 两阶段 preflight、问题决策、提交与丢弃；
- 中文卷章、段落和确定性 chunk，统一使用 Unicode code-point 坐标；
- raw/canonical 内容寻址资产、stable ID、切片哈希与逐字段证据回查；
- 正式来源树和段落回跳；
- `model_selection/train/validation/test` 按 `work_id` 整书互斥分区；
- draft CAS 修改、immutable assignment snapshot、nonreplace frozen manifest；
- MF-0 `model_selection/never-train` 永久保留：正文、书目和精确正文片段 witness；
- 先导入后冻结的历史 document 自动回填 witness；
- 冻结 MF-0 manifest/decoded asset 无法复验时，训练类分区 fail-closed；
- 关键归属、节点类型、冻结分区和 witness 均有 SQLite 不可变约束；
- Vue 工作台覆盖项目、文件选择、预检审核、提交、证据回查和作品分区。

## MF-0 永久禁训策略

1. 仅信任通过 `validate_selection_generation` 的 frozen MF-0 generation；
2. 登记整书规范化正文指纹及 title/author 书目指纹；
3. 对规范化后至少 1024 个 code point 的导入 document 执行 exact containment；
4. 命中后写入不可变 `mf_source_document_mf0_match`；
5. 分区前统一同步、回填并复验权威证据；无 evidence context 的 service 调用不得在存在
   body reservation 时创建训练类 assignment；
6. `model_selection` 始终允许，`train/validation/test` 被永久拒绝。

1023 个及以下的规范化 document 不做片段 witness。这是避免普通短句误报的明确产品阈值，
不是通用反规避或模糊查重系统。

## 验证证据

- Ruff：PASS；
- Backend Pytest：258 passed；
- TypeScript/ESLint：PASS；
- Frontend Vitest：16 files / 78 tests passed；
- Vite production build：PASS；
- Fresh read-only review：`P0=0 / P1=0`；
- Windows 安装产物：按全局规则延后到项目最终完成，本阶段未构建。

## 下一阶段

MF-1B 实现 `book-atom-candidate/v1`：单教师/人工导入、raw/parsed/bound、exact unique/
ambiguous/not-found、人工消歧、接受/拒绝/撤销、revision lineage 与 EvidencePopover 双链回跳。
