# MF-0 AutoDL Profile 与 Preflight 纵切

## 目标

这一纵切把 Windows 控制端连接到用户已有的 AutoDL 实例，并真实执行现有
`host`/`training` preflight runner。它不是完整训练平台，也不代表模型训练、resume、
export 或 GGUF 已经完成。

## 用户流程

```text
粘贴 AutoDL SSH 命令
  → 严格解析 host/port/user/key path
  → 创建本地 Profile，secret 写入 Windows Credential Manager
  → 不认证地探测 host key
  → 用户核对算法与 SHA256 指纹并精确确认
  → 重新探测，确认内容仍一致后写入独立 known_hosts
  → 认证并核对远端 instance marker
  → 上传固定 runner/model lock 并校验哈希
  → 执行 host 或 training preflight
  → 校验 receipt 后保存 stdout/stderr/receipt 与状态
```

界面入口位于主窗口的“AutoDL 实例与环境预检”区域。用户可以查看 Profile、重新核对
已确认指纹、选择 preflight 阶段并查看历史记录。

## 安全与真实性边界

- 密码和私钥口令只进入 Windows Credential Manager；SQLite、API 和日志不保存 secret。
- 私钥只保存用户选择的原路径，不复制私钥文件。
- 第一次 host-key probe 不认证，也不读取凭据。
- 不使用 `AutoAddPolicy`、`WarningPolicy`、`accept-new`、ssh-agent 或默认私钥发现。
- 已确认 host key 发生变化时硬阻断；当前版本不提供覆盖按钮。
- 每个 Profile 使用独立的 app-owned known_hosts 文件。
- 远端工作根固定为 `/root/autodl-tmp/novel-model-factory-v1`。
- 远端 `instance.json` 缺失、损坏或变化时按绑定状态阻断。
- 只有 receipt 的 schema、run_id、phase、runner hash、toolchain lock 和 exit code 全部
  一致，才可能写成 `succeeded`。
- SSH 在命令启动后断线时写成 `remote_unknown`，不自动重跑。
- 远端命令同时排空 stdout/stderr，并使用独立 monotonic deadline；超时主动关闭 channel
  后写成 `remote_unknown`，不依赖 Paramiko 无超时保证的 `recv_exit_status()`。
- `request_id` 幂等回放只返回原 attempt，不重复执行远端命令。

## 本地数据

SQLite migration：

- `remote_instance_profile`：连接端点、认证类型、credential reference、host-key pin、
  instance marker 和 revision；
- `autodl_preflight_attempt`：append-only attempt、输入指纹、远端相对路径、receipt hash、
  exit code 和错误码。

文件：

```text
%LOCALAPPDATA%\NovelModelFactory\
├─ database\model-factory.sqlite3
├─ ssh\known-hosts\<profile-id>
└─ workspace\autodl\preflights\<attempt-id>\
   ├─ stdout.bin
   ├─ stderr.bin
   └─ receipt.json          # 仅远端返回合法 receipt 时存在
```

## API

```text
POST /api/v1/autodl/profiles/parse-ssh
GET  /api/v1/autodl/profiles
POST /api/v1/autodl/profiles
POST /api/v1/autodl/profiles/{id}/probe-host-key
POST /api/v1/autodl/profiles/{id}/preflight
GET  /api/v1/autodl/preflights
GET  /api/v1/autodl/preflights/{id}
```

## 开源复用

- Paramiko：SSH host-key probe、RejectPolicy、认证、SFTP 和远端命令执行；
- keyring：Windows Credential Manager；
- Novel-Agent 已验收桌面供体：PyWebView 生命周期、FastAPI/Vue 桌面骨架和
  PyInstaller smoke；
- Hermes Agent SSH 供体：只参考端点校验、硬超时和错误分类；明确不吸收其
  `StrictHostKeyChecking=accept-new`、ControlMaster、tunnel 和 system ssh 路线。

正式训练阶段将直接调用固定版本的 LLaMA-Factory；GGUF 转换、量化和推理 smoke
直接调用固定版本的 llama.cpp，不在 Model Factory 内重写训练器或量化器。

## 验证与未完成项

本地门包括 Ruff、pytest、Vue TypeScript/ESLint、Vitest、Vite production build、
PyInstaller onedir、打包 API/database smoke、打包 WinVaultKeyring 写入/读取/删除回环以及
真实 GUI 关窗 lifecycle smoke。

这些本地门只能证明控制契约和打包完整性。必须连接用户真实 AutoDL 实例并取得合法的
`host` 与 `training` receipt 后，才能完成 `mf0f_autodl_toolchain_preflight`。Fake、mock、
Windows negative-control 或 tiny smoke 均不得标为真实通过或 `recommended`。
