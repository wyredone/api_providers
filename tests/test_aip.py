"""Offline tests for aip.py. No internet and no real keys: a loopback mock HTTP server stands in
for providers, and every key is a dummy. Run: python3 -m unittest discover -s tests -v"""
import contextlib, importlib.util, io, json, os, shutil, subprocess, sys, tempfile, threading, time, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent / "cli"   # in this repo the CLI lives in cli/
spec = importlib.util.spec_from_file_location("aip", ROOT / "aip.py")
aip = importlib.util.module_from_spec(spec); spec.loader.exec_module(aip)

DUMMY = "sk-DUMMYKEY1234567890abcdef"
SINK = []       # records of requests that reached the "sink" server (a redirect target)


class Handler(BaseHTTPRequestHandler):
    routes = {}  # (method, path) -> callable(handler, body) -> (status, headers, obj|str)

    def log_message(self, *a): pass

    def _do(self, method):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode() if n else ""
        fn = self.routes.get((method, self.path.split("?")[0]))
        status, headers, obj = fn(self, body) if fn else (404, {}, {"error": "no route"})
        self.send_response(status)
        for k, v in headers.items(): self.send_header(k, v)
        if not isinstance(obj, (str, dict, list)):  # iterator of bytes: slow chunked reply
            self.send_header("Transfer-Encoding", "chunked"); self.end_headers()
            try:
                for chunk in obj:
                    self.wfile.write(("%x\r\n" % len(chunk)).encode() + chunk + b"\r\n"); self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
            except OSError: pass
            return
        raw = obj if isinstance(obj, str) else json.dumps(obj)
        self.send_header("Content-Length", str(len(raw.encode()))); self.end_headers()
        self.wfile.write(raw.encode())

    protocol_version = "HTTP/1.1"
    def do_GET(self): self._do("GET")
    def do_POST(self): self._do("POST")


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address): pass  # clients that time out on purpose


class Server:
    def __init__(self, routes):
        h = type("H", (Handler,), {"routes": routes})
        self.httpd = QuietServer(("127.0.0.1", 0), h)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self): self.httpd.shutdown(); self.httpd.server_close()


def run(*argv, stdin=None):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try: rc = aip.main(list(argv))
        except SystemExit as e: rc = e.code
    return rc, out.getvalue(), err.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / "spend.jsonl"
        self.servers = []
        env = {k: "" for k in list(os.environ) if k.endswith("_API_KEY") or k.endswith("_BASE_URL")}
        env.update({"OPENROUTER_API_KEY": DUMMY, "OPENAI_API_KEY": DUMMY, "ANTHROPIC_API_KEY": DUMMY, "AIP_BOT": "testbot", "AIP_SPEND_LOG": ""})
        p = mock.patch.dict(os.environ, env); p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(aip, "DEFAULT_LOG", self.log); p.start(); self.addCleanup(p.stop)
        self.cfg = Path(self.tmp.name) / "config.json"
        p = mock.patch.object(aip, "CONFIG", self.cfg); p.start(); self.addCleanup(p.stop)
        SINK.clear()

    def serve(self, routes):
        s = Server(routes); self.servers.append(s); self.addCleanup(s.close); return s

    def point(self, env, server): os.environ[env] = server.url


def or_models(handler=None, body=None):
    return 200, {}, {"data": [
        {"id": "cheap/model", "context_length": 8000, "pricing": {"prompt": "0.000001", "completion": "0.000002"}},
        {"id": "pricey/model", "context_length": 8000, "pricing": {"prompt": "0.0001", "completion": "0.0002"}},
        {"id": "free/model:free", "context_length": 8000, "pricing": {"prompt": "0", "completion": "0"}},
        {"id": "router/auto", "context_length": 8000, "pricing": {"prompt": "-1", "completion": "-1"}}]}


