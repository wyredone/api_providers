"""Model types, capability tags, prices, context size and dates, read from provider model lists.

Standard library only. The standalone CLI carries a byte-for-byte copy in cli/categories.py
(checked by tools/sync_cli.py), so edit this file, never the copy.

Types (what a model makes or does): chat, vision (chat that also reads images), image, video,
tts (text to speech), stt (speech to text), music, embedding, rerank, moderation, other.
A model can have more than one type, for example chat + vision, or image + chat for a model that
answers in text and pictures. Its first type is its main one (ModelInfo.category). "audio" still
works as a filter and means tts, stt or music.

Types are decided in this order, first match wins:
  1. Provider metadata: OpenRouter's architecture.input_modalities / output_modalities or modality
     string, a "type" field (Together, LM Studio), a capabilities list (Ollama) or dict (Mistral),
     Ollama details.family for embedding families.
  2. Words in the model ID (dall-e, gpt-image, sora, whisper, tts, lyria, embed, rerank, ...).
  3. Otherwise "chat", since most listed models are text models.
Vision comes from input metadata when the provider gives it, else from well-known model names.

Capability tags (tools, json, reasoning, vision, long_context) are True, False or None. None means
the provider gave no data; a capability filter keeps only models where the tag is True, so models
without data are hidden while that filter is on. The same goes for prices under a price cap.
"""
import datetime
import math
import re

ALL = "all"
TYPES = ("chat", "vision", "image", "video", "tts", "stt", "music", "embedding", "rerank", "moderation", "other")
CATEGORIES = TYPES  # older name, kept for callers of 2.1
GROUPS = {"audio": ("tts", "stt", "music")}
LABELS = {
    ALL: "All types",
    "chat": "Chat / text",
    "vision": "Vision (image input)",
    "image": "Image generation",
    "video": "Video generation",
    "audio": "Audio (any)",
    "tts": "Text to speech",
    "stt": "Speech to text",
    "music": "Music",
    "embedding": "Embeddings",
    "rerank": "Rerank",
    "moderation": "Moderation",
    "other": "Other",
}
FILTERS = (ALL, "chat", "vision", "image", "video", "audio", "tts", "stt", "music", "embedding", "rerank",
           "moderation", "other")
_ALIASES = {
    "": ALL, "any": ALL, "*": ALL,
    "text": "chat", "llm": "chat", "language": "chat", "code": "chat", "completion": "chat",
    "vlm": "vision", "image-input": "vision", "multimodal": "vision",
    "images": "image", "img": "image", "image-generation": "image",
    "videos": "video", "video-generation": "video",
    "speech": "audio", "voice": "audio", "sound": "audio",
    "text-to-speech": "tts", "transcription": "stt", "transcribe": "stt", "speech-to-text": "stt", "asr": "stt",
    "songs": "music",
    "embeddings": "embedding", "embed": "embedding",
    "reranker": "rerank", "reranking": "rerank",
    "moderations": "moderation", "safety": "moderation", "guard": "moderation",
}

# Values that providers put in a model's "type" field, mapped to types.
_TYPE_FIELD = {
    "chat": ("chat",), "language": ("chat",), "code": ("chat",), "llm": ("chat",), "vlm": ("chat", "vision"),
    "image": ("image",), "images": ("image",),
    "video": ("video",),
    "audio": ("tts", "stt"), "tts": ("tts",), "speech": ("tts",),
    "stt": ("stt",), "transcribe": ("stt",), "transcription": ("stt",),
    "music": ("music",),
    "embedding": ("embedding",), "embeddings": ("embedding",),
    "rerank": ("rerank",), "moderation": ("moderation",), "classifier": ("moderation",),
}

