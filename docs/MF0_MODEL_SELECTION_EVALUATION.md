# MF-0 确定性评分、匿名 A/B 与唯一基础模型选择

## 目标与边界

本纵切承接已经完整冻结的两份基础模型输出，只解决一次性基础模型选型：

当前真实选型 generation 恰好包含 5 部作品、200 个 chunk；这是本轮实际输入，
不是接口写死的数量。通用选型合同仍接受 150～300 个 chunk，并要求至少覆盖 5 部作品。

```text
Qwen2.5 与 Qwen3 对同一冻结 generation 的原始输出
→ 严格解析与逐字 Quote 定位
→ 按作品配对 Bootstrap 的确定性评分
→ 100 个主判断 + 10 个重复控制样本的匿名 A/B
→ 全部判断冻结后揭盲
→ 后端按预注册门生成唯一基础模型选择
```

它不启动新的 AutoDL 任务，不训练 LoRA，也不替代 MF-6 的 Base/LoRA 正式评测。评分完全
使用已冻结的本地 Run Bundle、输出 Bundle、Gold generation 和选型门，前端不能上传分数、
阈值或胜者。

## 确定性评分

### 冻结输入复核

建立 Study 前，服务端重新验证：

- pair 恰好包含锁定的 `qwen25-7b-instruct` 和 `qwen3-8b-nonthinking`；
- 两份输出均完整覆盖冻结的 200 个 chunk；
- Run Bundle、输出 Bundle、manifest、成员大小和 SHA-256 均一致且为闭世界；
- 两候选绑定相同的 selection、Gold、response schema、gate 和 runtime manifest；
- Gold 仍为 frozen，全部 record 与来源逐字定位仍可重建；
- frozen gate 必须逐字段匹配 MF-0 预注册合同。

评分接口不接受文件路径、模型输出、Gold、指标或阈值作为请求参数。全软件只有一个
`challenge_slot=1`，因此不能通过建立第二个 Study 反复挑战或挑选有利结果。

### 严格解析与匹配

- 只接受 OpenAI-compatible wrapper 中的 `book-atom-candidate/v1` 严格 JSON；
- 非法 wrapper 或非法 schema 作为空预测进入分母，不能删除坏样本；
- Quote 只允许在规范来源段落中逐字且唯一命中；零命中与多处命中都不能获得 TP；
- 坐标使用 Unicode code point 的 `[start_cp, end_cp)`，不是 UTF-16 code unit；
- 匹配键固定为
  `work_id + paragraph_id + start_cp + end_cp + atom_kind`；
- 相同键执行一对一最大基数匹配；重复预测自然成为 FP；
- 空 Gold 且空预测的 F1 为 1；无可评分主体或 critical Gold 时指标为 N/A，不能伪造为 0
  或 1。

主指标和次级指标都按作品等权聚合。比较方向固定为 `Qwen3 - Qwen2.5`，按 `work_id`
进行 10,000 次 paired bootstrap，seed 固定为 `20260811`。评分写入不可覆盖的
`score-receipt.json`，并由 SQLite 保存文件哈希和 root hash 锚点。

## 匿名 A/B

### 队列

- 100 个互异主判断覆盖全部 5 部选型作品；
- 10 个重复控制样本只用于报告一致性，不在事后新增选择硬门；
- Qwen2.5/Qwen3 位于 A 侧的主样本数量各 50；
- 重复控制样本反转 A/B 位置，用真实候选归一化后计算一致性；
- 每项判断包含证据、主体、过度推断、分类、粒度、遗漏和总体 7 个维度；
- 判断可在冻结前修订，每次修订写入新的不可变 revision；冻结后不能修改。

### 揭盲前信息边界

匿名条目 API 和 DOM 只显示原文、输出 A/B 的规范候选、定位状态及错误码。揭盲前不得
出现：

- candidate ID、模型仓库或 revision；
- 输出 manifest、文件路径、提交顺序；
- 模型名、自动分数、成本或速度；
- 无效响应的原始内容。

完成全部 110 项判断后才能冻结并揭盲。冻结过程首先把 Study 原子切换为
`finalizing`，因此程序在生成终态收据时崩溃，可以用同一审核者标识幂等重试，不会重新开放
盲评。

## 唯一模型选择

前端没有胜者单选框。服务端在揭盲后执行冻结 gate：

1. 原子 F1 的 CI 下界严格大于 0；
2. Schema 有效率差的 CI 下界不低于 -1 个百分点；
3. 主体准确率差的 CI 下界不低于 -1 个百分点；
4. not-found rate 差的 CI 上界不高于 +0.5 个百分点；
5. critical recall 点差不低于 0，且 CI 下界不低于 -1 个百分点；
6. 匿名主判断不少于 100，盲评净胜率 CI 下界严格大于 0。

只有全部 gate 都适用且通过，Qwen3 才替换 Qwen2.5。任一 gate 失败或 N/A 都固定保留
Qwen2.5，不能产生“双默认”或由用户手选胜者。揭盲收据和最终选择报告均不可覆盖，并绑定
评分、Gold、两份输出和 gate 的哈希。

## API

```text
GET  /api/v1/mf0/evaluation/studies
GET  /api/v1/mf0/evaluation/selected-base
POST /api/v1/mf0/evaluation/studies
GET  /api/v1/mf0/evaluation/studies/{study_id}
GET  /api/v1/mf0/evaluation/studies/{study_id}/blind-items/{ordinal}
PUT  /api/v1/mf0/evaluation/studies/{study_id}/blind-items/{item_id}/decision
POST /api/v1/mf0/evaluation/studies/{study_id}/finalize
```

## 真实执行状态

本纵切的通过只能证明本地控制、评分、匿名化、冻结和选择规则可运行。只有用户完成正式
Gold 审核、真实 AutoDL 双模型推理以及全部匿名判断后，软件才会生成真实的基础模型选择
结论。在此之前不得声称 Qwen2.5 或 Qwen3 已经胜出，也不得声称 QLoRA、resume、merge、
GGUF 或最终 `recommended` 模型已经完成。
