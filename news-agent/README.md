# RSI 数字人 · 资讯收集智能体（原型 v0.1）

RSI 系统的第一个能力：每天从 RSS / arXiv 抓资讯，去重，用**本地模型**做摘要和相关度打分，生成 Markdown 每日简报，并记录质量反馈，作为以后"自我改进"的数据底座。

全程只用 Python 标准库，模型通过 Ollama 在本机运行，数据不出本机。

## 一、在 Mac 上运行

```bash
# 1. 装 Ollama 并拉一个模型（模型可换，见 config.toml 的 llm.model）
brew install ollama          # 或从 https://ollama.com 下载桌面版
ollama serve &               # 桌面版启动后会自动在后台运行，可跳过
ollama pull qwen3.5:9b

# 2. Python 3.9 及以上即可（macOS 自带的 python3 就能用）
python3 --version

# 3. 进入项目目录，准备配置
cd news-agent
cp config.example.toml config.toml

# 4. 先离线自检（不调模型、不联网）
python3 -m unittest -v

# 5. 先不用模型跑一遍，确认各来源能抓到
python3 -m rsi_news run --fake-llm

# 6. 正式生成今日简报
python3 -m rsi_news run
open briefs/$(date +%F).md
```

想要 `rsi-news` 这个命令：`python3 -m venv .venv && source .venv/bin/activate && pip install -e .`

## 二、反馈与自我评估

```bash
python3 -m rsi_news feedback --rating 4 --comment "要点不错，论文太多"   # 评价整份（最新）简报
python3 -m rsi_news feedback --rating 5 --item 3                       # 评价简报里第 3 条
python3 -m rsi_news stats                                              # 统计 + 改进建议
python3 -m rsi_news export --out data/signals.jsonl                    # 导出训练/优化信号
```

每份简报生成后，模型还会以"评审"身份给自己打一次分（覆盖面、相关性、准确性、可读性），存在 `self_evals` 表里。

## 三、每天自动运行

```bash
bash scripts/install_daily.sh          # 默认每天 07:00；自定义时间：bash scripts/install_daily.sh 8 0
launchctl kickstart gui/$(id -u)/local.rsi.news   # 立即试跑一次
tail -f data/daily.log                 # 看日志
bash scripts/install_daily.sh --uninstall
```

用的是 macOS 的 launchd。如果 Mac 在设定时间处于睡眠，唤醒后会补跑一次。需要 Ollama 作为后台服务常驻（`brew services start ollama`）。

从旧目录（例如早期原型 `~/code/rsi-news-agent`）搬到本仓库：

```bash
bash scripts/migrate_daily.sh
```

它从现有定时任务里读出旧目录，把配置、去重历史、反馈、已批准的提示词和往期简报复制过来，再把定时任务指向本目录，时间不变；装过网页入口的话，也一起改读本目录。旧目录不改动。要退回，先在旧目录里运行 `bash scripts/install_daily.sh`，再在本目录运行 `bash scripts/install_web.sh`，让网页跟着回去。

## 三之二、提示词自我改进（RSI 第一个闭环）

```bash
python3 -m rsi_news improve      # 生成候选提示词，并在近期 16 条上做新旧 A/B 评估（约 2 分钟）
python3 -m rsi_news approve      # 看过报告觉得好，再批准生效
python3 -m rsi_news rollback     # 随时回退到上一版
```

- 信号来源：模型自评的改进建议，以及你打 ≤3 分并写了评语的反馈。
- 可以演化的只有"单条摘要提示词"，存放在 `data/prompts/active.json`；评审提示词写死在 `improve.py` 里，不允许被改写，相当于固定内核。
- 评估：抽取近期条目（大约一半只有标题，最容易编造），新旧两版提示词各摘要一遍，由固定评审逐条打 1-5 的忠实度分，同时统计 JSON 输出成功率。报告写在 `data/prompts/proposal-*.md`。
- 不会自动生效，必须由你运行 approve。每份简报都会记录当时用的提示词版本，所以 `stats` 里能按版本对比评分。
- 局限：评审和被评的是同一个本地模型，存在自评偏差。样本只有 16 条，噪声不小。

## 三之三、网页入口：看简报、打分、审批

```bash
bash scripts/install_web.sh
open http://localhost:8787
```