# Words in a model ID (split on - _ / . : @ and spaces). Checked in this order; a word matches when it
# equals one of the names or starts with one of the prefixes.
_ID_RULES = (
    (("video",), {"sora", "veo", "kling", "seedance", "hailuo", "pika", "video", "videos", "ltxv", "mochi",
                  "runway", "gen4", "luma"},
                 ("wan2", "cogvideo", "hunyuanvideo", "stepvideo")),
    (("image",), {"dall", "dalle", "imagen", "image", "images", "diffusion", "midjourney", "ideogram", "recraft",
                  "seedream", "kandinsky", "playground", "hidream", "photon", "riverflow", "img"},
                 ("flux", "sdxl", "sd3", "sd1")),
    (("music",), {"lyria", "music", "suno", "udio"}, ("musicgen",)),
    (("stt",), {"transcribe", "transcription", "stt", "asr", "chirp"}, ("whisper",)),
    (("tts",), {"tts", "speech", "voice", "orpheus", "bark", "elevenlabs"}, ("kokoro",)),
    (("tts", "stt"), {"audio", "realtime"}, ()),
    (("rerank",), set(), ("rerank",)),
    (("embedding",), {"bge", "e5", "gte", "minilm", "mpnet", "colbert"}, ("embed",)),
    (("moderation",), {"guard", "shieldgemma"}, ("moderation",)),
    (("other",), {"davinci", "babbage"}, ()),
)
# Chat models known to read images when the provider says nothing about inputs (best guess by name).
_VISION_WORDS = {"vision", "vl", "llava", "bakllava", "pixtral", "moondream", "4o", "4v"}
_VISION_PREFIXES = ("gemini", "claude", "gemma3", "llama4", "minicpm", "llava")
_VISION_ID = re.compile(r"(^|/)(gpt-(4\.1|4\.5|5)|o[34])([-.:]|$)")
# Models known to reason step by step when the provider says nothing (best guess by name).
_REASONING_WORDS = {"r1", "qwq", "thinking", "reasoning", "reasoner", "magistral"}
_REASONING_ID = re.compile(r"(^|/)(o[134]|gpt-5)([-.:]|$)")
_SPLIT = re.compile(r"[\s\-_/.:@]+")
_EMBEDDING_FAMILIES = {"bert", "nomic-bert", "xlm-roberta", "jina-bert"}

CAPABILITIES = ("tools", "json", "reasoning", "vision", "long_context")
CAPABILITY_LABELS = {
    "tools": "Tools",
    "json": "JSON mode",
    "reasoning": "Reasoning",
    "vision": "Image input",
    "long_context": "Long context",
}
_CAP_ALIASES = {
    "tool": "tools", "function": "tools", "functions": "tools", "function-calling": "tools", "tool-calling": "tools",
    "json-mode": "json", "structured": "json", "structured-outputs": "json", "response-format": "json",
    "think": "reasoning", "thinking": "reasoning",
    "image-input": "vision", "images": "vision", "image": "vision",
    "long": "long_context", "long-context": "long_context", "context": "long_context",
}
LONG_CONTEXT = 100000  # tokens; a context window at least this big counts as long context

SORTS = ("default", "name", "price", "context", "newest")
SORT_LABELS = {
    "default": "Provider order",
    "name": "Name (A-Z)",
    "price": "Price (cheapest first)",
    "context": "Context (largest first)",
    "newest": "Newest first",
}
_SORT_ALIASES = {"": "default", "none": "default", "provider": "default", "id": "name", "a-z": "name",
                 "cheapest": "price", "cost": "price", "ctx": "context", "context-size": "context",
                 "new": "newest", "date": "newest", "recent": "newest", "created": "newest"}


def _key(text):
    return text.strip().lower().replace("_", "-").replace(" ", "-")


def parse_category(value):
    """Canonical type, group ("audio") or "all" for a name, label or common alias; ValueError when unknown."""
    if value is None:
        return ALL
    if not isinstance(value, str):
        raise ValueError("Model category must be text.")
    text = value.strip().lower()
    if text in LABELS:
        return text
    for key, name in LABELS.items():
        if text == name.lower():
            return key
    if text in _ALIASES:
        return _ALIASES[text]
    if _key(text) in _ALIASES:
        return _ALIASES[_key(text)]
    raise ValueError("Unknown model category %r; use one of: %s." % (value, ", ".join(FILTERS)))


def label(category):
    """Display label for a type, group or "all"."""
    return LABELS.get(category, LABELS["other"])


