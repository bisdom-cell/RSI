"""影子对比评测的离线测试：伪造一个 openclaw 缓存目录，跑 snapshot → replay → report。"""
import json
import os
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

from rsi_news import shadow

TEMPLATE = """你是论文深度分析师。对以下论文输出 6 字段中文分析:

📌 中文标题: 不超过 25 字
⭐ 评级: ⭐ × N (1-5 个)

---

"""


def out6(rating, align, title="智能体运行时治理", extra=""):
    return (f"📌 中文标题: {title}\n\n🔑 核心贡献:\n- 要点一\n- 要点二\n\n💡 关键方法:\n分析{extra}\n\n"
            f"🎯 实践启发:\n- 启发一\n\n⭐ 评级: {'⭐' * rating} / 推荐场景: 架构师\n\n"
            f"🎚️ 项目对齐度: {'⭐' * align} / 与控制平面相关\n")


class ParseTest(unittest.TestCase):
    def test_standard(self):
        p = shadow.parse_fields(out6(4, 3))
        self.assertEqual((p["rating"], p["align"]), (4, 3))
        self.assertEqual(p["missing"], [])
        self.assertEqual(p["title"], "智能体运行时治理")

    def test_markdown_bold_and_variation_selector(self):
        t = "**📌 中文标题**: 标题\n**⭐ 评级**: ⭐️⭐️⭐️⭐️⭐️ / 场景\n### 🎚️ 项目对齐度: ⭐️⭐️ / 原因"
        p = shadow.parse_fields(t)
        self.assertEqual((p["rating"], p["align"]), (5, 2))

    def test_alignment_before_rating_and_multiline(self):
        t = "📌 中文标题: x\n🎚️ 项目对齐度:\n⭐⭐ / 原因\n⭐ 评级: ⭐⭐⭐⭐⭐ / 场景"
        p = shadow.parse_fields(t)
        self.assertEqual((p["rating"], p["align"]), (5, 2))

    def test_numeric_fallback_and_missing(self):
        p = shadow.parse_fields("⭐ 评级: 4/5 推荐")
        self.assertEqual(p["rating"], 4)
        self.assertIn("align", p["missing"])

    def test_stars_inside_insight_not_taken_as_rating(self):
        t = ("📌 中文标题: x\n🔑 核心要点:\n- a\n💡 技术深度解读:\n⭐⭐⭐\n基于标题推断……\n"
             "🎯 实践启发:\n- b\n⭐ 评级: ⭐⭐⭐⭐ / 推荐场景: y\n🎚️ 项目对齐度: ⭐⭐ / z")
        p = shadow.parse_fields(t)
        self.assertEqual((p["rating"], p["align"], p["missing"]), (4, 2, []))

    def test_unlabeled_rating_after_practice(self):
        p = shadow.parse_fields("🎯 实践启发:\n- b\n⭐⭐⭐ / 推荐场景: y\n🎚️ 项目对齐度: ⭐ / z")
        self.assertEqual((p["rating"], p["align"]), (3, 1))

    def test_ungrounded_entities(self):
        tpl = ("你是分析师 (兼 OpenClaw 项目对齐评估师)。\n- 严禁推断 Hugging Face / OpenAI / GitHub 等平台的内部状态\n\n---\n\n")
        guard = "\n\n⚠️ 反幻觉守卫:\n- 严禁虚构 Anthropic\n"
        bare = tpl + "原文标题: Unexpected goal drift during use of an internal model\n" + guard
        out = "OpenAI 暂停实验，被路透社报道，对 OpenClaw 的 AI 控制平面有启发，Anthropic 也提过"
        self.assertEqual(shadow.ungrounded_entities(out, bare), ["Anthropic", "OpenAI", "路透社"])
        with_src = tpl + ("原文标题: Unexpected goal drift\n摘要: Article URL: https://www.reuters.com/x "
                          "OpenAI paused it\n") + guard
        self.assertEqual(shadow.ungrounded_entities(out, with_src), ["Anthropic"])

    def test_plain_capitalized_words_not_entities(self):
        prompt = "模板\n\n---\n\n论文标题: Self-Supervised RL\n" 
        out = "利用 Data 与 Trajectories 做 Learning，参考 LangChain 与 Google 的 GPT-4 和 HTML"
        self.assertEqual(shadow.ungrounded_entities(out, prompt), ["GPT-4", "Google", "LangChain"])

    def test_ungrounded(self):
        prompt = TEMPLATE + "论文标题: X\n论文摘要:\n准确率提升 12.5%\n"
        u = shadow.ungrounded("提升 12.5% 且延迟降低 37% 见 https://ex.com/a", prompt)
        self.assertEqual(u["numbers"], ["37%"])
        self.assertEqual(u["urls"], ["https://ex.com/a"])


class FlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home, self.data, self.locks = root / "oc", root / "data", root / "locks"
        self.locks.mkdir()
        self.adapter = root / "adapter.log"
        self.adapter.write_text("")

    def tearDown(self):
        self.tmp.cleanup()

    def make_run(self, jobdir, ts, items, stale_idx=()):
        cache = self.home / "jobs" / jobdir / "cache"
        cache.mkdir(parents=True, exist_ok=True)
        lines = []
        for idx, (title, doubao) in enumerate(items):
            pf = cache / f"llm_single_prompt_{idx}.txt"
            pf.write_text(TEMPLATE + f"论文标题: {title}\n", encoding="utf-8")
            pt = ts - 3600 * 24 if idx in stale_idx else ts - 60 * (len(items) - idx)
            os.utime(pf, (pt, pt))
            lines.append(json.dumps({"idx": idx, "content": doubao or "", "failed": not doubao,
                                     "fail_reason": ""}, ensure_ascii=False))
        res = cache / "llm_results.jsonl"
        res.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.utime(res, (ts, ts))

    def snap(self, now):
        return shadow.snapshot(self.home, self.data, self.adapter, now=now, lock_root=self.locks)

    def test_snapshot_rules(self):
        ts = datetime(2026, 12, 22, 8, 30).timestamp()
        self.make_run("arxiv_monitor", ts, [("A", out6(4, 4)), ("B", None), ("C", out6(3, 2))],
                      stale_idx=(2,))
        self.assertIn("静置", self.snap(ts + 60)["arxiv_monitor"])
        (self.locks / "arxiv_monitor.lockdir").mkdir()
        self.assertIn("正在运行", self.snap(ts + 3600)["arxiv_monitor"])
        (self.locks / "arxiv_monitor.lockdir").rmdir()
        msg = self.snap(ts + 3600)
        self.assertIn("取到 1 条", msg["arxiv_monitor"])
        self.assertIn("无结果文件", msg["rss_blogs"])
        self.assertIn("已取过", self.snap(ts + 7200)["arxiv_monitor"])
        run = json.loads(next((self.data / "runs").glob("*/*.json")).read_text(encoding="utf-8"))
        self.assertEqual(run["run_date"], "2026-12-22")
        self.assertEqual(run["skipped"], {"Doubao 本条失败": 1, "提示词不属于本轮": 1})
        self.assertTrue(run["items"][0]["prompt"].endswith("论文标题: A\n"))

    def test_snapshot_does_not_write_into_openclaw(self):
        ts = datetime(2026, 12, 22, 8, 30).timestamp()
        self.make_run("rss_blogs", ts, [("A", out6(4, 4))])
        before = {p: p.stat().st_mtime for p in self.home.rglob("*")}
        self.snap(ts + 3600)
        after = {p: p.stat().st_mtime for p in self.home.rglob("*")}
        self.assertEqual(before, after)

    def test_fallback_window_flagged(self):
        ts = datetime(2026, 12, 22, 8, 30).timestamp()
        self.make_run("rss_blogs", ts, [("A", out6(4, 4))])
        self.adapter.write_text(
            "[adapter:doubao] 2026-12-22 08:29:30 FALLBACK OK: 200 (10 bytes) 5ms via deepseek_full\n"
            "[adapter:doubao] 2026-12-22 09:30:00 FALLBACK OK: 200 (10 bytes) 5ms via deepseek_full\n")
        self.snap(ts + 3600)
        run = json.loads(next((self.data / "runs").glob("*/*.json")).read_text(encoding="utf-8"))
        self.assertEqual(run["adapter_window"]["fallback_ok"], 1)

    def test_replay_and_report(self):
        days = [datetime(2026, 12, 21, 9).timestamp()] + \
               [datetime(2026, 12, 22 + i, 9).timestamp() for i in range(6)]
        for i, ts in enumerate(days):
            items = [(f"T{i}-{k}", out6(4 if k % 2 else 3, 4)) for k in range(12)]
            self.make_run("arxiv_monitor", ts, items)
            self.snap(ts + 3600)

        def fake(url, model, prompt, timeout):
            title = shadow.source_title(prompt)
            k = int(title.split("-")[1])
            if title.startswith("T3-") and k < 4:   # 12-24：有 4 条差 2 星 → 当天未达标
                return {"content": out6(1, 1), "elapsed_s": 1}
            if k == 1:                               # Doubao 4 星，本地 3 星：±1 内但跨门槛
                return {"content": out6(3, 4), "elapsed_s": 1}
            return {"content": out6(4 if k % 2 else 3, 4), "elapsed_s": 1}

        n = shadow.replay(self.data, "u", "m", generate=fake, log=lambda *_: None, check=None)
        self.assertEqual(n, 7 * 12)
        self.assertEqual(shadow.replay(self.data, "u", "m", generate=fake, check=None), 0)

        tallies, dis, notes, _ = shadow.collect(self.data)
        self.assertNotIn(("2026-12-21", "arxiv_monitor"), tallies)
        self.assertEqual(notes["排除日期 2026-12-21 的轮次"], 1)
        t = tallies[("2026-12-22", "arxiv_monitor")]
        self.assertEqual((t.n, t.r["within1"], t.r["exact"], t.r["lost4"]), (12, 12, 11, 1))
        self.assertEqual(t.r["ge4_same"], 11)

        text = shadow.render_report(self.data)
        self.assertIn("当前连续达标 3 天", text)    # 12-25、26、27
        self.assertIn("历史最长 3 天", text)
        self.assertIn("| 2026-12-24 | 12 | 67% |", text)
        self.assertIn("Doubao≥4 而本地<4", text)
        self.assertIn("100%（全给 3 星）", text)   # Doubao 只给 3、4 星，全给 3 星即 100%

    def test_local_failure_counts_against(self):
        ts = datetime(2026, 12, 22, 9).timestamp()
        self.make_run("rss_blogs", ts, [("A", out6(4, 4)), ("B", out6(2, 2))])
        self.snap(ts + 3600)

        def boom(*a):
            raise TimeoutError("timed out")
        shadow.replay(self.data, "u", "m", generate=boom, log=lambda *_: None, check=None)
        shadow.replay(self.data, "u", "m", generate=boom, log=lambda *_: None, check=None)
        self.assertEqual(shadow.replay(self.data, "u", "m", generate=boom, check=None), 0)
        t = shadow.collect(self.data)[0][("2026-12-22", "rss_blogs")]
        self.assertEqual((t.n, t.local_failed, t.r["within1"], t.r["ge4_same"], t.r["lost4"]), (2, 2, 0, 0, 1))


if __name__ == "__main__":
    unittest.main()
