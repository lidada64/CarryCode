# CarryCode

一个尽量小的终端 agent loop：核心只用 Python 标准库，Skill 发现用 PyYAML。模型可以调用 12 个工具（`bash` / `read_file` / `write_file` / `edit_file` / `glob` / `grep` / `update_plan` / `load_skill`，再加 4 个管理只读子 agent 的工具），看结果，再决定下一步；需要同时查几件事时，它还能派只读子 agent 出去。

除了每轮追加的会话文件，还有两层跨轮、跨会话的东西：项目里的 `CaAgent.md` 固定规则，和按项目隔离、存在用户目录里的项目记忆。计划状态、子 agent 记录仍然只在内存里（计划快照会随压缩快照落盘）。入口在 `carrycode/__main__.py`，请求在 `carrycode/model.py`，循环在 `carrycode/agent_loop.py`，会话文件的读写与恢复在 `carrycode/session_store.py` 和 `carrycode/session_history.py`，压缩在 `carrycode/compact.py`，子 agent 在 `carrycode/subagents.py`，工具都在 `carrycode/tools/` 下（一个工具一个文件），审批在 `carrycode/permissions.py`，system 组装在 `carrycode/prompt.py`，本地 Skill 在 `carrycode/skills.py`（发现与加载）和 `carrycode/skill_context.py`（目录段），固定规则在 `carrycode/rules.py`，项目记忆在 `carrycode/memory.py`（存储、筛选、提取、整理）和 `carrycode/memory_context.py`（注入块与版本）。

## 跑起来

```powershell
cd CarryCode
pip install -e .        # 只为了 PyYAML（Skill 用）；不装也能跑，只是 Skill 停用
.\run-carrycode.cmd
```

还没有 API key、或者只想先玩一下会话保存/恢复：`.\run-session-demo.cmd`（本地假模型，不联网、不花钱，见本节末尾）。

不带任务参数就进对话框，一行一条任务：

```
● deepseek-v4-flash  ·  https://api.deepseek.com/anthropic  ·  ask  ·  会话 20260405-153012-1a2b3c4d
输入任务回车发送；/help 看命令，/exit 退出。

› 用 glob 找出所有 .py 文件，读出最大的那个的前 20 行
→ glob: {"pattern": "**/*.py"}
← ok · 156 字符
…

› 把刚才那个文件第 3 行的注释改成中文
（接着上一轮的上下文，不用重新说一遍）
```

| 命令 | 作用 |
|---|---|
| `/help` | 看命令 |
| `/plan` | 看当前计划（只读，不打印到聊天记录里） |
| `/memory` | 看项目记忆目录：条数、类型、来源、整理进度（只读） |
| `/context` | 看上下文占用：窗口、已用、用量锚点、估算系数 |
| `/compact` | 立刻压缩一次上下文（快照写进会话文件） |
| `/sessions` | 列出当前工作目录下的会话：ID、时间、轮数、第一个问题 |
| `/resume <id>` | 恢复一条会话：只回放对话文字（工具步骤不回放），再接着往下聊 |
| `/new` | 开一段新会话（历史和计划清空，子 agent 关掉，旧记录保留） |
| `/exit`（或 Ctrl-D） | 退出，释放会话写锁 |
| Ctrl-C | 中断当前这一轮；已经执行的部分留在会话里，不会整轮丢掉 |

历史一直留在同一个 `messages` 里，所以后面几轮能接着前面聊；请求开头那段原样不动，也能接着吃前缀缓存。每一轮都写进会话文件，退出时会打印恢复用的 ID：

```
（会话 ID：20260405-153012-1a2b3c4d）
（接着聊：python -m carrycode --resume 20260405-153012-1a2b3c4d）
```

也可以一次性跑完就退出（同样会保存，并打印 ID）：

```powershell
python -m carrycode "看看当前目录有什么文件"
python -m carrycode --resume 20260405-153012-1a2b3c4d            # 恢复后进对话框
python -m carrycode --resume 20260405-153012-1a2b3c4d "接着改"   # 恢复后直接跑这一轮
```

想先直观感受一下保存、中断和恢复，不需要 API key 也不用联网：

```powershell
.\run-session-demo.cmd
```

它起一个本地假模型，用真正的 CLI 跑五个独立进程：两轮完整对话 → 一轮执行到一半被强杀 → 三次 `--resume`（其中一次再恢复，验证幂等）→ 再把会话文件逐行打出来。全部数据落在 `.demo/`，不碰 `~/.carrycode`。

想看固定规则和项目记忆怎么工作（同样不联网、不要 key）：

```powershell
.\run-memory-demo.cmd
```

它用本地假模型跑真正的 `run_turn` 和真正的会话文件，依次演示：三份 `CaAgent.md` 的覆盖顺序 → 用户说偏好后轮后提取 → 次轮筛选并注入 → 压缩后摘要后面仍然有记忆 → 重启恢复不重复追加 → 同一项目的新会话复用记忆。全部数据落在 `.demo-memory/`。

## 配置

读仓库根的 `.env`，同名环境变量优先级更高：

```
ANTHROPIC_API_KEY=sk-...
ANTHROPIC_BASE_URL=https://api.deepseek.com/anthropic
ANTHROPIC_MODEL=deepseek-v4-flash
```

`CARRYCODE_MODEL` 也认（兼容旧配置）。没有 `.env` 时直接用环境变量即可。

会话文件默认写到 `~/.carrycode/sessions/`；`CARRYCODE_SESSION_DIR` 可以换根目录（测试、演示用，见下面的“会话保存与恢复”）。项目记忆默认写到 `~/.carrycode/memory/`；`CARRYCODE_MEMORY_DIR` 可以换根目录。

## 它怎么工作

1. 每轮开头组装一次系统提示（`prompt.py`），和任务、12 个工具的定义一起发给模型；
2. 模型返回 `tool_use` 就交给 `dispatch()`：查名字、跑函数、把结果变成 `tool_result` 回传；
3. 重复直到 `stop_reason` 不是 `tool_use`，打印最终回答；一回合最多 12 次模型请求，用满后再要一次不带工具的收尾请求（不计入这 12 次）。

assistant 的原始 content blocks（含 thinking）原样进历史——DeepSeek 的 Anthropic 兼容端点要求这样回传。

### 系统提示怎么组装

