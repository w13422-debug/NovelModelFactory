# MF-0 模型选型 Gold 审核工作台

## 目标

本纵切把冻结的 `model_selection / never-train` 选型 generation 变成可人工审核的 Gold sidecar：

```text
current selection generation
→ 浏览全部 chunks 与逐字原文
→ 保存完整 record(items=0..N) revision
→ 独立 human_local 批准
→ 全部批准后冻结不可变 Gold generation
```

它只服务 MF-0 基础模型选型，不是训练数据集，也不是通用标注平台。

## 已实现

- 逐 chunk 浏览真实 canonical paragraphs、Unicode code-point 范围和来源哈希。
- 从单个 paragraph 拖选逐字引文，服务端重新验证 source slice 与 quote SHA-256。
- 完整 record revision；修改永远创建新 revision，旧 revision 和批准记录保留。
- 空 Gold 与非空 Gold 使用不同的显式人工确认。
- 每个非空 item 与完整 record 分别产生 `human_local` 批准收据。
- `importance=critical|normal` sidecar；默认关键类型降为 normal 时理由必填。
- 200/200（或当前 generation 全量）批准前禁止冻结。
- 冻结包使用 staging、成员哈希、canonical root 和 nonreplace publish。
- 冻结校验同时检查：
  - selection generation/root/manifest；
  - model lock、selection gate、response schema、prompt、Gold policy 与 binder；
  - record/member/source/quote 完整性；
  - record/item 批准收据确实存在于本地不可变数据库；
  - 磁盘 manifest/root 与 SQLite 锚点一致；
  - 冻结目录不存在未声明文件。
- 未保存编辑会阻断批准、冻结和关闭；切换 chunk/generation/刷新前要求明确处理。
- durable mutation 成功但 projection 刷新失败时，界面明确区分“操作成功、刷新失败”，不会诱导重复写入。
- 支持“保存、批准并继续”：仍先创建不可变 revision，再写独立 `human_local` 批准收据；
  批准失败时明确保留已保存 revision，不把两次写入伪装成数据库原子操作。
- 批准成功后默认进入 `next_unapproved_chunk_id`，可关闭自动前进；目标 chunk 读取失败时仍明确
  显示当前批准已成功，并允许从左侧队列继续。
- `Ctrl+S` 保存 revision，`Ctrl+Enter` 执行与按钮完全相同的保存并批准流程；空 Gold 仍必须
  先勾选“已逐段阅读并确认无应标注原子”。

## API

```text
GET  /api/v1/mf0/selection/generations/{id}/gold
GET  /api/v1/mf0/selection/generations/{id}/gold/chunks/{chunk_id}
POST /api/v1/mf0/selection/generations/{id}/gold/chunks/{chunk_id}/records
POST /api/v1/mf0/selection/generations/{id}/gold/records/{record_id}/approve
POST /api/v1/mf0/selection/generations/{id}/gold/freeze
```

## 验证

- Backend Ruff：PASS。
- Backend pytest：124 passed。
- Frontend check：PASS。
- Frontend Vitest：29 passed。
- Frontend production build：PASS。
- PyInstaller onedir：PASS。
- Packaged API/database/GUI lifecycle smoke：PASS。
- 隔离复制的真实 5 部作品、200 chunks GUI：正文可见，空 revision 可保存并人工批准，关闭后进程退出。
- 隔离复制的真实数据 API：非空 revision、第二 revision、stale/CAS、空/非空统计和 freeze 前置门均通过。
- fresh read-only review：PASS，P0=0、P1=0、高价值 P2=0。

## 明确未完成

- 正式 200 chunks 的人工 Gold 审核与冻结尚未完成。
- Qwen2.5/Qwen3 尚未执行真实推理与匿名 A/B。
- 真实 AutoDL toolchain preflight、QLoRA、resume、merge/export、GGUF 双端 smoke 尚未完成。
- 只有真实候选模型输出存在后才建设匿名盲评；本纵切没有空盲评页面。