def parse_capability(value):
    """Canonical capability tag for a name, label or alias; ValueError when unknown."""
    if not isinstance(value, str):
        raise ValueError("Capability must be text.")
    text = _key(value)
    for key in CAPABILITIES:
        if text == _key(key) or text == _key(CAPABILITY_LABELS[key]):
            return key
    if text in _CAP_ALIASES:
        return _CAP_ALIASES[text]
    raise ValueError("Unknown capability %r; use one of: %s." % (value, ", ".join(CAPABILITIES)))


def parse_capabilities(values):
    """List of tags from None, one string (commas allowed) or an iterable; duplicates dropped, order kept."""
    if values is None:
        return []
    if isinstance(values, str):
        values = values.split(",")
    found = []
    for value in values:
        if isinstance(value, str) and not value.strip():
            continue
        tag = parse_capability(value)
        if tag not in found:
            found.append(tag)
    return found


def parse_sort(value):
    """Canonical sort key for a name, label or alias; ValueError when unknown."""
    if value is None:
        return "default"
    if not isinstance(value, str):
        raise ValueError("Sort must be text.")
    text = value.strip().lower()
    if text in SORTS:
        return text
    for key, name in SORT_LABELS.items():
        if text == name.lower():
            return key
    if _key(text) in _SORT_ALIASES:
        return _SORT_ALIASES[_key(text)]
    raise ValueError("Unknown sort %r; use one of: %s." % (value, ", ".join(SORTS)))