system 在一个回合开头组装一次（`carrycode/prompt.py`），整轮原样复用；下一轮按当时的环境、`CaAgent.md`、Skill 目录重新组装。五个 section 顺序固定，空的那段直接不出现：

| 顺序 | section | 内容 |
|---|---|---|
| 1 | `identity` | 身份和语言风格（解释用中文，代码与路径保持原样） |
| 2 | `work_rules` | 工具用法、审批、计划规则、子 agent 约束、项目记忆优先级 |
| 3 | `environment` | 工作区、操作系统、命令走 `cmd` 还是 `sh` |
| 4 | `project_rules` | 本回合的 `CaAgent.md` 快照（见下面的「固定规则」） |
| 5 | `skill_catalog` | Skill 的名字、来源、简介；正文按需 `load_skill`（见「Skill」） |

工具 schema 继续走 API 的 `tools` 字段，不复制进提示词。主 agent 和这一轮起的子 agent 用同一份规则与目录快照（子 agent 是白名单视图），但子 agent 的 system 是另一套 section：只读、只能用 `read_file` / `glob` / `grep` / `load_skill`，看不到 `bash`、`spawn_agent` 这些说明。

**计划不在 system 里**。计划每一步都可能变，放进 system 等于每一步换一次请求开头，同一条用户提示的前后两份请求还会收到不同的固定指令。现在 system 只有稳定规则，计划以快照形式出现在消息里：`update_plan` 的结果就是最新完整清单；压缩、恢复或回退让上下文里少了当前快照时，下一份请求之前补一份（见下面的「计划」）。

同一份快照重复组装逐字相同；system 的变化只来自环境、规则文件或 Skill 目录的变化，且都在下一轮生效。这里不承诺服务端一定命中前缀缓存：命中取决于实际服务，设计上只保证「同一回合内 system 不变、历史只追加」。

恢复和压缩之后都按冷启动算。恢复只回放对话文字，原来的工具调用、工具结果和内部上下文不在新请求里，前缀从第一处缺失就断开，跟计划恢不恢复无关；压缩换掉整段历史，同理。

### 会话保存与恢复

一个会话一个 JSONL 文件，按行追加；默认位置：

```text
~/.carrycode/sessions/<工作区绝对路径的稳定哈希>/<会话 ID>.jsonl
```

`CARRYCODE_SESSION_DIR` 可以换根目录（测试和演示用）。工作目录按规范化绝对路径哈希隔离，所以同一个目录只看得见自己的会话；首行还记着实际 `cwd`，恢复时会再核一遍。会话 ID 是可排序的本地时间 + 随机尾巴，只认这一种格式，不接受路径。

每行一条 JSON，公共字段 `v` / `type`，除首行外都带 `turn`：

```jsonl
{"v":1,"type":"session","id":"...","cwd":"...","created_at":"...","model":"..."}
{"v":1,"type":"message","turn":1,"message":{"role":"user","content":[...]}}
{"v":1,"type":"message","turn":1,"message":{"role":"assistant","content":[...]}}
{"v":1,"type":"tool_start","turn":1,"tool_use_id":"a"}
{"v":1,"type":"tool_result","turn":1,"result":{"type":"tool_result",...}}
{"v":1,"type":"turn_end","turn":1,"outcome":"completed"}
```

| 记录 | 存什么 |
|---|---|
| `session` | 首行：ID、规范化工作目录、创建时间、模型标识（不含凭据） |
| `message` | 用户提问，或 assistant 的完整原始 blocks（thinking、tool_use、未知 provider 字段都保留） |
| `tool_start` | 工具进入执行边界；只有调用 ID，入参在 assistant 消息里 |
| `tool_result` | 工具返回的原始 result block（原文，不是终端上那行摘要） |
| `turn_end` | `completed` / `incomplete` / `interrupted`；状态不等于工具成功 |
| `recovery` | 恢复时补的合成结果：哪个调用是“未知”、哪个是“没开始” |
| `compact` | 压缩快照：模型可见历史从这里重建（见下面的「上下文压缩」） |
| `memory_inject` | 追加进上下文的一块项目记忆：实际正文 + 条目 id、修订号、名字（见下面的「项目记忆」） |

写入顺序：

1. 用户提问先写，写成功才发模型请求；
2. 拿到完整 assistant 响应，先保存原始 blocks，再执行其中的工具；
3. 每个工具执行前写 `tool_start`，返回后立刻写 `tool_result`，两条都 fsync；
4. 收尾时写 `turn_end`。任何一次写失败都立刻停手、报错，不假装已经保存——已经发生的文件副作用不回滚。

跨进程用独立的 `<id>.lock` 加操作系统文件锁（Windows `msvcrt`、POSIX `flock`）：一个会话同时只有一个写入者，第二个进程会被明确拒绝，而不是悄悄换一个新会话。锁文件留着不删，判断占用只看锁，不看文件在不在；进程被杀时操作系统释放锁。

恢复规则：

- 展示按文件顺序、按轮次拼出用户问题、assistant 文本、工具名 + 入参、工具结果原文。恢复会话时只显示用户问题和 assistant 回答，工具调用、结果、内部提示和记忆注入都不展开；完整记录仍然在 JSONL 里。
- 最后一个没有 `turn_end` 的轮次算未完成：已经记下的内容全部保留。有 `tool_start` 没结果的调用标成“结果未知，可能已产生副作用”，没有 `tool_start` 的调用标成“未执行”；状态写进 `recovery` 记录，中断轮次另写 `turn_end(interrupted)`。恢复的模型上下文只回放对话文字，不再拼这些合成结果，警告照旧打印。
- 第一次恢复会把恢复标记写回文件；再次恢复结果一样，不会重复执行工具。恢复本身不发请求、不执行工具。
- 恢复只恢复对话：计划清空、子 agent 不重启、审批的临时决定不恢复。system 按当前环境、规则和 Skill 目录重新组装；计划从空清单开始，旧快照不会从历史里被当成当前计划。不承诺逐字重放当时的请求。
- 恢复只回放对话文字：用户问过什么、assistant 当时怎么答的。工具调用、工具结果、thinking、内部提示和记忆注入块都不回放；需要时重新执行或重新读取。
- 中断那一轮的工作区副作用仍然要用户自己检查：日志和 `recovery` 里写着哪些调用可能已经开始执行。
- 文件末尾如果是半行（进程写一行的中途被杀），打开时先把它抄到 `<id>.jsonl.broken-tail`，再把主文件截到最后一个换行；中间损坏、未知版本、ID 对不上则停止恢复并报行号，不猜着跳过。
- 压缩快照只有在它所在的轮次正常结束（`completed` / `incomplete`）后才生效，恢复时从最新的有效快照重建对话文字；展示仍按原始记录，不展开快照里的旧消息。