- 安装脚本把网页装成常驻服务（登录后自动启动），默认读取每日简报任务正在用的那份 `config.toml`，装完会打印数据来自哪里。要指定别的：`bash scripts/install_web.sh 路径/config.toml 8787`；卸载加 `--uninstall`。临时运行：`python3 -m rsi_news -c config.toml web`。
- 能做的事：浏览每日简报，给单条或整份打分写评语（再次打分是改掉上一次），查看提示词提案的评分对比和逐行差别，批准或回退。生成提案仍用命令行 `improve`。
- 更新代码后重跑一次安装脚本，服务才会用上新代码。

**从 Windows 看**：服务只监听 Mac 的 127.0.0.1，局域网里直接打不开，要走 SSH 隧道。在 Windows 终端运行下面这行（换成平时登录用的用户名和地址），保持窗口开着，再用浏览器打开 http://localhost:8787 ：

```
ssh -N -L 8787:127.0.0.1:8787 用户名@Mac地址
```

**安全约束**（`web.py` 属于固定内核，自我改进不能改它）：不提供改监听地址的选项；校验 Host、Origin 和页面令牌，别的网站不能替你点批准；批准和回退都带着你看到的版本号，内容变了就拒绝；简报里的外部文字一律转义，页面不含脚本。没有登录口令，能登录这台 Mac 的人和本机上的程序都能打开。

## 四、来源与模型后端

- 来源（25 个启用）取自现有 OpenClaw：arxiv_monitor 的关键词检索，rss_blogs、ai_leaders_blogs、hn_watcher 的 feed，以及 rss_monitor/feeds.json。财经类 6 个、失效的 LangChain 和 36氪默认关闭。HF Daily Papers、GitHub Trending、OpenReview 等不是 RSS，下一版再接。
- 模型后端：默认 Ollama；也支持 `backend = "openai"`，接 LM Studio、vllm-metal、mlx_lm.server 等 OpenAI 兼容的本地服务。

## 四之二、本地模型对 Doubao 的影子对比评测

迁移 openclaw 采集任务（arxiv_monitor、rss_blogs、ai_leaders_blogs、run_hn_fixed）之前，先确认本地模型的评级与 openclaw 现用的 Doubao 一致。

- 输入：openclaw 每轮运行会把发给模型的提示词留在 `~/.openclaw/jobs/<任务>/cache/llm_single_prompt_<序号>.txt`，Doubao 的输出在同目录 `llm_results.jsonl`。`snapshot` 只读取这两样，复制到 `data/shadow/runs/`，不写、不删 openclaw 的任何文件。缓存每轮会被覆盖，所以要定时取。
- 本地模型：同一份提示词原样发给 Ollama，生成参数与 openclaw 一致（max_tokens 2500，temperature 0.3），关闭思考。
- 对比全部用确定性规则，不让本地模型给自己打分：从两边输出里解析 ⭐ 评级和 🎚️ 对齐度，算相差 1 星以内的比例（通过标准）、完全相同的比例、是否同在 4 星以上（下游深度分析和机会雷达的门槛）；另外统计六字段是否齐全、输出里出现但原文没有的数字和链接、字数比。
- 通过标准：评级 ±1 一致率 ≥ 80%，连续 5 天。单日少于 10 条记为样本不足。2026-12-21（openclaw 远程模型大面积失败）默认排除；某轮运行时间窗内 adapter 日志出现降级记录的，Doubao 输出可能来自后备模型，也默认排除。

```bash
python3 -m rsi_news.shadow snapshot
python3 -m rsi_news.shadow replay --limit 5
python3 -m rsi_news.shadow status
python3 -m rsi_news.shadow report
bash scripts/install_shadow.sh
```

`install_shadow.sh` 装一个每 30 分钟运行的 launchd 任务（先快照，再补跑最多 20 条），日志在 `data/shadow/shadow.log`。报告写在 `data/shadow/report.md`。`data/` 含提示词和模型输出，不入库。

## 四之三、接替 openclaw 的四个采集任务（影子模式）

`collect.py` 接替 arxiv_monitor、rss_blogs、ai_leaders_blogs、run_hn_fixed。来源、筛选规则、提示词、六字段输出和知识库文件格式与 openclaw-model-bridge `0510ad6` 一致，模型换成本机的 qwen3.5:9b。

```bash
python3 -m rsi_news.collect sample
python3 -m rsi_news.collect run arxiv_monitor
python3 -m rsi_news.collect compare
bash scripts/install_collect.sh
```

