"""接替采集任务的离线测试。

ParityTest 从 openclaw-model-bridge 的四个脚本里抽出原来的 Python 片段真跑一遍，与本实现逐字比较；
找不到该仓库时跳过。仓库位置：环境变量 OPENCLAW_REPO，默认是与 RSI 同级的 openclaw-model-bridge。
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from rsi_news import collect as c

REPO = Path(os.environ.get("OPENCLAW_REPO")
            or Path(__file__).resolve().parents[3] / "openclaw-model-bridge")
SCRIPTS = {"arxiv_monitor": "arxiv_monitor/run_arxiv.sh", "rss_blogs": "rss_blogs/run_rss_blogs.sh",
           "ai_leaders_blogs": "ai_leaders_blogs/run_ai_leaders_blogs.sh",
           "run_hn_fixed": "hn_watcher/run_hn_fixed.sh"}
NOW = datetime(2026, 12, 22, 8, 3, 5, tzinfo=c.HKT)
RECENT = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


def out6(rating=4, align=3, title="智能体运行时治理", labels=("核心贡献", "关键方法")):
    return (f"📌 中文标题: {title}\n\n🔑 {labels[0]}:\n- 要点一\n  - 子要点\n\n💡 {labels[1]}:\n第一段\n\n第二段\n\n"
            f"🎯 实践启发:\n- 启发一\n\n⭐ 评级: {'⭐' * rating} / 推荐场景: 架构师\n\n"
            f"🎚️ 项目对齐度: {'⭐' * align} / 与控制平面相关\n\n---")


def arxiv_xml(n=12, old=1):
    entries = "".join(
        f"<entry><id>http://arxiv.org/abs/2612.{i:05d}v2</id><published>{RECENT}</published>"
        f"<title>Agent Runtime\n  Governance {i}</title><summary> Control plane audit &amp; guardrail {'x' * 400}</summary>"
        f"<author><name>Ann Lee</name></author><author><name>Bob</name></author></entry>" for i in range(n))
    entries += "".join(f"<entry><id>http://arxiv.org/abs/2001.{i:05d}v1</id><published>2020-01-01T00:00:00Z</published>"
                       "<title>Old</title></entry>" for i in range(old))
    return f'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">{entries}</feed>'.encode()


RSS = ('<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><title>b</title>'
       + "".join(f"<item><title>Post {i}</title><link>https://b.example/{i}</link>"
                 f"<pubDate>Mon, 21 Dec 2026 10:00:00 GMT</pubDate>"
                 + (f"<content:encoded>&lt;p&gt;Body {i} {'y' * 600}&lt;/p&gt;</content:encoded>" if i % 2 else "")
                 + f"<description>Desc &lt;b&gt;{i}&lt;/b&gt;</description></item>" for i in range(8))
       + "</channel></rss>").encode()
ATOM = ('<feed xmlns="http://www.w3.org/2005/Atom"><title>s</title><entry><title>Atom post</title>'
        '<link href="https://s.example/a"/><updated>2026-12-20T01:02:03+00:00</updated>'
        '<summary>ignored</summary></entry></feed>').encode()
HN = ('<rss version="2.0"><channel>'
      + "".join(f"<item><title>{t}</title><link>https://x.example/{i}</link>"
                f"<comments>https://news.ycombinator.com/item?id={i}</comments><pubDate>d</pubDate>"
                f"<description>&lt;p&gt;Article URL: https://x.example/{i}&lt;/p&gt;&lt;p&gt;Points: 12&lt;/p&gt; 45 comments"
                "</description></item>"
                for i, t in enumerate(["New LLM tool", "Gardening tips for you", "Rust 2.0", "SQLite trick",
                                       "GPU prices", "Linux 8", "Python 4"]))
      + "</channel></rss>").encode()
HTML = b"<html><body>blocked</body></html>"


def fetcher(url):
    if "arxiv.org" in url:
        return arxiv_xml()
    if "hnrss" in url:
        return HN
    return ATOM if "simonwillison" in url or "bearblog" in url else RSS


def ok(prompt):
    return {"content": out6(), "elapsed_s": 1.0}


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home = Path(t.name) / "home"
        self.data = Path(t.name) / "rsi" / "collect"
        self.home.mkdir()
        p = mock.patch.object(c, "log")
        p.start()
        self.addCleanup(p.stop)

    def run_job(self, job, generate=ok, fetch=fetcher, now=NOW, **kw):
        return c.run_job(job, self.data, generate, fetch, home=self.home, now=now, **kw)

    def source(self, job):
        p = self.data / "sources" / c.JOBS[job].kb_file
        return p.read_text(encoding="utf-8") if p.exists() else ""


class RunTest(Base):
    def test_arxiv_two_shifts_then_nothing_new(self):
        st = self.run_job("arxiv_monitor")
        self.assertEqual((st["status"], st["new"], st["section"]), ("ok", 10, "## 2026-12-22 08:03"))
        st = self.run_job("arxiv_monitor", now=NOW.replace(hour=20))
        self.assertEqual((st["new"], st["section"]), (2, "## 2026-12-22 20:03"))
        self.assertEqual(self.run_job("arxiv_monitor")["new"], 0)
        src = self.source("arxiv_monitor")
        self.assertTrue(src.startswith("# ArXiv AI论文监控\n\n## 2026-12-22 08:03\n📚 今日arXiv精选 (2026-12-22)\n"))
        self.assertEqual(src.count("链接: https://arxiv.org/abs/"), 12)
        self.assertNotIn("2001.", src)

    def test_blog_rerun_same_day_is_not_lost(self):
        self.assertEqual(self.run_job("rss_blogs")["section"], "## 2026-12-22")
        st = self.run_job("rss_blogs", now=NOW.replace(hour=19), fetch=lambda u: RSS.replace(b"b.example", b"n.example"))
        self.assertEqual(st["section"], "## 2026-12-22 19:03")
        self.assertIn("https://n.example/0", self.source("rss_blogs"))

    def test_hn_lines(self):
        self.assertEqual(self.run_job("run_hn_fixed")["new"], 5)
        lines = self.source("run_hn_fixed").splitlines()
        self.assertEqual(lines[0], "- **[New LLM tool](https://news.ycombinator.com/item?id=0)** | 2026-12-22 | "
                         + "⭐ 评级: ⭐⭐⭐⭐ / 推荐场景: 架构师"[:30])
        self.assertNotIn("Gardening", "".join(lines))

    def test_first_run_imports_openclaw_seen_read_only(self):
        inbox = self.home / ".kb" / "inbox.md"
        inbox.parent.mkdir()
        inbox.write_text("note\n- https://news.ycombinator.com/item?id=0\n", encoding="utf-8")
        before = (inbox.read_bytes(), inbox.stat().st_mtime_ns)
        self.run_job("run_hn_fixed")
        self.assertNotIn("New LLM tool", self.source("run_hn_fixed"))
        self.assertEqual(before, (inbox.read_bytes(), inbox.stat().st_mtime_ns))

    def test_model_down_keeps_items_for_next_run(self):
        def down(_):
            raise urllib.error.URLError(ConnectionRefusedError())
        self.assertEqual(self.run_job("arxiv_monitor", down)["status"], "llm_failed")
        self.assertEqual(self.source("arxiv_monitor"), "")
        self.assertEqual(self.run_job("arxiv_monitor")["new"], 10)

    def test_partial_failure(self):
        st = self.run_job("arxiv_monitor", lambda p: {"content": "抱歉" if "Governance 3\n" in p else out6()})
        self.assertEqual((st["status"], st["failed"]), ("partial_degraded", 1))
        self.assertIn("⚠️ [LLM_DEGRADED] 深度分析失败, 论文摘要供参考:", self.source("arxiv_monitor"))

    def test_retry_when_rating_missing(self):
        outs = iter([out6().replace("⭐ 评级: ⭐⭐⭐⭐ / 推荐场景: 架构师", ""), out6()])
        r = c.analyze("rss_blogs", {"title": "t", "abstract": "", "feed_label": "", "date": ""},
                      lambda p: {"content": next(outs)})
        self.assertIn("⭐ 评级", r["content"])

    def test_feed_failures(self):
        def one_ok(u):
            if "spaces.ac.cn" in u:
                return RSS
            return HTML
        st = self.run_job("rss_blogs", fetch=one_ok)
        self.assertEqual((st["status"], len(st["failed_feeds"])), ("ok", 8))
        for job, want in (("rss_blogs", "fetch_failed"), ("run_hn_fixed", "parse_failed"),
                          ("arxiv_monitor", "parse_failed")):
            self.assertEqual(self.run_job(job, fetch=lambda u: HTML)["status"], want)

    def test_sample_leaves_no_state(self):
        self.assertEqual(self.run_job("arxiv_monitor", sample=True, limit=2)["new"], 2)
        self.assertFalse((self.data / "arxiv_monitor" / "seen.txt").exists())

    def test_inner_h2_demoted(self):
        self.run_job("rss_blogs", lambda p: {"content": out6().replace("第二段", "## 小结\n第二段")})
        self.assertEqual(re.findall(r"^## .*", self.source("rss_blogs"), re.M), ["## 2026-12-22"])

    def test_429_backoff(self):
        waits = []
        err = urllib.error.HTTPError("u", 429, "slow", {}, None)
        with mock.patch.object(c, "fetch_bytes", side_effect=[err, b"ok"]):
            self.assertEqual(c.fetch("u", waits.append), b"ok")
        self.assertEqual(waits, [30])


class GuardTest(Base):
    def test_refuses_openclaw_dirs(self):
        for d in (".kb", ".openclaw/jobs/x", "openclaw-model-bridge"):
            with self.assertRaises(c.CollectError):
                c.run_job("run_hn_fixed", self.home / d, ok, fetcher, home=self.home, now=NOW)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_refuses_symlink_into_kb(self):
        kb = self.home / ".kb" / "sources"
        kb.mkdir(parents=True)
        self.data.mkdir(parents=True)
        (self.data / "sources").symlink_to(kb)
        self.assertEqual(self.run_job("run_hn_fixed")["status"], "refused")
        self.assertEqual(list(kb.iterdir()), [])


class ParseTest(unittest.TestCase):
    def test_bold_and_headings(self):
        t = ("### **📌 中文标题**: 标题\n**🔑 核心贡献:**\n- a\n**💡 关键方法**:\n⭐⭐⭐ 写约 100 字\n🎯 实践启发:\n- b\n"
             "**⭐ 评级**: ⭐️⭐️⭐️⭐️ / 场景\n**🎚️ 项目对齐度**: ⭐⭐ / 原因")
        f = c.parse_output(t)
        self.assertEqual((f["cn_title"], f["highlights"], f["practice"]), ("标题", "- a", "- b"))
        self.assertEqual((c.stars(f["rating"]), c.stars(f["alignment"])), (4, 2))
        self.assertIn("写约", f["insight"])

    def test_star_line_opening_insight_is_dropped(self):
        """2026-12-22 Mac 实跑：9B 在 💡 段第一行单独写了星级。"""
        f = c.parse_output(out6(4).replace("第一段", "⭐⭐⭐⭐\n第一段"))
        self.assertEqual(f["insight"], "第一段\n\n第二段")
        self.assertEqual(c.stars(f["rating"]), 4)

    def test_no_stars_is_zero(self):
        self.assertEqual(c.stars("⭐ 评级: 高"), 0)


class CompareTest(Base):
    def test_compare(self):
        for j in c.JOBS:
            self.run_job(j)
        shutil.copytree(self.data / "sources", self.home / ".kb" / "sources")
        text = c.compare(self.data, "2026-12-22", self.home, verbose=True)
        self.assertIn("arxiv_monitor: openclaw 10 条，RSI 10 条，相同条目 10；评级相差 1 星以内 10/10", text)
        self.assertIn("run_hn_fixed: openclaw 5 条，RSI 5 条，相同条目 5；评级相差 1 星以内 5/5", text)
        self.assertNotIn("  仅", text)

    def test_pairs_across_days(self):
        self.run_job("run_hn_fixed")
        kb = self.home / ".kb" / "sources"
        kb.mkdir(parents=True)
        (kb / "hn_daily.md").write_text(self.source("run_hn_fixed").replace("| 2026-12-22 |", "| 2026-12-23 |"),
                                        encoding="utf-8")
        for day, want in (("2026-12-22", "openclaw 0 条，RSI 5 条，相同条目 5"),
                          ("2026-12-23", "openclaw 5 条，RSI 0 条，相同条目 5")):
            self.assertIn(want, c.compare(self.data, day, self.home))


class ScriptTest(unittest.TestCase):
    def test_no_bare_variable_before_non_ascii(self):
        """macOS 自带 bash 3.2 会把紧跟在 $VAR 后面的中文标点当成变量名的一部分，须写 ${VAR}。"""
        for f in (Path(__file__).resolve().parents[1] / "scripts").glob("*.sh"):
            self.assertEqual(re.findall(r"\$[A-Za-z_]\w*[^\x00-\x7f]", f.read_text(encoding="utf-8"), re.A), [], f.name)


@unittest.skipUnless((REPO / "jobs").is_dir(), "没有 openclaw-model-bridge 仓库")
class ParityTest(Base):
    """原脚本片段与本实现逐字比较。"""

    def setUp(self):
        super().setUp()
        for f in ("project_alignment_scorer.py", "project_concepts.yaml"):
            shutil.copy(REPO / f, self.home)
        self.tmp = self.home / "w"
        self.tmp.mkdir()
        self.guard = subprocess.run([sys.executable, str(REPO / "hallucination_guards.py"), "--level",
                                     "LEVEL_4_PROJECT_AWARE"], capture_output=True, text=True, check=True).stdout

    def block(self, job, pattern):
        s = (REPO / "jobs" / SCRIPTS[job]).read_text(encoding="utf-8")
        m = re.search(pattern + r"[^\n]*\n(.*?)\nPYEOF\n", s, re.S)
        self.assertIsNotNone(m, pattern)
        return m.group(1)

    def exec(self, code, *args):
        env = dict(os.environ, HOME=str(self.home), HG_LEVEL_4_TEXT=self.guard.rstrip("\n"))
        r = subprocess.run([sys.executable, "-", *map(str, args)], input=code, capture_output=True,
                           text=True, env=env, cwd=self.tmp)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def original_items(self, job, data):
        """跑原脚本的解析片段，返回它产出的 JSONL。"""
        f = self.tmp / "feed.xml"
        f.write_bytes(data)
        (self.tmp / "seen").write_text("")
        if job == "arxiv_monitor":
            return self.exec(self.block(job, r'if ! python3 - "\$FEED_FILE"'), f, 14, 10, self.tmp / "seen",
                             self.tmp / "ids")
        if job == "run_hn_fixed":
            cache = self.home / ".openclaw/jobs/hn_watcher/cache"
            cache.mkdir(parents=True)
            (self.home / ".kb").mkdir()
            shutil.copy(f, cache / "hn_frontpage.xml")
            return self.exec(self.block(job, r"\$PYTHON3 - << 'PYEOF' > \"\$NEW_FILE\""))
        return self.exec(self.block(job, r'\$PYTHON3 - "\$FEED_FILE"'), f, self.tmp / "seen", "名", "标签")

    def test_parse_prompt_and_output(self):
        for job in c.JOBS:
            data = {"arxiv_monitor": arxiv_xml(), "run_hn_fixed": HN}.get(job, RSS)
            with self.subTest(job):
                raw = self.original_items(job, data)
                theirs = [json.loads(l) for l in raw.splitlines() if l.startswith("{")]
                if job == "arxiv_monitor":
                    mine = c.parse_arxiv(data, set())
                elif job == "run_hn_fixed":
                    mine = c.parse_hn(data, set())
                else:
                    mine = c.parse_blog(data, "标签", set())
                self.assertEqual([i["title"] for i in mine], [i["title"] for i in theirs])
                self.assertEqual([i["abstract"] for i in mine],
                                 [i.get("abstract", i.get("description", i.get("desc"))) for i in theirs])

                items_f, res_f, msg_f, kb_f = (self.tmp / n for n in ("items", "res", "msg", "kb"))
                items_f.write_text(raw, encoding="utf-8")
                build = self.block(job, r"PYEOF' > \"\$SINGLE_PROMPT\"")
                for i in range(len(mine)):
                    self.assertEqual(c.build_prompt(job, mine[i]), self.exec(build, items_f, i))

                results = [{"idx": i, "content": out6(1 + i % 5, 5 - i % 5, labels=c.JOBS[job].labels),
                            "failed": i == 1, "fail_reason": ""} for i in range(len(mine))]
                results[1]["content"] = ""
                res_f.write_text("".join(json.dumps(r) + "\n" for r in results), encoding="utf-8")
                self.exec(self.block(job, r'"\$RESULTS_FILE" "\$\w+" "\$MSG_FILE"[^\n]*PYEOF\''),
                          items_f, res_f, "2026-12-22", msg_f, *([kb_f] if job == "run_hn_fixed" else []))
                msg = c.render_message(job, mine, results, "2026-12-22")
                self.assertEqual(msg, msg_f.read_text(encoding="utf-8"))
                if job == "run_hn_fixed":
                    self.assertEqual(c.hn_lines(mine, results, "2026-12-22"), kb_f.read_text(encoding="utf-8"))

    def test_append_matches_shell_helper(self):
        msg = "标题\n\n## 内层\n正文\n"
        theirs = self.tmp / "s.md"
        theirs.write_text("# ArXiv AI论文监控\n", encoding="utf-8")
        marker = "## 2026-12-22 08:03"
        subprocess.run(["bash", str(REPO / "kb_append_source.sh"), str(theirs), marker],
                       input=f"\n{marker}\n{msg}", text=True, check=True)
        mine = self.data / "s.md"
        c.append_source(mine, "arxiv_monitor", msg, "", NOW, self.home)
        self.assertEqual(mine.read_text(encoding="utf-8"), theirs.read_text(encoding="utf-8"))

    def test_config_matches(self):
        s = (REPO / "jobs" / SCRIPTS["arxiv_monitor"]).read_text(encoding="utf-8")
        self.assertEqual(c.arxiv_url(), re.search(r'ARXIV_URL="(.*)"', s).group(1))
        for job in ("rss_blogs", "ai_leaders_blogs"):
            s = (REPO / "jobs" / SCRIPTS[job]).read_text(encoding="utf-8")
            body = s[s.index("RSS_FEEDS=("):s.index("SEEN_FILE=")]
            feeds = [tuple(m.split("|")) for m in re.findall(r'^\s+"(.*)"\s*$', body, re.M)]
            self.assertEqual(list(c.JOBS[job].feeds), feeds)


if __name__ == "__main__":
    unittest.main()
