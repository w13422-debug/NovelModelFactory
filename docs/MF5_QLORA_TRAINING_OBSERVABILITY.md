# MF-5 QLoRA 模板、资源估算与训练诊断投影

## 范围

本纵切在既有七阶段 QLoRA、checkpoint resume 与 phase receipt 权威链上补齐 MF-5 的三个
缺口：服务端权威训练模板、冻结输入驱动的资源估算、远端结构化训练日志投影。它不改变
训练终态权威，也不声称已经完成真实 AutoDL 训练。

## 接手审计与修复

接手审计先复核了 MF-4/MF-5 未提交工作树，而不是依赖交接文字。已关闭的问题包括：

- 排队任务不得提前读取凭据、probe host key 或连接 SSH；
- 相同 `request_id` 并发败者不得破坏赢家、遗留孤立 plan 或误做 stale recovery；
- submission/phase receipt 必须匹配冻结 identity、正式远端收据和状态互斥规则；
- checkpoint 必须属于当前 plan 的 checkpoint root；
- controller 初始化失败也必须释放数据目录锁；
- 训练估算必须绑定 Dataset/spec/template/preflight，输入变化后前端旧估算立即失效；
- V1 明确拒绝未实现的多机或 DeepSpeed 训练配置。

MF-4 接手 findings `MF4-AUD-001`～`MF4-AUD-005` 已由 fresh reviewer 定向复核为 CLOSED。

## 服务端训练模板与资源估算

服务端提供五个权威模板：快速验证、通用、高质量慢速、低显存、长上下文。模板目录和每次
估算都有稳定 schema/hash。估算只统计 train split；optimizer step 按每 epoch 向上取整；同时
记录 token work 上界、峰值显存、峰值磁盘和训练时间。没有可验证小时费率时费用必须返回
`no_verified_hourly_rate`，不得伪造价格。

创建 experiment 后，模板目录 hash、模板 ID 和完整估算快照进入 experiment/manifest。旧的
0015 draft 由 0016 在首次冻结时一次性补齐估算；同一 Dataset/profile/spec 不能换模板身份。

## 训练诊断投影

远端 runner 写入 `logs/events.jsonl`，每行使用 `nmf-training-event/v1`。Windows 控制端：

- 按 byte offset 增量读取，单次最多 256 KiB，单行最多 16 KiB；
- partial line 不推进 offset；非法 JSON/schema/sequence/numeric 不推进 cursor；
- 文件缩小或冻结前缀 hash 改变时开启新 generation，sequence 从 1 重新验证；
- SQLite 只存 cursor、hash 与 latest step/loss/peak VRAM 投影，不保存无限日志正文；
- `/events` 不执行 reconcile，不改变 remote task 或 experiment 终态；
- queued/submitting 阶段在读取 Credential Manager、probe 或 SSH connect 前返回 409；
- runner 和控制端双重脱敏 Bearer、HF/OpenAI token 以及环境变量式 API key/token/secret；
- loss/epoch 支持科学计数法，并拒绝 NaN/Infinity；
- UI 只提供用户手动刷新，不做无限轮询，且明确标注“诊断投影，不决定终态”。

训练终态仍然只信经过严格验证的远端 `phase receipt + exit code`。日志文本、step、loss、VRAM
或“Training completed”字符串都不能迁移任务状态。

## 当前验收

- Backend Ruff：PASS；
- 远端 runner `py_compile`：PASS；
- 受影响后端联合矩阵：75 tests PASS；
- Frontend TypeScript/ESLint：PASS；
- Frontend 定向 Vitest：3 files / 21 tests PASS；
- Frontend 全量 Vitest：23 files / 135 tests PASS；
- Backend 全量 pytest：395 passed / 1 skipped（Windows 上 Linux-only `flock`）；
- 两处从 0013 升级的测试已改为按实际 `0014+` migration 文件动态计数，消除 0017 加入后的过期断言；
- `git diff --check`：PASS；
- fresh read-only 定向复核：P0=0 / P1=0 / P2=0，`MF5-AUD-UI-001` CLOSED，0017 PASS；
- 未执行 PyInstaller、Windows EXE/安装包、GUI smoke 或 `dist` 刷新。

## 未完成边界

- 200 chunk 正式人工 Gold 审核与冻结；
- 用户真实 AutoDL 凭据、实例和网络；
- 真实 QLoRA、中断、checkpoint resume、merge/export、AutoDL/Windows GGUF 矩阵；
- MF-6A 必须等待真实训练产物，不能用 fixture 产物做预注册冻结。
