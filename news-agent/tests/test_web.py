"""网页入口：真的起一个服务，用 HTTP 走浏览、打分、审批、回退，以及各种该拒绝的请求。"""
import http.client
import re
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from rsi_news import improve, sources, web
from rsi_news.config import load_config
from rsi_news.llm import FakeLLM
from rsi_news.pipeline import run
from rsi_news.store import Store
from tests.test_pipeline import CFG, fake_fetch


class WebTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "config.toml").write_text(CFG, encoding="utf-8")
        self.cfg = load_config(self.dir / "config.toml")
        with mock.patch.object(sources, "fetch_bytes", side_effect=fake_fetch):
            self.path = run(self.cfg, FakeLLM())
        self.srv = web.make_server(self.cfg, 0)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.token = self.srv.RequestHandlerClass.app.token

    def req(self, method, path, form=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": f"localhost:{self.port}"}
        body = None
        if form is not None:
            body = urlencode({"token": self.token, **form})
            h["Content-Type"] = "application/x-www-form-urlencoded"
            h["Origin"] = f"http://localhost:{self.port}"
        h.update(headers or {})
        c.request(method, path, body, h)
        r = c.getresponse()
        text = r.read().decode("utf-8")
        c.close()
        return r.status, text, r

    def feedback(self):
        db = sqlite3.connect(self.cfg.db_path)
        self.addCleanup(db.close)
        return db.execute("SELECT brief_id, item_id, rating, comment FROM feedback ORDER BY id").fetchall()

    def propose(self):
        improve.propose(Store(self.cfg.db_path), FakeLLM(), self.cfg, n_eval=3)
        return self.srv.RequestHandlerClass.app.candidate()["version"]

    def test_loopback_only(self):
        self.assertEqual(self.srv.server_address[0], "127.0.0.1")

    def test_browse(self):
        code, text, r = self.req("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("Recursive Self-Improvement", text)
        self.assertIn('href="https://ex.com/', text)
        self.assertNotIn("<script", text)
        self.assertIn("default-src 'none'", r.getheader("Content-Security-Policy"))
        self.assertEqual(self.req("GET", "/briefs")[0], 200)
        self.assertEqual(self.req("GET", "/brief/1")[0], 200)
        for p in ("/brief/99", "/brief/x", "/nope", "/proposal/../../config", "/proposal/%2e%2e%2fconfig"):
            self.assertEqual(self.req("GET", p)[0], 404, p)

    def test_brief_dir_moved(self):   # 库里存的是绝对路径，目录搬家后仍能打开
        db = sqlite3.connect(self.cfg.db_path)
        db.execute("UPDATE briefs SET path='/old/place/' || ?", (self.path.name,))
        db.commit()
        db.close()
        self.assertEqual(self.req("GET", "/")[0], 200)

    def test_feedback(self):
        code, _, r = self.req("POST", "/feedback", {"brief": 1, "item": 1, "rating": 2, "comment": "编造了 <b>"})
        self.assertEqual((code, r.getheader("Location")), (303, "/brief/1#i1"))
        self.req("POST", "/feedback", {"brief": 1, "item": "", "rating": 5, "comment": ""})
        self.req("POST", "/feedback", {"brief": 1, "item": 1, "rating": 3, "comment": "改一下 <b>"})   # 改分，不新增
        rows = self.feedback()
        self.assertEqual([(r[2], r[3]) for r in rows], [(3, "改一下 <b>"), (5, "")])
        self.assertIsNone(rows[1][1])
        text = self.req("GET", "/")[1]
        self.assertIn("改一下 &lt;b&gt;", text)
        self.assertEqual(len(re.findall(r" checked", text)), 2)

    def test_feedback_invalid(self):
        for form, want in (({"brief": 1, "rating": 6}, 400), ({"brief": 1}, 400), ({"brief": 9, "rating": 3}, 404),
                           ({"brief": 1, "item": 99, "rating": 3}, 404)):
            self.assertEqual(self.req("POST", "/feedback", form)[0], want, form)
        self.assertEqual(self.feedback(), [])

    def test_approve_and_rollback(self):
        self.assertNotIn("/approve", self.req("GET", "/prompts")[1])
        ver = self.propose()
        self.assertIn("等你审批", self.req("GET", "/")[1])
        text = self.req("GET", "/prompts")[1]
        self.assertIn(ver, text)
        self.assertIn("建议批准", text)
        self.assertIn('class="add"', text)
        self.assertEqual(self.req("GET", f"/proposal/{ver}")[0], 200)

        # 看的是旧提案：拒绝，且不生效
        self.assertEqual(self.req("POST", "/approve", {"version": "v2.old"})[0], 409)
        self.assertEqual(self.req("POST", "/approve", {})[0], 400)
        self.assertEqual(improve.load_active(self.cfg.db_path)[0], "v2")

        self.assertEqual(self.req("POST", "/approve", {"version": ver})[0], 303)
        self.assertEqual(improve.load_active(self.cfg.db_path)[0], ver)
        self.assertIn("已批准", self.req("GET", "/prompts")[1])
        self.assertNotIn("已批准", self.req("GET", "/prompts")[1])

        self.assertEqual(self.req("POST", "/rollback", {"version": ver})[0], 303)
        self.assertEqual(improve.load_active(self.cfg.db_path)[0], "v2")
        self.assertEqual(self.req("POST", "/rollback", {"version": ver})[0], 409)   # 重复点击不会连退

    def test_stale_baseline_warning(self):
        self.propose()
        d = improve.prompt_dir(self.cfg.db_path)
        (d / "active.json").write_text('{"version": "v9", "parent": "v2", "item_system": "x"}', encoding="utf-8")
        self.assertIn("不能直接采信", self.req("GET", "/prompts")[1])

    def test_cross_site_rejected(self):
        ver = self.propose()
        form = {"version": ver}
        for h in ({"Origin": "https://evil.example"}, {"Origin": "null"}, {"Host": f"evil.example:{self.port}"},
                  {"Host": ""}):
            self.assertEqual(self.req("POST", "/approve", form, h)[0], 403, h)
        self.assertEqual(self.req("POST", "/approve", {**form, "token": "bad"})[0], 403)
        self.assertEqual(self.req("POST", "/approve", {**form, "x": "a" * 20000})[0], 413)
        self.assertEqual(self.req("GET", "/", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.req("GET", "/approve")[0], 404)
        self.assertEqual(improve.load_active(self.cfg.db_path)[0], "v2")
        # 隧道换了本地端口也能用
        h = {"Host": "localhost:9999", "Origin": "http://localhost:9999"}
        self.assertEqual(self.req("POST", "/approve", form, h)[0], 303)

    def test_untrusted_text(self):
        html = web.brief_html("# t\n### 1. [<img src=x> [pdf]](javascript:alert(1))\n*a<b*\n\n<script>x</script> **粗**\n"
                              "### 2. [ok [pdf]](https://ex.com/a_(b)?x=\"1)\n- 点", lambda n: f"<{n}>")
        self.assertNotIn("<script", html)
        self.assertNotIn("<img", html)
        self.assertNotIn("javascript:", html)
        self.assertIn("<strong>粗</strong>", html)
        self.assertIn('href="https://ex.com/a_(b)?x=&quot;1"', html)
        self.assertIn("<li>点</li>", html)
        self.assertIn("</ul>\n<2></section>", html)

    def test_no_data(self):
        self.cfg.db_path.unlink()
        code, text, _ = self.req("GET", "/")
        self.assertEqual(code, 404)
        self.assertIn("-c", text)
        self.assertFalse(self.cfg.db_path.exists())   # 不替用户建空库

    def test_db_busy(self):
        db = sqlite3.connect(self.cfg.db_path)
        self.addCleanup(db.close)
        db.execute("BEGIN IMMEDIATE")
        real = sqlite3.connect
        with mock.patch("rsi_news.store.sqlite3.connect", lambda p: real(p, timeout=0.1)):
            self.assertEqual(self.req("POST", "/feedback", {"brief": 1, "rating": 4})[0], 503)
            self.assertEqual(self.req("GET", "/")[0], 200)


if __name__ == "__main__":
    unittest.main()