终端上长工具结果会截断到前几行，并提示去看会话文件；文件里始终是完整原文。工具输出可能包含敏感信息，所以会话只写到用户私有目录，不保存 API key 或请求头。

### 上下文压缩

历史平时只追加，所以前缀缓存一直有效。唯一的例外是轮次结束时的压缩：把整段历史换成「一份摘要 + 最近一段」。

两条触发路径。轮次结束时，已用超过可用输入的 85% 就自动压一次；`/compact` 手动立刻压。压缩成功之后才写 `compact` 记录，写失败就整份放弃，不留半份快照。

手动 `/compact` 自己占一轮（写 `compact`，再写一条 `turn_end(completed)`）。原因是快照只有在它所在的轮次正常结束时才算数；少了结束标记，快照写进去也永远不会生效，还不报错。

压缩的形状：

- 从尾部往前攒到可用输入的 5%（上限 5 万 token），最少保留 10 条消息
- 切口不能落在「只装工具结果」的 user 消息上，否则会把 `tool_use` 和结果拆开，恢复时直接报错
- 摘要按七段写，第一段是原始目标；摘要消息开头注明「前面的内容已不在上下文里，需要时重新读取，不要凭印象推断」
- 压完校验：必须更短、首条是 user、不能新造孤立的工具配对
- 旧的记忆注入块先按结构化记录剔除，不进摘要也不留在尾段；本轮仍然有效的那块重新放在摘要之后（见「项目记忆」）
- 压完检查当前计划：摘要把最后一份计划快照压掉时补一份在尾段之后，跟压缩快照一起落盘（见「计划」）

摘要那一次请求也走同一把请求锁和同一份统计，但不碰上下文锚点：它发的是一段临时提示，不能当成「当前上下文有多大」的证据。记忆的筛选、提取、整理请求走同一条路（`track_context=False`），报告里单独记一项。

`/context` 会把口径摊开，方便核对：

```
上下文 412,880 / 991,808 token（41.6%）
  锚点 398,120（上次请求发了 42 条消息）· 其后新增估算 14,760
  窗口 1,000,000（模型表 deepseek-flash）· 输出预留 8,192
  估算系数 1.23（校准 6 次）
  触发压缩 85% · 尾段预算 49,590 token · 最少保留 10 条
```

估算没用 tokenizer：按内容 JSON 长度除以 3，再用每次响应报的真实用量自校准。中文会低估一半左右，所以阈值本身留了 15% 的余量。

不联网看效果：`.\run-compact-demo.cmd`。

### 计划

三个组件各管一件事，谁都不兼职：

| 组件 | 文件 | 职责 |
|---|---|---|
| `PlanManager` | `carrycode/plan.py` | 存清单、校验、通知订阅者 |
| `update_plan` | `carrycode/tools/update_plan.py` | 模型改清单的唯一入口 |
| `plan_context` | `carrycode/plan_context.py` | 快照长什么样、历史里有没有、下一次请求前要不要补 |

模型每次提交**完整清单**：已有条目带上原来的 `id`，新条目不带 `id`；同一时间最多一个 `in_progress`；空数组表示清空。不认识的 `id`、缺 `title`、`status` 写错都会被拒，而且拒的时候内部状态一个字段都不动。

计划**不进 system**。`update_plan` 成功且真的改了清单时，工具结果就是最新的完整快照：稳定 ID、标题、状态、进度，外加「以此最新快照为准」的标记。提交的内容和现状一样时，结果只说「计划没有变化」，不额外产生一份快照；清空时给一条清空标记。

计划也可能从工具之外变化（压缩把快照压掉、恢复、回退、界面清理）。每次请求之前会话层比对「有效历史里最后一份快照」和当前计划：缺了或旧了才追加，空计划只有在需要覆盖旧计划时才补清空标记。追加永远落在一批完整 `tool_result` 之后（或用户提问之后），不会插进 `tool_use` 和结果中间；和上一条同角色时并成一条消息。

计划只活在内存里：`/new` 一起清空；`--resume` 也只恢复对话，不恢复计划（恢复后从空清单开始）。压缩快照里会带着当前计划一起落盘，但恢复投影会把计划快照从对话视图里排除，旧计划不会被当成用户要求重新读一遍。

界面要看进度就读 `PlanManager` 的快照（`/plan` 就是这么做的），不要去聊天记录里解析。

### Skill

Skill 是一份写在目录里的本地说明，模型按需加载，不用每轮都塞进 system：

```text
<workspace>/.carrycode/skills/<目录>/SKILL.md     # 项目级，优先
~/.carrycode/skills/<目录>/SKILL.md               # 用户级
```

一个最小样例：

```markdown
---
name: repo-orientation
description: 熟悉一个陌生仓库的固定路线：先看入口，再读 README 和测试，最后列出没搞清的地方。
---

# 仓库速览

1. 用 glob 找入口文件和测试文件。
2. 用 read_file 打开 README，记下怎么跑、怎么测。
3. 用 read_file 打开本目录下的 `references/checklist.md`，逐项核对。
```

三层渐进式披露：

| 层 | 什么时候进上下文 | 谁负责 |
|---|---|---|
| 名字 + 简介 | 每轮刷新后放进 system 的 `skill_catalog` 段 | `skill_context.py` + `prompt.py` |
| 正文 | 模型调用 `load_skill` 时从磁盘现读 | `skills.py` |
| `references/`、`scripts/` | 模型按正文指引，用 `read_file` / `bash` 打开 | 现有工具 |

规矩：

