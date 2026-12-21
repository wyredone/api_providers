"""Pure standard-library pricing policy shared by the CLI and reusable engine.
Rates are inherited approximate configuration, not verified current vendor prices.
No network requests or credentials are accessed by this module.
"""
import math
import re
from urllib.parse import urlparse

DEFAULT_MAX_TOKENS = 1024
MAX_COST_CLAIM = 1000.0
FALLBACK_FLOOR = (30.0, 180.0)

PRICE_TABLE = {
    "claude-sonnet-5.5": (2.0, 10.0, []),
    "claude-haiku-5.5": (0.10, 0.50, [(100000, 0.50, 2.50)]),
    "gpt-6-luna": (0.05, 0.25, []),
    "gpt-6.1-terra": (0.50, 2.50, []),
    "gemini-4-hydrogen": (1.5, 7.5, []),
    "gemini-4-neon": (3.0, 15.0, []),
}


def is_local(url):
    """True only for the literal loopback names. No *.localhost (DNS may answer for it), no look-alikes."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in ("localhost", "127.0.0.1", "::1")


def is_free_endpoint(name, base):
    """Kevin's final policy (Dec 11, 2026): ONLY Ollama on a loopback address is free (no cost check). Everything else is priced."""
    try:
        return name == "Ollama" and is_local(base)
    except (ValueError, TypeError):
        return False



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


def price_for(provider, base, model, tin=0, catalog=None):
    """(in_per_M, out_per_M, basis) for the estimate and for computed costs. Tier prices apply for a prompt of `tin` tokens."""
    if is_free_endpoint(provider, base):
        return 0.0, 0.0, "free local endpoint (Ollama on loopback)"
    cat = None
    if provider == "OpenRouter":
        cat = catalog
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


def estimate_parts(provider, base, model, messages, catalog=None):
    """(input tokens, in price per M, out price per M, basis) at the tier price that input reaches."""
    tin = input_tokens_upper(messages)
    pi, po, basis = price_for(provider, base, model, tin, catalog)
    return tin, pi, po, basis


def estimate_cost(provider, base, model, messages, max_tokens, catalog=None):
    """Worst case: pessimistic input tokens plus the full max_tokens produced, at the tier price that input reaches."""
    tin, pi, po, basis = estimate_parts(provider, base, model, messages, catalog)
    return (tin * pi + max_tokens * po) / 1e6, tin, basis


def fit_tokens(tin, pi, po, budget):
    """Largest output size (capped at the default) whose worst case stays within `budget` dollars; 0 if none fits."""
    if po <= 0: return DEFAULT_MAX_TOKENS
    room = budget - tin * pi / 1e6
    return max(0, min(DEFAULT_MAX_TOKENS, int(room * 1e6 / po))) if room > 0 else 0

def calculate_cost(provider, base, model, usage, catalog=None):
    """Return (USD cost or None, provenance); never treat missing tokens as zero."""
    cost = as_cost(usage.get("cost"))
    if cost is not None:
        return cost, "reported"
    pt = as_int(usage.get("prompt_tokens", usage.get("input_tokens")))
    ct = as_int(usage.get("completion_tokens", usage.get("output_tokens")))
    pi, po, basis = price_for(provider, base, model, pt or 0, catalog)
    if is_free_endpoint(provider, base):
        return 0.0, "free endpoint"
    if pt is None or ct is None:
        return None, "none"
    return (pt * pi + ct * po) / 1e6, "computed"
