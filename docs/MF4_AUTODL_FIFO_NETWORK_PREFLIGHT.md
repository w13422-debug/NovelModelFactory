# MF-4 AutoDL 实例 FIFO 与网络 Preflight

## 范围

MF-4 将同一 AutoDL Profile 上会触发远端操作的阶段统一到一个持久 FIFO：

- `host_preflight` / `training_preflight`
- `bootstrap_toolchain`
- `mf0_base_inference`
- 七个 QLoRA phase

同一 Profile 最多一个 active；不同 Profile 可并行。排队任务不读取凭据、不探测 host key、
不建立 SSH。`remote_unknown` 与 `cancelling` 继续占用实例，直到用户对账或终结。

## 数据权威

- `autodl_remote_task.queue_seq` 是每 Profile 单调 FIFO 票号；
- 普通远端任务的执行状态由 `autodl_remote_task.state` 保存；
- preflight 业务状态仍由 `autodl_preflight_attempt.state` 保存，`remote_task_id` 将其绑定到
  唯一 FIFO 票；其终态镜像到 remote task 只用于通用历史展示；
- `BEGIN IMMEDIATE` 保护票号分配与 phase-link 原子发布；
- `request_id` replay 复用原任务，不生成第二张票；
- 自动训练下一阶段按正常入队，不得越过更早的用户任务。

## 网络回执

Preflight 使用冻结 toolchain/model lock 派生五个精确资源：两个 Git revision、PyPI cmake
版本、两个 Hugging Face model revision。Git 同时验证 smart HTTP advertisement 与
`git ls-remote HEAD`，PyPI 验证版本 JSON 到 `files.pythonhosted.org` wheel 下载链，Hugging
Face 验证冻结 revision 的 `/resolve/.../config.json`。检查分为 configuration、DNS、TCP、
TLS 与 HTTP semantic。host 阶段五项 required；training 阶段仅两个模型资源 required，
Git/PyPI 故障不阻断已经安装好的训练环境。

回执固定 schema、scope hash、check ID、resource hash、阶段前缀与聚合状态。回执不保存 token、
query/fragment、响应正文、解析 IP 或原始异常文本。

## 远端互斥

preflight、bootstrap、base inference 与 QLoRA runner 统一使用：

`<REMOTE_ROOT>/locks/instance.lock`

Preflight 获取不到锁时生成严格 `instance_busy` 失败回执；控制端不会把它误报为环境通过。
控制端启动时将上次进程遗留的同步 preflight 明确终结为 `preflight_interrupted` 并释放 FIFO；
本次进程内未预期异常或取消同样会原子终结 attempt/parent。同一 request_id 的并发败者请求
claim 失败时不会触碰胜者已 claim 的活 attempt——恢复只在本次请求真正赢得 claim 后执行。
该恢复只服务同步 preflight，不扩张为后台调度或网络监控平台。

## 当前验收

- 后端 Ruff：PASS；
- MF-4 remediation/FIFO/preflight/bootstrap/training 定向：114 tests PASS（1 个 Linux-only
  flock 测试在 Windows 跳过）；
- 推理 FIFO API：2 tests PASS；推理 runner：7 tests PASS；
- 其余后端分片回归：118 + 106 tests PASS；
- 前端 TypeScript/ESLint：PASS；Vitest：23 files / 130 tests PASS；
- fresh database：15 migrations、`foreign_key_check=[]`、`integrity_check=ok`；
- fresh hard-read-only 初审 `P0=0 / P1=1 / P2=0`：败者重放误杀活 attempt 的 F2 窗口已修复
  并补回归测试；定向复审 `P0=0 / P1=0 / P2=0`，五项 finding 全部关闭；
- 未执行 Windows 安装产物、PyInstaller 或 GUI smoke。

## 未完成边界

- 用户真实 AutoDL 网络与模型仓库访问尚未验证；
- 真实 QLoRA/resume/export/GGUF smoke 仍属于 MF-0 active matrix；
- WorkBuddy 机械索引任务因账户积分耗尽无交付，不构成代码验收阻塞。
