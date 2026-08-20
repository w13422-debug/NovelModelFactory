# MF-2 不可变 Training Dataset 与整书 split

## 目标与权威边界

MF-2 把 current、具名 `human_local` 批准且来源可复验的完整
`sample_record(items=0..N)` 发布为不可变 Training Dataset generation。合法空 Gold 记录必须经过
同一独立人工批准；教师、候选审核和 LLaMA-Factory 都不能替代 Dataset 发布权威。

Training Dataset 只含 `train` 与 `validation`，以 `work_id` 保证整书互斥。`model_selection` 与
sealed test 不进入训练 generation；最终 evaluation test 仍由 MF-6B 另行发布。

## 数据与发布闭环

- 一个 chunk 只有一个 sample-record root；修改产生 immutable revision；
- constituent candidate 必须是 current、人工接受、`exact_unique|manual` 且绑定可回查；
- 发布前执行来源、别名、污染、中文 n-gram、chunk overlap、分布和 work-level split 诊断；
- manifest root 承诺 members/files、contract/pipeline/toolchain、source materials、教师 profile/model/
  params/attempt receipts，以及 sample/candidate accepted/rejected/revoked 决策摘要；
- manifest 文件、train/validation JSONL、provenance 和 validation report 使用 nonreplace generation；
- 数据库先登记 `publishing` reservation，文件发布后再冻结；若数据库冻结失败，相同 orphan 可重放
  恢复，不同字节明确冲突；
- `validate_dataset()` 从 frozen DB members 重算 toolchain、来源、教师和决策权威，并闭合
  manifest—DB—JSONL—provenance—validation report；不能只接受 hash-coherent 自洽伪造。

## MF-0 与真实训练链

MF-0 registry 不再扫描任意 snapshot。只有 frozen MF-2 Dataset 可以确定性 materialize；创建实验时
还会再次回查 Dataset ID、root、manifest hash、snapshot、sidecars 与成员投影。

LLaMA-Factory 派生输入物理分离：

- `engine/train.jsonl` → `mf0_book_atom_train`；
- `engine/validation.jsonl` → `mf0_book_atom_validation`；
- YAML 的 `dataset` 只指向 train，`eval_dataset` 指向 validation；
- Windows runtime 分别上传两份文件，远端 runner 在调用 `llamafactory-cli train` 前复验两份 hash。

## 桌面工作台

MF-2 工作台支持 sample record 创建、revision、批准/拒绝/撤销、合法空 target、eligibility/QC、
污染与分布查看，以及显式确认后的不可变发布。发布后可查看 manifest、members 与 validations。
QLoRA 工作台只选择已由 MF-2 发布的 Dataset；dirty/busy 状态阻止错误切换。

## 最终验证

- Backend Ruff：PASS；
- Backend Pytest：329 passed；
- Frontend TypeScript/ESLint：PASS；
- Frontend Vitest：23 files / 129 tests passed；
- Vite production build：PASS；
- `git diff --check`：PASS（仅 Git 的 CRLF 提示）；
- fresh hard-read-only review 初审：P0=0 / P1=5 / P2=0；
- 第一轮修复复审：P0=0 / P1=1 / P2=0；
- 最终定向复核：P0=0 / P1=0 / P2=0。

现有 Starlette/httpx2 deprecation、Naive UI test stub 与 Vite chunk-size warning 为非阻塞项；未为
消除低收益 warning 扩大范围。按项目规则，本阶段未构建 PyInstaller、Windows EXE 或安装包。

## WorkBuddy 机械任务

任务 `nmf-mf2-p1-contract-checklist-20260813-v1` 已生成文件，但未满足 stable requirement ID、JSON、
免责声明和 confidence 契约，机械验收失败。它没有被用于架构判断或完成验收，也不会因上下文压缩
被重复提交。最终结论只依据当前源码、测试和独立复审。

## 下一阶段

进入 MF-4 AutoDL 连接与远端 preflight；已有 WorkBuddy 机械索引
`开发审计交付物（未随公开快照发布）`
只作为来源定位。MF-0 正式 200 Gold、真实基础模型比较、真实 AutoDL QLoRA/resume/export 和双 GGUF
smoke 仍未完成，不能由 MF-2 通过替代。