- frontmatter 只消费 `name` 和 `description`。`name` 缺省用目录名，不能含路径分隔符，不能是 `.` / `..`；`description` 必须是非空字符串。其它字段忽略，不会变成工具白名单或执行上下文。
- 项目级覆盖用户级。同一个根目录里两个目录声明同一个名字时，这几个都跳过并报诊断，不靠目录遍历顺序。
- 每轮开跑前刷新目录：新文件、删掉的文件、改过的简介下一轮生效；正文每次加载都重新读盘。扫描后文件没了就报错，不会退回去用同名的低优先级那一项。
- 上限：简介 400 字符（超了只截显示）；`SKILL.md` 64 KB / 10,000 字符（超了直接报错，不截断——细节该挪进 `references/`）；目录最多 50 个。
- 单个文件解析失败、名称不安全、超限都只影响它自己：报出路径和原因，其它 Skill 照常发现。
- 读盘前后都验证解析后的真实路径在 Skill 根目录内，`..` 和符号链接越界都会被拒。Skill 正文属于外部指令，不能覆盖用户要求，也不能绕过审批。
- 子 agent 有一份白名单（`subagents.py` 的 `WORKER_SKILL_NAMES`，初始只有 `repo-orientation`）：目录摘要只显示白名单里的，`load_skill` 也只认这些。白名单名字不存在不算启动失败，只记一条诊断。

终端上能看见发现和加载，但看不到正文：

```text
● Skill 2 个：code-review（项目级）、repo-orientation（用户级）
→ load_skill: {"name": "repo-orientation"}
● Skill repo-orientation（用户级）：正文 412 字符
```

`load_skill` 返回名称、来源、Skill 目录和 `SKILL.md` 路径，后面跟正文——正文里的相对路径从 `DIR` 算起。

**加载成功只说明正文已经作为工具结果回到模型，不等于它照着做了。** 要验证这一点，看它后面有没有按正文说的调用 `read_file`、结果里有没有清单要求的东西。测试里的假模型只验证管线接通，不代表真实模型的判断。

样例在 `tests/fixtures/skills/`（`repo-orientation` 带 `references/checklist.md`；`code-review` 用来验证重名、白名单和正文加载），**不会**装到用户目录。

### 固定规则（CaAgent.md）

项目里可以放 `CaAgent.md`，作为高优先级的工作要求。每轮入口读一次、整轮用同一份快照：主步骤、收尾/综合请求、这一轮起的子 agent 用的是同一份；改规则下一轮才生效。

依次读取（后面的更具体，冲突时优先）：

```text
~/.carrycode/CaAgent.md                 全局默认
<项目根>/CaAgent.md                     项目级
<项目根>/…/<工作目录>/CaAgent.md        一路往下的各层目录
```

项目根取最近的 Git 工作树根（`.git` 是目录或文件都认，worktree 也算）；没有 Git 时用启动时的工作目录。向上扫描止于项目根，不去读盘符根之类的无关父目录。规则拼进 system 的第 4 段（环境之后、Skill 目录之前），但不会覆盖程序固定的安全约束和审批机制：该问的照样问，该拒的照样拒。子 agent 继承这一轮的规则，但不会因此获得新的执行能力。

文件不存在、正文为空都正常跳过；存在但读不了、不是普通文件、单份超过 20,000 字符或整轮超过 60,000 字符，会报出路径和原因并跳过那一份，不静默丢掉要求。内容没变时渲染结果逐字相同，不会因为每轮重新读取就把服务端缓存的前缀弄失效。

### 项目记忆

会话有损压缩会丢细节，新会话更是连摘要都没有。项目记忆是另一层：按项目隔离、存在用户目录里的长期细节，跨压缩、跨会话保留。

```text
~/.carrycode/memory/<project-id>/
  MEMORY.md          目录：一行一条，名称、简介、文件链接
  entries/<id>.md    正文与元数据
  state.json         各会话的提取进度、整理进度
```

`<project-id>` 由规范化后的项目根路径生成，所以同一项目的新会话、恢复的会话共用一份；换个目录就是另一份。`CARRYCODE_MEMORY_DIR` 可以换根目录。自动记忆只留在当前项目，不自动提升成全局偏好，也不要求提交进项目仓库。

每条记忆有稳定 id、名称、简介、类型、正文、来源会话与轮次、创建时间、更新时间和修订号。类型沿用四类：`user`（你是谁）、`feedback`（怎么做事）、`project`（正在发生什么）、`reference`（东西在哪找）。类型不代表作用范围，即使是 `user` 类型，这一阶段也只在当前项目使用。

提取放在每轮结束时。从**原始会话日志**里读还没处理的、已经结束的轮次（压缩快照、旧记忆注入、内部综合提示、thinking、恢复时合成的工具结果都不算新事实），发一次不带工具的提取请求。值得保留的是稳定偏好、明确纠正、验证过的解决办法、代码里不容易恢复的项目背景；临时安排、当前任务进度、未经验证的推测、整段工具输出、密钥不保留。中断或没做完的轮次只提取用户明确说过的要求，不会把没做完的事写成成功经验。来源与进度写进 `state.json`：空结果也推进进度，同一批日志重复处理不会不断生成重复条目；输入过长、没有结束标记或请求失败时进度停在原地，下一轮重试。

注入发生在每轮开始：把当前问题和少量近期真实对话，连同记忆的名称和简介，发给模型做一次轻量筛选（最多 5 条；无关不选）。筛选失败时退回关键词匹配。选中的正文拼成一块追加在本轮用户提问后面：

```text
已发送历史（原样不动）
  → 本轮用户问题
  → 项目记忆块
  → assistant / 工具调用及结果
```

注入块的身份由结构化记录决定：会话文件里写一条 `memory_inject`，带实际正文、条目 id 和修订号，日志里永远追得回去。恢复会话时只取对话文字，注入块不塞回上下文；下一轮按当时的记忆重新筛选。同一 id + 修订号已经在当前有效上下文里就不重复追加；选中新版时另追加一块，并写明替代此前的哪个修订。判定看的是「当前上下文里还在不在这块文字」，不是进程内「曾经注入过」的永久集合。

压缩时会重排记忆块。压缩输入和尾段先按结构化记录剔除旧注入；真实用户偏好仍然由摘要正常总结。本轮仍然有效的块放在摘要之后、尾段之前，避免同一批记忆同时出现在摘要、注入区和尾巴三处：

```text
compact 摘要块
  → 本轮有效的项目记忆块
  → 去掉旧记忆块后的近期历史
```

压缩后的完整候选照常校验长度、缩减比例和工具配对，通过后才写快照、替换内存、清空用量锚点；只有新前缀里还留着的块才算「已经注入」，之后可以再次追加此前被压掉但重新相关的条目。

