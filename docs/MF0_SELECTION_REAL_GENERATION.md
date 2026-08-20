# MF-0 本地真实模型选型集

Model Factory 已使用用户提供的五部互不相同的中文小说，生成一份真实的
`model_selection/never-train` 冻结 generation。原书与逐字 chunk 只保存在
`%LOCALAPPDATA%\NovelModelFactory`，不进入 Git。

## 冻结结果

- generation：`mf0-selection-20260811-203152-0f5d74fd`
- 作品数：5
- chunk 数：200
- member 数：410
- root SHA-256：`040418c68cc72d0633582d7fd3952c0c14c8077a7a0ba99c68eb25b6b55eb270`
- raw output contract：`book-atom-candidate/v1`
- partition：`model_selection`
- training eligibility：`never`
- 禁止用途：`train`、`validation`、`evaluation_test`、`few_shot`

## 真实数据发现并关闭的缺陷

部分来源包含 CRLF。Windows 的 `Path.read_text()` 会把 CRLF 转换成 LF，导致冻结
generation 的 Unicode code-point 坐标与逐字 chunk 在复验时错位。验证器现改为从原始
UTF-8 字节显式解码，完整保留换行；新增 CRLF 端到端回归测试，重新生成后 200 个 chunk
全部通过逐字 source-slice 校验。

首次真实代际还暴露了早期简化 response schema 与已冻结设计不一致。软件现使用完整
`book-atom-candidate/v1`：原子类型、标题、观察/解释、适用范围、限制、逐字引用、
非权威 paragraph hint、人物称呼/角色及双置信度均已进入正式 schema；模型明确不得输出
坐标、hash、重要性或审批权限。旧代际
`mf0-selection-20260811-201638-0b788fae` 保留为 `superseded` 诊断证据，禁止进入正式 A/B。
界面会分别统计 current 与 superseded generation。

## 当前边界

这份 generation 已满足 MF-0 的本地选型输入门槛，但尚未上传 AutoDL，也尚未产生
Qwen2.5-7B/Qwen3-8B 推理结果、人工 Gold 或匿名盲评结果。它不能证明基础模型选型或
模型训练已经完成。