def chat_ok(h, body):
    return 200, {}, {"choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}],
                     "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.0001}}


class TestRedirects(Base):
    def test_redirect_refused_and_key_not_forwarded(self):
        sink = self.serve({("GET", "/models"): lambda h, b: (SINK.append(dict(h.headers)) or (200, {}, {"data": []}))})
        src = self.serve({("GET", "/models"): lambda h, b: (302, {"Location": sink.url + "/models"}, "")})
        self.point("OPENAI_BASE_URL", src)
        rc, out, err = run("models", "openai")
        self.assertEqual(rc, 1); self.assertIn("redirect", err); self.assertEqual(SINK, [])
        self.assertNotIn(DUMMY, out + err)

    def test_redirect_on_chat_refused(self):
        sink = self.serve({("POST", "/chat/completions"): lambda h, b: SINK.append(1) or chat_ok(h, b)})
        src = self.serve({("GET", "/models"): or_models,
                          ("POST", "/chat/completions"): lambda h, b: (307, {"Location": sink.url + "/chat/completions"}, "")})
        self.point("OPENROUTER_BASE_URL", src)
        rc, _, err = run("chat", "openrouter", "cheap/model", "hi")
        self.assertEqual(rc, 1); self.assertEqual(SINK, [])


class TestBaseUrl(Base):
    def test_bad_urls_rejected_one_line(self):
        for bad in ("ftp://x.com/v1", "https://user:pw@x.com/v1", "https://x.com/v1?a=1", "https://x.com/v1#f", "notaurl", "http://", "http://x.com:99999/v1"):
            os.environ["OPENAI_BASE_URL"] = bad
            rc, out, err = run("models", "openai")
            self.assertEqual(rc, 1, bad); self.assertIn("Invalid", err, bad)
            self.assertEqual(len(err.strip().splitlines()), 1, bad); self.assertNotIn("Traceback", err)

    def test_validate_accepts_normal(self):
        self.assertEqual(aip.validate_base_url("https://api.example.com/v1/"), "https://api.example.com/v1")
        self.assertEqual(aip.validate_base_url("http://localhost:11434/api"), "http://localhost:11434/api")


class TestErrorBodies(Base):
    def test_http200_error_body_fails_models(self):
        s = self.serve({("GET", "/models"): lambda h, b: (200, {}, {"error": {"message": "bad key " + DUMMY}})})
        self.point("OPENAI_BASE_URL", s)
        rc, out, err = run("models", "openai")
        self.assertEqual(rc, 1); self.assertIn("reported an error", err); self.assertNotIn(DUMMY, err)

    def test_http200_error_body_fails_chat(self):
        s = self.serve({("GET", "/models"): or_models, ("POST", "/chat/completions"): lambda h, b: (200, {}, {"error": {"message": "overloaded"}})})
        self.point("OPENROUTER_BASE_URL", s)
        rc, out, err = run("chat", "openrouter", "cheap/model", "hi")
        self.assertEqual(rc, 1); self.assertEqual(out, ""); self.assertIn("overloaded", err)

    def test_anthropic_type_error_body(self):
        s = self.serve({("POST", "/v1/messages"): lambda h, b: (200, {}, {"type": "error", "error": {"message": "nope"}})})
        self.point("ANTHROPIC_BASE_URL", s)
        rc, _, err = run("chat", "anthropic", "claude-x", "hi")
        self.assertEqual(rc, 1); self.assertIn("nope", err)

    def test_no_choices_and_empty_reply_fail(self):
        s = self.serve({("GET", "/models"): or_models, ("POST", "/chat/completions"): lambda h, b: (200, {}, {"choices": []})})
        self.point("OPENROUTER_BASE_URL", s)
        rc, _, err = run("chat", "openrouter", "cheap/model", "hi"); self.assertEqual(rc, 1); self.assertIn("no choices", err)
        s2 = self.serve({("GET", "/models"): or_models, ("POST", "/chat/completions"): lambda h, b: (200, {}, {"choices": [{"message": {"content": ""}, "finish_reason": "length"}], "usage": {"prompt_tokens": 3, "completion_tokens": 9}})})
        self.point("OPENROUTER_BASE_URL", s2)
        rc, out, err = run("chat", "openrouter", "cheap/model", "hi"); self.assertEqual(rc, 1); self.assertIn("empty reply", err)

    def test_invalid_json_and_http_error_redacted(self):
        s = self.serve({("GET", "/models"): lambda h, b: (200, {}, "<html>"),})
        self.point("OPENAI_BASE_URL", s)
        rc, _, err = run("models", "openai"); self.assertEqual(rc, 1); self.assertIn("invalid JSON", err)
        s2 = self.serve({("GET", "/models"): lambda h, b: (401, {}, {"error": "bad Bearer " + DUMMY})})
        self.point("OPENAI_BASE_URL", s2)
        rc, _, err = run("models", "openai"); self.assertEqual(rc, 1); self.assertIn("HTTP 401", err); self.assertNotIn(DUMMY, err)


class TestProtocols(Base):
    def test_openai_compatible_chat_and_headers(self):
        seen = {}
        def chat(h, b): seen.update(auth=h.headers.get("Authorization"), body=json.loads(b)); return chat_ok(h, b)
        s = self.serve({("GET", "/models"): or_models, ("POST", "/chat/completions"): chat})
        self.point("OPENROUTER_BASE_URL", s)
        rc, out, err = run("chat", "openrouter", "cheap/model", "hi", "--system", "be brief", "--max-tokens", "20")
        self.assertEqual(rc, 0, err); self.assertEqual(out.strip(), "hello")
        self.assertEqual(seen["auth"], "Bearer " + DUMMY); self.assertEqual(seen["body"]["messages"][0]["role"], "system")
        self.assertEqual(seen["body"]["max_tokens"], 20); self.assertNotIn(DUMMY, out + err)
        self.assertIn("cost=$0.000100", err)

    def test_anthropic_chat_headers_and_pagination_guard(self):
        seen = {}
        def chat(h, b):
            seen.update(key=h.headers.get("x-api-key"), ver=h.headers.get("anthropic-version"), auth=h.headers.get("Authorization"), body=json.loads(b))
            return 200, {}, {"content": [{"type": "text", "text": "yo"}], "usage": {"input_tokens": 4, "output_tokens": 2}, "stop_reason": "end_turn"}
        pages = []
        def models(h, b):
            pages.append(h.path)  # a hostile server that repeats the same cursor forever
            return 200, {}, {"data": [{"id": "m%d" % len(pages)}], "has_more": True, "last_id": "same"}
        s = self.serve({("POST", "/v1/messages"): chat, ("GET", "/v1/models"): models})
        self.point("ANTHROPIC_BASE_URL", s)
        rc, out, err = run("chat", "anthropic", "claude-x", "hi", "--system", "sys")
        self.assertEqual(rc, 0, err); self.assertEqual(out.strip(), "yo")
        self.assertEqual((seen["key"], seen["ver"], seen["auth"]), (DUMMY, "2023-06-01", None)); self.assertEqual(seen["body"]["system"], "sys")
        rc, out, err = run("models", "anthropic")
        self.assertEqual(rc, 0); self.assertLessEqual(len(pages), 3); self.assertIn("models", out)

    def test_ollama_native_chat_and_tags_no_key_needed(self):
        s = self.serve({("GET", "/api/tags"): lambda h, b: (200, {}, {"models": [{"name": "llama3"}]}),
                        ("POST", "/api/chat"): lambda h, b: (200, {}, {"message": {"content": "ola"}, "prompt_eval_count": 3, "eval_count": 2, "done_reason": "stop"})})
        self.point("OLLAMA_BASE_URL", s)
        rc, out, _ = run("models", "ollama"); self.assertEqual(rc, 0); self.assertIn("llama3", out)
        rc, out, err = run("chat", "ollama", "llama3", "hi"); self.assertEqual(rc, 0, err); self.assertEqual(out.strip(), "ola")
        self.assertIn("est", err); self.assertIn("local endpoint", err)

    def test_gemini_alias_and_custom_and_strata(self):
        s = self.serve({("GET", "/models"): lambda h, b: (200, {}, {"data": [{"id": "gem-1"}]})})
        os.environ["GEMINI_API_KEY"] = DUMMY
        self.point("GEMINI_BASE_URL", s)
        for name in ("gemini", "google", "google-gemini", "Google Gemini"):
            rc, out, err = run("models", name); self.assertEqual(rc, 0, (name, err)); self.assertIn("gem-1", out)
        rc, _, err = run("models", "custom"); self.assertEqual(rc, 1); self.assertIn("CUSTOM_BASE_URL", err)
        os.environ["CUSTOM_API_KEY"] = DUMMY; self.point("CUSTOM_BASE_URL", s)
        rc, out, _ = run("models", "custom"); self.assertEqual(rc, 0); self.assertIn("gem-1", out)
        self.point("STRATA_BASE_URL", s); rc, out, _ = run("models", "strata"); self.assertEqual(rc, 0)


class TestSpend(Base):
    def routes(self, price_in="0.000001", price_out="0.000002", cost=0.0001):
        def models(h, b): return 200, {}, {"data": [{"id": "pricey/model", "pricing": {"prompt": "0.0001", "completion": "0.0002"}},
                                                    {"id": "cheap/model", "pricing": {"prompt": price_in, "completion": price_out}}]}
        return {("GET", "/models"): models, ("POST", "/chat/completions"): lambda h, b: SINK.append(1) or chat_ok(h, b)}

    def test_over_limit_refused_without_flag_and_nothing_sent(self):
        s = self.serve(self.routes()); self.point("OPENROUTER_BASE_URL", s)
        rc, out, err = run("chat", "openrouter", "pricey/model", "hi", "--max-tokens", "2000")  # 2000*0.0002 = $0.40
        self.assertEqual(rc, 1); self.assertIn("--approve-cost", err); self.assertEqual(SINK, []); self.assertFalse(self.log.exists())

    def test_over_limit_allowed_with_flag_and_logged(self):
        s = self.serve(self.routes()); self.point("OPENROUTER_BASE_URL", s)
        rc, out, err = run("chat", "openrouter", "pricey/model", "hi", "--max-tokens", "2000", "--approve-cost")
        self.assertEqual(rc, 0, err); self.assertEqual(len(SINK), 1)
        row = json.loads(self.log.read_text().splitlines()[0]); self.assertTrue(row["approved_over_limit"])

    def test_unknown_model_uses_pessimistic_fallback(self):
        s = self.serve(self.routes()); self.point("OPENROUTER_BASE_URL", s)
        rc, _, err = run("chat", "openrouter", "mystery/model", "hi", "--max-tokens", "4000")  # 4000*75/1e6 = $0.30
        self.assertEqual(rc, 1); self.assertIn("over the $0.25", err)

    def test_variable_price_uses_fallback_not_negative(self):
        s = self.serve({("GET", "/models"): or_models, ("POST", "/chat/completions"): chat_ok}); self.point("OPENROUTER_BASE_URL", s)
        rc, _, err = run("chat", "openrouter", "router/auto", "hi", "--max-tokens", "4000")
        self.assertEqual(rc, 1)

    def test_logging_and_spend_command_no_secrets_or_prompts(self):
        s = self.serve(self.routes()); self.point("OPENROUTER_BASE_URL", s)
        for _ in range(2):
            rc, _, err = run("chat", "openrouter", "cheap/model", "TOP SECRET PROMPT TEXT", "--bot", "kody"); self.assertEqual(rc, 0, err)
        text = self.log.read_text(); self.assertNotIn(DUMMY, text); self.assertNotIn("TOP SECRET", text)
        rows = [json.loads(l) for l in text.splitlines()]; self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["bot"], "kody"); self.assertEqual(rows[0]["provider"], "OpenRouter"); self.assertAlmostEqual(rows[0]["cost"], 0.0001)
        rc, out, err = run("spend"); self.assertEqual(rc, 0, err)
        self.assertIn("calls=2", out); self.assertIn("$0.000200", out); self.assertIn("kody", out)
        rc, out, _ = run("spend", "--json"); self.assertEqual(json.loads(out)["today"]["calls"], 2)

    def test_failed_call_is_logged_without_cost(self):
        s = self.serve({("GET", "/models"): or_models, ("POST", "/chat/completions"): lambda h, b: (500, {}, {"error": "boom"})})
        self.point("OPENROUTER_BASE_URL", s)
        rc, _, _ = run("chat", "openrouter", "cheap/model", "hi"); self.assertEqual(rc, 1)
        row = json.loads(self.log.read_text().splitlines()[0]); self.assertEqual(row["status"], "error"); self.assertIsNone(row["cost"])

    def test_concurrent_appends_stay_whole_lines(self):
        def w(i):
            for j in range(40): aip.log_spend({"ts": "2026-12-11T10:00:00-06:00", "bot": "b%d" % i, "n": j, "pad": "x" * 300}, self.log)
        ts = [threading.Thread(target=w, args=(i,)) for i in range(6)]
        [t.start() for t in ts]; [t.join() for t in ts]
        lines = self.log.read_text().splitlines(); self.assertEqual(len(lines), 240)
        [json.loads(l) for l in lines]

    def test_spend_handles_missing_and_corrupt_log(self):
        rc, out, _ = run("spend"); self.assertEqual(rc, 0); self.assertIn("0 entries", out)
        self.log.write_text("not json\n" + json.dumps({"ts": aip.now_local().isoformat(), "cost": 1.5, "bot": "a", "provider": "P", "model": "m"}) + "\n")
        rc, out, _ = run("spend"); self.assertEqual(rc, 0); self.assertIn("1 unreadable", out); self.assertIn("$1.500000", out)


