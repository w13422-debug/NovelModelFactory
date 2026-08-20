# MF-0 中文小说正文与章节切块重建

## 事故

旧 generation `mf0-selection-20260811-203152-0f5d74fd` 的 hash/offset 虽可回放，
但 selector 直接对整书做固定字符窗口，未识别正文与章节。它只能作为历史诊断证据，
不得再用于 Gold、正式 A/B 或后续模型选择。

## 复用选型

- 主干：Novel-Agent `paragraphs.py` 与 `chunker.py` 的原文 codepoint span、连续段落、
  章内合并思想；明确禁用 `structure.py` 的 hardcut 与 synthetic preface。
- 中文标题：`zh-chapter-splitter==0.1.0`（MIT，revision
  `d7e0dd0c008f19ba0e5e2fdcf7edb36ac8d3eecd`）的 strong heading patterns 与
  `extract_seq`；明确禁用它的清洗重写、auto orchestrator 和 fixed-window fallback。
- 拒绝：`MetaZeroDev/novel-chapter-splitter` 的四组规则在冻结五书上全部 0 命中；
  StoryWeaver/AnythingLLM 是全书语义或长度切块，不能提供章节硬边界。

## 冻结质量合同

1. 首个可靠章节前的内容全部排除；已知后记、附录、推广等尾料排除。
2. 只接受可靠序号序列；不可靠时 fail closed，禁止整书、固定窗口或伪前言回退。
3. 每个 chunk 仅由同一章节内连续、非空原文行组成；无 overlap，不跨章。
4. chunk、paragraph 与 chapter 坐标都是 decoded source Unicode codepoint offset，
   validator 从冻结原文重新解析并验证。
5. 结构 policy 作为 frozen generation member；policy hash 变化会让旧 generation
   自动变成 `superseded`。
6. 网文标题前缀中途变化时，只接受至少 20 个、序号高置信连续的替代前缀；允许一个
   可证实的 `正文 第N章` 桥接标题和拆开的末位数字。题外话在章内截断，推广/水印标记
   会使候选 chunk 被丢弃；异常长且边界未证实的末章直接失败。

## 新 generation

- ID：`mf0-selection-20260813-171144-a9093fe7`
- root：`f38961a5be048a32613cddd3f33e0b52b092436e922a2931643cf4deba1f070e`
- manifest SHA-256：`a5399430fea7c1476fd38300a9df66ac92c649524474fde173218f46c1ce6458`
- 5 书 / 200 chunks / 411 bound members
- validation：PASS；200/200 精确 source slice；跨章 0；非正文 marker 0；每书首/中/尾
  spot hash 已记录。
- 《卿本凶悍》恢复到 286 个正文章节；此前被启发式误删的正文已重新纳入结构解析，
  大结局后的 50,343 codepoints 番外/尾料不进入正式选择集。

机器证据：

对应验证收据属于开发现场，未随公开快照发布。

## 人工边界

程序验证只能证明来源、正文边界、章节边界和连续性，不能替代内容语义 Gold。
恢复人工审核前仍需人在工作台审阅新的 001–020；工作台按五书 round-robin 展示，
使首批覆盖 5/5 作品。每个队列项是独立抽样片段，相邻项不表示故事连续；连续性要求只
约束单个 chunk 内部。程序或 Agent 不代替用户批准/冻结。
