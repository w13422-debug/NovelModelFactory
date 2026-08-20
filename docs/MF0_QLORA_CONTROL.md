# MF-0F 可恢复 AutoDL QLoRA 与本机 GGUF 验证

## 目标与边界

本纵切为 `book_atom_extraction` 建立从冻结训练数据到 Windows 本机 GGUF 验证的控制链：

```text
不可变 Training Dataset
→ 冻结 Training Experiment
→ AutoDL 七阶段 QLoRA
→ checkpoint 显式续训
→ LoRA 合并
→ GGUF 转换与 Q4_K_M 量化
→ 远端 GGUF smoke
→ 断点下载与 SHA-256 校验
→ Windows llama-cli smoke
```

实现直接调用冻结版本的 LLaMA-Factory 和 llama.cpp，不自研训练循环。当前证据只证明本地
控制、状态恢复、产物校验和打包程序可运行；fixture、fake executable 和模拟 SSH 不能替代
真实 AutoDL、真实模型加载或真实训练验收。

## 冻结输入

- 训练入口只接受 `partition=training` 且允许训练的不可变 Dataset Bundle；
- 导入时验证 closed-world manifest、成员大小、SHA-256 和 root hash；
- Experiment 绑定 Dataset、AutoDL Profile、唯一基础模型选择、工具链 lock 和受限
  TrainingSpec；
- Experiment 冻结后不能替换数据、基础模型、训练参数或 Profile；
- 本纵切只允许中文 `book_atom_extraction` 和 4-bit QLoRA。

## 七阶段运行

固定顺序为：

1. `acquire_base_model`
2. `prepare_base_gguf`
3. `train_qlora`
4. `merge_lora`
5. `convert_gguf`
6. `quantize_gguf`
7. `gguf_smoke`

每阶段先生成确定性的本地 Plan，再通过已确认 host key 的 AutoDL Profile 提交到 `tmux`。
远端 Runner 只解释受限 Plan，不接受任意 shell 字符串。阶段收据和产物 manifest 使用
nonreplace publish；本地只在重新核对 manifest、成员和哈希后推进状态。

运行方式有两种：

- `stepwise`：每个成功阶段后等待用户显式提交下一阶段；
- `automatic`：服务端只在前一阶段存在成功收据后提交下一阶段。

如果 automatic 在“前一阶段已成功、下一阶段尚未创建”的窗口崩溃，重新打开或刷新工作台
会从持久化 frontier 恢复；读取已终态远端任务也提供第二条恢复入口。确定性 request ID 保证
恢复幂等，不会生成第二条并行流水线。

## Checkpoint 与续训

`train_qlora` 会登记最近一个完整 checkpoint。续训必须显式选择先前 attempt，并绑定：

- checkpoint 相对路径；
- checkpoint step；
- 全部成员路径、大小与 SHA-256；
- `resume_checkpoint_manifest_root_sha256`；
- 覆盖上述内容的 resume fingerprint。

远端 Runner 在续训前重新计算 checkpoint 全部成员和根哈希。目录内容发生替换、增加、缺失
或变化时返回 `checkpoint_manifest_mismatch`，不得继续训练。

## 远端丢失与产物下载

- 远端状态无法证明时使用 `remote_unknown` 对账，不把断线解释为成功或失败；
- Plan/receipt 已存在但远端运行目录丢失时记录 `remote_lost`；
- GGUF/JSON 单文件使用 `.part`、持久化 offset 和远端大小执行断点下载；
- 下载完成后重新计算 SHA-256，再通过 nonreplace publish 成为 `local_verified` 产物；
- 已下载文件后来缺失或损坏时，可以回到修复下载流程；
- adapter 和 merged HF 是目录型产物，当前界面明确延后到模型包阶段逐文件交付，不伪装成
  单文件下载。

## Windows 本机 GGUF smoke

本机 smoke 只接受同时满足以下条件的产物：

```text
state=local_verified
kind=gguf_q4_k_m
format=gguf
quantization=Q4_K_M
role=merged
```

软件以固定 prompt、固定 seed 和 64 tokens 调用用户选择的真实 `llama-cli.exe`。不可变收据
记录 executable 路径、SHA-256、revision，模型 SHA-256，完整 command，exit code，stdout /
stderr 路径和哈希，以及 receipt 自身路径和哈希。只有本机 smoke 成功，Experiment 才能从
`downloading` 进入 `local_verified`。

## 主要 API 与桌面入口

```text
GET  /api/v1/mf0/qlora/readiness
POST /api/v1/mf0/qlora/datasets/import
POST /api/v1/mf0/qlora/experiments
POST /api/v1/mf0/qlora/experiments/{id}/freeze
GET  /api/v1/mf0/qlora/experiments/{id}/runtime
POST /api/v1/mf0/qlora/experiments/{id}/phases/{phase}/submit
GET  /api/v1/mf0/qlora/remote-tasks/{task_id}
POST /api/v1/mf0/qlora/experiments/{id}/artifacts/{artifact_id}/download
POST /api/v1/mf0/qlora/experiments/{id}/local-gguf-smoke
```

桌面 QLoRA 工作台支持 Dataset 导入、readiness gate、Experiment 创建与冻结、七阶段执行、
checkpoint 续训、产物下载、本机 `llama-cli.exe` 选择、smoke 收据历史和 automatic 恢复。

## 本地封版验证

- Ruff：PASS；
- Backend Pytest：213 passed；
- TypeScript / ESLint：PASS；
- Frontend Vitest：12 files / 59 tests passed；
- Frontend production build：PASS；
- PyInstaller onedir：PASS；
- clean-home packaged API/SQLite、Credential Manager round-trip、migration 0008/0009、Runner
  包内哈希和 GUI 自动关窗 smoke：PASS；
- 独立只读复核：`P0=0 / P1=0`。

最终打包程序 SHA-256：

```text
1F842D597C3918915810D1EDC3E5E23F68F92DA6AFAF83F94EFBA9860E750822
```

## 尚未完成

- 正式 200 chunk Gold 人工审核和冻结；
- 真实 AutoDL 工具链 preflight；
- Qwen2.5/Qwen3 真实推理、盲评和唯一基础模型选择；
- 真实 QLoRA、主动中断、checkpoint resume、merge、GGUF、Q4_K_M；
- AutoDL 真实 `llama-cli` smoke、下载和 Windows 真实 `llama-cli` smoke。

在这些外部执行证据齐全前，不得声称已经稳定训练出模型，也不得把 fixture 测试解释为真实
模型验收。
