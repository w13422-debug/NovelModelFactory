# MF-0 双基础模型真实推理控制纵切

## 目标

本纵切把已经冻结的 `model_selection / never-train` 选型集、人工 Gold 和已完成
bootstrap/preflight 的 AutoDL Profile 绑定成一次不可变的双基础模型推理任务：

```text
current selection + frozen human Gold + verified AutoDL runtime
→ Qwen2.5-7B-Instruct（默认基线）
→ Qwen3-8B non-thinking（一次性挑战者）
→ 两套各 200 chunk 的原始输出 Bundle
```

本阶段只取得真实原始输出，不评分、不揭盲、不推荐基础模型，也不执行 QLoRA。

## 已实现

### 固定候选与运行时

- `Qwen/Qwen2.5-7B-Instruct@a09a35458c702b33eeacc393d103063234e8bc28`；
- `Qwen/Qwen3-8B@b968826d9c46dd6066d109eabc6255188de91218`；
- Qwen3 固定 `enable_thinking=false`；
- llama.cpp 固定构建 `llama-cli`、`llama-server`、`llama-quantize`；
- 模型先转 F16 GGUF，再量化为 Q4_K_M；固定 context、采样参数和 seed；
- 每个候选只加载一次模型，顺序处理全部 200 个 chunk。

### 三层运行身份

```text
plan_run_id = mf0_base_inference_run.id
run_id      = autodl_remote_task.run_id
request_id  = 单次幂等远程提交 ID
```

Run Bundle 只绑定不会变化的计划身份。提交收据、阶段收据、chunk 输出和输出
manifest 同时绑定三层身份，以及 pair、输入 Bundle、runtime manifest、runner、
toolchain lock 和 Run manifest root 的 SHA-256。

### 前置门与顺序

创建 pair 前必须同时通过：

1. 当前 selection generation；
2. selection 精确包含 200 个 chunk；
3. 与 selection 对应的 frozen human Gold；
4. AutoDL Profile 已启用；
5. host key 已确认；
6. AutoDL instance marker 已绑定；
7. 当前 toolchain lock 的 bootstrap 已成功；
8. 当前 toolchain lock 的 training preflight 已成功。

前后端都强制先运行 Qwen2.5，只有前者输出完整冻结后才允许提交 Qwen3。`planned` 和 `failed`
可创建新 attempt；`submitting`、`running`、`remote_unknown` 使用既有 request/task 对账，
不得生成第二个并发任务。submission receipt 已存在但 tmux 消失且没有 terminal receipt 时，
使用同一个 run/request identity 重启 worker。

同一 selection + frozen Gold 只能存在一个 pair；重复 POST 幂等返回已有 pair。Pair 在创建时
复制并冻结唯一 bootstrap task 的 runtime manifest，两个候选及后续 reconcile 都必须使用
相同 runtime-manifest SHA-256。

### 输出冻结

- 每套成功输出必须精确覆盖冻结 selection 的 200 个 chunk；
- chunk ID、输入相对路径、输入 SHA-256、响应 SHA-256 和各层身份均须匹配；
- ZIP 采用 closed-world 校验，未声明文件、重复成员和错误 chunk 集合均拒绝；
- manifest root 使用 canonical JSON 计算；
- 本地输出使用 nonreplace publish，成功输出不可覆盖；
- 仅当两套输出都完整冻结时，`two_real_outputs_ready=true`。

## API

```text
GET  /api/v1/mf0/inference/readiness
POST /api/v1/mf0/inference/pairs
GET  /api/v1/mf0/inference/pairs
GET  /api/v1/mf0/inference/pairs/{pair_id}
POST /api/v1/mf0/inference/pairs/{pair_id}/candidates/{candidate_id}/submit
```

## Windows 打包

PyInstaller onedir 固定包含：

- `remote/mf0_base_inference.py`；
- `remote/mf0_toolchain_bootstrap.py`；
- `remote/mf0_preflight.py`；
- `model_factory/core/migrations/0006_mf0_base_inference.sql`。

启动时会校验打包资产与 `/api/v1/mf0/plan` 暴露的契约哈希一致。

## 本地验证

- Ruff：PASS；
- Backend pytest：134 passed；
- Frontend check：PASS；
- Frontend Vitest：39 passed；
- Vite production build：PASS；
- PyInstaller onedir：PASS；
- packaged API/database/GUI lifecycle smoke：PASS；
- smoke run：`20260812-084203907-4de7d0f3`；
- EXE SHA-256：`7F60BA29E82B6D67301B9918474D69005A66E869769E853FC7E85704CEFC8153`；
- fresh read-only review：PASS，P0=0、P1=0、P2=0。

## 明确未完成

- 正式 200 条 Gold 尚未由用户审核并冻结；
- 尚未连接用户真实 AutoDL 实例重新完成新版三二进制 bootstrap/preflight；
- 尚未产生 Qwen2.5/Qwen3 真实输出；
- 匿名盲评、指标评分和唯一基础模型选择尚未实现；
- QLoRA、resume、merge/export 和 GGUF 双端 smoke 尚未执行。

因此本纵切证明的是“控制程序与不可变证据链可运行”，不是“真实 A/B 或模型训练已经完成”。
