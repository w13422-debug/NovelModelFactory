# MF-0 AutoDL 固定工具链安装纵切

本纵切把 Windows Model Factory 与 AutoDL 上的固定训练工具链连接起来，但不自研训练器。
主训练引擎仍是固定 commit 的 LLaMA-Factory，GGUF 工具仍是固定 commit 的 llama.cpp。

## 操作顺序

1. 创建 AutoDL Profile，探测并人工确认完整 host key；
2. 运行 `host` preflight，绑定远端实例 marker；
3. 点击“安装固定工具链”；
4. 控制端上传只读 bootstrap runner、`toolchain-lock.v1.json` 与完整
   `python-requirements.lock.txt`，上传后逐文件重新校验 SHA-256；
5. runner 在 `tmux` 中安装工具链，任务状态先进入 `running`；
6. `submitting`/`remote_unknown` 使用原 `request_id` 点击“恢复提交”，`running` 点击“刷新/对账”；
   只有合法终态 phase receipt 才能得到 `succeeded` 或 `failed`；
7. 同一 Profile、同一 toolchain lock 的 bootstrap 成功后，才允许运行 `training` preflight。

本机 mock、单元测试、打包 smoke 都不等于真实 AutoDL 成功。真实状态仍需用户启动实例后取得远端收据。

## 固定供体

| 组件 | revision | V1动作 |
|---|---|---|
| `hiyouga/LLaMA-Factory` | `0bbe481e6e621527284d37f1e13a6b9556c303ec` | clean checkout、hash-lock 依赖闭包后 `--no-deps --no-build-isolation --editable` 安装 |
| `ggml-org/llama.cpp` | `153d324bcf86d220b235ca010eeb11213f32b5d1` | CUDA CMake build `llama-cli` |
| `modelscope/ms-swift` | `c1da149fff8cf3f33c1904f61089e9fa22abc92e` | 仅记录，未安装 |
| `huggingface/lighteval` | `64f4f5ae173626509fad6e477ca4ee56ebb26129` | 仅记录，未安装 |

工具链 lock 与 Python 依赖闭包 SHA-256：

```text
toolchain-lock.v1.json            e378097f1b51052f2326c339d258a96309f02061e8ffb2d5d0c47d1f66e9d900
python-requirements.lock.txt      d2212169c10890ff11b4802334fcdc3024f8f87894c07c0a71f36af717eee1ec
```

bootstrap runner 的 SHA-256 由每次构建动态计算，并同时绑定数据库任务、提交收据、阶段收据与
runtime manifest；不能把旧 hash 写死为当前证据。

## 远端路径

```text
/root/autodl-tmp/novel-model-factory-v1/
  jobs/<remote-task-id>/
    mf0_toolchain_bootstrap.py
    toolchain-lock.v1.json
    python-requirements.lock.txt
    receipts/
  locks/instance.lock
  runtime/toolchains/<toolchain-lock-sha256>/LLaMA-Factory
  runtime/toolchains/<toolchain-lock-sha256>/llama.cpp
  runtime/envs/<toolchain-lock-sha256>/
```

runtime 路径由 lock hash 寻址，实例级 `flock` 禁止两个任务同时改写同一 runtime。
venv 禁止继承 system site-packages，依赖使用 `pip --require-hashes` 安装并执行 `pip check`。
training preflight 必须由该 venv 的 Python 启动，不能误用系统 `python3`。runtime manifest
记录 Python 3.11、系统 `nvcc` CUDA Toolkit 12.4、Torch CUDA 12.4、核心包精确版本、requirements hash、完整 `pip freeze`
hash、checkout revision、CLI 路径和未安装侧车。

## 状态语义

```text
queued -> submitting -> running
                   \-> remote_unknown
submitting -> submitting       (控制端崩溃恢复，attempt_no + 1)
remote_unknown -> submitting  (同一 request_id 幂等恢复，attempt_no + 1)
running/remote_unknown -> succeeded | failed | remote_unknown
```

- `succeeded`、`failed` 是不可回写终态；
- `remote_unknown` 不是失败，也不是成功；可先对账，也可用同一 `request_id` 幂等恢复提交；
- 已有 submission receipt、没有终态且原 tmux 已消失时，runner 使用同一 `run_id/request_id`
  重新启动；submission receipt 保持逐字不变；
- 远端返回失败 submission receipt 时，控制端必须同时下载并严格校验同一失败 phase receipt，
  且两者的任务路径、requirements、tmux session 与 error 完全一致，才允许本地进入 `failed`；
- 只有身份、hash、规范 JSON、固定路径和 runtime manifest 全部匹配的合法 phase receipt 才能终结；
- 收据损坏、暂时读不到、SSH 断线或对账结果矛盾均保留 `remote_unknown`，避免错误宣告失败；
- `attempt_no` 是同一远端任务记录的**提交尝试编号**，不是新的 phase attempt；每次恢复提交前
  先分配新编号，诊断日志分代保存，避免日志已落盘但数据库尚未转态时发生覆盖冲突；
- 本机保存单一不可变 submission receipt、phase receipt 与 runtime manifest，不覆盖旧文件。

## 当前验证边界

已完成：后端状态机、前端操作入口、runner/双 lock 上传 readback、隔离 venv 与严格收据契约、
打包内四项资产逐字节 hash、mock/negative-control、Windows 构建与本地 smoke。

仍待真实 AutoDL：实际 clone/install/CUDA build、training preflight、`pip freeze` 冻结、QLoRA
中断恢复、merge/export、GGUF 与本机加载。完成这些之前，MF-0 仍保持 active。