整理由阈值触发：记忆数达到 10 条，且自上次整理以来累计新增或更新达到 10 次时，发一次整理请求：合并重复、处理冲突、清理过时内容，保留来源。只整理这次送进提示词的那一批（最多 50 条），其余原样不动；整理完成后重置变更计数，避免到了阈值之后每轮全量整理。

`/memory` 只读地列出条数、目录位置、整理进度和前 20 条。查看、编辑、删除的完整交互命令按计划留到后续。不联网看效果：`.\run-memory-demo.cmd`。

### 子 agent

模型可以把一件独立的调查甩给只读子 agent：`spawn_agent` 立刻返回 `agent_id`，worker 在自己的线程里跑同一个循环（`agent_loop.py`），但有自己的消息、system 和工具清单——看不到主对话，也碰不到计划；Skill 目录也是白名单视图。

| 工具 | 干什么 |
|---|---|
| `spawn_agent` | 起一个 worker，立刻返回 `agent_id` 和 `running` |
| `list_agents` | 本会话创建过的 worker：id、任务、状态，失败的带错误摘要 |
| `wait_agent` | 等一批 id（默认 30 秒，最长 120 秒）；完成带报告，失败带错误，超时不关它们 |
| `close_agent` | 请求关闭，等线程真的退出后返回最终状态 |

```
→ spawn_agent: {"task": "数一下 tests 目录里有哪些测试文件"}
→ 启动子 agent agent_1：数一下 tests 目录里有哪些测试文件
← agent_1 完成
← ok · 44 字符
```

规矩：

- 同时最多 3 个 worker，一个 worker 最多 40 次模型请求；schema 和执行层都只给它 `read_file` / `glob` / `grep`，外加按白名单加载的 `load_skill`——模型伪造 `bash` 也进不了 `dispatch`。
- 任务要窄：一个问题、一个目录或一个符号。范围大就让主 agent 拆成几次派；system 提示词里也写明了先停下汇报、不要自己扩大范围。
- 报告进主 agent 之前截到 4,000 字符；撞到 `max_tokens` 被截断、或者到步数上限时，会把已经写出来的部分带一条说明交回去，不让主 agent 什么都拿不到。完全没有文字才记成失败。
- 子 agent 的 Skill 是白名单视图：system 里只列 `repo-orientation`（存在的话），`load_skill` 走同一条名单；名单外的名字在执行层就被拒，正文读不到。
- 主、子 agent 共用**一把请求锁**（`model.py`）：一次只发一份请求，响应读完才放锁——锁只包请求，不包工具。
- 终端上的启动/结束提示是整行加锁输出的（`_line()`），不会和 markdown 渲染插在一起；worker 的中间过程不打印。
- 一回合结束时还有没交付的报告，主 agent 先等 worker 全停，把报告注入上下文再请求**一次综合**（`synthesize`，不带工具），然后才给最终答复；在那之前模型准备收尾的那段文本先压着不发。
- 综合没成功（请求失败、没有有效文本、回复里还想调工具、被 `max_tokens` 截断）就把原始报告摆出来，并明说这一回合没完成——不假装综合过。没配对的 `tool_use` 不会进历史。
- 报告按「哪个主回合创建」交付：`wait_agent` / `close_agent` 交过的不会再注入一遍；`list_agents` 仍然列出本会话全部 worker。Ctrl-C 保留这一轮已经写下的记录（半截的调用在恢复时标成“结果未知”），并给这一轮的 worker 发关闭请求（只请求，不等）。
- worker 的审批是另一份 `Permissions`（`asker=None`）：读工作区和 Skill 根目录不用问，需要问的（比如读别的工作区外路径）一律拒——后台线程不该抢终端的输入。
- `/new` 和退出都会先请求关闭、再等 worker 真的退出；已经发出去的同步请求没法强杀，可能要等它返回或超时。

子 agent 的记录只在内存里，退出就没了；worker 不能派孙 agent，也不能改代码——改代码始终只有主 agent 能做。

### 回答的渲染

模型的回答是 markdown（标题、列表、表格、代码块），直接 `print` 出去很难读，所以统一走 `carrycode/render.py`：装了 rich 就排成终端样式，没装就退化成纯文本（标题加下划线、去掉行内标记、代码块缩进），两条路都不输出 ANSI，老版 PowerShell 里也不会出现 `←[1m`。

### 会话结束的报告

退出（`/exit`、Ctrl-D、Ctrl-C，或者一次性任务跑完/失败）时会走一次 `session_end`：`carrycode/hooks.py` 喊一声，`carrycode/session_report.py` 把本次统计拼成 markdown 再渲染出来。

```
# CarryCode 会话报告

| 项目 | 值 |
| --- | --- |
| 模型 | deepseek-v4-flash |
| 任务轮数 | 3 |
| 模型请求（含子 agent） | 7 |

## 算力

| 输入 tokens | 输出 tokens | 合计 |
| ---: | ---: | ---: |
| 18,432 | 2,310 | 20,742 |

## 工具调用

| 工具 | 次数 |
| --- | ---: |
| bash | 2 |
```

装了 `rich` 就按终端样式渲染（`pip install -e .[render]`）；没装就退化成带 ANSI 的纯文本，不报错、不影响退出——Skill 之外的默认依赖只有 PyYAML，rich 仍然是可选的。钩子只做通知：handler 自己出错会被就地吞掉，不会把退出流程一起弄挂。

模型请求和工具调用都把子 agent 的算进去（同一把锁、同一份账），任务轮数只数主 agent 的回合。记忆的筛选、提取、整理和压缩摘要也算请求，报告里「其中：记忆筛选/提取/整理」一行单独标出来；它们不写进主对话，也不参与上下文用量锚点。

### 工具表为什么是常量

工具清单由 `tools/__init__.py` 装配：按固定顺序登记，`TOOL_SCHEMAS` 在加载时算一次，之后每次请求原样发出去。工具顺序、说明文字都不随请求变化，所以请求开头那段逐字相同，服务端的前缀缓存才认得出来——改一个字段，就从那个字往后全部重算。测试里有一条断言盯着这个顺序（`tests/test_architecture.py`）。

要停用某个工具，在 `dispatch()` 里拒绝并返回结果，不要从册子里删：删掉会改变发出去的说明，等于每次请求都换个开头。

## 审批

写文件、改文件、执行命令之前都会问一句；看文件、找文件不问。