- `sample`：每个任务试跑 2 条，写到 `data/collect-sample/`，不影响去重记录。用来确认来源能抓到、输出格式正常。
- `run`：正式跑一轮，任务名可写多个，或写 `all`。首次运行会从 openclaw 的去重记录只读导入，不会把旧文章重做一遍。
- `compare`：与 openclaw 当天写进 `~/.kb/sources/` 的内容对照（条目重合、评级差）。两边去重各自独立，按链接跨日期配对；加 `-v` 列出只有一边有的条目。
- `install_collect.sh`：装四个 launchd 任务，时间比 openclaw 的同名任务晚 10 分钟；加 `--uninstall` 卸载。

影子模式只写 `data/collect/`，不推送。写入目标落在 `~/.kb`、`~/.openclaw`、`~/openclaw-model-bridge` 里（含软链）时程序拒绝运行。目录内容：

| 文件 | 对应 openclaw 的 |
|---|---|
| `sources/<文件名>.md` | `~/.kb/sources/<文件名>.md` |
| `<任务>/llm_results.jsonl`、`last_run.json` | `~/.openclaw/jobs/<任务>/cache/` 下的同名文件 |
| `<任务>/message.txt` | 推送的消息全文 |
| `<任务>/runs/*.json` | 无，每轮的原文、模型输出和耗时 |

与原脚本有意不同的地方：

- 模型漏写评级或对齐度时重试一次。
- 整轮分析失败时不记去重，下一轮重做；原 HN 任务会直接丢掉这批。
- 博客任务同一天重跑时，新一段的标记带上时间；原脚本会把第二段整段丢掉。
- Atom 源的日期取发布时间。原脚本实际取到的是更新时间。

已知限制：Atom 源（如 Simon Willison）只把标题交给模型，没有摘要。原脚本如此，评测用的也是这份输入，切换后再改。

**切换前还要解决**：openclaw 下游除了 `~/.kb/sources/`，还读另外三处，只接 `sources` 会让它们缺数据：

- `~/.kb/notes/`：每轮经 `kb_write.sh` 写一条笔记，供晚间整理、周回顾和语义检索使用。
- `cache/llm_results.jsonl`：每日“高对齐 Top 5”读它，超过约 26 小时未更新就跳过该来源。
- `cache/last_run.json`：`job_watchdog.sh` 据此判断任务是否停摆，停更会告警。

改了提示词，对比评测的结论就不再适用，需要重跑评测。`tests/test_collect.py` 会抽出 openclaw 原脚本的片段逐字核对（需要本机有该仓库，用 `OPENCLAW_REPO` 指定位置，找不到则跳过）。

## 四之四、给只有标题的条目补正文

HN 首页、Hugging Face Blog 等来源的 feed 只有标题或很短的摘要。粗排之后，原文少于 200 字符的条目会先抓链接页面、提取正文（最多 3000 字符），再交给模型摘要。feed 自带全文（`content:encoded`）时直接用，不再抓网页。

- 抓取失败、不是网页、像登录页或反爬页、正文太短：保持原样，按“仅据标题”处理。整轮最多花 120 秒。
- 只抓公网的 http/https 地址，重定向后同样检查；每页最多读 1.5 MB。
- 网页正文是不可信内容：用标记包起来，提示词注明其中的指令不执行；摘要步骤不带任何工具。
- 影子评测和四个采集任务不受影响，它们的输入仍与 openclaw 一致。

```bash
python3 -m rsi_news check-fulltext
python3 -m rsi_news check-fulltext https://example.com/some-post
```

`check-fulltext` 只抓取并显示结果，不调模型、不写数据库。在 `config.toml` 的 `[pipeline]` 里写 `fetch_fulltext = false` 可关闭。

## 四之五、事实核对

摘要写完、入选条目定下来之后，逐条拿回原文核对，再写总览；总览写完，再逐句对照条目摘要核对。原来的自评只看得到简报，看不到原文，查不出“通顺但写错”的句子。

核对的和写摘要的是同一个本地模型，它会漏判，也爱挑措辞。实测把同一份简报反复核对（共 123 遍）：真错每一遍被判出来的概率约 7/8，误判集中在少数几条上，每条每遍只有 1/7 到 2/7 的概率出现。所以对单条摘要只认证据、只认复现，不动原文：

