#!/usr/bin/env python3
"""aip - call external AI model APIs from the shared box.

Provider definitions come from Kevin's repo https://github.com/wyredone/api_providers
(vendored in providers.json, refreshable with `aip.py refresh`).
Keys are read ONLY from environment variables and are never printed, logged or written.
Stdlib only. Safeguards mirror the repo: redirects are never followed, base URLs must be
plain HTTP(S) without credentials or query, and a 200 reply carrying an error is a failure.
Every chat call is cost-estimated first (refused over $0.25 unless --approve-cost) and
logged to a shared spend log (no prompts, no keys); see the `spend` command.
"""
import argparse, ast, contextlib, datetime, errno, json, math, os, re, shutil, signal, stat, subprocess, sys
import tempfile, threading, time
import socket
import posixpath
import sqlite3
import uuid
import urllib.error, urllib.request
from pathlib import Path
from urllib.parse import urlparse

try:
    import fcntl
except ImportError:  # non-POSIX: locking degrades to a no-op
    fcntl = None

if os.name == "nt":
    import msvcrt
else:
    msvcrt = None

HERE = Path(__file__).resolve().parent
DEFS = HERE / "providers.json"
PREVIOUS = HERE / "providers.previous.json"   # the definitions that the last accepted change replaced
LASTGOOD = HERE / "providers.lastgood.json"   # last providers.json that was applied (the review baseline)
CLONE = HERE / "repo"
REPO_URL = "https://github.com/wyredone/api_providers"
LOCK_FILE = HERE / ".refresh.lock"
CONFIG = HERE / "config.json"             # {"daily_cap_usd": 2.0}
DEFAULT_LOG = HERE / "spend.jsonl"            # the shared log: every sent call is ALWAYS recorded here
SPEND_LOG = DEFAULT_LOG                       # kept for older callers

DEFAULT_TIMEOUT = 60          # seconds for a whole request, as in the repo
MAX_TIMEOUT = 3600
DEFAULT_DAILY_CAP = 2.00       # USD per Central day across ALL bots (Kevin, Dec 11, 2026); config.json may change it
DEFAULT_MAX_TOKENS = 1024     # used when --max-tokens is not given; lowered automatically to fit the $0.25 guard
MIN_AUTO_TOKENS = 16          # below this the call is refused instead of lowered
COST_LIMIT = 0.25             # USD; estimated worst-case cost above this needs --approve-cost
OPENROUTER_LIMIT = 50.0       # USD credit limit on the shared OpenRouter key
MAX_BODY = 20 * 1024 * 1024   # refuse to read replies bigger than this
MAX_INPUT_BYTES = 8 * 1024 * 1024   # largest --file / stdin accepted
MIN_FREE_BYTES = 1024 * 1024  # free disk space required next to the spend log before a call is sent
MAX_COST_CLAIM = 1000.0       # a reply claiming a larger cost is not believed
FALLBACK_FLOOR = (30.0, 180.0)  # USD per million tokens (in, out): floor for unknown / variable-price models

# The repo stores keys in the OS keyring, so it defines no env var names; these are ours.
ENV_OVERRIDES = {"OpenRouter": "OPENROUTER_API_KEY", "OpenAI": "OPENAI_API_KEY",
                 "Anthropic": "ANTHROPIC_API_KEY", "Google Gemini": "GEMINI_API_KEY",
                 "Ollama": "OLLAMA_API_KEY", "Strata": "STRATA_API_KEY", "Custom": "CUSTOM_API_KEY"}
KEYLESS_OK = {"Ollama", "Strata"}  # local endpoints; key optional
ALIASES = {"gemini": "google-gemini", "google": "google-gemini", "googlegemini": "google-gemini",
           "claude": "anthropic", "gpt": "openai", "or": "openrouter"}

# Approximate DIRECT-provider prices, USD per million tokens: model -> (in, out, [(min_prompt_tokens, in, out)]).
# Looked up by exact id (vendor prefix and a trailing date such as -2026-12-01 ignored), never by substring.
# Anything not listed is priced at the pessimistic unknown price. Checked against vendor pages on 2026-12-11.
PRICE_TABLE = {
    "claude-sonnet-5.5": (2.0, 10.0, []),
    "claude-haiku-5.5": (0.10, 0.50, [(100000, 0.50, 2.50)]),
    "gpt-6-luna": (0.05, 0.25, []),
    "gpt-6.1-terra": (0.50, 2.50, []),
    "gemini-4-hydrogen": (1.5, 7.5, []),
    "gemini-4-neon": (3.0, 15.0, []),
}
BLOCKED_DIRS = ("/proc", "/sys", "/dev", "/home/box/private-secrets")


class AipError(Exception):
    """A clean, one-line, user-facing failure."""


class _Deadline(TimeoutError):
    pass


def clean(text, keep_newlines=False):
    """Escape control characters (ANSI/ESC sequences, NUL, bidi marks) so output cannot drive a terminal."""
    pat = re.compile("[\x00-\x08\x0b\x0c\x0d-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]") if keep_newlines else re.compile(
        "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")
    return pat.sub(lambda m: "\\x%02x" % ord(m.group()) if ord(m.group()) < 256 else "\\u%04x" % ord(m.group()), str(text))


def slug(name): return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
def envname(name): return ENV_OVERRIDES.get(name) or re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_") + "_API_KEY"
def baseenv(name): return envname(name).replace("_API_KEY", "_BASE_URL")


def one_line(text, limit=300):
    t = re.sub(r"\s+", " ", clean(text)).strip()
    return t if len(t) <= limit else t[:limit - 3] + "..."


def redact(text, secrets=()):
    text = re.sub(r"(?i)(bearer\s+|x-api-key[\"':= ]+)[A-Za-z0-9_\-\.]{8,}", r"\1[REDACTED]", str(text))
    text = re.sub(r"\b(sk|key|gsk|xai)-[A-Za-z0-9_\-]{16,}", "[REDACTED]", text)
    for s in secrets:
        if s: text = text.replace(s, "[REDACTED]")
    return text


def validate_base_url(url, label="base URL"):
    """Same rule as the repo's Adapter.__init__: HTTP(S), a host, no credentials, query or fragment."""
    try:
        p = urlparse(url)
        bad = (p.scheme not in ("http", "https") or not p.netloc or not p.hostname
               or p.query or p.fragment or p.username or p.password is not None)
        _ = p.port  # raises ValueError on a bad port
    except ValueError:
        bad = True
    if bad:
        raise AipError("Invalid %s: enter an HTTP(S) URL without credentials, query or fragment." % label)
    return url.rstrip("/")


def is_local(url):
    """True only for the literal loopback names. No *.localhost (DNS may answer for it), no look-alikes."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in ("localhost", "127.0.0.1", "::1")


def load_config():
    """config.json: {"daily_cap_usd": 2.0}. Missing, damaged or out-of-range values mean the default cap of $2.00."""
    cap = DEFAULT_DAILY_CAP
    try:
        if not CONFIG.is_symlink() and CONFIG.is_file():
            d = json.loads(CONFIG.read_text())
            v = d.get("daily_cap_usd") if isinstance(d, dict) else None
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and 0 < v <= OPENROUTER_LIMIT:
                cap = float(v)
    except (OSError, ValueError, RecursionError):
        pass
    return {"daily_cap_usd": cap}


def is_free_endpoint(name, base):
    """Kevin's final policy (Dec 11, 2026): ONLY Ollama on a loopback address is free (no cost check). Everything else is priced."""
    try:
        return name == "Ollama" and is_local(base)
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------- providers