| 用法 | 行为 |
|---|---|
| 默认 | 有副作用的调用先问 `[y/a/N/d]` |
| `--readonly` | 写和执行一律拒，一个字节都不改 |
| `--yes` | 常规调用不问；**不可逆命令仍然问一次**（只给 `y/N`） |
| `--allow-outside` | 放开工作区边界（写和读都放） |

```
要执行一条不可撤销的命令，允许吗？
  命令: git push
  会失去：这次提交留在本机的独占权
  能不能恢复：能，但要别人配合；CI 可能已经跑过
  影响范围：远端仓库，不只是本机
  更安全的做法：先 git log 看一眼要推什么
  [y/N]
```

三类东西**不问、直接拒**：禁令（`sudo`、`rm -rf`、`format`、`shutdown`）、禁区文件（`.env`、`~/.ssh`、`*.pem`；`.env.example` 可以读）、写越界（只有 `--allow-outside` 能开）。

Skill 的两个根目录是**只读范围**：`read_file` 读那里不弹审批，`--readonly` 也照读；但往那里写仍然算写越界，只有 `--allow-outside` 能开。读 Skill 目录不解锁执行、也不改任何批准记忆。

`a` / `d` 记住的是"这一类"：`write_file` 按工具名，`bash` 按命令的第一个词（`git`、`npm`）。**不可逆命令和出工作区的读不吃这套记忆**，每次都要问。

判定全在 `permissions.py`；工具只负责说"我有多危险"（`RISK` / `inspect()` / `preview()`），不决定问不问。禁令表防手滑，不防蓄意绕——`python -c "import shutil; shutil.rmtree('.')"` 抓不到，这点要知道。

## 工具

| 工具 | 干什么 | 关键参数 |
|---|---|---|
| `bash` | 执行一条 shell 命令，返回 exit_code / stdout / stderr | `command` |
| `read_file` | 读文件的一段，每行带行号 | `path`、`offset`、`limit`（默认 200 行） |
| `write_file` | 整份写入（覆盖），父目录自动创建 | `path`、`content` |
| `edit_file` | 把一段**唯一出现**的原文替换掉 | `path`、`old_string`、`new_string`、`replace_all` |
| `glob` | 按模式找文件，按路径排序 | `pattern`、`limit`（默认 100） |
| `grep` | 按正则搜文件内容，返回「路径:行号: 内容」 | `pattern`、`path`、`glob`、`limit`（默认 100） |
| `update_plan` | 整张换掉当前会话的待办清单 | `todos`（每项 `title`、`status`，已有项再带 `id`） |
| `spawn_agent` | 派一个只读子 agent 查一件独立的事，立刻返回 id | `task` |
| `list_agents` | 列出本会话的子 agent：id、任务、状态、错误摘要 | 无 |
| `wait_agent` | 等一批子 agent 结束（默认 30 秒，最长 120 秒） | `agent_ids`、`timeout_ms` |
| `close_agent` | 请求关闭并等它真的退出 | `agent_id` |
| `load_skill` | 读出一个本地 Skill 的正文（名字来自系统提示里的目录） | `name` |

`edit_file` 的 `old_string` 必须和文件里的字符完全一致（含缩进和换行）；找不到、或者出现多次，都直接作为错误结果返回，让模型自己补上下文——不去猜改哪一处。CRLF 的文件会自动保住原来的行尾。

`glob` 和 `grep` 默认跳过 `.git`、`node_modules`、`__pycache__`、`dist` 这类目录；`grep` 还会跳过二进制文件和超过 2MB 的文件。

## 现在没有

- 压缩：自动压缩只在轮次结束时尝试，手动用 `/compact`；`CARRYCODE_CONTEXT_WINDOW` 可以覆盖窗口，不填就按模型名查表。
- 记忆的查看、编辑、删除命令只做了只读的 `/memory`；提取和整理都在轮后同步执行，没有后台线程、向量库或跨项目自动记忆。
- 规则文件只认 `CaAgent.md`：不支持 `@` 引用、规则目录、额外本地覆盖文件；也不自动改写规则。
- 子 agent 的记录和报告只活在内存里，退出就没了；恢复时也不会重启它们。
- 会话分叉、历史编辑、数据库索引；会话是普通 JSONL，直接读或者删都行。
- Skill 的安装、远程下载、用户管理命令（按计划暂不做）；示例只在测试夹具里，不会装到用户目录。
- 流式输出 / 大结果外置到文件。
- Unix 语义：Windows 上命令走 `cmd`，`ls` 会失败，用 `dir` 或 `python`。

## 跑测试

```powershell
python -m unittest discover -s tests -t .
```

现在有 21 个测试文件、428 条用例（跳过 3 条）：架构约束（工具层不许反向 import、工具顺序固定、每个工具都有说明和参数、空参数工具要登记）、审批判定（假 asker，断言问没问、允不允许；含 Skill 根目录的只读范围）、系统提示组装（section 顺序、主/子 agent 各自的规则、同一份快照逐字相同、空段省略）、计划状态（整表替换、id 规则、订阅、重置）、计划快照（渲染与标记、没变化、清空、历史里认快照、缺了才补、工具外变更）、循环里的计划（假模型，断言同一回合 system 不变、快照跟着 `update_plan` 结果走、不重复追加、不拆工具配对）、`update_plan`（接参、完整快照、错误结果、未绑定时的兜底）、子 agent（独立消息、共享请求锁、白名单、并发上限、等待/超时、关闭、自动收集与失败兜底、步数/输出上限的兜底报告、Ctrl-C 和 `/new` 清理、终端提示）、子 agent 工具（参数校验、未绑定兜底、JSON 结果）、Skill（frontmatter 解析与校验、项目级覆盖、同源重名、上限、路径与符号链接越界、刷新时机、白名单视图、终端事件）、循环里的 Skill（假模型，`load_skill → read_file` 链路、system 里只有目录没有正文、子 agent 白名单、读 Skill 目录不弹审批）、固定规则（Git 工作树定位、全局/项目/子目录优先级、稳定渲染、空文件与损坏文件、单份与整轮上限、每轮快照、综合与子 agent 接入）、项目记忆（条目与目录读写、原子替换、ID 与路径安全、state 进度、原始日志证据、跨压缩取原文、提取与更新、结构校验、阈值整理、模型筛选与关键词降级）、项目记忆的注入（块拼装与长度预算、同修订去重、新版替代旧版、memory_inject 记录与重放、压缩后摘要在前/记忆在后、恢复的注入集合）、循环里的记忆（真会话 + 假模型：轮后提取 → 次轮注入 → 压缩 → 重启恢复只带对话文字并重新注入 → 新会话复用，截断/失败不前进进度）、会话报告与钩子（不联网，断言统计和 markdown 拼得对）、渲染（纯文本兜底的结构与"不出 ANSI"）、会话文件（目录隔离、ID 校验、跨进程锁、半行隔离、中间损坏报行号、追加/读回）、恢复投影（合成记录：角色配对、中断占位、恢复记录幂等、压缩快照是否生效、结构错误、对话视图只留文字）、压缩（窗口表与环境变量覆盖、估算自校准、切口不拆工具对、压不成时整体放弃、落盘后重建一致、手动压缩必须补结束标记、压缩快照里保留当前计划）、会话集成（真会话文件 + 假模型：保存后重建一字不差、保存失败不执行工具、Ctrl-C 保留半轮、`/sessions` `/resume` `/new`、`--resume` 和一次性任务）。