def parse_price(value, what="price"):
    """A price cap: None for empty, else a finite number of dollars >= 0; ValueError otherwise."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise ValueError("Max %s must be a number." % what)
    try:
        number = float(value.strip().lstrip("$")) if isinstance(value, str) else float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Max %s must be a number." % what) from None
    if not math.isfinite(number) or number < 0:
        raise ValueError("Max %s must be zero or more." % what)
    return number


# ---------------------------------------------------------------- types

def _words(model_id):
    return [w for w in _SPLIT.split((model_id or "").strip().lower()) if w]


def _order(types):
    """Main type first, the rest in TYPES order; vision always comes with chat."""
    found = []
    for kind in types:
        if kind not in found:
            found.append(kind)
    if "vision" in found and "chat" not in found:
        found.append("chat")
    if found and found[0] == "vision":
        found.remove("chat")
        found.insert(0, "chat")
    rest = sorted(found[1:], key=TYPES.index)
    return tuple(found[:1] + rest)


def _clean_set(values):
    return {str(x).strip().lower() for x in values if isinstance(x, str) and x.strip()}


def _from_modalities(inputs, outputs):
    """Types from input and output modality names, or None when outputs are unknown."""
    outputs = _clean_set(outputs)
    if not outputs:
        return None
    inputs = _clean_set(inputs)
    found = []
    if "video" in outputs:
        found.append("video")
    if "image" in outputs:
        found.append("image")
    if "music" in outputs:
        found.append("music")
    if outputs & {"audio", "speech"}:
        found.append("tts")
    if "transcription" in outputs:
        found.append("stt")
    if outputs & {"embeddings", "embedding"}:
        found.append("embedding")
    if "rerank" in outputs:
        found.append("rerank")
    if outputs & {"moderation", "decisions"}:
        found.append("moderation")
    if "text" in outputs:
        found.append("chat")
        if "audio" in inputs:
            found.append("stt")
        if "image" in inputs:
            found.append("vision")
    if not found:
        found.append("other")
    return _order(found)


def _openrouter_types(arch):
    if not isinstance(arch, dict):
        return None
    inputs = arch.get("input_modalities") if isinstance(arch.get("input_modalities"), list) else []
    outputs = arch.get("output_modalities")
    if isinstance(outputs, list):
        found = _from_modalities(inputs, outputs)
        if found:
            return found
    modality = arch.get("modality")
    if isinstance(modality, str) and "->" in modality:
        left, right = modality.split("->", 1)
        return _from_modalities(inputs or left.split("+"), right.split("+"))
    return None


def _input_info(metadata):
    """True/False when the metadata says whether a model reads images, else None."""
    if not isinstance(metadata, dict):
        return None
    arch = metadata.get("architecture")
    if isinstance(arch, dict):
        inputs = arch.get("input_modalities")
        if isinstance(inputs, list) and _clean_set(inputs):
            return "image" in _clean_set(inputs)
        modality = arch.get("modality")
        if isinstance(modality, str) and "->" in modality:
            return "image" in _clean_set(modality.split("->", 1)[0].split("+"))
    caps = metadata.get("capabilities")
    if isinstance(caps, list) and _clean_set(caps):
        return "vision" in _clean_set(caps)
    if isinstance(caps, dict) and isinstance(caps.get("vision"), bool):
        return caps["vision"]
    return None


def _metadata_types(metadata):
    if not isinstance(metadata, dict):
        return None
    found = _openrouter_types(metadata.get("architecture"))
    if found:
        return found
    kind = metadata.get("type")
    if isinstance(kind, str) and kind.strip().lower() in _TYPE_FIELD:
        return _order(_TYPE_FIELD[kind.strip().lower()])
    caps = metadata.get("capabilities")
    if isinstance(caps, list):
        caps = _clean_set(caps)
        if "embedding" in caps and "completion" not in caps:
            return ("embedding",)
        if "image" in caps and "completion" not in caps:
            return ("image",)
    if isinstance(caps, dict):
        on = {str(k).lower() for k, v in caps.items() if v is True}
        if "classification" in on and "completion_chat" not in on:
            return ("moderation",)
    details = metadata.get("details")
    if isinstance(details, dict):
        families = [details.get("family")] + (details.get("families") if isinstance(details.get("families"), list) else [])
        if any(isinstance(f, str) and f.lower() in _EMBEDDING_FAMILIES for f in families):
            return ("embedding",)
    return None


def _id_types(model_id):
    words = _words(model_id)
    for kinds, names, prefixes in _ID_RULES:
        if any(w in names or (prefixes and w.startswith(prefixes)) for w in words):
            return kinds
    return None


def _vision_by_name(model_id):
    text = (model_id or "").strip().lower()
    return bool(_VISION_ID.search(text) or any(w in _VISION_WORDS or w.startswith(_VISION_PREFIXES) for w in _words(text)))


def model_types(model_id, metadata=None):
    """Every type of one model, main type first (see the module notes for the order of evidence)."""
    found = _metadata_types(metadata)
    if found is None:
        found = _id_types(model_id) or ("chat",)
    if "chat" in found and "vision" not in found:
        reads_images = _input_info(metadata)
        if reads_images is None and found[0] == "chat":
            reads_images = _vision_by_name(model_id)
        if reads_images:
            found = _order(found + ("vision",))
    return found


def model_category(model_id, metadata=None):
    """Main type of one model: the first of model_types()."""
    return model_types(model_id, metadata)[0]


def matches(types, wanted):
    """True when a model with `types` (one type or several) belongs under the filter `wanted`
    (a type, the "audio" group or "all")."""
    wanted = parse_category(wanted)
    if wanted == ALL:
        return True
    have = (types,) if isinstance(types, str) else tuple(types)
    return any(kind in have for kind in GROUPS.get(wanted, (wanted,)))


def counts(categories):
    """Number of models per main type, in TYPES order, for the given iterable of types."""
    tally = dict.fromkeys(TYPES, 0)
    for category in categories:
        tally[category if category in tally else "other"] += 1
    return tally


# ---------------------------------------------------------------- numbers from metadata

def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value.strip() if isinstance(value, str) else value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def context_length(metadata):
    """Context window in tokens from common provider fields, or None."""
    if not isinstance(metadata, dict):
        return None
    candidates = [metadata.get(k) for k in ("context_length", "context_window", "max_context_length",
                                            "max_input_tokens", "max_model_len", "input_token_limit")]
    top = metadata.get("top_provider")
    if isinstance(top, dict):
        candidates.append(top.get("context_length"))
    for value in candidates:
        number = _number(value)
        if number is not None and number > 0:
            return int(number)
    return None


def _price(value, scale=1.0):
    number = _number(value)
    return None if number is None or number < 0 else number * scale


def prices(metadata):
    """{"input", "output"} in dollars per million tokens and {"image"} in dollars per generated image,
    each None when the provider gives no price (or a variable one, like OpenRouter's -1 routers)."""
    found = {"input": None, "output": None, "image": None}
    pricing = metadata.get("pricing") if isinstance(metadata, dict) else None
    if not isinstance(pricing, dict):
        return found
    if set(pricing) & {"prompt", "completion", "image_output", "request", "internal_reasoning"}:
        # OpenRouter: dollars per token; "image_output" is per generated image when given.
        found["input"] = _price(pricing.get("prompt"), 1e6)
        found["output"] = _price(pricing.get("completion"), 1e6)
        found["image"] = _price(pricing.get("image_output"))
    else:
        # Together and similar: dollars per million tokens.
        found["input"] = _price(pricing.get("input"))
        found["output"] = _price(pricing.get("output"))
        found["image"] = _price(pricing.get("per_image", pricing.get("image")))
    return found


_FRACTION = re.compile(r"(\.\d{1,6})\d*")
_DIGITS = re.compile(r"^\d+(\.\d+)?$")


def created(metadata):
    """When the model was published (or, for Ollama, pulled), as a Unix timestamp, or None."""
    if not isinstance(metadata, dict):
        return None
    for key in ("created", "created_at", "modified_at", "release_date"):
        value = metadata.get(key)
        if isinstance(value, str) and not _DIGITS.match(value.strip()):
            text = value.strip().replace("Z", "+00:00").replace(" ", "T", 1)
            text = _FRACTION.sub(lambda m: m.group(1).ljust(7, "0"), text, count=1)
            try:
                when = datetime.datetime.fromisoformat(text)
            except ValueError:
                continue
            if when.tzinfo is None:
                when = when.replace(tzinfo=datetime.timezone.utc)
            return when.timestamp()
        number = _number(value)
        if number is not None and number > 0:
            return number / 1000 if number > 1e11 else number  # milliseconds -> seconds
    return None


# ---------------------------------------------------------------- capabilities

def capabilities(model_id, metadata=None, long_context=LONG_CONTEXT, types=None):
    """{tag: True / False / None} for every tag in CAPABILITIES; None means no data."""
    types = tuple(types) if types else model_types(model_id, metadata)
    found = dict.fromkeys(CAPABILITIES)
    meta = metadata if isinstance(metadata, dict) else {}
    params = meta.get("supported_parameters")
    if isinstance(params, list):  # OpenRouter
        params = _clean_set(params)
        found["tools"] = bool(params & {"tools", "tool_choice"})
        found["json"] = bool(params & {"response_format", "structured_outputs"})
        found["reasoning"] = bool(params & {"reasoning", "include_reasoning", "reasoning_effort"})
    caps = meta.get("capabilities")
    if isinstance(caps, list) and _clean_set(caps):  # Ollama /api/show
        caps = _clean_set(caps)
        found["tools"] = "tools" in caps
        found["reasoning"] = "thinking" in caps
    elif isinstance(caps, dict) and isinstance(caps.get("function_calling"), bool):  # Mistral
        found["tools"] = caps["function_calling"]
    if found["reasoning"] is None:
        text = (model_id or "").strip().lower()
        if _REASONING_ID.search(text) or any(w in _REASONING_WORDS for w in _words(text)):
            found["reasoning"] = True
    if "vision" in types:
        found["vision"] = True
    elif "chat" not in types or _input_info(metadata) is False:
        found["vision"] = False
    size = context_length(metadata)
    if size is not None:
        found["long_context"] = size >= long_context
    if "chat" not in types:
        for tag in ("tools", "json", "reasoning"):
            if found[tag] is None:
                found[tag] = False
    return found


# ---------------------------------------------------------------- choosing models

def _parts(model):
    """(id, name, metadata) for a ModelInfo-like object or a {"id", "raw"/"metadata", "name"} dict."""
    if isinstance(model, dict):
        meta = model.get("raw", model.get("metadata", {}))
        meta = meta if isinstance(meta, dict) else {}
        return str(model.get("id", "")), str(model.get("name") or meta.get("name") or ""), meta
    meta = getattr(model, "metadata", None)
    return str(getattr(model, "id", "")), str(getattr(model, "name", "") or ""), meta if isinstance(meta, dict) else {}


def search_matches(query, model_id, name=""):
    """True when every word of `query` appears (any case) in the model ID or name."""
    words = (query or "").lower().split()
    text = ("%s %s" % (model_id or "", name or "")).lower()
    return all(w in text for w in words)


class Facts:
    """Everything the filter knows about one model."""
    __slots__ = ("model", "id", "name", "types", "capabilities", "prices", "context", "created")

    def __init__(self, model, fallback_price=None, long_context=LONG_CONTEXT):
        self.model = model
        self.id, self.name, meta = _parts(model)
        self.types = model_types(self.id, meta)
        self.capabilities = capabilities(self.id, meta, long_context, self.types)
        self.prices = prices(meta)
        if fallback_price and (self.prices["input"] is None or self.prices["output"] is None):
            extra = fallback_price(self.id)
            if extra:
                if self.prices["input"] is None:
                    self.prices["input"] = extra[0]
                if self.prices["output"] is None:
                    self.prices["output"] = extra[1]
        self.context = context_length(meta)
        self.created = created(meta)


def _sort_key(sort):
    if sort == "name":
        return lambda f: f.id.lower()
    if sort == "price":
        def key(f):
            p = f.prices
            if p["output"] is not None and p["input"] is not None:
                return (0, p["output"], p["input"], f.id.lower())
            if p["image"] is not None:
                return (1, p["image"], 0, f.id.lower())
            return (2, 0, 0, f.id.lower())
        return key
    if sort == "context":
        return lambda f: (f.context is None, -(f.context or 0), f.id.lower())
    if sort == "newest":
        return lambda f: (f.created is None, -(f.created or 0), f.id.lower())
    return None


def select(models, category=None, capabilities=None, search=None, sort=None, max_input_price=None,
           max_output_price=None, max_image_price=None, fallback_price=None, long_context=LONG_CONTEXT,
           report=None):
    """Models that pass every filter, sorted. Works on ModelInfo items or {"id", "raw"} dicts.

    category: a type, "audio" or "all". capabilities: tags that must all be True. search: words that
    must all appear in the ID or name. sort: one of SORTS (models without the value go last). Price
    caps are dollars per million tokens (input / output) or per image; a model without that price is
    hidden while its cap is set. fallback_price(model_id) -> (input, output) per million tokens, or
    None, fills token prices the provider did not give. When `report` is a dict it gets "total",
    "shown" and "no_data" (models hidden only because a wanted capability or price was unknown).
    """
    wanted = parse_category(category)
    tags = parse_capabilities(capabilities)
    order = parse_sort(sort)
    limits = {"input": parse_price(max_input_price, "input price"),
              "output": parse_price(max_output_price, "output price"),
              "image": parse_price(max_image_price, "image price")}
    kept, no_data, total = [], 0, 0
    for model in models:
        total += 1
        facts = Facts(model, fallback_price, long_context)
        if not matches(facts.types, wanted) or not search_matches(search, facts.id, facts.name):
            continue
        unknown = failed = False
        for tag in tags:
            value = facts.capabilities.get(tag)
            if value is None:
                unknown = True
            elif value is not True:
                failed = True
        for part, limit in limits.items():
            if limit is not None:
                value = facts.prices[part]
                if value is None:
                    unknown = True
                elif value > limit:
                    failed = True
        if failed:
            continue
        if unknown:
            no_data += 1
            continue
        kept.append(facts)
    key = _sort_key(order)
    if key:
        kept.sort(key=key)
    if isinstance(report, dict):
        report.update(total=total, shown=len(kept), no_data=no_data)
    return [f.model for f in kept]


def describe(model, fallback_price=None, long_context=LONG_CONTEXT):
    """Plain dict of what the filter knows about one model (for JSON output and debugging)."""
    facts = Facts(model, fallback_price, long_context)
    return {"types": list(facts.types), "capabilities": facts.capabilities, "prices": facts.prices,
            "context_length": facts.context, "created": facts.created}