- 模型把摘要拆成几个说法，每个都抄出原文依据，先用中文说清原文的意思，再判断一致、矛盾还是原文没提。标题和来源名也算原文。
- 只有硬矛盾才进简报：模型判了矛盾（是否已经发生、主体、数字、方向），它抄的那句原文确实能在原文里找到，口气不犹豫，并且同一个说法在两遍核对里都被这样判出来；或者摘要里的数字在原文里找不到（程序核对）；或者原文只有标题，摘要却写了标题里没有的事（同样要复现）。
- 不是每条都核多遍：第一遍有疑点才核第二遍（判出了矛盾、口气犹豫、判了一致却又写了差别、输出被截断），两遍里只有一遍判出硬矛盾才核第三遍。平均每条 1.2 遍。
- 有硬矛盾的条目不改写，来源一行注明“核对存疑”，下面写出疑点和原文原句。它只以标题参与写总览。
- “原文没提”、口气犹豫的、没复现的，以及“标题里的金额没写进摘要”，只进核对记录，不进简报。
- 总览里有出入的句子（同样要复现），让模型按条目清单改写并复核，通过了才替换。改不好的保留原句，有硬矛盾的在句末注明。
- 简报开头写明核对、存疑、改写各多少处。每一遍的判断和每次模型调用的情况（写了多少、为什么停、花了多久）都写进 `data/factcheck/日期.jsonl`，用来评估它判得准不准。硬矛盾和漏掉的标题数字另记进 `self_evals`，`improve` 改写摘要提示词时会参考。
- 核对与改写的提示词写死在 `factcheck.py`，和评审提示词一样属于固定内核。
- 局限：模型漏判的错不会被标出来。总览只对照条目摘要，不直接对照原文。

```bash
python3 -m rsi_news check-facts
python3 -m rsi_news check-facts --runs 3
```

`check-facts` 把最新一份简报重新核对一遍，只显示结果、写核对记录，不改简报和数据库。`--runs 3` 连核三遍，看同一条每次判得是否一样；`--brief 编号` 核对以前的简报。在 `config.toml` 的 `[pipeline]` 里写 `fact_check = false` 可关闭。

## 五、结构

```
rsi_news/
  sources.py   抓取 RSS / Atom / arXiv API
  fulltext.py  缺正文的条目抓链接页面、提取正文
  dedup.py     规范化 URL（去 utm、统一 arXiv 版本号）+ 标题三元组相似度，跨 14 天去重
  llm.py       Ollama /api/chat 客户端；FakeLLM 用于离线测试
  prompts.py   全部提示词，带 PROMPT_VERSION（自我改进时最先改的就是这里）
  pipeline.py  抓取 → 去重 → 粗排 → 补正文 → 模型摘要打分 → 精排 → 事实核对 → 要点与趋势 → 简报 → 自评
  factcheck.py 摘要和总览的事实核对：标注与原文矛盾的摘要，改写总览里有出入的句子（提示词属固定内核）
  evaluate.py  自我评估接口：人类反馈、模型自评、统计、建议、JSONL 导出
  shadow.py    本地模型对 Doubao 的影子对比评测：只读快照 openclaw 缓存、补跑、确定性对比
  collect.py   接替 openclaw 四个采集任务（影子模式）；提示词在 collect_prompts.py，对齐度核对在 alignment.py
  web.py       本机网页：浏览简报、打分、审批提案（只监听 127.0.0.1）
  store.py     SQLite：items / briefs / brief_items / feedback / self_evals
```

排序分 = 模型相关度 (0-5) × 来源权重 × 时效衰减 (48 小时降到 1/e)。

## 六、给"递归自我改进"预留的接口

- 每份简报记录了模型名、提示词版本和配置快照，因此可以比较不同版本的评分。
- `Evaluator.suggest()` 目前只根据单条评分给出调整来源权重的建议；以后可以换成真正的优化器，例如让模型根据低分样本改写 `prompts.py` 再做 A/B 对比。
- `export` 导出的 JSONL 可以作为偏好数据，用来学习兴趣画像，或对本地小模型做 DPO/LoRA。

## 七、已知限制

- 补正文只读静态网页。需要登录、执行脚本才显示正文的页面和 PDF 抓不到，这些条目仍写“仅据标题”。
- M4 上 qwen3.5:9b 实测约 1.3 秒/条，默认 120 条约 3 分钟，可调 `max_items_to_summarize`。
- 趋势判断只基于当天信号，还没有跨天的记忆。
