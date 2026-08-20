# 供体来源与改造边界

## 固定供体

- 仓库：本机只读 Novel-Agent 供体仓库（路径不进入提交）
- commit：`bf5accfc8ac5a5192f2b9e6cd488cf09c06e4769`
- tag：`novel-agent-delivery-NA-006`
- 提取方式：`git archive <commit> <allowlist>`
- 精确 allowlist 和每个供体 blob SHA-1 属于开发审计材料，未随公开快照发布。

## 已提取并改造

- `desktop/main.py`：动态 loopback、PyWebView 生命周期、单实例、异步关窗；
- `desktop/*.spec`：PyInstaller onedir 和 WebView 资源收集模式；
- `scripts/build_windows.ps1`：独立 venv、前后端构建和双 smoke；
- Vue/Vite/TypeScript/Naive UI 工程骨架；
- `backend/tests/desktop/test_shutdown.py`：关窗死锁回归测试。

## MF-1A 来源导入纵切

MF-1A 继续只从上述固定 `NA-006` commit 的精确 allowlist 提取行为，不导入
`novelagent` 包，也不打开供体数据库：

- TXT 原始字节解码、EPUB OPF/spine 与 ZIP 约束；
- 中文卷章、段落与确定性 chunk；
- stable ID、code-point 坐标、逐字 exact binder；
- 内容寻址来源资产、两阶段导入和证据回查；
- 前端 EvidencePopover 与来源审核交互模式。

具体供体文件、完整 blob SHA-1、实际落点和改造判断仍以
开发审计清单未随公开快照发布；模块级说明见 `../backend/model_factory/sources/DONOR_PROVENANCE.md`。

## 明确没有复制

- Novel-Agent `.git`、数据库、模型、引擎、凭据、缓存和构建产物；
- 小说项目、卷章场景、正文编辑器、人物资产和长篇 Memory；
- Novel-Agent 的 `novelagent` Python 包、SQL schema 与 prompts；
- NA-007 人物蒸馏导入增量。

## AutoDL 纵切新增依赖与参考供体

- `paramiko==4.0.0`：直接依赖；负责 SSH/SFTP，应用强制 RejectPolicy、禁止 ssh-agent
  和默认私钥发现；
- `keyring==25.7.0`：直接依赖；只接受 Windows `WinVaultKeyring`，没有明文 fallback；
- Hermes Agent `ssh-connection.ts`，SHA256
  `6971234d6707c8ae0c93fbc26aab871aa0862677d44a5724d6f0938bbfb2902e`：只参考目标
  校验、硬超时和错误分类。其 `accept-new`、ControlMaster、tunnel 和 system ssh 路线明确
  禁止吸收。

正式训练/量化继续遵循冻结设计：固定 bootstrap runner 直接安装并调用 LLaMA-Factory 主训练
引擎和 llama.cpp；ms-swift 仅为证据触发的备用，LightEval 仅为后续拆书原子专项评测侧车。
Model Factory 只实现 AutoDL 控制、收据和中文拆书业务契约，不实现训练循环或 GGUF 算法。
LLaMA-Factory 的 Python 依赖通过固定 Linux/Python 3.11/CUDA 12.4 平台生成的完整
hash requirements 闭包安装；不使用系统 site-packages，也不在 AutoDL 上实时解析浮动依赖。

## 改名与隔离

| 边界 | Novel-Agent | Model Factory |
|---|---|---|
| Python package | `novelagent` | `model_factory` |
| EXE/process | `NovelAgent` | `NovelModelFactory` |
| environment | `NOVEL_AGENT_HOME` | `MODEL_FACTORY_HOME` |
| data root | `%LOCALAPPDATA%\NovelAgent` | `%LOCALAPPDATA%\NovelModelFactory` |
| database | Novel-Agent own SQLite | `database\model-factory.sqlite3` |
| close hook | `__novelAgentFlushBeforeClose` | `__modelFactoryFlushBeforeClose` |

\n