## 文件

```
CarryCode\
├─ carrycode\
│  ├─ __init__.py          版本号
│  ├─ __main__.py          入口：装配会话、主回合与收尾、对话框、终端输出、恢复
│  ├─ model.py             一次模型请求：共享锁、超时、错误转换、load_config
│  ├─ agent_loop.py        模型 → 工具 → 模型的循环 + 收尾综合（主、子共用）
│  ├─ session_store.py     会话文件：目录、ID、跨进程锁、追加写、读取与校验
│  ├─ session_history.py   记录 → 模型 messages + 展示条目（纯内存投影）
│  ├─ compact.py           上下文压缩：窗口预算、用量估算与自校准、摘要生成
│  ├─ subagents.py         子 agent：记录、线程、等待/关闭、报告拼装
│  ├─ prompt.py            system 组装：具名 section、主/子 agent 两套规则、快照
│  ├─ plan.py              计划状态：PlanManager（存、校验、订阅）
│  ├─ plan_context.py      计划快照：渲染、认快照、下一次请求前要不要补
│  ├─ rules.py             固定规则：项目根定位、CaAgent.md 发现与渲染（RuleManager）
│  ├─ memory.py            项目记忆：存储、筛选、提取、更新、整理（MemoryManager）
│  ├─ memory_context.py    记忆注入块：拼装、版本判定、压缩后重排（MemoryContext）
│  ├─ skills.py            本地 Skill：扫描、校验、快照、按需加载（SkillManager）
│  ├─ skill_context.py     Skill 目录那一段的措辞（主 / 子 agent 各一份）
│  ├─ permissions.py       审批：三档模式 + 边界 + 记忆，十步判定链（不 print、不 input）
│  ├─ hooks.py             生命周期钩子：session_start / session_end，出错不影响主流程
│  ├─ render.py            回答的 markdown 渲染：rich 可用就排版，否则纯文本兜底
│  ├─ session_report.py    会话统计 → markdown → 交给 render.py 渲染
│  └─ tools\
│     ├─ __init__.py       装配：装哪几个工具、按什么顺序（唯一能改顺序的地方）
│     ├─ tool.py           花名册 + dispatch（不认识任何具体工具）
│     ├─ base.py           公共件：路径、文本读写、参数兜底、禁区表（不 import 任何东西）
│     ├─ agents.py         四个管理工具共用的接线：bind / current（和 update_plan 一个路子）
│     ├─ commands.py       命令串的知识：切词、找命令名、禁令表、不可逆表
│     ├─ bash.py           每个工具一个文件，里面是 NAME / SCHEMA / run 三件套
│     ├─ read_file.py      外加可选的 RISK / PATHS / preview / inspect
│     ├─ write_file.py
│     ├─ edit_file.py
│     ├─ glob.py
│     ├─ grep.py
│     ├─ update_plan.py
│     ├─ spawn_agent.py
│     ├─ list_agents.py
│     ├─ wait_agent.py
│     ├─ close_agent.py
│     └─ load_skill.py     读 Skill 正文：bind 到 SkillManager，主、子共用 render
├─ tests\
│  ├─ __init__.py
│  ├─ fixtures\skills\    两个样例：repo-orientation（带 references）、code-review
│  ├─ test_architecture.py 架构约束：不许反向 import、顺序固定、安全账本
│  ├─ test_permissions.py  审批：全程无终端，用假 asker 断言"问没问、允不允许"
│  ├─ test_prompt.py       系统提示组装：section 顺序、两套规则、快照确定性
│  ├─ test_plan.py         计划状态：整表替换、id 规则、订阅、重置
│  ├─ test_plan_context.py 计划快照：渲染、标记、没变化、清空、识别与补齐
│  ├─ test_plan_loop.py    循环与对话框：假模型，断言同一回合的 system 与快照时序
│  ├─ test_plan_tool.py    update_plan：接参、完整快照、错误结果、未绑定时的兜底
│  ├─ test_subagents.py    子 agent：独立消息、共享锁、白名单、收尾、Ctrl-C 与 /new
│  ├─ test_subagent_tools.py 四个管理工具：参数校验、未绑定兜底、JSON 结果
│  ├─ test_skills.py       Skill：解析、优先级、冲突、上限、越界、刷新、白名单
│  ├─ test_skill_loop.py   循环里的 Skill：load_skill → read_file、白名单、事件
│  ├─ test_rules.py        固定规则：定位、优先级、稳定渲染、上限、刷新、接入
│  ├─ test_memory.py       项目记忆：存储、证据、提取、更新、整理、筛选降级
│  ├─ test_memory_context.py 注入块：拼装、版本、记录重放、压缩后重排
│  ├─ test_memory_loop.py  循环里的记忆：提取 → 注入 → 压缩 → 恢复 → 新会话
│  ├─ test_session_store.py 会话文件：目录、ID、跨进程锁、半行修复、损坏报错
│  ├─ test_session_history.py 恢复投影：配对、中断占位、压缩快照、结构错误
│  ├─ test_compact.py      压缩：窗口表、估算校准、切口对齐、落盘与恢复
│  ├─ test_session_loop.py 会话集成：真文件 + 假模型，保存/恢复/中断/命令
│  ├─ test_render.py       渲染：纯文本兜底的结构与"不出 ANSI"
│  └─ test_session_report.py 会话报告与钩子：不联网，只断言拼出来的东西对不对
├─ scripts\session_demo.py 演示：本地假模型 + 真 CLI，走一遍保存/中断/恢复
├─ scripts\compact_demo.py 演示：本地假模型，几十轮之后看到一次压缩
├─ scripts\memory_demo.py  演示：规则优先级、记忆提取/注入/压缩/恢复/新会话
├─ docs\permission-design.md  审批的设计与决策记录（D1–D6）
├─ docs\session-persistence-plan.md  会话持久化的施工计划与验收标准
├─ docs\compact-plan.md    上下文压缩的实现计划与取舍记录
├─ docs\memory-system-plan.md 固定规则与项目记忆的设计计划、实施进度
├─ docs\system-prompt-assembly-plan.md 系统提示组装的设计计划与实施进度
├─ .env.example            密钥模板
├─ run-carrycode.cmd       一键启动，可在任意目录运行
├─ run-session-demo.cmd    会话保存/恢复演示（不联网、不需要 key）
├─ run-compact-demo.cmd    上下文压缩演示（不联网、不需要 key）
├─ run-memory-demo.cmd     固定规则与项目记忆演示（不联网、不需要 key）
└─ pyproject.toml          包元数据
```

