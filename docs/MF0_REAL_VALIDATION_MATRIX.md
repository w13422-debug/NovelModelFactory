# MF-0 真实模型与训练链验证矩阵

桌面基线通过不等于整个 MF-0 完成。以下全部完成后，才允许将 MF-0 标为完成。

## 固定供体版本

- LLaMA-Factory：`0bbe481e6e621527284d37f1e13a6b9556c303ec`
- llama.cpp：`153d324bcf86d220b235ca010eeb11213f32b5d1`
- ms-swift fallback：`c1da149fff8cf3f33c1904f61089e9fa22abc92e`
- LightEval 侧车：`64f4f5ae173626509fad6e477ca4ee56ebb26129`

主命令必须显式使用：

```bash
USE_V1=0 llamafactory-cli train train.yaml
USE_V1=0 llamafactory-cli export export.yaml
```

## 验证项

1. **F1 Toolchain bootstrap + preflight**：先通过 host preflight 绑定实例 marker，再由固定
   bootstrap runner 按固定 requirements hash 安装同一 toolchain lock 的 LLaMA-Factory、
   llama.cpp 与独立 venv；取得合法
   phase/runtime manifest 后，再在真实 AutoDL GPU 上冻结 driver、CUDA、Python、Torch、
   Transformers、PEFT、BitsAndBytes、Accelerate、Safetensors 和完整 `pip freeze`。
2. **F2 基础模型 A/B**：至少 5 部互斥 `model_selection/never-train` 中文作品，
   总计 150～300 个冻结 chunk；比较 Qwen2.5-7B-Instruct 与 Qwen3-8B non-thinking。
3. **F3 QLoRA smoke**：只对唯一胜者运行 smoke-only 数据集，禁止冒充正式训练集。
4. **F4 Resume**：生成完整 checkpoint，主动中断后从显式 checkpoint 继续并向前推进；
   fingerprint 任一字段变化必须拒绝续训。
5. **F5 Export/Merge**：用未量化基础模型导出 merged generation，LoRA 与 merged 均能加载。
6. **F6 GGUF**：merged HF → F16/BF16 GGUF → Q4_K_M；禁止二次量化；
   AutoDL 和本机各完成一次真实加载与生成 smoke。
7. **F7 Freeze**：最终只能有一个 `validated_model_template`。

## Qwen3 替换默认模型的硬门

以下全部预注册、全部通过，Qwen3 才能替换 Qwen2.5：

- `raw_work_macro_atom_f1` paired bootstrap 95% CI 下界大于 0；
- Schema 合法率、主体正确率差值下界均不低于 -1 个百分点；
- not-found 引文率差值上界不高于 +0.5 个百分点；
- critical atom recall 点估计不下降，差值下界不低于 -1 个百分点；
- 至少 100 个匿名判断，胜率差 CI 下界大于 0。

任一失败，默认保持 Qwen2.5。MF-0 tiny LoRA 只能标记 `smoke_only`；最终
`recommended` 门属于 MF-6B。

当前 Windows 控制面和打包 smoke 只能证明 bootstrap 协议可用，F1 仍需真实 AutoDL 收据。
操作与状态语义见 `MF0_AUTODL_TOOLCHAIN_BOOTSTRAP.md`。

## 控制实现与真实执行状态

截至本次封版，以下**软件控制纵切已经实现并通过本地测试、打包 smoke 与独立复核**：

- Frozen Dataset、TrainingSpec 与 Experiment 冻结；
- 七阶段 QLoRA `stepwise/automatic` 编排；
- automatic 崩溃窗口恢复；
- checkpoint manifest root 绑定的显式 resume；
- 产物 manifest、断点下载和本地损坏修复；
- Windows 本机 merged Q4_K_M `llama-cli` smoke 门禁。

但 F1～F7 中依赖外部 GPU、正式人工审核或真实模型产物的部分仍未执行：真实 AutoDL
preflight、双基础模型推理与盲评、真实 QLoRA 主动中断/resume、merge、Q4_K_M，以及 AutoDL
与 Windows 双端真实模型 smoke。控制代码存在不能替代这些真实证据。