def read_defs(path):
    path = Path(path)
    try:
        if path.is_symlink() or not path.is_file(): raise ValueError("not a plain file")
        d = json.loads(path.read_text())
        assert isinstance(d["providers"], list) and d["providers"]
        for p in d["providers"]:
            assert isinstance(p["name"], str) and isinstance(p["base_url"], str) and p["protocol"] in ("openai", "anthropic", "ollama")
        return d
    except (ValueError, KeyError, TypeError, AssertionError, OSError, RecursionError):
        raise AipError("%s is missing, unreadable or damaged." % path.name)


def load_defs():
    try:
        return read_defs(DEFS)
    except AipError:
        raise AipError("providers.json is missing or damaged; ask Kevin, then run: aip.py refresh (it compares with %s)" % LASTGOOD.name)


def find_provider(defs, name):
    n = slug(name or "")
    if not n:
        raise AipError("Provider name is empty. Run: aip.py providers")
    n = ALIASES.get(n, n)
    for p in defs["providers"]:
        if slug(p["name"]) == n:
            return p
    hits = [p for p in defs["providers"] if slug(p["name"]).startswith(n)]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise AipError("Provider %r is ambiguous (%s). Use the full name." % (name, ", ".join(slug(p["name"]) for p in hits)))
    raise AipError("Unknown provider %r. Run: aip.py providers" % name)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the key must not be forwarded anywhere (repo: allow_redirects=False)."""
    def redirect_request(self, *a, **k): return None


OPENER = urllib.request.build_opener(_NoRedirect)
OPENER_DIRECT = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))  # loopback: ignore proxy env


@contextlib.contextmanager
def alarm(seconds):
    """Hard wall-clock limit for a whole request (SIGALRM, main thread only; the read loop also checks a deadline)."""
    use = (hasattr(signal, "setitimer") and threading.current_thread() is threading.main_thread())
    if not use:
        yield; return
    def handler(signum, frame): raise _Deadline("request timed out")
    outer_left, outer_interval = signal.getitimer(signal.ITIMER_REAL)   # an outer timer of the caller is restored afterwards
    started = time.monotonic()
    old = signal.signal(signal.SIGALRM, handler)
    signal.setitimer(signal.ITIMER_REAL, min(seconds, outer_left) if outer_left > 0 else seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
        if outer_left > 0:
            signal.setitimer(signal.ITIMER_REAL, max(outer_left - (time.monotonic() - started), 0.001), outer_interval)


def error_text(d):
    e = d.get("error")
    if isinstance(e, dict): e = e.get("message") or e.get("type") or e.get("code")
    return one_line(e if e else (d.get("message") or "provider reported an error"))


def as_int(v):
    """Token counts from a reply: a non-negative whole number or None. Never raises."""
    try:
        if isinstance(v, bool): return None
        if isinstance(v, str): v = int(v.strip()) if v.strip().isdigit() and len(v.strip()) < 14 else None
        if isinstance(v, float): v = int(v) if math.isfinite(v) and v == int(v) else None
        return v if isinstance(v, int) and 0 <= v <= 10 ** 12 else None
    except (ValueError, OverflowError, TypeError):
        return None


def as_cost(v):
    """A reply-claimed cost: finite, 0..MAX_COST_CLAIM, else None (unknown)."""
    if isinstance(v, bool) or not isinstance(v, (int, float, str)): return None
    try: c = float(v)
    except (ValueError, OverflowError): return None
    return c if math.isfinite(c) and 0 <= c <= MAX_COST_CLAIM else None


class Prov:
    def __init__(self, p, timeout=DEFAULT_TIMEOUT):
        self.p, self.name, self.kind = p, p["name"], p["protocol"]
        self.timeout = timeout
        self.key = os.environ.get(envname(self.name), "")
        base = (os.environ.get(baseenv(self.name)) or p["base_url"] or "").strip()
        if not base:
            raise AipError("%s has no base URL; set %s" % (self.name, baseenv(self.name)))
        base = validate_base_url(base, "%s base URL (%s)" % (self.name, baseenv(self.name)))
        if self.kind == "anthropic" and not base.endswith("/v1"): base += "/v1"
        if self.kind == "ollama" and not base.endswith("/api"): base += "/api"
        self.base = base
        self._catalog = None
        if not self.key and self.name not in KEYLESS_OK:
            raise AipError("%s is not set. Ask Kevin for it via a secure secret request (never in chat)." % envname(self.name))

    def headers(self):
        h = {"Content-Type": "application/json", "User-Agent": "aip/3.0"}
        if self.kind == "anthropic":
            h.update({"x-api-key": self.key, "anthropic-version": "2023-06-01"})
        elif self.key:
            h["Authorization"] = "Bearer " + self.key
        return h

    def _fetch(self, req):
        if threading.current_thread() is threading.main_thread() and hasattr(signal, "setitimer"):
            return self._fetch_inner(req)
        # Other threads cannot use a timer signal: run the request in a helper thread and stop waiting at the deadline.
        box = {}
        def work():
            try: box["ok"] = self._fetch_inner(req)
            except BaseException as e: box["err"] = e
        t = threading.Thread(target=work, daemon=True); t.start(); t.join(self.timeout)
        if t.is_alive(): raise _Deadline("request timed out")
        if "err" in box: raise box["err"]
        return box["ok"]

    def _fetch_inner(self, req):
        deadline = time.monotonic() + self.timeout
        opener = OPENER_DIRECT if is_local(self.base) else OPENER
        with alarm(self.timeout):
            try:
                with opener.open(req, timeout=self.timeout) as r:
                    chunks, size = [], 0
                    while True:
                        if time.monotonic() > deadline: raise _Deadline("request timed out")
                        chunk = r.read1(65536) if hasattr(r, "read1") else r.read(65536)
                        if not chunk: break
                        size += len(chunk); chunks.append(chunk)
                        if size > MAX_BODY: break
            except urllib.error.HTTPError as e:
                body = b""
                try:   # the error body is read here, inside the same deadline
                    while len(body) < 2000 and time.monotonic() < deadline:
                        chunk = e.read1(2000 - len(body)) if hasattr(e, "read1") else e.read(2000 - len(body))
                        if not chunk: break
                        body += chunk
                except Exception:
                    pass
                e.aip_body = body
                raise
        return b"".join(chunks)

    def call(self, method, path, body=None):
        req = urllib.request.Request(self.base + path, method=method, headers=self.headers(),
                                     data=None if body is None else json.dumps(body).encode())
        try:
            raw = self._fetch(req)
        except urllib.error.HTTPError as e:
            if 300 <= e.code < 400:
                raise AipError("%s answered with a redirect (HTTP %s); redirects are refused so the key is not forwarded. "
                               "Check the base URL (%s)." % (self.name, e.code, baseenv(self.name)))
            detail = one_line(redact(getattr(e, "aip_body", b"").decode(errors="replace"), [self.key]), 300) or "(no detail)"
            raise AipError("HTTP %s from %s %s: %s" % (e.code, self.name, path, detail))
        except (TimeoutError, socket.timeout):
            raise AipError("Request to %s timed out after %ss (use --timeout)." % (self.name, self.timeout))
        except urllib.error.URLError as e:
            if isinstance(e.reason, (TimeoutError, socket.timeout)):
                raise AipError("Request to %s timed out after %ss (use --timeout)." % (self.name, self.timeout))
            raise AipError("Request to %s failed: %s" % (self.name, one_line(redact(e.reason, [self.key]))))
        except (OSError, ValueError) as e:
            raise AipError("Request to %s failed: %s" % (self.name, one_line(redact(e, [self.key]))))
        if len(raw) > MAX_BODY:
            raise AipError("Reply from %s is larger than %d MB; refused." % (self.name, MAX_BODY // 1048576))
        try:
            d = json.loads(raw.decode("utf-8", errors="replace"))
        except (ValueError, RecursionError):
            raise AipError("%s returned invalid JSON." % self.name)
        if not isinstance(d, dict):
            raise AipError("%s returned an unexpected reply (not a JSON object)." % self.name)
        if d.get("error") or d.get("type") == "error":
            raise AipError("%s reported an error: %s" % (self.name, redact(error_text(d), [self.key])))
        return d

    def models(self):
        if self.kind == "ollama":
            d = self.call("GET", "/tags")
            return [{"id": m["name"], "raw": m} for m in d.get("models") or [] if isinstance(m, dict) and isinstance(m.get("name"), str)]
        out, params, seen = [], "", set()
        for _ in range(200):
            d = self.call("GET", "/models" + params)
            data = d.get("data")
            if not isinstance(data, list):
                raise AipError("%s returned no model list." % self.name)
            out += [{"id": m["id"], "raw": m} for m in data if isinstance(m, dict) and isinstance(m.get("id"), str)]
            last = d.get("last_id")
            if self.kind == "anthropic" and d.get("has_more") and isinstance(last, str) and last and last not in seen:
                seen.add(last)
                params = "?limit=100&after_id=" + last
            else:
                return out
        raise AipError("%s model list has too many pages; stopped." % self.name)

    def catalog(self):
        """OpenRouter model records (cached for this process) or None when the list can't be read."""
        if self._catalog is None:
            try: self._catalog = [m["raw"] for m in self.models()]
            except AipError: self._catalog = False
        return self._catalog or None

    def chat(self, model, messages, max_tokens, temperature):
        """Returns (text, usage dict with prompt_tokens/completion_tokens/cost, finish reason). Parses defensively."""
        if self.kind == "anthropic":
            sys_t = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
            body = {"model": model, "max_tokens": max_tokens,
                    "messages": [m for m in messages if m["role"] != "system"]}
            if sys_t: body["system"] = sys_t
            if temperature is not None: body["temperature"] = temperature
            d = self.call("POST", "/messages", body)
            if not isinstance(d.get("content"), list):
                raise AipError("%s reply has no content." % self.name)
            text = "".join(b.get("text", "") for b in d["content"] if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text", ""), str))
            u = d.get("usage") if isinstance(d.get("usage"), dict) else {}
            return text, {"prompt_tokens": as_int(u.get("input_tokens")), "completion_tokens": as_int(u.get("output_tokens"))}, str(d.get("stop_reason"))[:40]
        if self.kind == "ollama":
            opts = {"num_predict": max_tokens}
            if temperature is not None: opts["temperature"] = temperature
            d = self.call("POST", "/chat", {"model": model, "messages": messages, "options": opts, "stream": False})
            if not isinstance(d.get("message"), dict):
                raise AipError("%s reply has no message." % self.name)
            c = d["message"].get("content")
            return (c if isinstance(c, str) else ""), {"prompt_tokens": as_int(d.get("prompt_eval_count")),
                    "completion_tokens": as_int(d.get("eval_count"))}, str(d.get("done_reason"))[:40]
        body = {"model": model, "messages": messages, "max_tokens": max_tokens, "stream": False}
        if temperature is not None: body["temperature"] = temperature
        if self.name == "OpenRouter": body["usage"] = {"include": True}
        d = self.call("POST", "/chat/completions", body)
        choices = d.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise AipError("%s reply has no choices." % self.name)
        ch = choices[0]
        if ch.get("error") or ch.get("finish_reason") == "error":
            raise AipError("%s reported an error: %s" % (self.name, redact(error_text(ch), [self.key])))
        msg = ch.get("message") if isinstance(ch.get("message"), dict) else {}
        content = msg.get("content")
        if isinstance(content, list):
            content = "".join(b.get("text", "") for b in content if isinstance(b, dict) and isinstance(b.get("text", ""), str))
        u = d.get("usage") if isinstance(d.get("usage"), dict) else {}
        usage = {"prompt_tokens": as_int(u.get("prompt_tokens")), "completion_tokens": as_int(u.get("completion_tokens")),
                 "cost": as_cost(u.get("cost"))}
        return (content if isinstance(content, str) else ""), usage, str(ch.get("finish_reason"))[:40]


# ---------------------------------------------------------------- prices and cost

def per_m(v):
    try:
        x = float(v) * 1e6
        return x if math.isfinite(x) else None
    except (TypeError, ValueError, OverflowError): return None


def real_price(x):
    """None for missing/negative (OpenRouter router models use -1 = variable)."""
    return x if x is not None and x >= 0 and math.isfinite(x) else None


def fmt_price(x):
    if x is None or x < 0: return "variable"
    return "free" if x == 0 else "$%.3g" % x


def parse_or_pricing(pr):
    """OpenRouter pricing record -> (in_per_M, out_per_M, [(min_prompt_tokens, in, out)]) or None if variable/unreadable."""
    if not isinstance(pr, dict): return None
    pi, po = real_price(per_m(pr.get("prompt"))), real_price(per_m(pr.get("completion")))
    if pi is None or po is None: return None
    tiers = []
    ov = pr.get("overrides")
    for o in ov if isinstance(ov, list) else []:
        if not isinstance(o, dict): continue
        mn = as_int(o.get("min_prompt_tokens")) or 0
        ti, to = real_price(per_m(o.get("prompt"))), real_price(per_m(o.get("completion")))
        tiers.append((mn, pi if ti is None else ti, po if to is None else to))
    return pi, po, tiers


def apply_tiers(pi, po, tiers, tin):
    """Context-tier pricing: any tier whose threshold the prompt reaches may apply; charge the dearest."""
    for mn, ti, to in tiers:
        if tin >= mn: pi, po = max(pi, ti), max(po, to)
    return pi, po


def catalog_max(cat):
    """Highest in/out price (including tiers) anywhere in a live catalog, never below FALLBACK_FLOOR."""
    mi, mo = FALLBACK_FLOOR
    for m in cat or []:
        r = parse_or_pricing(m.get("pricing") if isinstance(m, dict) else None)
        if not r: continue
        for i, o in [(r[0], r[1])] + [(t[1], t[2]) for t in r[2]]:
            mi, mo = max(mi, i), max(mo, o)
    return mi, mo


_DATE_SUFFIX = re.compile(r"^-?(\d{4}-\d{2}-\d{2}|\d{8})$")


def table_price(model):
    """Exact id match (vendor prefix and a trailing date allowed). A variant such as gpt-6-luna-ultra is NOT matched."""
    m = model.lower().split("/")[-1].strip()
    for k, v in PRICE_TABLE.items():
        if m == k or (m.startswith(k) and _DATE_SUFFIX.match(m[len(k):])): return v
    return None


def price_for(pv, model, tin=0):
    """(in_per_M, out_per_M, basis) for the estimate and for computed costs. Tier prices apply for a prompt of `tin` tokens."""
    if is_free_endpoint(pv.name, pv.base):
        return 0.0, 0.0, "free local endpoint (Ollama on loopback)"
    cat = None
    if pv.name == "OpenRouter":
        cat = pv.catalog()
        for r in cat or []:
            if isinstance(r, dict) and r.get("id") == model:
                parsed = parse_or_pricing(r.get("pricing"))
                if parsed:
                    pi, po = apply_tiers(parsed[0], parsed[1], parsed[2], tin)
                    return pi, po, "live OpenRouter price" + (" (context tier)" if (pi, po) != parsed[:2] else "")
                break
    else:
        t = table_price(model)
        if t:
            pi, po = apply_tiers(t[0], t[1], t[2], tin)
            return pi, po, "price table (approximate)" + (" (context tier)" if (pi, po) != t[:2] else "")
    pi, po = catalog_max(cat)
    return pi, po, "unknown or variable price; pessimistic $%g/$%g per M" % (pi, po)


def input_tokens_upper(messages):
    """Pessimistic input token count: 1 token per 3 ASCII chars, 1 token per UTF-8 byte of everything else (emoji, CJK, marks)."""
    total = 0
    for m in messages:
        s = m["content"]
        ascii_n = len(s.encode("ascii", "ignore"))
        total += math.ceil(ascii_n / 3) + (len(s.encode("utf-8", "surrogatepass")) - ascii_n) + 16
    return total


def estimate_parts(pv, model, messages):
    """(input tokens, in price per M, out price per M, basis) at the tier price that input reaches."""
    tin = input_tokens_upper(messages)
    pi, po, basis = price_for(pv, model, tin)
    return tin, pi, po, basis


def estimate_cost(pv, model, messages, max_tokens):
    """Worst case: pessimistic input tokens plus the full max_tokens produced, at the tier price that input reaches."""
    tin, pi, po, basis = estimate_parts(pv, model, messages)
    return (tin * pi + max_tokens * po) / 1e6, tin, basis


def fit_tokens(tin, pi, po, budget):
    """Largest output size (capped at the default) whose worst case stays within `budget` dollars; 0 if none fits."""
    if po <= 0: return DEFAULT_MAX_TOKENS
    room = budget - tin * pi / 1e6
    return max(0, min(DEFAULT_MAX_TOKENS, int(room * 1e6 / po))) if room > 0 else 0


# ---------------------------------------------------------------- time and spend log

def now_local():
    try:
        from zoneinfo import ZoneInfo
        return datetime.datetime.now(ZoneInfo("America/Chicago"))
    except Exception:
        return datetime.datetime.now(datetime.timezone.utc)


def stamp(dt): return dt.strftime("%m-%d-%y %I:%M %p") + " CT"


def bot_name(arg=None):
    return one_line(arg or os.environ.get("AIP_BOT") or os.environ.get("USER") or "unknown", 60)


def lock_fd(fd, exclusive=True, wait=None):
    """Lock an open descriptor across processes; Windows uses an exclusive byte lock."""
    if fcntl is not None and wait is None:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        return
    end = None if wait is None else time.monotonic() + wait
    while True:
        try:
            if fcntl is not None:
                fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            elif msvcrt is not None:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                raise AipError("File locking is unsupported on this platform.")
            return
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            if end is not None and time.monotonic() >= end:
                raise AipError("Timed out waiting for file lock.") from exc
            time.sleep(0.05)


def read_last_byte(fd, size):
    os.lseek(fd, size - 1, os.SEEK_SET)
    return os.read(fd, 1)


@contextlib.contextmanager
def flock(path, exclusive=True, wait=None):
    """Advisory file lock; wait=None blocks, otherwise polls up to `wait` seconds."""
    try:
        try:
            if is_link_stat(os.lstat(path)):
                raise AipError("Refused symlink or reparse-point lock file.")
        except FileNotFoundError:
            pass
        fd = os.open(str(path), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o664)
    except PermissionError:
        raise AipError("Cannot open the lock file %s (permission denied); run this command as the user that owns the tool folder." % Path(path).name)
    except OSError as e:
        raise AipError("Cannot open the lock file %s (%s)." % (Path(path).name, e.strerror))
    try:
        if os.name != "nt" and hasattr(os, "fchmod"):
            with contextlib.suppress(OSError): os.fchmod(fd, 0o664)
        lock_fd(fd, exclusive, wait)
        yield
    finally:
        os.close(fd)  # closing releases the lock


def log_targets():
    """Every call goes to the shared default log. AIP_SPEND_LOG adds a second copy; it can never replace the default."""
    t = [Path(DEFAULT_LOG)]
    e = os.environ.get("AIP_SPEND_LOG")
    if e and Path(e) != t[0]:
        extra = Path(e)
        try: same = (not extra.is_symlink()) and extra.exists() and t[0].exists() and os.path.samefile(extra, t[0])
        except OSError: same = False
        if not same: t.append(extra)   # a symlink stays a separate target so the preflight refuses it
    return t


def is_link_stat(st):
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def check_log_writable(path):
    """Fail closed BEFORE a call is sent: the log must be a writable regular file (or char device) with disk room."""
    path = Path(path)
    try:
        try:
            st = os.lstat(str(path))
        except FileNotFoundError:
            d = path.parent
            if not (d.is_dir() and os.access(str(d), os.W_OK)): raise OSError(errno.EACCES, "folder not writable")
            free = shutil.disk_usage(d).free
            if free < MIN_FREE_BYTES: raise OSError(errno.ENOSPC, "less than 1 MB free")
            return
        if is_link_stat(st): raise OSError(errno.ELOOP, "is a symlink or reparse point")
        if stat.S_ISREG(st.st_mode) and not st.st_mode & 0o222: raise OSError(errno.EACCES, "file is read-only")
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISCHR(st.st_mode)): raise OSError(errno.EINVAL, "not a regular file")
        fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0))
        try:
            if stat.S_ISREG(st.st_mode):
                free = shutil.disk_usage(path.parent).free
                if free < MIN_FREE_BYTES: raise OSError(errno.ENOSPC, "less than 1 MB free")
            elif stat.S_ISCHR(st.st_mode):
                os.write(fd, b"\n")  # probe a device such as /dev/full; blank lines are ignored by readers
            else:
                raise OSError(errno.EINVAL, "not a regular file")
        finally:
            os.close(fd)
    except OSError as e:
        raise AipError("The spend log %s is not usable (%s); nothing was sent. Fix it first." % (clean(path), e.strerror or e))