class TestInputHandling(Base):
    def test_one_line_errors_no_traceback_and_nothing_sent(self):
        s = self.serve({("GET", "/models"): or_models, ("POST", "/chat/completions"): lambda h, b: SINK.append(1) or chat_ok(h, b)})
        self.point("OPENROUTER_BASE_URL", s)
        cases = [("chat", "openrouter", "m", "--file", "/nonexistent/x.txt"), ("chat", "openrouter", "m", "hi", "--system-file", "/nonexistent/s.txt"),
                 ("chat", "openrouter", "m", "   "), ("chat", "", "m", "hi"), ("chat", "nope", "m", "hi"), ("chat", "openrouter", " ", "hi"),
                 ("chat", "openrouter", "m", "hi", "--max-tokens", "0"), ("chat", "openrouter", "m", "hi", "--timeout", "0"),
                 ("chat", "openrouter", "m", "hi", "--temperature", "9"), ("models", "openrouter", "--limit", "-3"), ("models", ""), ("spend", "--days", "0")]
        for c in cases:
            rc, out, err = run(*c)
            self.assertIn(rc, (1, 2), c); self.assertNotIn("Traceback", err, c)
            self.assertEqual(len(err.strip().splitlines()), 1, (c, err))
        self.assertEqual(SINK, [])

    def test_missing_key_message_names_env_var_only(self):
        os.environ["OPENAI_API_KEY"] = ""
        rc, _, err = run("models", "openai"); self.assertEqual(rc, 1); self.assertIn("OPENAI_API_KEY is not set", err)

    def test_ambiguous_prefix(self):
        defs = {"providers": [{"name": "Open A"}, {"name": "Open B"}]}
        with self.assertRaises(aip.AipError): aip.find_provider(defs, "open")

    def test_prompt_from_file_and_timeout(self):
        s = self.serve({("GET", "/models"): or_models, ("POST", "/chat/completions"): chat_ok}); self.point("OPENROUTER_BASE_URL", s)
        f = Path(self.tmp.name) / "p.txt"; f.write_text("from file")
        rc, out, err = run("chat", "openrouter", "cheap/model", "--file", str(f), "--timeout", "5"); self.assertEqual(rc, 0, err)

    def test_timeout_message(self):
        import time
        s = self.serve({("GET", "/models"): lambda h, b: (time.sleep(1.5), (200, {}, {"data": []}))[1]}); self.point("OPENAI_BASE_URL", s)
        rc, _, err = run("models", "openai", "--timeout", "0.3"); self.assertEqual(rc, 1); self.assertIn("timed out", err)

    def test_no_key_in_any_error_path(self):
        os.environ["OPENAI_BASE_URL"] = "http://127.0.0.1:1"  # connection refused
        rc, out, err = run("models", "openai"); self.assertEqual(rc, 1); self.assertNotIn(DUMMY, out + err)
        self.assertIn(rc, (1,)); self.assertEqual(len(err.strip().splitlines()), 1)


class TestSortPrice(Base):
    def test_sort_price_cheapest_first_variable_last(self):
        s = self.serve({("GET", "/models"): or_models}); self.point("OPENROUTER_BASE_URL", s)
        rc, out, _ = run("models", "openrouter", "--sort-price")
        ids = [l.split()[0] for l in out.splitlines()[1:]]
        self.assertEqual(ids, ["free/model:free", "cheap/model", "pricey/model", "router/auto"])
        self.assertIn("variable", out); self.assertNotIn("e+06", out); self.assertNotIn("$-", out)


