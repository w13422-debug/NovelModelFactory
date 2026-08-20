# 发布说明（公开快照）

- 快照：2026-08-20
- 项目：NovelModelFactory 模型工厂
- 许可证：MIT
- 来源：NovelModelFactory 源仓库当前工作树（不含开发现场目录）

## 已执行检查

- 排除 `.git`、`cases`、`evidence`、`exports`、构建目录、缓存、数据库、凭据和模型权重
- 未发现开发机绝对路径或私钥标记
- `ruff check .`：通过
- MF-0/MF-1 定向后端测试：通过（仅有 Starlette/httpx 弃用警告）

## 尚未宣称

真实 AutoDL 连接、真实模型推理、真实 QLoRA 训练、resume/export/GGUF 双端验证仍需使用者自行完成；本快照不包含任何模型权重或小说原文。

\n