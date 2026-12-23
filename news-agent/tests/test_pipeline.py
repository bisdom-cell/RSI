"""离线测试：用内置样例 feed + FakeLLM 跑通全流程。运行：python -m unittest -v"""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from rsi_news import sources
from rsi_news.config import load_config
from rsi_news.dedup import canonical_url
from rsi_news.evaluate import Evaluator
from rsi_news.llm import FakeLLM
from rsi_news.pipeline import run
from rsi_news.store import Store

NOW = datetime.now(timezone.utc)
RSS = f"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>New open LLM agent framework released</title><link>https://ex.com/a?utm_source=x</link>
<pubDate>{(NOW - timedelta(hours=2)).strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate>
<description>&lt;p&gt;An agent framework for local models.&lt;/p&gt;</description></item>
<item><title>New open LLM agent framework released!</title><link>https://ex.com/a-copy</link>
<pubDate>{(NOW - timedelta(hours=3)).strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate>
<description>dup</description></item>
<item><title>Gardening tips</title><link>https://ex.com/g</link>
<pubDate>{(NOW - timedelta(hours=1)).strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate>
<description>plants</description></item>
<item><title>Very old news</title><link>https://ex.com/old</link>
<pubDate>Mon, 01 Jan 2024 00:00:00 +0000</pubDate><description>old</description></item>
</channel></rss>""".encode()
ATOM = f"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><id>http://arxiv.org/abs/2612.00001v2</id><title>Recursive Self-Improvement of Language Agents</title>
<published>{(NOW - timedelta(hours=5)).isoformat()}</published>
<summary>We study language model agents that improve themselves.</summary>
<author><name>A. Author</name></author>
<link href="http://arxiv.org/abs/2612.00001v2" rel="alternate"/></entry>
</feed>""".encode()

CFG = """
[llm]
backend = "fake"
[profile]
interests = ["智能体"]
[pipeline]
top_k_in_brief = 5
fetch_fulltext = false
[[sources]]
name = "Blog"
type = "rss"
url = "https://ex.com/feed"
[[sources]]
name = "arXiv"
type = "arxiv"
query = "cat:cs.CL"
"""


def fake_fetch(url, timeout=30):
    return ATOM if "arxiv" in url else RSS


class T(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "config.toml").write_text(CFG, encoding="utf-8")
        self.cfg = load_config(self.dir / "config.toml")

    def test_canonical(self):
        self.assertEqual(canonical_url("http://www.arxiv.org/pdf/2612.00001v3"),
                         "https://arxiv.org/abs/2612.00001")
        self.assertEqual(canonical_url("https://ex.com/a/?utm_source=x&id=1#top"), "https://ex.com/a?id=1")

    @mock.patch.object(sources, "fetch_bytes", side_effect=fake_fetch)
    def test_end_to_end(self, _):
        path = run(self.cfg, FakeLLM())
        text = path.read_text(encoding="utf-8")
        self.assertIn("Recursive Self-Improvement", text)
        self.assertIn("Gardening", text)
        self.assertNotIn("Very old news", text)          # 超出时间窗
        self.assertEqual(text.count("[New open LLM agent framework released"), 1)  # 近似重复被去掉
        # 智能体相关的排在园艺前面
        self.assertLess(text.index("agent framework"), text.index("Gardening"))

        store = Store(self.cfg.db_path)
        self.assertEqual(store.db.execute("SELECT count(*) FROM self_evals WHERE evaluator LIKE 'llm:%'").fetchone()[0], 1)

        ev = Evaluator(store)
        ev.record_feedback(4, comment="不错")
        for _ in range(3):
            ev.record_feedback(5, rank=1)
        s = ev.stats()
        self.assertEqual(s["feedback"], 4)
        self.assertEqual(s["avg_brief_rating"], 4.0)
        self.assertTrue(any("上调" in x for x in ev.suggest()))
        self.assertEqual(ev.export_signals(self.dir / "s.jsonl"), 4)

        # 第二次运行：全部已见过，跨天去重生效
        path2 = run(self.cfg, FakeLLM())
        self.assertIn("今天没有新的资讯", path2.read_text(encoding="utf-8"))

    @mock.patch.object(sources, "fetch_bytes", side_effect=fake_fetch)
    def test_fulltext_in_pipeline(self, _):
        self.cfg.fetch_fulltext = True
        with mock.patch("rsi_news.fulltext.fetch_page", return_value=f"<p>{'body text ' * 50}</p>") as fp:
            run(self.cfg, FakeLLM())
        self.assertIn(mock.call("https://ex.com/g"), fp.mock_calls)
        rows = Store(self.cfg.db_path).db.execute("SELECT content FROM items WHERE url='https://ex.com/g'").fetchall()
        self.assertTrue(rows[0]["content"].startswith("body text"))

    def test_tolerant_xml(self):
        import gzip
        bad = RSS.replace(b"<title>Gardening tips</title>", b"<title>Tips & tricks\x01</title>")
        src = self.cfg.sources[0]
        items = sources.parse_feed(bad, src)
        self.assertTrue(any(i.title == "Tips & tricks" for i in items))
        with mock.patch("urllib.request.urlopen") as uo:
            uo.return_value.__enter__.return_value.read.return_value = gzip.compress(RSS)
            self.assertEqual(sources.fetch_bytes("https://x"), RSS)
        with self.assertRaises(ValueError):
            sources.parse_feed(b"<!DOCTYPE html><html><script>a<b</script></html>", src)

    def test_preflight_fails_fast(self):
        from rsi_news.llm import LLMUnavailable, OllamaLLM
        llm = OllamaLLM(base_url="http://127.0.0.1:9", model="m", timeout=2)
        with self.assertRaises(LLMUnavailable):
            run(self.cfg, llm)
        self.assertFalse(self.cfg.db_path.exists())   # 没有污染去重历史

    def test_coarse_select_round_robin(self):
        from rsi_news.models import Item
        from rsi_news.pipeline import coarse_select
        hn = [Item("HN", f"h{i}", f"u{i}", NOW, weight=2) for i in range(10)]
        ax = [Item("arXiv", f"a{i}", f"v{i}", NOW - timedelta(days=3)) for i in range(3)]
        got = coarse_select(hn + ax, 4)
        self.assertEqual(sum(i.source == "arXiv" for i in got), 2)

    @mock.patch.object(sources, "fetch_bytes", side_effect=fake_fetch)
    def test_improve_loop(self, _):
        from rsi_news import improve
        run(self.cfg, FakeLLM())
        store = Store(self.cfg.db_path)
        report = improve.propose(store, FakeLLM(), self.cfg, n_eval=4)
        text = report.read_text(encoding="utf-8")
        self.assertIn("候选更好", text)
        self.assertEqual(improve.load_active(self.cfg.db_path)[0], "v2")   # 未批准不生效
        ver = improve.approve(self.cfg)
        self.assertEqual(improve.load_active(self.cfg.db_path)[0], ver)
        run(self.cfg, FakeLLM())                                            # 新版本能用于正式运行
        self.assertEqual(improve.rollback(self.cfg), "v2（默认版本）")
        with self.assertRaises(ValueError):
            improve.validate("坏提示词 {foo}")


if __name__ == "__main__":
    unittest.main()
