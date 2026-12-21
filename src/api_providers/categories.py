"""Model categories: what kind of output a model makes (chat text, images, video, audio, embeddings).

Standard library only. The standalone CLI carries a byte-for-byte copy in cli/categories.py
(checked by tools/sync_cli.py), so edit this file, never the copy.

A model's category is decided in this order, first match wins:
  1. Provider metadata about output: OpenRouter's architecture.output_modalities or modality string.
  2. A provider "type" field (Together-style "image", "embedding", ...; LM Studio "embeddings").
  3. A capabilities list (Ollama /api/show style: "embedding", "completion").
  4. Ollama details.family for embedding model families (bert, nomic-bert).
  5. Words in the model ID (dall-e, gpt-image, imagen, sora, veo, whisper, tts, embedding, ...).
  6. Otherwise "chat", since most listed models are text models.
"""
import re

ALL = "all"
CATEGORIES = ("chat", "image", "video", "audio", "embedding", "other")
LABELS = {
    ALL: "All types",
    "chat": "Chat / text",
    "image": "Image generation",
    "video": "Video generation",
    "audio": "Audio / speech",
    "embedding": "Embeddings",
    "other": "Other",
}
_ALIASES = {
    "": ALL, "any": ALL, "*": ALL,
    "text": "chat", "llm": "chat", "vlm": "chat", "language": "chat", "code": "chat", "completion": "chat",
    "images": "image", "img": "image", "image-generation": "image",
    "videos": "video", "video-generation": "video",
    "speech": "audio", "tts": "audio", "stt": "audio", "voice": "audio", "transcription": "audio",
    "transcribe": "audio", "music": "audio",
    "embeddings": "embedding", "embed": "embedding",
    "moderation": "other", "rerank": "other",
}

# Values that providers put in a model's "type" field, mapped to a category.
_TYPE_FIELD = {
    "chat": "chat", "language": "chat", "code": "chat", "llm": "chat", "vlm": "chat",
    "image": "image", "images": "image",
    "video": "video",
    "audio": "audio", "tts": "audio", "stt": "audio", "transcribe": "audio", "transcription": "audio", "speech": "audio",
    "embedding": "embedding", "embeddings": "embedding",
    "moderation": "other", "rerank": "other", "classifier": "other",
}

# Words in a model ID (split on - _ / . : @ and spaces). Checked in this order: video, image, audio,
# embedding, other. A word matches when it equals one of the names or starts with one of the prefixes.
_ID_RULES = (
    ("video", {"sora", "veo", "kling", "seedance", "hailuo", "pika", "video", "videos", "ltxv", "mochi",
               "runway", "gen4", "luma"},
              ("wan2", "cogvideo", "hunyuanvideo", "stepvideo")),
    ("image", {"dall", "dalle", "imagen", "image", "images", "diffusion", "midjourney", "ideogram", "recraft",
               "seedream", "kandinsky", "playground", "hidream", "photon", "riverflow", "img"},
              ("flux", "sdxl", "sd3", "sd1")),
    ("audio", {"tts", "transcribe", "transcription", "speech", "audio", "realtime", "lyria", "music",
               "orpheus", "voice", "stt", "asr", "chirp", "bark", "elevenlabs", "suno"},
              ("whisper", "kokoro")),
    ("embedding", {"bge", "e5", "gte", "minilm", "mpnet", "colbert"},
              ("embed",)),
    ("other", {"davinci", "babbage"},
              ("rerank", "moderation")),
)
_SPLIT = re.compile(r"[\s\-_/.:@]+")
_EMBEDDING_FAMILIES = {"bert", "nomic-bert", "xlm-roberta", "jina-bert"}


def parse_category(value):
    """Canonical category (or "all") for a name, label or common alias; ValueError when unknown."""
    if value is None:
        return ALL
    if not isinstance(value, str):
        raise ValueError("Model category must be text.")
    text = value.strip().lower()
    if text in LABELS:
        return text
    for key, label in LABELS.items():
        if text == label.lower():
            return key
    if text in _ALIASES:
        return _ALIASES[text]
    raise ValueError("Unknown model category %r; use one of: %s." % (value, ", ".join((ALL,) + CATEGORIES)))


def label(category):
    """Display label for a category or "all"."""
    return LABELS.get(category, LABELS["other"])


def _from_outputs(outputs):
    outputs = {str(x).strip().lower() for x in outputs if isinstance(x, str)}
    if not outputs:
        return None
    if "video" in outputs:
        return "video"
    if "image" in outputs:
        return "image"
    if "embeddings" in outputs or "embedding" in outputs:
        return "embedding"
    if outputs & {"audio", "speech", "transcription"}:
        return "audio"
    if outputs & {"rerank", "decisions", "moderation"}:
        return "other"
    if "text" in outputs:
        return "chat"
    return "other"


def _from_metadata(metadata):
    if not isinstance(metadata, dict):
        return None
    arch = metadata.get("architecture")
    if isinstance(arch, dict):
        outputs = arch.get("output_modalities")
        if isinstance(outputs, list):
            found = _from_outputs(outputs)
            if found:
                return found
        modality = arch.get("modality")
        if isinstance(modality, str) and "->" in modality:
            found = _from_outputs(modality.split("->", 1)[1].split("+"))
            if found:
                return found
    kind = metadata.get("type")
    if isinstance(kind, str) and kind.strip().lower() in _TYPE_FIELD:
        return _TYPE_FIELD[kind.strip().lower()]
    caps = metadata.get("capabilities")
    if isinstance(caps, list):
        caps = {str(x).lower() for x in caps if isinstance(x, str)}
        if "embedding" in caps and "completion" not in caps:
            return "embedding"
        if "image" in caps and "completion" not in caps:
            return "image"
    details = metadata.get("details")
    if isinstance(details, dict):
        families = [details.get("family")] + (details.get("families") if isinstance(details.get("families"), list) else [])
        if any(isinstance(f, str) and f.lower() in _EMBEDDING_FAMILIES for f in families):
            return "embedding"
    return None


def _from_id(model_id):
    text = (model_id or "").strip().lower()
    words = [w for w in _SPLIT.split(text) if w]
    for category, names, prefixes in _ID_RULES:
        if any(w in names or w.startswith(prefixes) for w in words):
            return category
    return None


def model_category(model_id, metadata=None):
    """Category for one model: provider metadata first, then words in its ID, else "chat"."""
    return _from_metadata(metadata) or _from_id(model_id) or "chat"


def matches(category, wanted):
    """True when a model in `category` belongs under the filter `wanted` (a category or "all")."""
    wanted = parse_category(wanted)
    return wanted == ALL or category == wanted


def counts(categories):
    """Number of models per category, in CATEGORIES order, for the given iterable of categories."""
    tally = dict.fromkeys(CATEGORIES, 0)
    for category in categories:
        tally[category if category in tally else "other"] += 1
    return tally