def log_spend(entry, path=None):
    """Append ONE JSON line with ONE write under a lock (several bots can write at once).
    Returns True when the record is safely on disk. A short or failed write is rolled back so no half line is left."""
    path = Path(path or DEFAULT_LOG)
    try:
        if is_link_stat(os.lstat(path)):
            return False
    except FileNotFoundError:
        pass
    except OSError:
        return False
    line = (json.dumps(entry, separators=(",", ":"), default=str, allow_nan=False) + "\n").encode()
    try:
        fd = os.open(str(path), os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o664)
    except OSError:
        return False
    try:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            lock_fd(fd)
        st = os.fstat(fd)
        size = st.st_size
        if stat.S_ISREG(st.st_mode):
            if size == 0:
                if os.name != "nt" and hasattr(os, "fchmod"):
                    with contextlib.suppress(OSError): os.fchmod(fd, 0o664)
            else:
                with contextlib.suppress(OSError):
                    if read_last_byte(fd, size) != b"\n": line = b"\n" + line   # heal a file that ends mid-line
        try:
            os.lseek(fd, 0, os.SEEK_END) if stat.S_ISREG(st.st_mode) else None
            n = os.write(fd, line)
            if n != len(line): raise OSError(errno.ENOSPC, "short write")
        except OSError:
            if stat.S_ISREG(st.st_mode):
                with contextlib.suppress(OSError): os.ftruncate(fd, size)
            return False
        with contextlib.suppress(OSError): os.fsync(fd)
        return True
    except (OSError, AipError):
        return False
    finally:
        os.close(fd)


