# MF-0F 真实模型验证执行入口

## 已冻结

- Qwen2.5-7B-Instruct：`a09a35458c702b33eeacc393d103063234e8bc28`
- Qwen3-8B：`b968826d9c46dd6066d109eabc6255188de91218`
- 模型、训练引擎和评测侧车：`backend/model_factory/mf0/config/model-candidates.lock.json`
- A/B 指标口径及替换硬门：`model-selection-gate.v1.json`
- 模型 raw response schema 与中文原子提取 prompt 已单独固定。

冻结 revision 只证明远端提交存在，不证明模型已经下载、可加载或适合任务。

## 准备 model_selection generation

先把至少五部**只用于模型选型、永久 never-train** 的中文小说放入一个独立来源目录。V1
MF-0 入口只接受 TXT/Markdown；EPUB/DOCX 的正式导入属于 MF-1。

复制并填写：

```text
config/mf0/source-set.example.json
```

生成 150～300 个冻结 chunk（默认 200）：

```powershell
Push-Location backend
& ..\.build-venv\Scripts\python.exe -m model_factory.mf0.selection `
  --source-root D:\MF0-Selection-Books `
  --spec ..\config\mf0\source-set.local.json `
  --output-root D:\MF0-Selection-Generations `
  --target-chunks 200
Pop-Location
```

输出目录采用 nonreplace publish；同一个 `generation_id` 已存在时拒绝覆盖。每部原书、UTF-8
decoded asset、逐字 chunk、offset、SHA-256 和 generation root 都会冻结。输出永久标记：

```text
partition=model_selection
training_eligibility=never
forbidden_uses=train, validation, evaluation_test, few_shot
```

上传或使用前重新验证完整 generation：

```powershell
Push-Location backend
& ..\.build-venv\Scripts\python.exe -m model_factory.mf0.validate_selection `
  D:\MF0-Selection-Generations\<generation-id>\manifest.json `
  --receipt D:\MF0-Selection-Generations\<generation-id>-validation.json
Pop-Location
```

验证器会重新计算 generation root、所有 member hash、冻结契约、作品/chunk 数量，并逐条检查
`decoded_source[start_cp:end_cp] == chunk`，并验证 raw→decoded、去重 identity、paragraph input
envelope 和 `paragraph_id`；额外文件、缺失文件和路径逃逸都拒绝。所有 offset 都是 decoded
canonical source 的 Unicode code-point offset。模型输出完整 `book-atom-candidate/v1`，其中
`paragraph_id_hint` 只是提示；binder 必须在输入的全部 paragraphs 中重新做 exact search，只有
唯一逐字命中才附加权威坐标。模型不得输出正式坐标、hash、重要性或批准状态。

## AutoDL 远端主机预检

从软件界面的“下载 AutoDL preflight runner”取得与当前软件 hash 绑定的脚本；源码开发时它位于
`scripts/remote/mf0_preflight.py`。把脚本上传到用户已手动启动的 AutoDL 实例。安装训练环境前：

```bash
python mf0_preflight.py \
  --phase host \
  --run-id host-001 \
  --workspace /root/autodl-tmp/novel-model-factory \
  --output /root/autodl-tmp/novel-model-factory/receipts/preflight-host.json
```

安装固定训练工具链后再次运行：

```bash
python mf0_preflight.py \
  --phase training \
  --run-id training-001 \
  --workspace /root/autodl-tmp/novel-model-factory \
  --output /root/autodl-tmp/novel-model-factory/receipts/preflight-training-001.json \
  --toolchain-lock /root/autodl-tmp/novel-model-factory/model-candidates.lock.json \
  --expected-toolchain-lock-sha256 f892b42cd51879826e8672b89ecb71df5ac3f503c88a396ac643bee59b5a0746 \
  --llama-factory-dir /root/autodl-tmp/novel-model-factory/src/LLaMA-Factory \
  --llama-cpp-dir /root/autodl-tmp/novel-model-factory/src/llama.cpp \
  --llama-cli /root/autodl-tmp/novel-model-factory/src/llama.cpp/build/bin/llama-cli
```

训练阶段 receipt 要求 torch、transformers、peft、bitsandbytes、accelerate、safetensors、datasets
全部**实际 import 成功**且 `torch.cuda.is_available()` 为真；仅存在 distribution metadata 不算
通过。上传的 lock SHA-256 必须与本机软件公开的 `model_lock_sha256` 一致；主训练引擎和
llama.cpp checkout 必须 clean 且 HEAD 等于 lock 中的固定 commit。`llamafactory-cli --help`、
`llamafactory-cli train --help`、`llamafactory-cli export --help`、LLaMA-Factory import path 和
`pip freeze` 都必须成功；locked checkout 下的 `llama-cli --version` 还必须报告与 lock 匹配的
llama.cpp commit 前缀，避免 clean checkout 中残留旧构建产物被误判为可用。receipt 使用唯一
run ID 和 nonreplace publish，已有 output 会拒绝覆盖。receipt 同时记录 GPU、driver、磁盘、
tmux、工具版本和完整 `pip freeze`。

## 尚不能声称完成

在真实 AutoDL receipt、两模型 Q4_K_M artifact、200 个 chunk 的 A/B、人工 Gold/盲评、唯一胜者
tiny QLoRA、主动中断/resume、merge/export、本机 GGUF smoke 全部存在之前，MF-0F 仍为进行中。

## QLoRA 工作台执行顺序

完成正式 Gold、真实 A/B 并由软件冻结唯一基础模型后，从桌面软件的 **QLoRA 训练与 GGUF**
工作台继续：

1. 导入已经由 Dataset 工具生成并冻结的 training manifest；
2. 选择已通过 training preflight 的 AutoDL Profile，填写受限 TrainingSpec；
3. 创建 Experiment，检查 readiness 后冻结；
4. 选择 `stepwise` 或 `automatic`，从 `acquire_base_model` 开始执行七阶段；
5. `train_qlora` 产生完整 checkpoint 后可以主动中断；选择该 attempt 执行“从 checkpoint
   续训”，软件会绑定 checkpoint manifest root；
6. 依次完成 merge、GGUF 转换、Q4_K_M 量化和 AutoDL `gguf_smoke`；
7. 下载 `merged + Q4_K_M + GGUF` 产物。单文件支持断点续传和损坏修复；目录型 adapter /
   merged HF 将在模型包阶段逐成员交付；
8. 选择本机真实 `llama-cli.exe`，执行 Windows local smoke。只有成功后 Experiment 才进入
   `local_verified`。

`automatic` 仍然只在服务端拿到上一阶段成功收据后继续。程序在阶段边界退出时，重新打开或
刷新工作台会恢复唯一持久化 frontier；不会跳过远端收据，也不会把断线当作成功。