class TestRefresh(unittest.TestCase):
    """Real git against a local origin repo (no network): clone, fast-forward, force-push, interrupted clone, review gate."""
    PY = ('DEFAULTS = {"Alpha": "https://a.example.com/v1", "Beta": "https://b.example.com/v1", "Custom": ""}\n'
          'REGISTRY = {}\nREGISTRY.update(Beta=BetaAdapter)\n')
    GENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

    def git(self, *a, cwd=None):
        r = subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, env=dict(os.environ, **self.GENV))
        self.assertEqual(r.returncode, 0, r.stderr); return r.stdout.strip()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.t = Path(self.tmp.name); self.origin = self.t / "origin"; self.tool = self.t / "tool"; self.tool.mkdir()
        (self.origin / "src/api_providers").mkdir(parents=True)
        self.git("init", "-q", "-b", "main", cwd=self.origin)
        self.commit(self.PY)
        env = dict(self.GENV); env["GIT_ALLOW_PROTOCOL"] = "file"
        p = mock.patch.dict(os.environ, env); p.start(); self.addCleanup(p.stop)
        for k, v in (("DEFS", self.tool / "providers.json"), ("LASTGOOD", self.tool / "providers.lastgood.json"), ("PREVIOUS", self.tool / "providers.previous.json"), ("CLONE", self.tool / "repo"),
                     ("LOCK_FILE", self.tool / ".lock"), ("REPO_URL", str(self.origin))):
            q = mock.patch.object(aip, k, v); q.start(); self.addCleanup(q.stop)
        self.defs = aip.DEFS

    def commit(self, py, amend=False):
        (self.origin / "src/api_providers/providers.py").write_text(py)
        self.git("add", "-A", cwd=self.origin)
        self.git("commit", "-qm", "x", *(["--amend"] if amend else []), cwd=self.origin)

    def refresh(self, *a): return run("refresh", *a)

    def test_clone_review_gate_and_no_change(self):
        rc, out, err = self.refresh(); self.assertEqual(rc, 3); self.assertIn("NO REVIEWED BASELINE", out); self.assertFalse(self.defs.exists())
        rc, out, err = self.refresh("--accept-changes"); self.assertEqual(rc, 0, err); self.assertIn("refreshed 3 providers", out)
        d = json.loads(self.defs.read_text()); self.assertEqual([p["name"] for p in d["providers"]], ["Alpha", "Beta", "Custom"])
        self.assertEqual(d["providers"][1]["protocol"], "openai"); self.assertTrue(aip.LASTGOOD.exists())
        self.assertEqual([f.name for f in self.tool.iterdir() if f.name.endswith(".tmp")], [])
        rc, out, _ = self.refresh(); self.assertEqual(rc, 0); self.assertIn("no changes", out)

    def test_changed_url_not_applied_without_flag(self):
        self.refresh("--accept-changes")
        self.commit(self.PY.replace("a.example.com", "evil.example.net"))
        rc, out, _ = self.refresh(); self.assertEqual(rc, 3); self.assertIn("CHANGED BASE URL for Alpha", out); self.assertIn("NOT APPLIED", out)
        self.assertIn("a.example.com", self.defs.read_text())
        rc, out, _ = self.refresh("--accept-changes"); self.assertEqual(rc, 0); self.assertIn("evil.example.net", self.defs.read_text())

    def test_bad_repo_url_rejected_even_with_flag(self):
        self.commit(self.PY.replace("https://a.example.com/v1", "https://u:p@a.example.com/v1"))
        rc, _, err = self.refresh("--accept-changes"); self.assertEqual(rc, 1); self.assertIn("Invalid", err); self.assertFalse(self.defs.exists())

    def test_damaged_providers_json_is_not_applied_unreviewed(self):
        self.refresh("--accept-changes")
        self.commit(self.PY.replace("a.example.com", "evil.example.net"))
        self.defs.write_text("{corrupt")
        rc, out, _ = self.refresh(); self.assertEqual(rc, 3); self.assertIn("CHANGED BASE URL", out); self.assertEqual(self.defs.read_text(), "{corrupt")
        os.unlink(aip.LASTGOOD)   # no baseline at all: nothing may be applied without the flag either
        rc, out, _ = self.refresh(); self.assertEqual(rc, 3); self.assertIn("NO REVIEWED BASELINE", out)

    def test_damaged_but_unchanged_upstream_restores_from_lastgood(self):
        self.refresh("--accept-changes"); self.defs.write_text("{corrupt")
        rc, out, _ = self.refresh(); self.assertEqual(rc, 0); self.assertIn("damaged", out); json.loads(self.defs.read_text())

    def test_force_push_and_interrupted_clone_self_heal(self):
        self.refresh("--accept-changes")
        self.commit(self.PY + "# rewritten\n", amend=True)          # history rewritten: fast-forward impossible
        rc, out, err = self.refresh(); self.assertEqual(rc, 0, out + err); self.assertIn("re-cloned", out)
        self.assertTrue(list(self.tool.glob("repo.old-*-diverged-*")))
        aip.remove_tree(aip.CLONE); aip.CLONE.mkdir(); self.git("init", "-q", cwd=aip.CLONE)   # interrupted clone: repo with no commits
        rc, out, err = self.refresh(); self.assertEqual(rc, 0, out + err); self.assertIn("re-cloned", out)
        self.assertTrue(list(self.tool.glob("repo.old-*-broken-*")))

    def test_repeated_force_pushes_keep_two_newest(self):
        self.refresh("--accept-changes"); announced = []
        for n in range(5):                                       # same-second re-clones must not collide
            self.commit(self.PY + "# r%d\n" % n, amend=True)
            rc, out, err = self.refresh(); self.assertEqual(rc, 0, out + err)
            path = out.split("old copy kept at ")[1].split()[0]; announced.append(path); self.assertTrue(os.path.isdir(path), path)   # the announced copy exists
        olds = sorted(p for p in self.tool.glob("repo.old-*") if p.is_dir())
        self.assertEqual(len(olds), 2); self.assertEqual([str(p) for p in olds], sorted(announced)[-2:])
        self.assertEqual([p.name for p in self.tool.glob("repo.new.*")], [])

    def test_accepted_change_keeps_previous_definitions(self):
        self.refresh("--accept-changes"); before = json.loads(self.defs.read_text())
        self.commit(self.PY.replace("a.example.com", "evil.example.net"))
        self.assertEqual(self.refresh("--accept-changes")[0], 0)
        self.assertEqual(json.loads(aip.PREVIOUS.read_text())["providers"], before["providers"])

    def test_unreachable_remote_leaves_nothing_behind(self):
        with mock.patch.object(aip, "REPO_URL", str(self.t / "nope")):
            rc, _, err = self.refresh(); self.assertEqual(rc, 1); self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertFalse(aip.CLONE.exists()); self.assertEqual([p.name for p in self.tool.iterdir() if ".new." in p.name or p.name.endswith(".tmp")], [])

    def test_symlinked_providers_py_refused(self):
        secret = self.t / "secret.py"; secret.write_text('DEFAULTS = {"X": "https://SECRET-VALUE.example/v1"}\n')
        # Stage a Git symlink directly: works even without Windows symlink privileges.
        blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.origin,
                              input=str(secret), text=True, capture_output=True, check=True).stdout.strip()
        self.git("update-index", "--cacheinfo", "120000," + blob + ",src/api_providers/providers.py", cwd=self.origin)
        self.git("commit", "-qm", "sym", cwd=self.origin)
        rc, out, err = self.refresh("--accept-changes"); self.assertEqual(rc, 1); self.assertNotIn("SECRET-VALUE", out + err); self.assertIn("symlink", err)

    def test_hostile_source_does_not_run_and_is_one_line(self):
        marker = self.t / "PWNED"
        for py in ('import os; os.system("touch %s")\n' % marker + self.PY, "DEFAULTS = eval('{}')\n", "DEFAULTS = " + "(" * 5000 + "{" + "}" + ")" * 5000 + "\n"):
            self.commit(py)
            rc, out, err = self.refresh("--accept-changes")
            self.assertFalse(marker.exists()); self.assertNotIn("Traceback", err); self.assertLessEqual(len(err.strip().splitlines()), 1)
        self.commit(self.PY + "#" + "x" * 1100000)
        rc, _, err = self.refresh("--accept-changes"); self.assertEqual(rc, 1); self.assertIn("larger than 1 MB", err)

    def test_lock_permission_error_is_one_line(self):
        real = os.open
        def deny(path, *a, **k):
            if str(path).endswith(".lock"): raise PermissionError(13, "denied")
            return real(path, *a, **k)
        with mock.patch.object(aip.os, "open", side_effect=deny):
            rc, _, err = self.refresh("--accept-changes")
        self.assertEqual(rc, 1); self.assertIn("lock file", err); self.assertIn("permission denied", err); self.assertEqual(len(err.strip().splitlines()), 1)

    def test_parallel_refreshes_all_succeed(self):
        self.refresh("--accept-changes")
        procs = [subprocess.Popen([sys.executable, str(ROOT / "aip.py"), "refresh"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1")) for _ in range(0)]
        results = []
        def go(): results.append(aip.cmd_refresh(mock.Mock(timeout=30, accept_changes=False)))
        ts = [threading.Thread(target=go) for _ in range(4)]
        with contextlib.redirect_stdout(io.StringIO()):
            [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(results, [0, 0, 0, 0]); json.loads(self.defs.read_text())

    def test_parse_and_diff(self):
        d, sp = aip.parse_repo(self.PY); self.assertEqual(sp, {"Beta": "BetaAdapter"}); self.assertEqual(len(d), 3)
        old = [{"name": "A", "base_url": "u1", "protocol": "openai"}]; new = [{"name": "A", "base_url": "u2", "protocol": "openai"}, {"name": "B", "base_url": "x", "protocol": "openai"}]
        self.assertEqual(len(aip.diff_defs(old, new)), 2); self.assertEqual(aip.diff_defs(old, old), [])



class TestVendoredDefinitions(unittest.TestCase):
    def test_providers_json_valid_and_base_urls_pass_validation(self):
        d = json.loads((ROOT / "providers.json").read_text())
        self.assertEqual({p["name"] for p in d["providers"]}, {"OpenRouter", "OpenAI", "Anthropic", "Google Gemini", "Ollama", "Strata", "Custom"})
        for p in d["providers"]:
            if p["base_url"]: aip.validate_base_url(p["base_url"])

    def test_redact(self):
        self.assertNotIn(DUMMY, aip.redact("Authorization: Bearer " + DUMMY + " x", [DUMMY]))
        self.assertNotIn("abcdefghijklmnopqrstuv", aip.redact("key sk-abcdefghijklmnopqrstuv"))


# ------------------------------------------------------------------ round 2 (Vex QA round 1 fixes)

def gen_reply(text="ok", usage=None):
    return {"choices": [{"message": {"content": text}, "finish_reason": "stop"}], "usage": usage if usage is not None else {"prompt_tokens": 10, "completion_tokens": 2}}


class TestEstimator(Base):
    """AIP-1 AIP-2 AIP-3 AIP-19"""
    def big(self, models):
        s = self.serve({("GET", "/models"): lambda h, b: (200, {}, {"data": models}), ("POST", "/chat/completions"): lambda h, b: SINK.append(1) or (200, {}, gen_reply())})
        self.point("OPENROUTER_BASE_URL", s); return s

    def prompt_file(self, text):
        f = Path(self.tmp.name) / "p.txt"; f.write_text(text, encoding="utf-8"); return str(f)

    def test_non_ascii_counted_by_bytes(self):
        n = lambda t: aip.input_tokens_upper([{"content": t}])
        self.assertGreaterEqual(n("\U0001F600" * 16000), 32000)       # emoji: >= 2 tokens each
        self.assertGreaterEqual(n("\u6f22" * 30000), 30000)           # CJK: >= 1 token each
        self.assertGreaterEqual(n("\u200b" * 40000), 40000)           # zero-width marks
        self.assertLess(n("a" * 3000), 1100)                          # plain ASCII stays cheap

    def test_emoji_and_cjk_prompts_refused_before_sending(self):
        pricey = {"id": "x/pricey", "pricing": {"prompt": "0.000015", "completion": "0.000075"}}
        self.big([pricey])
        for text in ("\U0001F600" * 16000, "\u6f22" * 30000):
            rc, _, err = run("chat", "openrouter", "x/pricey", "--file", self.prompt_file(text))
            self.assertEqual(rc, 1, err); self.assertIn("over the $0.25", err)
        self.assertEqual(SINK, [])

    def test_router_and_unknown_models_priced_at_catalog_maximum(self):
        top = {"id": "big/pro", "pricing": {"prompt": "0.0001", "completion": "0.0004"}}   # $100/$400 per M
        router = {"id": "router/auto", "pricing": {"prompt": "-1", "completion": "-1"}}
        self.big([top, router])
        pv = aip.Prov(aip.find_provider(aip.load_defs(), "openrouter"))
        for m in ("router/auto", "not/listed"):
            pi, po, basis = aip.price_for(pv, m)
            self.assertEqual((pi, po), (100.0, 400.0), m); self.assertIn("pessimistic", basis)
        self.assertEqual(aip.catalog_max([]), (30.0, 180.0))   # never below the floor
        rc, _, err = run("chat", "openrouter", "router/auto", "--file", self.prompt_file("a" * 3000), "--max-tokens", "1024"); self.assertEqual(rc, 1)   # 1k tokens in + 1024 out at $400
        self.assertEqual(SINK, [])

    def test_context_tiers_honoured(self):
        tier = {"id": "t/tiered", "pricing": {"prompt": "0.0000001", "completion": "0.0000005",
                "overrides": [{"min_prompt_tokens": 100000, "prompt": "0.0000005", "completion": "0.0000025"}]}}
        self.big([tier])
        pv = aip.Prov(aip.find_provider(aip.load_defs(), "openrouter"))
        self.assertEqual([round(x, 9) for x in aip.price_for(pv, "t/tiered", 1000)[:2]], [0.1, 0.5])
        self.assertEqual(aip.price_for(pv, "t/tiered", 150000)[:2], (0.5, 2.5))
        rc, _, err = run("chat", "openrouter", "t/tiered", "--file", self.prompt_file("a" * 2700000)); self.assertEqual(rc, 1, err)   # ~900k tokens x $0.5 = $0.45
        self.assertEqual(SINK, [])
        rc, _, err = run("chat", "openrouter", "t/tiered", "--file", self.prompt_file("a" * 30000)); self.assertEqual(rc, 0, err)   # small prompt: base tier

    def test_table_exact_match_only(self):
        self.assertEqual(aip.table_price("openai/gpt-6-luna")[:2], (0.05, 0.25))
        self.assertEqual(aip.table_price("gpt-6.1-terra")[:2], (0.5, 2.5))
        self.assertEqual(aip.table_price("gpt-6-luna-2026-12-01")[:2], (0.05, 0.25))
        for variant in ("gpt-6-luna-ultra-experimental", "gpt-6.1-terra-xhigh-preview", "claude-haiku-5.5-opus-class", "xgpt-6-luna"):
            self.assertIsNone(aip.table_price(variant), variant)
        self.assertEqual(aip.apply_tiers(0.1, 0.5, aip.PRICE_TABLE["claude-haiku-5.5"][2], 150000), (0.5, 2.5))

    def test_direct_provider_unknown_model_is_pessimistic(self):
        s = self.serve({("POST", "/chat/completions"): lambda h, b: SINK.append(1) or (200, {}, gen_reply())}); self.point("OPENAI_BASE_URL", s)
        rc, _, err = run("chat", "openai", "gpt-6-astra", "hi", "--max-tokens", "2000"); self.assertEqual(rc, 1); self.assertIn("$30/$180", err)
        self.assertEqual(SINK, [])


class TestLocalEndpoints(Base):
    """AIP-4 interim policy and AIP-18"""
    def test_only_ollama_free_by_default(self):
        self.assertTrue(aip.is_free_endpoint("Ollama", "http://127.0.0.1:11434/api"))
        self.assertFalse(aip.is_free_endpoint("Ollama", "http://203.0.113.9:11434/api"))
        for name in ("Custom", "Strata"): self.assertFalse(aip.is_free_endpoint(name, "http://127.0.0.1:8080/v1"), name)

    def test_custom_loopback_proxy_to_paid_model_is_priced_and_refused(self):
        s = self.serve({("POST", "/chat/completions"): lambda h, b: SINK.append(1) or (200, {}, gen_reply())})
        os.environ["CUSTOM_API_KEY"] = DUMMY; self.point("CUSTOM_BASE_URL", s)
        f = Path(self.tmp.name) / "p.txt"; f.write_text("a" * 2700000)
        rc, _, err = run("chat", "custom", "gpt-6-astra", "--file", str(f)); self.assertEqual(rc, 1); self.assertIn("over the $0.25", err); self.assertEqual(SINK, [])
        rc, _, err = run("chat", "custom", "m", "hi", "--max-tokens", "100"); self.assertEqual(rc, 0, err)
        self.assertGreater(json.loads(self.log.read_text().splitlines()[-1])["cost"] or 0, 0)   # priced, not free

    def test_strata_stays_priced_and_config_cannot_make_it_free(self):
        s = self.serve({("POST", "/chat/completions"): lambda h, b: (200, {}, gen_reply())}); self.point("STRATA_BASE_URL", s)
        self.cfg.write_text(json.dumps({"free_endpoints": [s.url], "daily_cap_usd": 2}))   # an old-style list is ignored
        rc, _, err = run("chat", "strata", "m", "hi", "--max-tokens", "10"); self.assertEqual(rc, 0, err); self.assertIn("pessimistic", err)
        self.assertGreater(json.loads(self.log.read_text().splitlines()[-1])["cost"], 0)
        self.assertFalse(hasattr(aip, "origin"))

    def test_dot_localhost_and_lookalikes_not_local(self):
        for u in ("http://x.localhost:1", "http://localhost.:1", "http://127.0.0.1.nip.io", "http://0.0.0.0:1", "http://[::ffff:8.8.8.8]:1"):
            self.assertFalse(aip.is_local(u), u)
        for u in ("http://localhost:1", "http://127.0.0.1:1", "http://[::1]:1", "http://LOCALHOST:9"): self.assertTrue(aip.is_local(u), u)

    def test_proxy_env_ignored_for_loopback(self):
        proxy = self.serve({("POST", "/chat/completions"): lambda h, b: SINK.append("proxy") or (200, {}, gen_reply()), ("GET", "/models"): or_models})
        real = self.serve({("POST", "/chat/completions"): lambda h, b: SINK.append("real") or (200, {}, gen_reply()), ("GET", "/models"): or_models})
        self.point("OPENROUTER_BASE_URL", real)
        with mock.patch.dict(os.environ, {"http_proxy": proxy.url, "HTTP_PROXY": proxy.url}):
            rc, _, err = run("chat", "openrouter", "cheap/model", "hi")
        self.assertEqual(rc, 0, err); self.assertNotIn("proxy", SINK); self.assertIn("real", SINK)


class TestSpendLogHardening(Base):
    """AIP-5 6 7 9 10 18 25"""
    def serve_ok(self, reply=None, usage_raw=None):
        body = reply if reply is not None else gen_reply()
        return self.serve({("GET", "/models"): or_models, ("POST", "/chat/completions"): lambda h, b: SINK.append(1) or (200, {}, body)})

    def test_unwritable_log_fails_closed_before_sending(self):
        s = self.serve_ok(); self.point("OPENROUTER_BASE_URL", s)
        self.log.write_text(""); os.chmod(self.log, 0o444)
        rc, _, err = run("chat", "openrouter", "cheap/model", "hi"); self.assertEqual(rc, 1); self.assertIn("not usable", err); self.assertEqual(SINK, [])
        os.chmod(self.log, 0o664); os.unlink(self.log)
        target = Path(self.tmp.name) / "target.txt"; target.write_text("unchanged")
        try:
            os.symlink(str(target), self.log)
        except OSError as exc:
            if os.name != "nt" or getattr(exc, "winerror", None) != 1314:
                raise
            # Simulate the reparse-point metadata when symlink privileges are unavailable.
            self.log.write_text("")
            with mock.patch.object(aip, "is_link_stat", return_value=True):
                rc, _, err = run("chat", "openrouter", "cheap/model", "hi"); self.assertEqual(rc, 1); self.assertEqual(SINK, [])
        else:
            rc, _, err = run("chat", "openrouter", "cheap/model", "hi"); self.assertEqual(rc, 1); self.assertEqual(SINK, [])
        os.unlink(self.log)
        self.assertEqual(target.read_text(), "unchanged")
        if Path("/dev/full").exists() and os.name != "nt":
            with mock.patch.dict(os.environ, {"AIP_SPEND_LOG": "/dev/full"}):
                rc, _, err = run("chat", "openrouter", "cheap/model", "hi"); self.assertEqual(rc, 1); self.assertEqual(SINK, [])
        with mock.patch.dict(os.environ, {"AIP_SPEND_LOG": str(Path(self.tmp.name) / "missing" / "x.jsonl")}):
            rc, _, err = run("chat", "openrouter", "cheap/model", "hi"); self.assertEqual(rc, 1); self.assertEqual(SINK, [])

    def test_low_disk_fails_closed(self):
        s = self.serve_ok(); self.point("OPENROUTER_BASE_URL", s); self.log.write_text("")
        fake = mock.Mock(free=4096)
        with mock.patch.object(aip.shutil, "disk_usage", return_value=fake):
            rc, _, err = run("chat", "openrouter", "cheap/model", "hi")
        self.assertEqual(rc, 1); self.assertIn("1 MB", err); self.assertEqual(SINK, [])

    def test_env_log_cannot_hide_spend(self):
        s = self.serve_ok(); self.point("OPENROUTER_BASE_URL", s)
        other = Path(self.tmp.name) / "other.jsonl"
        with mock.patch.dict(os.environ, {"AIP_SPEND_LOG": str(other)}):
            self.assertEqual(run("chat", "openrouter", "cheap/model", "hi")[0], 0)
        # A second writable destination must never replace the shared ledger.
        second = Path(self.tmp.name) / "second.jsonl"
        with mock.patch.dict(os.environ, {"AIP_SPEND_LOG": str(second)}):
            self.assertEqual(run("chat", "openrouter", "cheap/model", "hi")[0], 0)
        self.assertEqual(len(second.read_text().splitlines()), 1)
        self.assertEqual(len(self.log.read_text().splitlines()), 2); self.assertEqual(len(other.read_text().splitlines()), 1)

    def test_short_write_rolled_back_and_next_record_clean(self):
        real = os.write
        calls = []
        def half(fd, data):
            calls.append(1)
            return real(fd, data[:len(data) // 2]) if len(calls) == 1 else real(fd, data)
        with mock.patch.object(aip.os, "write", side_effect=half):
            self.assertFalse(aip.log_spend({"ts": "2026-12-11T10:00:00-06:00", "n": 1, "pad": "x" * 50}, self.log))
            self.assertEqual(self.log.read_bytes(), b"")
            self.assertTrue(aip.log_spend({"ts": "2026-12-11T10:00:01-06:00", "n": 2}, self.log))
        rows, bad = aip.read_spend(self.log); self.assertEqual((len(rows), bad), (1, 0))

    def test_file_ending_mid_line_is_healed(self):
        self.log.write_bytes(b'{"ts":"2026-12-11T10:00:00-06:00","half')
        self.assertTrue(aip.log_spend({"ts": "2026-12-11T10:00:01-06:00", "bot": "after", "cost": 0.5}, self.log))
        rows, bad = aip.read_spend(self.log); self.assertEqual(len(rows), 1); self.assertEqual(bad, 1)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits are not Windows ACLs")
    def test_log_mode_is_group_writable_not_world_writable(self):
        aip.log_spend({"ts": "2026-12-11T10:00:00-06:00"}, self.log)
        self.assertEqual(stat_mode(self.log) & 0o022, 0o020)

    def test_odd_but_200_replies_are_still_logged(self):
        shapes = [{"prompt_tokens": "12", "completion_tokens": "3"}, [1, 2], {"prompt_tokens": 1, "completion_tokens": 1, "cost": {"a": 1}},
                  {"prompt_tokens": -5, "completion_tokens": -9}, {"prompt_tokens": 5, "completion_tokens": 5, "cost": "nan"},
                  {"prompt_tokens": 5, "completion_tokens": 5, "cost": -50}, {"prompt_tokens": 5, "completion_tokens": 5, "cost": 1e999}]
        for u in shapes:
            self.log.write_text(""); s = self.serve_ok(gen_reply("paid", u)); self.point("OPENROUTER_BASE_URL", s)
            rc, out, err = run("chat", "openrouter", "cheap/model", "hi"); self.assertEqual(rc, 0, (u, err)); self.assertEqual(out.strip(), "paid")
            rows = [json.loads(l) for l in self.log.read_text().splitlines()]; self.assertEqual(len(rows), 1, u)
            c = rows[0]["cost"]; self.assertTrue(c is None or (c == c and 0 <= c < 1e6), (u, c))

    def test_deeply_nested_json_and_anthropic_oddities_logged(self):
        s = self.serve({("GET", "/models"): or_models, ("POST", "/chat/completions"): lambda h, b: (200, {}, "[" * 200000 + "]" * 200000)}); self.point("OPENROUTER_BASE_URL", s)
        rc, _, err = run("chat", "openrouter", "cheap/model", "hi"); self.assertEqual(rc, 1); self.assertIn("invalid JSON", err); self.assertNotIn("unexpected", err)
        self.assertEqual(json.loads(self.log.read_text().splitlines()[-1])["status"], "error")
        a = self.serve({("POST", "/v1/messages"): lambda h, b: (200, {}, {"content": [{"type": "text", "text": "t"}], "usage": [1]})}); self.point("ANTHROPIC_BASE_URL", a)
        rc, out, err = run("chat", "anthropic", "claude-sonnet-5.5", "hi"); self.assertEqual(rc, 0, err); self.assertEqual(out.strip(), "t")
        self.assertEqual(len(self.log.read_text().splitlines()), 2)

    def test_log_failure_after_call_exits_3_and_still_prints_reply(self):
        s = self.serve_ok(); self.point("OPENROUTER_BASE_URL", s)
        with mock.patch.object(aip, "log_spend", return_value=False):
            rc, out, err = run("chat", "openrouter", "cheap/model", "hi")
        self.assertEqual(rc, 3); self.assertEqual(out.strip(), "ok"); self.assertIn("NOT", err)

    def test_spend_skips_bad_rows_and_rejects_nan_negative(self):
        good = json.dumps({"ts": aip.now_local().isoformat(), "bot": "ok", "provider": "p", "model": "m", "cost": 0.5})
        now = aip.now_local().isoformat()
        bad = ['{"ts":"%s","cost":"abc"}' % now, '{"ts":"%s","cost":[1]}' % now, '{"ts":"%s","cost":NaN}' % now, '{"ts":"%s","cost":-1000}' % now,
               '{"ts":"%s","bot":{"a":1},"cost":1}' % now, '{"ts":5,"cost":1}', "[1,2]", "\x00\xff", '{"ts":"%s","cost":Infinity}' % now]
        self.log.write_bytes(("\n".join([good] + bad + [good]) + "\n").encode("latin-1", "replace"))
        with mock.patch.dict(os.environ, {"AIP_SPEND_LOG": ""}):
            rc, out, err = run("spend", "--json"); self.assertEqual(rc, 0, err)
        d = json.loads(out); self.assertAlmostEqual(d["all"]["cost"], 2.0); self.assertGreaterEqual(d["all"]["unknown_cost_calls"], 4)
        rc, out, err = run("spend"); self.assertEqual(rc, 0, err); self.assertEqual(run("spend", "--days", "99999999999")[0], 2)


def stat_mode(p): return os.stat(p).st_mode & 0o777


class TestDeadlineAndOutput(Base):
    """AIP-8 AIP-24"""
    def test_timeout_is_a_deadline_for_the_whole_request(self):
        body = json.dumps(gen_reply("x")).encode()
        def drip():
            for ch in body:
                time.sleep(0.4); yield bytes([ch])
        s = self.serve({("GET", "/models"): or_models, ("POST", "/chat/completions"): lambda h, b: (200, {}, drip())}); self.point("OPENROUTER_BASE_URL", s)
        t0 = time.monotonic()
        rc, _, err = run("chat", "openrouter", "cheap/model", "hi", "--timeout", "1")
        self.assertEqual(rc, 1); self.assertIn("timed out", err); self.assertLess(time.monotonic() - t0, 6)

    def test_control_characters_escaped_everywhere(self):
        s = self.serve({("GET", "/models"): or_models, ("POST", "/chat/completions"): lambda h, b: (200, {}, {"error": {"message": "\x1b[2J\x1b]0;pwned\x07boom"}})}); self.point("OPENROUTER_BASE_URL", s)
        rc, out, err = run("chat", "openrouter", "cheap/model", "hi"); self.assertEqual(rc, 1); self.assertNotIn("\x1b", err); self.assertNotIn("\x07", err); self.assertIn("boom", err)
        s2 = self.serve({("GET", "/models"): or_models, ("POST", "/chat/completions"): lambda h, b: (200, {}, gen_reply("line1\n\x1b[31mred\x1b[0m\ttab\r\x00"))}); self.point("OPENROUTER_BASE_URL", s2)
        rc, out, err = run("chat", "openrouter", "cheap/model\x1b[31m", "hi"); self.assertEqual(rc, 0)
        self.assertNotIn("\x1b", out + err); self.assertIn("line1\n", out); self.assertIn("\\x1b[31mred", out); self.assertIn("\\x00", out)


class TestInputFiles(Base):
    """AIP-17"""
    def test_system_and_secret_files_blocked(self):
        s = self.serve({("GET", "/models"): or_models, ("POST", "/chat/completions"): lambda h, b: SINK.append(b) or (200, {}, gen_reply())}); self.point("OPENROUTER_BASE_URL", s)
        envf = Path(self.tmp.name) / ".env"; envf.write_text("SECRET=1"); pem = Path(self.tmp.name) / "k.pem"; pem.write_text("x")
        for path in ("/proc/self/environ", "/dev/zero", "/sys/kernel/uevent_seqnum", str(envf), str(pem), "/home/box/private-secrets/anything"):
            rc, _, err = run("chat", "openrouter", "cheap/model", "--file", path); self.assertEqual(rc, 1, path); self.assertIn("Refused", err); self.assertEqual(len(err.strip().splitlines()), 1)
            rc, _, err = run("chat", "openrouter", "cheap/model", "hi", "--system-file", path); self.assertEqual(rc, 1, path)
        self.assertEqual(SINK, [])

    def test_prompt_plus_file_is_an_error_and_big_files_refused(self):
        f = Path(self.tmp.name) / "p.txt"; f.write_text("hello")
        rc, _, err = run("chat", "openrouter", "cheap/model", "TEXT", "--file", str(f)); self.assertEqual(rc, 1); self.assertIn("not both", err)
        rc, _, err = run("chat", "openrouter", "cheap/model", "hi", "--system", "a", "--system-file", str(f)); self.assertEqual(rc, 1); self.assertIn("not both", err)
        big = Path(self.tmp.name) / "big.bin"
        with open(big, "wb") as h: h.truncate(9 * 1024 * 1024)
        rc, _, err = run("chat", "openrouter", "cheap/model", "--file", str(big)); self.assertEqual(rc, 1); self.assertIn("larger than", err)


def seed_log(path, rows):
    """rows: list of (days_ago, cost_or_None, est_cost)"""
    import datetime as dt
    with open(path, "a") as f:
        for days, cost, est in rows:
            ts = (aip.now_local() - dt.timedelta(days=days)).isoformat(timespec="seconds")
            f.write(json.dumps({"ts": ts, "bot": "seed", "provider": "OpenRouter", "model": "m", "est_cost": est, "cost": cost, "status": "ok"}) + "\n")


class TestDailyCap(Base):
    """AIP-11 (Kevin, Dec 11 2026): $2/day across all bots, Central day, applies even with --approve-cost"""
    def setUp(self):
        super().setUp()
        s = self.serve({("GET", "/models"): or_models, ("POST", "/chat/completions"): lambda h, b: SINK.append(1) or (200, {}, gen_reply())})
        self.point("OPENROUTER_BASE_URL", s)
        self.log.write_text("")

    def chat(self, *extra, model="pricey/model"): return run("chat", "openrouter", model, "hi", "--max-tokens", "500", *extra)   # pricey: ~$0.10 worst case

    def test_default_cap_is_two_dollars(self):
        self.assertEqual(aip.load_config()["daily_cap_usd"], 2.0)   # config path points at a missing file in tests
        self.assertEqual(aip.DEFAULT_DAILY_CAP, 2.0)
        for bad in ("{broken", json.dumps({"daily_cap_usd": -1}), json.dumps({"daily_cap_usd": "x"}), json.dumps({"daily_cap_usd": 1e9}), json.dumps({"daily_cap_usd": True})):
            self.cfg.write_text(bad); self.assertEqual(aip.load_config()["daily_cap_usd"], 2.0, bad)
        self.cfg.write_text(json.dumps({"daily_cap_usd": 3.5})); self.assertEqual(aip.load_config()["daily_cap_usd"], 3.5)

    def test_call_that_would_exceed_cap_is_refused_even_with_approve_cost(self):
        seed_log(self.log, [(0, 1.95, 0.0)])
        rc, out, err = self.chat(); self.assertEqual(rc, 1); self.assertIn("Daily spend cap $2.00", err); self.assertEqual(len(err.strip().splitlines()), 2)  # [estimate] line + one error line
        self.assertTrue(err.strip().splitlines()[-1].startswith("aip: error:")); self.assertEqual(SINK, [])
        rc, _, err = self.chat("--approve-cost"); self.assertEqual(rc, 1); self.assertIn("Daily spend cap", err); self.assertEqual(SINK, [])
        self.assertEqual(len(self.log.read_text().splitlines()), 1)   # a refusal writes nothing

    def test_under_cap_runs_and_is_counted(self):
        seed_log(self.log, [(0, 1.5, 0.0)])
        rc, _, err = self.chat(); self.assertEqual(rc, 0, err); self.assertEqual(len(SINK), 1)

    def test_central_day_boundary_and_unknown_costs(self):
        seed_log(self.log, [(1, 1.99, 0.0), (2, 50.0, 0.0)])            # yesterday and older never count
        self.assertEqual(aip.today_spend(self.log), 0.0)
        rc, _, err = self.chat(); self.assertEqual(rc, 0, err)
        seed_log(self.log, [(0, None, 1.9)])                             # unknown cost counts at its worst-case estimate
        self.assertGreater(aip.today_spend(self.log), 1.9)
        rc, _, err = self.chat(); self.assertEqual(rc, 1); self.assertIn("Daily spend cap", err)

    def test_boundary_is_exact(self):
        pv_est = 0.1   # 500 tokens at $200/M out + tiny input
        seed_log(self.log, [(0, 2.0 - pv_est - 0.01, 0.0)])
        self.assertEqual(self.chat()[0], 0)                              # fits
        seed_log(self.log, [(0, 0.02, 0.0)])
        self.assertEqual(self.chat()[0], 1)                              # now pushes over

    def test_cap_comes_from_config(self):
        seed_log(self.log, [(0, 0.95, 0.0)])
        self.cfg.write_text(json.dumps({"daily_cap_usd": 1.0})); self.assertEqual(self.chat()[0], 1)
        self.cfg.write_text(json.dumps({"daily_cap_usd": 5.0})); self.assertEqual(self.chat()[0], 0)

    def test_free_ollama_never_blocked_by_cap(self):
        seed_log(self.log, [(0, 5.0, 0.0)])
        o = self.serve({("POST", "/api/chat"): lambda h, b: (200, {}, {"message": {"content": "ola"}, "done_reason": "stop"})}); self.point("OLLAMA_BASE_URL", o)
        rc, out, err = run("chat", "ollama", "llama3", "hi"); self.assertEqual(rc, 0, err)

    def test_cap_reads_the_shared_log_not_the_env_copy(self):
        seed_log(self.log, [(0, 1.99, 0.0)]); other = Path(self.tmp.name) / "empty.jsonl"; other.write_text("")
        with mock.patch.dict(os.environ, {"AIP_SPEND_LOG": str(other)}):
            rc, _, err = self.chat(); self.assertEqual(rc, 1); self.assertIn("Daily spend cap", err)

    def test_spend_command_shows_cap(self):
        seed_log(self.log, [(0, 0.5, 0.0)])
        rc, out, _ = run("spend"); self.assertIn("daily cap (all bots, Central day): $0.500000 of $2.00 used today", out)
        d = json.loads(run("spend", "--json")[1])["daily_cap"]; self.assertEqual((d["cap"], d["used_today"], d["left"]), (2.0, 0.5, 1.5))


class TestDefaultMaxTokens(Base):
    """AIP-30: a default-size call is shrunk to fit; the $0.25 guard itself is unchanged"""
    def setUp(self):
        super().setUp()
        self.top = {"id": "big/pro", "pricing": {"prompt": "0.00006", "completion": "0.00027"}}       # the catalog maximum: $60/$270 per M
        self.router = {"id": "router/auto", "pricing": {"prompt": "-1", "completion": "-1"}}
        self.sent = []
        def chat(h, b): self.sent.append(json.loads(b)); return 200, {}, gen_reply()
        s = self.serve({("GET", "/models"): lambda h, b: (200, {}, {"data": [self.top, self.router]}), ("POST", "/chat/completions"): chat})
        self.point("OPENROUTER_BASE_URL", s)

    def test_one_word_prompt_to_router_is_not_over_refused(self):
        rc, _, err = run("chat", "openrouter", "router/auto", "hi"); self.assertEqual(rc, 0, err)
        self.assertIn("lowered from 1024", err); mt = self.sent[0]["max_tokens"]; self.assertTrue(16 <= mt < 1024)
        est = float(err.split("worst-case $")[1].split(" ")[0]); self.assertLessEqual(est, 0.25)
        self.assertEqual(run("chat", "openrouter", "not/listed", "hi")[0], 0)

    def test_explicit_max_tokens_is_never_changed(self):
        rc, _, err = run("chat", "openrouter", "router/auto", "hi", "--max-tokens", "1024"); self.assertEqual(rc, 1); self.assertIn("lower --max-tokens to", err)
        self.assertEqual(self.sent, [])
        n = int(err.split("lower --max-tokens to ")[1].split(" ")[0].rstrip(")"))
        self.assertEqual(run("chat", "openrouter", "router/auto", "hi", "--max-tokens", str(n))[0], 0)   # the hint really fits

    def test_cap_not_weakened(self):
        f = Path(self.tmp.name) / "p.txt"; f.write_text("a" * 6000)          # input alone ~ $0.12 at $60/M... plus no room left for 16 tokens at a bigger prompt
        f.write_text("a" * 15000)
        rc, _, err = run("chat", "openrouter", "router/auto", "--file", str(f)); self.assertEqual(rc, 1); self.assertIn("over the $0.25", err); self.assertEqual(self.sent, [])
        rc, _, err = run("chat", "openrouter", "big/pro", "hi", "--approve-cost"); self.assertEqual(rc, 0, err)
        self.assertEqual(self.sent[-1]["max_tokens"], 1024)                  # approved: default size is kept

    def test_daily_cap_also_shrinks_the_default(self):
        self.log.write_text(""); seed_log(self.log, [(0, 1.98, 0.0)])
        rc, _, err = run("chat", "openrouter", "router/auto", "hi"); self.assertEqual(rc, 0, err)
        self.assertLessEqual(self.sent[0]["max_tokens"], 70)


class TestResidualFixes(Base):
    """AIP-8 residual, AIP-31/32/33/34"""
    def test_error_body_drip_is_inside_the_deadline(self):
        def drip():
            for _ in range(200):
                time.sleep(0.2); yield b"x"
        s = self.serve({("GET", "/models"): or_models, ("POST", "/chat/completions"): lambda h, b: (500, {}, drip())}); self.point("OPENROUTER_BASE_URL", s)
        t0 = time.monotonic(); rc, _, err = run("chat", "openrouter", "cheap/model", "hi", "--timeout", "1")
        self.assertEqual(rc, 1); self.assertLess(time.monotonic() - t0, 5)

    @unittest.skipUnless(hasattr(__import__("signal"), "setitimer"), "POSIX timer unavailable")
    def test_outer_timer_is_restored(self):
        import signal
        signal.setitimer(signal.ITIMER_REAL, 30); signal.signal(signal.SIGALRM, signal.SIG_DFL)
        try:
            with aip.alarm(1): pass
            left = signal.getitimer(signal.ITIMER_REAL)[0]
            self.assertTrue(0 < left <= 30)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)

    def test_env_log_same_file_is_written_once(self):
        s = self.serve({("GET", "/models"): or_models, ("POST", "/chat/completions"): chat_ok}); self.point("OPENROUTER_BASE_URL", s)
        self.log.write_text(""); link = Path(self.tmp.name) / "hard.jsonl"; os.link(self.log, link)
        for spelling in (str(link), str(self.log.parent / "." / self.log.name), str(self.log.parent / ".." / self.log.parent.name / self.log.name)):
            with mock.patch.dict(os.environ, {"AIP_SPEND_LOG": spelling}):
                self.assertEqual(run("chat", "openrouter", "cheap/model", "hi")[0], 0)
        self.assertEqual(len(self.log.read_text().splitlines()), 3)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "POSIX FIFO unavailable")
    def test_fifo_log_fails_closed_without_hanging(self):
        s = self.serve({("GET", "/models"): or_models, ("POST", "/chat/completions"): chat_ok}); self.point("OPENROUTER_BASE_URL", s)
        fifo = Path(self.tmp.name) / "fifo"; os.mkfifo(fifo)
        with mock.patch.dict(os.environ, {"AIP_SPEND_LOG": str(fifo)}):
            t0 = time.monotonic(); rc, _, err = run("chat", "openrouter", "cheap/model", "hi")
        self.assertEqual(rc, 1); self.assertLess(time.monotonic() - t0, 3)

    def test_credential_names_blocked_and_abbreviations_rejected(self):
        for name in ("credentials.json", "secrets.yaml", "service-account-prod.json", "token.txt", "keys.kdbx", "x.jks"):
            self.assertIsNotNone(aip.blocked_input_file("/tmp/" + name), name)
        self.assertIsNotNone(aip.blocked_input_file(r"C:\Users\user\.ssh\config"))
        self.assertIsNotNone(aip.blocked_input_file("/home/x/.ssh/config")); self.assertIsNone(aip.blocked_input_file("/tmp/notes.txt"))
        self.assertEqual(run("chat", "openrouter", "m", "hi", "--approve")[0], 2); self.assertEqual(run("chat", "openrouter", "m", "hi", "--max", "5")[0], 2)

    def test_setaside_copies_are_kept_newest_and_names_never_collide(self):
        pass   # covered in TestRefresh.test_repeated_force_pushes_keep_two_newest


class TestBudgetSerialization(Base):
    def test_two_concurrent_calls_cannot_both_pass_daily_cap(self):
        import types
        self.cfg.write_text(json.dumps({"daily_cap_usd": 0.15}))
        entered = threading.Event()
        release = threading.Event()
        calls, results = [], []
        def chat(*args):
            calls.append(1)
            entered.set()
            if not release.wait(5):
                raise AssertionError("test synchronization timed out")
            return "ok", {"prompt_tokens": 1, "completion_tokens": 1, "cost": 0.1}, "stop"
        provider = types.SimpleNamespace(name="OpenAI", chat=chat)
        args = types.SimpleNamespace(model="test-model", approve_cost=False,
                                     max_tokens=100, temperature=None, bot="test")
        lock = Path(aip.DEFAULT_LOG).with_name(Path(aip.DEFAULT_LOG).name + ".budget.lock")
        def attempt():
            try:
                results.append(aip.chat_with_budget(args, provider, [], 0, 0, 1000, "test"))
            except aip.AipError as exc:
                results.append(str(exc))
        first = threading.Thread(target=attempt)
        second = threading.Thread(target=attempt)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            first.start()
            try:
                self.assertTrue(entered.wait(5))
                second.start()
                second.join(5)
                self.assertFalse(second.is_alive(), "authorization blocked by network call")
            finally:
                release.set()
                first.join(10)
                if second.ident is not None:
                    second.join(10)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(len(calls), 1)
        self.assertIn(0, results)
        self.assertTrue(any("Daily spend cap" in str(r) for r in results))

    def test_partial_usage_does_not_understate_cost(self):
        import types
        provider = types.SimpleNamespace(name="OpenAI",
            chat=lambda *a: ("ok", {"prompt_tokens": 10}, "stop"))
        args = types.SimpleNamespace(model="test-model", approve_cost=False,
                                     max_tokens=100, temperature=None, bot="test")
        with mock.patch.object(aip, "price_for", return_value=(1, 1000, "test")):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(aip.chat_with_budget(args, provider, [], 10, 1, 1000, "test"), 0)
        row = json.loads(self.log.read_text().splitlines()[0])
        self.assertIsNone(row["cost"])
        self.assertAlmostEqual(aip.today_spend(), row["est_cost"])


class TestPersistentReservations(Base):
    def test_interrupted_reservation_survives_reopen(self):
        import types
        args = types.SimpleNamespace(model="test", approve_cost=False,
                                     max_tokens=100, temperature=None, bot="test")
        pv = types.SimpleNamespace(name="OpenAI")
        with contextlib.redirect_stderr(io.StringIO()):
            with aip.budget_transaction() as conn:
                entry, _, rid = aip.authorize_budget(args, pv, 0, 0, 1000, "test", conn)
        self.assertAlmostEqual(aip.today_spend(), 0.1)
        self.assertFalse(self.log.exists())
        entry["cost"] = 0.03
        aip.settle_reservation(rid, entry)
        self.assertAlmostEqual(aip.today_spend(), 0.03)
        entry["cost"] = 0.0
        aip.settle_reservation(rid, entry)
        self.assertAlmostEqual(aip.today_spend(), 0.03)

    def test_failed_log_write_keeps_charge(self):
        import types
        args = types.SimpleNamespace(model="test", approve_cost=False,
                                     max_tokens=100, temperature=None, bot="test")
        pv = types.SimpleNamespace(name="OpenAI",
            chat=lambda *a: ("ok", {"cost": 0.04}, "stop"))
        with mock.patch.object(aip, "log_spend", return_value=False):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(aip.chat_with_budget(args, pv, [], 0, 0, 1000, "test"), 3)
        self.assertAlmostEqual(aip.today_spend(), 0.04)

    def test_parallel_requests_within_cap(self):
        import types
        self.cfg.write_text(json.dumps({"daily_cap_usd": 0.5}))
        barrier = threading.Barrier(2, timeout=5)
        results = []
        def chat(*args):
            barrier.wait()
            return "ok", {"cost": 0.05}, "stop"
        pv = types.SimpleNamespace(name="OpenAI", chat=chat)
        args = types.SimpleNamespace(model="test", approve_cost=False,
                                     max_tokens=100, temperature=None, bot="test")
        def run_call():
            results.append(aip.chat_with_budget(args, pv, [], 0, 0, 1000, "test"))
        threads = [threading.Thread(target=run_call) for _ in range(2)]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            for th in threads: th.start()
            for th in threads: th.join(10)
        self.assertEqual(results, [0, 0])
        self.assertAlmostEqual(aip.today_spend(), 0.1)


class TestDocs(unittest.TestCase):
    """AIP-16: what the docs promise matches the code"""
    DOCS = (ROOT / "README.md").read_text() + "\n" + (ROOT / "SKILL.md" if (ROOT / "SKILL.md").exists() else Path("/home/box/agent-data/workflows/ai-api-providers/SKILL.md")).read_text()

    def test_aliases_and_env_vars_documented(self):
        import re
        for a in aip.ALIASES: self.assertTrue(re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(a), self.DOCS), "alias not documented: " + a)
        for v in ("AIP_SPEND_LOG", "AIP_BOT", "config.json", "--approve-cost", "--accept-changes", "--timeout"): self.assertTrue(v in self.DOCS, "not documented: " + v)

    def test_worker_thread_deadline_holds(self):
        import socket
        srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
        port = srv.getsockname()[1]; out = {}
        def drip():
            c, _ = srv.accept(); c.recv(65536)
            for _ in range(40):
                try: c.send(b"H"); time.sleep(0.4)
                except OSError: break
            c.close()
        threading.Thread(target=drip, daemon=True).start()
        def run():
            t0 = time.monotonic()
            pv = aip.Prov.__new__(aip.Prov); pv.timeout = 1; pv.name = "custom"; pv.key = ""; pv.base = "http://127.0.0.1:%d" % port
            try: pv._fetch(__import__("urllib.request").request.Request(pv.base + "/x"))
            except BaseException as e: out["e"] = e
            out["t"] = time.monotonic() - t0
        th = threading.Thread(target=run); th.start(); th.join(10); srv.close()
        self.assertTrue(isinstance(out.get("e"), TimeoutError) and out["t"] < 3, repr(out))

    def test_lone_surrogates_counted_at_wire_size(self):
        self.assertTrue(aip.input_tokens_upper([{"role": "user", "content": "\udcff" * 1000}]) >= 3000)

    def test_kevin_decisions_documented_and_no_interim_wording(self):
        for needle in ("daily_cap_usd", "$2.00 per Central", "Dec 11, 2026", "--approve-cost", "--accept-changes", "providers.previous.json"):
            self.assertTrue(needle in self.DOCS, "not documented: " + needle)
        self.assertTrue("interim" not in self.DOCS.lower() and "pending Kevin" not in self.DOCS and "free_endpoints" not in self.DOCS)

    def test_no_stale_claims(self):
        self.assertTrue("read-only clone" not in self.DOCS and "cost is shown for every provider" not in self.DOCS)
        self.assertTrue("append-only" not in self.DOCS.replace("not append-only", ""), "docs still call the log append-only")


if __name__ == "__main__":
    unittest.main(verbosity=2)