def record_spend(entry):
    """Write the record to every log target. Returns the list of targets that FAILED."""
    return [str(p) for p in log_targets() if not log_spend(entry, p)]


def coerce_row(r):
    """A log row made safe for summing: bad/NaN/negative cost -> None (unknown); wrong-typed text -> '?'. None if unusable."""
    if not isinstance(r, dict) or not isinstance(r.get("ts"), str): return None
    try:
        ts = datetime.datetime.fromisoformat(r["ts"])
    except ValueError:
        return None
    if ts.tzinfo is None: ts = ts.replace(tzinfo=now_local().tzinfo)
    def s(k): return one_line(r[k], 80) if isinstance(r.get(k), str) and r.get(k) else "?"
    return {"ts": ts, "bot": s("bot"), "provider": s("provider"), "model": s("model"), "cost": as_cost(r.get("cost")), "est": as_cost(r.get("est_cost"))}


def read_spend(path=None):
    path = Path(path or os.environ.get("AIP_SPEND_LOG") or DEFAULT_LOG)
    rows, bad = [], 0
    try:
        f = open(path, "rb")
    except OSError:
        return rows, bad
    with f:
        for raw in f:
            if not raw.strip(): continue
            try:
                row = coerce_row(json.loads(raw))
            except (ValueError, RecursionError):
                row = None
            if row is None: bad += 1
            else: rows.append(row)
    return rows, bad