加一个工具 = 新建 `tools/<名字>.py`（`NAME` / `SCHEMA` / `run` 三件套 + 一行 `RISK`）+ 在 `tools/__init__.py` 的 `_MODULES` 末尾加一行，其它文件一个字不用动。

忘了写 `RISK` 会被测试抓住；而且 `register()` 的缺省值落在"要问"那一边，不会静默放行。

需要共享状态的工具（比如 `update_plan`、`load_skill` 和四个子 agent 管理工具）走的是另一条路：工具层不许向上 import，所以状态由会话在启动时 `bind()` 进去，工具只负责接参和转字符串。四个管理工具共用 `tools/agents.py` 里那一个引用；`load_skill` 接的是 `SkillManager.load`。

## 已知限制

- 命令超时 120 秒，输出回给模型前截断到 12000 字符。
- Windows 上超时只杀直接子进程，孙进程可能残留。
- 模型可能不按约定调用工具；失败会作为工具结果回传，让它自己调整。
- 子 agent 只读、不能嵌套；它们需要审批的调用（比如读工作区外面）一律拒——后台线程没有终端可问。
- 子 agent 最多 40 步，报告进主上下文前截到 4,000 字符；撞到输出上限或步数上限时交回的部分带说明，不等于是完整结论。
- `close_agent`、`/new` 和退出都要等 worker 真的停下；已经发出去的模型请求没法强杀，最多等它超时。
- 综合请求只有一次：失败就把原始报告摆出来并标明没完成，不会自动重试。
- 一回合最多 12 次模型请求；用满时补一次收尾请求，只给基于「已经做完的部分」的结论，可能仍不完整，终端会注明。
- Skill 每轮刷新一次：一轮中途新增或删掉的文件下一轮才生效；正文上限 10,000 字符，超了报错而不是截断。子 agent 的白名单是 `subagents.py` 里的常量，要改只能改代码。
- 固定规则每轮读一次、整轮用一份快照；单份上限 20,000 字符、整轮 60,000 字符，超了报诊断并跳过那一份。只认 `CaAgent.md`，不支持 `@` 引用或规则目录。
- 项目记忆每个项目一份，按项目根路径隔离：项目移动、换 worktree 之后不会被自动认成同一份。写入只有进程内串行化，没有跨进程锁。
- 整理时被淘汰的记忆不会立刻从已经发出去的上下文里消失；旧块要等下一次压缩才被移除，或者被新版本的注入覆盖。
- 记忆超过 200 条时报诊断，筛选只取前 200 条；不会因为到达容量就强制整轮整理。
- 记忆注入每轮最多 5 条、正文合计最多 20,000 字符（单条 8,000）；目录满了 200 条会先报出来，不会静默隐藏。上下文接近触发线时宁可本轮不注入，也不在一轮中途改写历史；压缩照旧在轮末做。
- 提取和整理在轮后同步执行，各是一次不带工具的模型请求；失败只报诊断，进度停在原地下一轮重试，没有重试上限和告警。
- 提取输入按轮次和字符上限分批：单轮原始记录超过单批上限时这一轮不提取，进度停在它前面，不会裁掉输入又把整段日志标成已处理。
- 会话只保存对话：计划、子 agent、审批记忆都不恢复；system 每轮按当前环境、规则和 Skill 目录重新组装，不保证和当时逐字相同。
- 计划快照只随压缩快照落盘；正常会话的计划快照不单独写会话记录，中断后从文件重建时丢了也不要紧，下一次请求之前会按当前内存状态补一份。
- system 只放稳定内容，同一回合内逐字不变；规则文件或 Skill 目录一变，system 下一轮就变，历史前半段的前缀缓存要重新算。这里不承诺服务端一定命中缓存。
- 计划快照会占上下文，也会参与压缩；它只保证「最后一份和当前计划一致」，不保证每次请求都重新发一遍。
- 恢复只回放对话文字：旧工具调用和结果不回放，模型需要时会重新读取或重新执行；中断轮次的工作区副作用仍然只能靠 `recovery` 警告和用户自己检查。
- 压缩只在轮次边界发生：轮内上下文涨满会直接把请求打回去，没有提前收尾，也没有请求被拒后的自动补救。
- 压缩后总量大约在 5 万 token 上下（摘要加最近一段），和窗口大小无关；`MIN_KEEP_MESSAGES` 是保底，窗口很小时它会占掉大部分预算。
- 估算没有用 tokenizer：按内容 JSON 长度除以 3，靠每次响应的真实用量自校准。中文偏低估，所以阈值留了余量。
- 工具输出原文会写进会话文件（可能有敏感信息），只写到用户私有目录；没有过期清理，会话会越积越多。
- 一个会话同时只允许一个进程写；第二个进程会被拒绝。会话按工作目录隔离，`--resume` 只在当前目录的会话里找。
- 长工具结果在终端只显示前几行，完整原文要去会话文件里看（第一版没有交互式展开）。

## 密钥红线

本仓库是公开的：`.env` 被 `.gitignore` 排除，永不入库；模板是 `.env.example`。
