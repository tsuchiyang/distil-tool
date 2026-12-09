# Distil-Tool

把一句能力需求编译成可调用的 Agent Skill。Distil-Tool 搜集可读教师、检查当前工作流已有的能力、提取会改变行动的专家判断，并用同任务的有／无 Skill 试跑验证增量。

## 使用

安装本项目的 Codex 入口。需要 Python 3.10+ 和已登录的 Codex CLI。以下命令在项目目录运行。

```powershell
uv run --no-project python -m distil_tool install-agent-skill
```

也可以用 `python -m distil_tool`。安装使用当前 Codex 的 Skill 目录。在新聊天中输入下面的请求。

```text
$distil-tool 我要一个摄影构图 Skill
```

也可以直接用 CLI 发起同一个请求。

```powershell
uv run --no-project python -m distil_tool run "我要一个摄影构图 Skill"
```

默认在当前项目的 `.distil/runs/` 下生成结果。可用 `--project` 指定实际工作目录，`--teacher` 补充原始参考，`--context` 和 `--history` 补充关联项目和历史。各来源选项可以重复。已有测试题时用 `--benchmark`。结果包含 Skill 文件夹、可解包的 `.skill` 归档和简要报告。运行中断后用 `resume <run-dir>` 复用已冻结的来源、候选和已完成的试跑。

Distil-Tool 在编译前检查本地 Skill 和公开目录，读取候选的 `SKILL.md` 及可读的脚本、参考文件和依赖声明。它使用 [find-skills](https://github.com/vercel-labs/skills/blob/main/skills/find-skills/SKILL.md) 同一个 [skills.sh 查询入口](https://github.com/vercel-labs/skills/blob/main/src/find.ts)，由 Python 发出只读请求。普通网页检索也会收集公开 Skill 源文件。使用 `--no-discovery` 可关闭自动联网查找，使用 `--no-context` 可跳过本地自动扫描。

## 交付与验证

- `skill-discovery.json` 记录候选的源码位置、已读文件、覆盖范围、依赖与选定的对照 Skill。选定后，同一批开发和保留用例比较原模型、原模型加载现成 Skill、原模型加载新 Skill。评审使用相同标准匿名评分。现成 Skill 的文件作为文本输入，评测覆盖在这些输入下的行为。
- `recommendation` 记录复用、使用蒸馏扩展或使用新 Skill 的建议。现成 Skill 已覆盖需求时可直接交付来源和评测。新 Skill 有现成对照时，`validated` 还需要在保留题上显示相对现成 Skill 的增量，且必需项无回退。
- `result.json` 和 `RESULT.md` 记录选中的候选、新增决策、证据范围、测试结果和限制。`validated` 表示开发和保留用例均满足本次必需条件，保留用例有可测增量。`candidate` 需要更多增量或质量证据。`inconclusive` 可恢复未评分的试跑。`already_covered` 表示证据指向现有技能复用。
- `corpus.json` 保留来源、哈希、文本或提取片段及读取缺口。每轮的 `distillation.json` 记录教师筛选、逐项差分、可核查锚点、失败类别和修订。可移植包保留生成的执行说明、必要资源和已用的公开来源链接。
- 独立复核检查题面与必需评分项是否相符，并核查编译后的关键动作是否与引用证据一致。自动生成的测试在有问题时会修订一次。`benchmark-contract.json` 记录题面问题和参考答案的解析结果。存在争议的评分项保留在评估记录里，不作为 Skill 修复依据。
- 开发样本驱动重蒸馏。选定候选后才执行保留样本。每对试跑使用相同题目和输入、相同求解模型、不同 Codex 会话。运行器把编译后的技能内容交给有技能的一侧，记录提示与输出哈希。这里测量加载后的行为，Codex 的发现与调用另行检查。
- 保留题暴露实质失败时，可用 `redistill <run-dir>` 从原来源、编译后的 Skill、失败答复和诊断开启新一轮。可用 `--benchmark` 指定新保留题，或 `--teacher` 补充针对性来源。原测试记录可追溯。
- `validation_scope` 记录归档字节核验、输入媒介、配对答复和评估契约的实际覆盖范围。它也标明原生 Skill 调用及目标环境效果是否纳入本次测试。
- 有明确预期时用 JSON 指针断言任务结果。其它标准由独立新会话匿名比较，并保留实际观察、平手和运行错误。`blind-review.json` 供真人或外部评估；用 `review <run-dir> <review.json>` 导入与原始输出哈希绑定的结果。真人选择可主导个人取舍，任务断言和模型结果仍可复查。

## 范围

- 自动查找相关的本地项目文档、已装 Skill 和同项目近期 Codex 消息。可读的历史由实际文件和宿主授权决定，跳过的来源可在记录里查看。相关片段用于已登录 Codex 的推理，记录留在本地运行目录。
- 文本来源包括 GitHub 文件与 README、公开 HTTPS HTML、Markdown、JSON、文本和已有字幕。PDF、视频或交互页面可由宿主提取带页码、时间码或片段来源的证据。现有 Codex 登录提供生成、搜索和试跑。
- 一次评估的结论适用于该任务和模型。视觉测试可附实际图片。生成、导出、真人审美与客户端触发各需要相应测试证据。

## 开发与记录

```powershell
uv run --no-project python -m unittest discover -s tests -v
uv run --no-project python -m distil_tool validate skills/distil-tool
```

## 从一个小例子开始

代码需要 Python 3.10 或更高版本。测试、校验和安装入口都能离线使用。生成候选 Skill 和模型对照评估需要已登录的 Codex CLI。默认的本地项目或历史检索可用 `--no-context` 关闭，外部 Skill 发现可用 `--no-discovery` 关闭。

```sh
python -m pip install .
distil-tool validate skills/distil-tool
distil-tool install-agent-skill
distil-tool run "检查库存导入表中的数量字段" --teacher examples/quantities/teacher.md --benchmark examples/quantities/benchmark.json --no-context --no-discovery
```

[示例规则](examples/quantities/teacher.md)使用虚构的输入。你可以调整规则，再用[开发题和保留题](examples/quantities/benchmark.json)检查行为变化。运行证据存入当前工程的 `.distil/`。仓库代码使用 [MIT 许可证](LICENSE)。