def money(x): return "$%.6f" % x


@contextlib.contextmanager
def budget_transaction(path=None):
    ledger = Path(path or DEFAULT_LOG)
    db = ledger.with_name(ledger.name + ".budget.sqlite3")
    conn = None
    try:
        try:
            if is_link_stat(os.lstat(db)):
                raise AipError("Refused symlink or reparse-point budget database.")
        except FileNotFoundError:
            pass
        conn = sqlite3.connect(str(db), timeout=30, isolation_level=None)
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS reservations (
            id TEXT PRIMARY KEY, ts TEXT NOT NULL, estimate REAL NOT NULL,
            final REAL, state TEXT NOT NULL CHECK(state IN ('reserved','settled'))
        )""")
        yield conn
        conn.commit()
    except sqlite3.Error as exc:
        raise AipError("Budget database unavailable; cannot safely authorize or reconcile spend.") from exc
    finally:
        if conn is not None:
            conn.close()


def budget_rows(conn, nowl):
    result = {}
    for rid, ts, estimate, final, state in conn.execute(
            "SELECT id, ts, estimate, final, state FROM reservations"):
        try:
            day = datetime.datetime.fromisoformat(ts).astimezone(nowl.tzinfo).date()
        except (ValueError, TypeError):
            raise AipError("Invalid reservation timestamp in budget database.")
        if day != nowl.date():
            continue
        value = estimate if state == "reserved" or final is None else final
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise AipError("Invalid reservation amount in budget database.")
        result[rid] = value
    return result


def today_spend(path=None, conn=None):
    """Include unresolved reservations, counting matching JSONL records only once."""
    path = Path(path or DEFAULT_LOG)
    if conn is None:
        with budget_transaction(path) as transaction:
            return today_spend(path, transaction)
    nowl = now_local()
    reserved = budget_rows(conn, nowl)
    legacy = 0.0
    try:
        f = open(path, "rb")
    except FileNotFoundError:
        return sum(reserved.values())
    except OSError as exc:
        raise AipError("Cannot read the spend log; nothing was sent.") from exc
    with f:
        for raw in f:
            if not raw.strip():
                continue
            try:
                data = json.loads(raw)
                row = coerce_row(data)
            except (ValueError, RecursionError):
                continue
            if row is None or row["ts"].astimezone(nowl.tzinfo).date() != nowl.date():
                continue
            amount = row["cost"] if row["cost"] is not None else (row["est"] or 0.0)
            rid = data.get("reservation_id")
            if isinstance(rid, str) and rid in reserved:
                reserved[rid] = max(reserved[rid], amount)
            else:
                legacy += amount
    return legacy + sum(reserved.values())


def settle_reservation(rid, entry):
    """Idempotent: first settlement wins; unknown actual cost retains the estimate."""
    with budget_transaction() as conn:
        conn.execute("UPDATE reservations SET final=?, state='settled' WHERE id=? AND state='reserved'",
                     (entry["cost"], rid))


def cmd_spend(a):
    rows, bad = read_spend()
    nowl = now_local()
    def local(r): return r["ts"].astimezone(nowl.tzinfo)
    today = [r for r in rows if local(r).date() == nowl.date()]
    cutoff = nowl - datetime.timedelta(days=a.days)
    recent = [r for r in rows if local(r) >= cutoff]
    def tot(rs): return sum(r["cost"] or 0 for r in rs)
    def unk(rs): return sum(1 for r in rs if r["cost"] is None)
    src = os.environ.get("AIP_SPEND_LOG") or DEFAULT_LOG
    cap = load_config()["daily_cap_usd"]; used = today_spend()
    if a.json:
        print(json.dumps({"log": str(src), "entries": len(rows), "skipped_lines": bad,
                          "daily_cap": {"cap": cap, "used_today": used, "left": max(cap - used, 0.0)},
                          "today": {"calls": len(today), "cost": tot(today), "unknown_cost_calls": unk(today)},
                          "window_days": a.days, "window": {"calls": len(recent), "cost": tot(recent), "unknown_cost_calls": unk(recent)},
                          "all": {"calls": len(rows), "cost": tot(rows), "unknown_cost_calls": unk(rows)}}, indent=1))
        return 0
    print("spend log: %s (%d entries%s)" % (clean(src), len(rows), ", %d unreadable lines skipped" % bad if bad else ""))
    for label, rs in (("today (%s)" % nowl.strftime("%m-%d-%y"), today), ("last %d days" % a.days, recent), ("all time", rows)):
        print("%-18s calls=%-4d cost=%s%s" % (label, len(rs), money(tot(rs)),
              "  (+%d call(s) with unknown cost)" % unk(rs) if unk(rs) else ""))
    print("daily cap (all bots, Central day): %s of $%.2f used today, %s left" % (money(used), cap, money(max(cap - used, 0.0))))
    for title, key in (("by provider/model", lambda r: "%s/%s" % (r["provider"], r["model"])), ("by bot", lambda r: r["bot"])):
        groups = {}
        for r in recent: groups.setdefault(key(r), []).append(r)
        if groups:
            print("%s (last %d days):" % (title, a.days))
            for k, rs in sorted(groups.items(), key=lambda kv: -tot(kv[1]))[:15]:
                print("  %-55s calls=%-4d cost=%s" % (k, len(rs), money(tot(rs))))
    if a.live:
        pv = Prov(find_provider(load_defs(), "openrouter"), a.timeout)
        d = pv.call("GET", "/key").get("data")
        d = d if isinstance(d, dict) else {}
        used, lim = as_cost(d.get("usage")), as_cost(d.get("limit"))
        print("OpenRouter live: usage=%s limit=%s (key limit used: %s)" % (
            used, lim if lim is not None else OPENROUTER_LIMIT,
            "%.2f%%" % (100 * used / (lim or OPENROUTER_LIMIT)) if used is not None else "?"))
    else:
        print("Add --live to compare with the OpenRouter key's own usage and $%g limit." % OPENROUTER_LIMIT)
    return 0


# ---------------------------------------------------------------- commands

def cmd_providers(a):
    defs = load_defs()
    print("definitions: %s @ %s" % (clean(defs.get("source", "?")), clean(str(defs.get("commit", "?"))[:10])))
    print("%-15s %-10s %-9s %-24s %s" % ("PROVIDER", "PROTOCOL", "KEY", "ENV VAR", "BASE URL"))
    for p in defs["providers"]:
        e = envname(p["name"])
        st = "set" if os.environ.get(e) else ("optional" if p["name"] in KEYLESS_OK else "not set")
        ov = os.environ.get(baseenv(p["name"]))
        print("%-15s %-10s %-9s %-24s %s" % (slug(p["name"]), p["protocol"], st, e,
              ("(override via %s)" % baseenv(p["name"])) if ov else (clean(p["base_url"]) or "(set %s)" % baseenv(p["name"]))))
    print("aliases: " + ", ".join("%s=%s" % kv for kv in sorted(ALIASES.items())))
    print("free endpoints: only Ollama on loopback. daily spend cap across all bots: $%.2f (config.json)" % load_config()["daily_cap_usd"])
    return 0


def cmd_models(a):
    pv = Prov(find_provider(load_defs(), a.provider), a.timeout)
    ms = pv.models()
    if a.filter:
        f = a.filter.lower()
        ms = [m for m in ms if f in (m["id"] + " " + str(m["raw"].get("name", ""))).lower()]
    if a.sort_price:
        if pv.name == "OpenRouter":
            def key(m):
                pr = m["raw"].get("pricing") or {}
                o, i = real_price(per_m(pr.get("completion"))), real_price(per_m(pr.get("prompt")))
                return (o is None or i is None, o if o is not None else 0, i if i is not None else 0, m["id"])
            ms.sort(key=key)
        else:
            print("aip: note: --sort-price only works for OpenRouter; list not sorted", file=sys.stderr)
    if a.json:
        print(clean(json.dumps([m["raw"] for m in ms], indent=1), keep_newlines=False)); return 0
    print("%d models%s" % (len(ms), " matching %r" % a.filter if a.filter else ""))
    for m in ms[:a.limit]:
        r = m["raw"]
        if pv.name == "OpenRouter":
            pr = r.get("pricing") or {}
            print("%-50s ctx=%-8s in=%s out=%s /M" % (clean(m["id"]), clean(r.get("context_length", "?")),
                  fmt_price(per_m(pr.get("prompt"))), fmt_price(per_m(pr.get("completion")))))
        else:
            print("%-50s %s" % (clean(m["id"]), clean(r.get("display_name") or r.get("context_length") or "")))
    if len(ms) > a.limit: print("... %d more (use --filter or --limit)" % (len(ms) - a.limit))
    return 0


def blocked_input_file(path):
    """Refuse files that would leak secrets or never end: /proc, /sys, /dev, the private-secrets folder, env-like and key files."""
    spellings = [posixpath.normpath(str(p).replace("\\", "/")).lower()
                 for p in (path, os.path.realpath(path))]
    for real in spellings:
        for d in BLOCKED_DIRS:
            if real == d or real.startswith(d + "/"):
                return "files under %s are never sent to a model" % d
    names = {posixpath.basename(p).split(":")[0].rstrip(" .") for p in spellings}
    parts = {part.rstrip(" .") for p in spellings for part in p.split("/")}
    for base in names:
        if (base in (".env", "environ", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", ".netrc", ".npmrc", ".pgpass", ".git-credentials", ".pypirc")
                or base.startswith((".env.", "credentials", "secret", "service-account", "client_secret", "token", "apikey", "api_key"))
                or base.endswith((".env", ".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx"))
                or parts & {".ssh", ".aws", ".gnupg", ".kube", ".docker"}):
            return "environment, key and credential files are never sent to a model"
    return None


def read_text(path, what):
    why = blocked_input_file(path)
    if why: raise AipError("Refused %s file %s: %s." % (what, clean(path), why))
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode): raise AipError("%s file %s is not a regular file." % (what.capitalize(), clean(path)))
        if st.st_size > MAX_INPUT_BYTES: raise AipError("%s file %s is larger than %d MB; refused." % (what.capitalize(), clean(path), MAX_INPUT_BYTES // 1048576))
        with open(path, "rb") as f:
            data = f.read(MAX_INPUT_BYTES + 1)
        if len(data) > MAX_INPUT_BYTES: raise AipError("%s file %s is larger than %d MB; refused." % (what.capitalize(), clean(path), MAX_INPUT_BYTES // 1048576))
        return data.decode("utf-8")
    except FileNotFoundError:
        raise AipError("%s file not found: %s" % (what, clean(path)))
    except UnicodeDecodeError:
        raise AipError("Cannot read %s file %s: not valid UTF-8 text" % (what, clean(path)))
    except OSError as e:
        raise AipError("Cannot read %s file %s: %s" % (what, clean(path), e.strerror or "error"))


def cmd_chat(a):
    if not a.model.strip():
        raise AipError("Model name is empty.")
    if a.file and a.prompt is not None:
        raise AipError("Give either a prompt or --file, not both (nothing was sent).")
    if a.system and a.system_file:
        raise AipError("Give either --system or --system-file, not both (nothing was sent).")
    if a.file: prompt = read_text(a.file, "prompt")
    elif a.prompt is not None: prompt = a.prompt
    elif not sys.stdin.isatty():
        data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(data) > MAX_INPUT_BYTES: raise AipError("Input on stdin is larger than %d MB; refused." % (MAX_INPUT_BYTES // 1048576))
        try: prompt = data.decode("utf-8")
        except UnicodeDecodeError: raise AipError("Input on stdin is not valid UTF-8 text.")
    else: raise AipError("Give a prompt, --file, or stdin.")
    if not prompt.strip():
        raise AipError("The prompt is empty; nothing was sent.")
    msgs = []
    if a.system: msgs.append({"role": "system", "content": a.system})
    elif a.system_file: msgs.append({"role": "system", "content": read_text(a.system_file, "system prompt")})
    msgs.append({"role": "user", "content": prompt})
    pv = Prov(find_provider(load_defs(), a.provider), a.timeout)

    tin, pi, po, basis = estimate_parts(pv, a.model, msgs)
    for t in log_targets(): check_log_writable(t)   # fail closed: no record, no call
    return chat_with_budget(a, pv, msgs, tin, pi, po, basis)


def authorize_budget(a, pv, tin, pi, po, basis, conn):
    approved = bool(a.approve_cost)
    explicit = a.max_tokens is not None
    max_tokens = a.max_tokens if explicit else DEFAULT_MAX_TOKENS
    cap = load_config()["daily_cap_usd"]
    free = pi == 0 and po == 0
    spent = 0.0 if free else today_spend(conn=conn)
    est = (tin * pi + max_tokens * po) / 1e6
    note = ""
    if not explicit and not free:
        budget = min(COST_LIMIT if not approved else float("inf"), cap - spent)
        if est > budget:   # default size: shrink the answer allowance so a small call is not over-refused; the cap itself is unchanged
            n = fit_tokens(tin, pi, po, budget)
            if n >= MIN_AUTO_TOKENS:
                max_tokens = n; est = (tin * pi + max_tokens * po) / 1e6
                note = "; --max-tokens not given, lowered from %d to %d to fit" % (DEFAULT_MAX_TOKENS, n)
    print("[estimate] worst-case $%.4f (~%d input tokens + up to %d output; %s%s)" % (est, tin, max_tokens, clean(basis), note), file=sys.stderr)
    if est > COST_LIMIT and not approved:
        n = fit_tokens(tin, pi, po, COST_LIMIT)
        hint = "; or lower --max-tokens to %d" % n if explicit and n >= MIN_AUTO_TOKENS else ""
        raise AipError("Estimated worst-case cost $%.4f is over the $%.2f limit; nothing was sent. If the call is worth it rerun with "
                       "--approve-cost%s (or shorten the input)." % (est, COST_LIMIT, hint))
    if not free and spent + est > cap:   # applies even with --approve-cost
        raise AipError("Daily spend cap $%.2f (all bots, Central day) would be exceeded: $%.4f spent today + $%.4f estimated for this call; "
                       "nothing was sent. The cap resets at midnight Central." % (cap, spent, est))

    when = now_local()
    entry = {"ts": when.isoformat(timespec="seconds"), "when": stamp(when), "bot": bot_name(a.bot),
             "provider": pv.name, "model": a.model[:200], "est_cost": round(est, 6), "max_tokens": max_tokens,
             "approved_over_limit": approved and est > COST_LIMIT,
             "status": "error", "prompt_tokens": None, "completion_tokens": None, "cost": None, "cost_source": "none"}
    rid = uuid.uuid4().hex
    entry["reservation_id"] = rid
    conn.execute("INSERT INTO reservations VALUES (?, ?, ?, NULL, 'reserved')",
                 (rid, entry["ts"], est))
    return entry, max_tokens, rid


def chat_with_budget(a, pv, msgs, tin, pi, po, basis):
    with budget_transaction() as conn:
        entry, max_tokens, rid = authorize_budget(a, pv, tin, pi, po, basis, conn)
    # The reservation is committed before network I/O; no database lock spans the call.
    text = ""
    try:
        text, usage, reason = pv.chat(a.model, msgs, max_tokens, a.temperature)
        pt, ct = usage.get("prompt_tokens"), usage.get("completion_tokens")
        cost, source = usage.get("cost"), "reported"
        if cost is None:
            source = "none"
            try:
                pi, po, _ = price_for(pv, a.model, pt or 0)
                if pi == 0 and po == 0: cost, source = 0.0, "free endpoint"
                elif pt is not None and ct is not None: cost, source = (pt * pi + ct * po) / 1e6, "computed"
            except Exception:
                cost, source = None, "none"
        entry.update(prompt_tokens=pt, completion_tokens=ct, cost=None if cost is None else round(cost, 8), cost_source=source,
                     status="ok" if text.strip() else "empty")
    finally:
        try:
            settle_reservation(rid, entry)
        except AipError:
            # The original estimate remains reserved if settlement fails.
            print("aip: warning: budget reconciliation failed; reservation retained.", file=sys.stderr)
        failed = record_spend(entry)   # compatibility reporting; database retains charge even if this fails
    line = "[usage] model=%s prompt_tokens=%s completion_tokens=%s finish=%s" % (clean(a.model), pt, ct, clean(reason))
    if cost is not None: line += " cost=$%.6f (%s)" % (cost, source)
    if not text.strip():
        print(line, file=sys.stderr)
        if failed: print("aip: warning: could not write the spend log: %s" % ", ".join(clean(f) for f in failed), file=sys.stderr)
        raise AipError("%s returned an empty reply (finish=%s). A reasoning model may need a larger --max-tokens." % (pv.name, clean(reason)))
    print(clean(text, keep_newlines=True))
    print(line, file=sys.stderr)
    if failed:
        print("aip: error: the call was sent and answered but could NOT be written to the spend log (%s); tell Kevin: spend is unrecorded." % ", ".join(clean(f) for f in failed), file=sys.stderr)
        return 3
    return 0


def parse_repo(src):
    try:
        tree = ast.parse(src)
        defaults, special = {}, {}
        for n in ast.walk(tree):
            if isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "DEFAULTS" for t in n.targets):
                defaults = ast.literal_eval(n.value)
            if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "update" and getattr(getattr(n.func, "value", None), "id", "") == "REGISTRY":
                for k in n.keywords:
                    special[k.arg] = getattr(k.value, "id", "")
    except (SyntaxError, ValueError, TypeError, MemoryError, RecursionError):
        raise AipError("Could not safely parse the repo's providers.py.")
    if not isinstance(defaults, dict) or not defaults or not all(isinstance(k, str) and isinstance(v, str) for k, v in defaults.items()):
        raise AipError("DEFAULTS in the repo's providers.py is missing or not a plain name-to-URL table.")
    return defaults, special


def diff_defs(old, new):
    """Human-readable changes between two provider lists; empty list = no change."""
    o = {p["name"]: p for p in old}
    n = {p["name"]: p for p in new}
    out = []
    for name in sorted(n.keys() - o.keys()): out.append("ADDED provider %s (%s, %s)" % (name, n[name]["protocol"], n[name]["base_url"] or "no base URL"))
    for name in sorted(o.keys() - n.keys()): out.append("REMOVED provider %s" % name)
    for name in sorted(o.keys() & n.keys()):
        if o[name]["base_url"] != n[name]["base_url"]:
            out.append("CHANGED BASE URL for %s: %s -> %s" % (name, o[name]["base_url"] or "(none)", n[name]["base_url"] or "(none)"))
        if o[name]["protocol"] != n[name]["protocol"]:
            out.append("CHANGED PROTOCOL for %s: %s -> %s" % (name, o[name]["protocol"], n[name]["protocol"]))
    return out


def atomic_write(path, text):
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text); f.flush(); os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, str(path))
    except BaseException:
        with contextlib.suppress(OSError): os.unlink(tmp)
        raise


def remove_tree(path, ignore_errors=False):
    """Remove Git clones containing read-only objects on Windows."""
    def retry(func, name, info):
        if os.name == "nt" and isinstance(info[1], PermissionError) and not os.path.islink(name):
            try:
                os.chmod(name, stat.S_IREAD | stat.S_IWRITE)
                func(name)
                return
            except OSError:
                if ignore_errors:
                    return
                raise
        if not ignore_errors:
            raise info[1]
    if not os.path.lexists(path):
        return
    shutil.rmtree(path, onerror=retry)


def cmd_refresh(a):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    parent = CLONE.parent

    def git(*args):
        try:
            r = subprocess.run(["git", *args], env=env, timeout=a.timeout, capture_output=True, text=True)
        except subprocess.TimeoutExpired:
            raise AipError("git timed out after %ss (use --timeout)." % a.timeout)
        except FileNotFoundError:
            raise AipError("git is not installed.")
        if r.returncode != 0:
            verb = next((x for x in args if x in ("clone", "fetch", "merge", "rev-parse")), args[0])
            raise AipError("git %s failed: %s" % (verb, one_line(redact(r.stderr or r.stdout, []), 200)))
        return r.stdout.strip()

    def move_aside(kind):
        dest = parent / ("%s.old-%s-%09d-%s-%d" % (CLONE.name, time.strftime("%Y%m%d-%H%M%S"), int(time.time() * 1e9) % 10**9, kind, os.getpid()))
        os.replace(str(CLONE), str(dest))
        olds = sorted(p for p in parent.glob(CLONE.name + ".old-*") if p.is_dir())   # timestamp comes first, so name order = age
        for p in olds[:-2]:
            if p != dest: remove_tree(p, ignore_errors=True)   # keep the two newest copies we set aside, never the one just made
        return dest

    def fresh_clone(kind=None):
        tmp = parent / ("%s.new.%d" % (CLONE.name, os.getpid()))
        remove_tree(tmp, ignore_errors=True)
        try:
            git("clone", "-q", REPO_URL, str(tmp))
            git("-C", str(tmp), "rev-parse", "--verify", "HEAD")
            note = None
            if CLONE.exists(): note = move_aside(kind or "replaced")
            os.replace(str(tmp), str(CLONE))
            return note
        finally:
            remove_tree(tmp, ignore_errors=True)   # nothing half-made is ever left behind

    notes = []
    with flock(LOCK_FILE, wait=max(a.timeout * 2, 30)):
        for stale in parent.glob(CLONE.name + ".new.*"): remove_tree(stale, ignore_errors=True)   # from killed runs; we hold the lock
        if not CLONE.exists():
            fresh_clone()
        else:
            try:
                if not (CLONE / ".git").exists(): raise AipError("repo clone has no .git of its own")   # never fetch into an outer repository
                git("-C", str(CLONE), "rev-parse", "--verify", "HEAD"); healthy = True
            except AipError: healthy = False
            if not healthy:
                old = fresh_clone("broken"); notes.append("the old clone was damaged (interrupted clone?); re-cloned, old copy kept at %s" % old)
            else:
                git("-C", str(CLONE), "fetch", "-q", "origin", "HEAD")   # network failure stops here; nothing is changed
                try:
                    git("-C", str(CLONE), "merge", "--ff-only", "-q", "FETCH_HEAD")
                except AipError:
                    old = fresh_clone("diverged"); notes.append("the upstream history was rewritten (force-push?); re-cloned, old copy kept at %s" % old)
        commit = git("-C", str(CLONE), "rev-parse", "HEAD")
        pyfile = CLONE / "src/api_providers/providers.py"
        try:
            tree_entry = git("-C", str(CLONE), "ls-tree", "HEAD", "--", "src/api_providers/providers.py")
            if tree_entry.startswith("120000 "):
                raise AipError("providers.py in the clone is a Git symlink; refused.")
            if pyfile.is_symlink() or not str(os.path.realpath(pyfile)).startswith(str(os.path.realpath(CLONE)) + os.sep):
                raise AipError("providers.py in the clone is a symlink or points outside the clone; refused.")
            if pyfile.stat().st_size > 1024 * 1024:
                raise AipError("providers.py in the clone is larger than 1 MB; refused.")
            src = pyfile.read_text()
        except FileNotFoundError:
            raise AipError("providers.py not found in the repo clone.")
        except (OSError, UnicodeDecodeError):
            raise AipError("providers.py in the clone is unreadable.")
        defaults, special = parse_repo(src)
        provs = []
        for name, url in defaults.items():
            if url: validate_base_url(url, "repo base URL for %s" % clean(name))
            cls = special.get(name.replace(" ", ""), "")
            proto = {"AnthropicAdapter": "anthropic", "OllamaAdapter": "ollama"}.get(cls, "openai")
            provs.append({"name": name, "base_url": url, "protocol": proto, "env_var": envname(name)})
        baseline, damaged = None, False
        for path in (DEFS, LASTGOOD):
            try: baseline = read_defs(path); break
            except AipError:
                if path == DEFS and (DEFS.exists() or DEFS.is_symlink()): damaged = True
        if baseline is not None:
            changes = diff_defs(baseline["providers"], provs)
            if damaged: notes.append("providers.json was damaged; compared against the last reviewed copy (%s)" % LASTGOOD.name)
        else:
            changes = ["NO REVIEWED BASELINE (providers.json is %s and there is no %s): all %d providers would be new" % (
                "damaged" if damaged else "missing", LASTGOOD.name, len(provs))]
        for n in notes: print("note: " + n)
        if changes and not a.accept_changes:
            print("refresh found %d provider change(s) in %s @ %s; NOT APPLIED. Show Kevin, then rerun with --accept-changes:" % (len(changes), REPO_URL, commit[:10]))
            for c in changes: print("  " + clean(c))
            return 3
        text = json.dumps({"source": REPO_URL, "commit": commit, "file": "src/api_providers/providers.py", "providers": provs}, indent=1) + "\n"
        if baseline is not None and changes:   # keep what was replaced, so an accepted change can be rolled back
            atomic_write(PREVIOUS, json.dumps(baseline, indent=1) + "\n")
        atomic_write(DEFS, text)
        atomic_write(LASTGOOD, text)
    print("refreshed %d providers from %s @ %s" % (len(provs), REPO_URL, commit[:10]))
    for c in changes: print("  applied: " + clean(c))
    if not changes and baseline is not None and baseline.get("commit") == commit: print("  no changes since the last refresh")
    return 0


# ---------------------------------------------------------------- CLI

class QuietParser(argparse.ArgumentParser):
    def error(self, message):
        print("aip: error: %s (see: aip.py --help)" % one_line(message), file=sys.stderr)
        raise SystemExit(2)


def pos_int(s):
    try: v = int(s)
    except ValueError: raise argparse.ArgumentTypeError("%r is not a whole number" % clean(s)[:40])
    if v < 1: raise argparse.ArgumentTypeError("must be 1 or more (got %d)" % v)
    return v


def days_val(s):
    v = pos_int(s)
    if v > 36500: raise argparse.ArgumentTypeError("must be at most 36500 days")
    return v


def timeout_val(s):
    try: v = float(s)
    except ValueError: raise argparse.ArgumentTypeError("%r is not a number" % clean(s)[:40])
    if not (0 < v <= MAX_TIMEOUT): raise argparse.ArgumentTypeError("timeout must be above 0 and at most %d seconds" % MAX_TIMEOUT)
    return v


def temp_val(s):
    try: v = float(s)
    except ValueError: raise argparse.ArgumentTypeError("%r is not a number" % clean(s)[:40])
    if not (0 <= v <= 2): raise argparse.ArgumentTypeError("temperature must be between 0 and 2")
    return v


def build_parser():
    ap = QuietParser(prog="aip.py", description=__doc__.split("\n")[0], allow_abbrev=False)
    sp = ap.add_subparsers(dest="cmd", required=True, parser_class=QuietParser)
    common = QuietParser(add_help=False, allow_abbrev=False)
    common.add_argument("--timeout", type=timeout_val, default=DEFAULT_TIMEOUT, help="seconds for a whole request (default %d, max %d)" % (DEFAULT_TIMEOUT, MAX_TIMEOUT))
    sp.add_parser("providers", allow_abbrev=False, help="list providers and whether key env vars are set").set_defaults(f=cmd_providers)
    m = sp.add_parser("models", parents=[common], allow_abbrev=False, help="list live models"); m.set_defaults(f=cmd_models)
    m.add_argument("provider"); m.add_argument("--filter"); m.add_argument("--limit", type=pos_int, default=50)
    m.add_argument("--sort-price", action="store_true", help="OpenRouter: cheapest output price first, variable-price last")
    m.add_argument("--json", action="store_true")
    c = sp.add_parser("chat", parents=[common], allow_abbrev=False, help="send a prompt (cost-estimated and logged)"); c.set_defaults(f=cmd_chat)
    c.add_argument("provider"); c.add_argument("model"); c.add_argument("prompt", nargs="?")
    c.add_argument("--file", help="read the prompt from this text file (use it INSTEAD of a prompt argument)")
    c.add_argument("--system"); c.add_argument("--system-file")
    c.add_argument("--max-tokens", type=pos_int, default=None, help="answer size cap (default %d, lowered automatically to fit the $%.2f guard)" % (DEFAULT_MAX_TOKENS, COST_LIMIT)); c.add_argument("--temperature", type=temp_val)
    c.add_argument("--approve-cost", "--kevin-approved", dest="approve_cost", action="store_true",
                   help="ONLY after Kevin approved: allow an estimated cost over $%.2f" % COST_LIMIT)
    c.add_argument("--bot", help="name recorded in the spend log (default: $AIP_BOT or $USER)")
    s = sp.add_parser("spend", parents=[common], allow_abbrev=False, help="summarize the shared spend log"); s.set_defaults(f=cmd_spend)
    s.add_argument("--days", type=days_val, default=7); s.add_argument("--json", action="store_true")
    s.add_argument("--live", action="store_true", help="also ask OpenRouter for the key's live usage and limit")
    r = sp.add_parser("refresh", parents=[common], allow_abbrev=False, help="re-pull the repo and rebuild providers.json (locked, atomic, reviewed)")
    r.set_defaults(f=cmd_refresh)
    r.add_argument("--accept-changes", action="store_true", help="apply changed/added/removed providers after Kevin reviewed them")
    return ap


def main(argv=None):
    try:
        a = build_parser().parse_args(argv)
        return a.f(a) or 0
    except AipError as e:
        print("aip: error: %s" % one_line(redact(e), 700), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("aip: interrupted", file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 0
    except OSError as e:
        print("aip: error: %s" % one_line(redact(e.strerror or e)), file=sys.stderr)
        return 1
    except Exception as e:  # last resort: never show a traceback or a key
        print("aip: unexpected error: %s: %s" % (type(e).__name__, one_line(redact(e))), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
