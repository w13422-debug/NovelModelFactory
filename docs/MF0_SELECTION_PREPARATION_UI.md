# MF-0 一次性模型选型数据入口

## 作用

桌面控制台现在可以直接选择本机 TXT/Markdown 中文小说，冻结为一次性的
`model_selection / never-train` generation。用户不再需要手写 source-set JSON 或运行 CLI。

这一步只准备 Qwen2.5-7B 与 Qwen3-8B 的公平 A/B 输入，不会训练模型。

## 使用规则

1. 点击“选择 TXT / Markdown 小说”；
2. 至少选择5部彼此不同的完整中文小说；
3. 核对自动填写的作品名，可补充作者；
4. 选择150～300个 chunks，默认200；
5. 勾选永久隔离确认；
6. 点击“冻结选型数据”。

确认后的整部作品永久禁止进入：

- train；
- validation；
- evaluation_test；
- few-shot。

创建后的 generation 不允许覆盖。重新执行会建立新的 generation，不会修改旧版本。

## 支持范围

- 文件：`.txt`、`.md`、`.markdown`；
- 编码：UTF-8、UTF-8 BOM、GB18030 自动识别；
- 内容：仅以中文为主且具备足够长度的完整小说；
- 每部作品至少分配一个 chunk；
- 重复原始字节、重复解码文本及跨编码/换行/NFC 伪重复均拒绝。

## 本地位置

默认输出：

```text
%LOCALAPPDATA%\NovelModelFactory\workspace\mf0\model-selection\generations\<generation_id>
```

每个 generation 包含：

- 原始字节资产；
- 解码后的 UTF-8 资产；
- 逐 chunk 原文；
- 带稳定 paragraph ID 和 Unicode code-point 坐标的模型输入；
- 固定 model lock、selection gate、response schema、prompt 和 source-set；
- 带 root hash 的不可变 manifest。

界面只有在 builder 内部完整验证、API 再次复核都通过后才显示“冻结并完整校验通过”。

## 当前边界

- 尚未替用户选择正式5部作品；
- 尚未生成真实的200个选型 chunks；
- 尚未调用 Qwen2.5/Qwen3；
- 尚未连接 AutoDL；
- 不能把本入口或其空 generation 列表称为完整 MF-0。
