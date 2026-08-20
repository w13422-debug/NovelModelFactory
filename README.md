# NovelModelFactory

中文小说专用的模型制作与评测控制面。项目当前只面向一个 V1 能力：
`book_atom_extraction`（从中文网文中提取可审核的拆书原子）。

> 这是**模型工厂**，不是 Novel-Agent 写作软件。两者独立运行、独立存储，本仓库不包含写作软件的业务代码。

## 当前包含

- FastAPI + SQLite 本地控制面与独立 migration
- Vue 3 + Naive UI 工作台
- TXT/EPUB 中文小说来源导入、章节边界和 code-point provenance
- 拆书原子候选、逐字引用绑定、人工审核与证据回查
- Qwen2.5/Qwen3 基础模型选型控制、匿名评测和 Gold 审核工作台
- 多教师候选生成、确定性校验、风险队列和审计收据
- immutable training dataset、QLoRA 任务编排与断点续训控制
- AutoDL SSH、host-key 校验、网络预检、FIFO 与远端任务回执
- Windows PyWebView/PyInstaller 桌面壳

## 状态边界

源码控制链和 mock/fixture 测试已覆盖 MF-0～MF-5 的主要流程；真实 AutoDL 账号、真实模型推理、真实训练产物与 GGUF 双端验证仍需使用者自行完成。因此本仓库不发布模型权重，也不把 fixture 结果宣称为真实训练结果。

## 快速开始（开发环境）

要求：Python 3.11+、Node.js 20+。

```powershell
# 后端
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r .\backend\requirements.txt

Push-Location backend
..\.venv\Scripts\python.exe -m ruff check .
..\.venv\Scripts\python.exe -m pytest -q
Pop-Location

# 前端
Push-Location frontend
npm ci
npm run check
npm run test
npm run build
Pop-Location
```

应用数据默认写入 `%LOCALAPPDATA%\NovelModelFactory`，也可以用 `MODEL_FACTORY_HOME` 或桌面启动器的 `--data-dir` 覆盖。AutoDL 凭据通过 Windows Credential Manager 保存，不应写入仓库。

## Windows 构建

整个项目完成后再执行：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_windows.ps1
```

输出目录为 `dist\NovelModelFactory\`。构建产物、模型权重和运行时数据库不会进入 Git。

## 目录结构

```text
backend/    FastAPI、SQLite migration、模型工厂服务与测试
frontend/  Vue 工作台（实际目录名为 frontend/）
desktop/    PyWebView/PyInstaller 启动器
scripts/    Windows 构建和 AutoDL 远端脚本
config/     可复制修改的配置示例
docs/       MF-0～MF-5 设计与操作文档
```

## 数据与版权边界

本仓库只发布程序代码、配置示例、schema、prompt 和文档，不发布小说原文、人工 Gold、数据库、AutoDL 凭据、模型权重或任何本地运行时产物。使用第三方模型、小说文本和训练框架时，请分别遵守其许可证与内容授权要求；第三方来源记录见 `docs/DONOR_PROVENANCE.md` 及各组件的 provenance 文件。

## 贡献

见 [CONTRIBUTING.md](CONTRIBUTING.md)。安全问题请看 [SECURITY.md](SECURITY.md)。

## 许可证

本项目采用 [MIT License](LICENSE)。第三方依赖和模型仍受各自许可证约束。

\n