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

## 五、结构

```
rsi_news/
  sources.py   抓取 RSS / Atom / arXiv API
  dedup.py     规范化 URL（去 utm、统一 arXiv 版本号）+ 标题三元组相似度，跨 14 天去重
  llm.py       Ollama /api/chat 客户端；FakeLLM 用于离线测试
  prompts.py   全部提示词，带 PROMPT_VERSION（自我改进时最先改的就是这里）
  pipeline.py  抓取 → 去重 → 粗排 → 模型摘要打分 → 精排 → 要点与趋势 → 简报 → 自评
  evaluate.py  自我评估接口：人类反馈、模型自评、统计、建议、JSONL 导出
  shadow.py    本地模型对 Doubao 的影子对比评测：只读快照 openclaw 缓存、补跑、确定性对比
  store.py     SQLite：items / briefs / brief_items / feedback / self_evals
```

排序分 = 模型相关度 (0-5) × 来源权重 × 时效衰减 (48 小时降到 1/e)。

## 六、给"递归自我改进"预留的接口

- 每份简报记录了模型名、提示词版本和配置快照，因此可以比较不同版本的评分。
- `Evaluator.suggest()` 目前只根据单条评分给出调整来源权重的建议；以后可以换成真正的优化器，例如让模型根据低分样本改写 `prompts.py` 再做 A/B 对比。
- `export` 导出的 JSONL 可以作为偏好数据，用来学习兴趣画像，或对本地小模型做 DPO/LoRA。

## 七、已知限制

- 只读 feed 自带的摘要，不抓全文。HN 的 feed 基本只有标题，所以摘要较浅。
- M4 上 qwen3.5:9b 实测约 1.3 秒/条，默认 120 条约 3 分钟，可调 `max_items_to_summarize`。
- 趋势判断只基于当天信号，还没有跨天的记忆。
