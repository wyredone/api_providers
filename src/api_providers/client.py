"""Public AI client with app-specific profile resolution."""
import time
import warnings
from . import categories
from .pricing import is_free_endpoint, table_price
from .context import USE_CONFIGURED_LIMIT, ContextTrimWarning, configured_limit, plan_context
from .providers import DEFAULTS, REGISTRY
from .storage import SettingsStore
from .types import AIError, ConnectionResult


_DEFAULT = object()


class AIClient:
    def __init__(self, app_id="manager", store=None, timeout=60, session=None):
        self.app_id = app_id
        self.store = store if store is not None else SettingsStore()
        self.timeout = timeout
        self.session = session

    def _target(self, profile=None, model=None, *, load_key=False):
        prefs = self.store.app_preferences(self.app_id)
        name = profile or prefs.get("profile")
        if not name:
            raise AIError("Open AI Settings and select a profile for this app.", "configuration")
        config = self.store.load_profile(name) if load_key else self.store.list_profiles().get(name)
        if config is None:
            raise AIError("Selected profile does not exist.", "configuration")
        provider = config["provider"]
        if provider not in REGISTRY:
            raise AIError("Provider is not registered.", "configuration")
        selected = model or (prefs.get("model") if name == prefs.get("profile") else None) or config.get("model", "")
        return name, config, selected, prefs

    def _resolve(self, profile=None, model=None):
        _, config, selected, prefs = self._target(profile, model, load_key=True)
        provider = config["provider"]
        adapter = REGISTRY[provider](provider, config["base_url"] or DEFAULTS[provider],
                                     api_key=config["api_key"], timeout=self.timeout, session=self.session)
        return adapter, selected, prefs

    def list_models(self, profile=None, category=None, *, capabilities=None, search=None, sort=None,
                    max_input_price=None, max_output_price=None, max_image_price=None):
        """Models for a profile, filtered and sorted. With no filters this is the provider's whole list.

        category: a type ("chat", "vision", "image", "video", "tts", "stt", "music", "embedding",
        "rerank", "moderation", "other"), "audio" (tts, stt or music) or "all". A model with several
        types (chat + vision, image + chat) matches each of them.
        capabilities: tags that must all be present: "tools", "json", "reasoning", "vision",
        "long_context" (a list, or one comma-separated string).
        search: words that must all appear in the model ID or name.
        sort: "default" (provider order), "name", "price", "context" or "newest".
        max_input_price / max_output_price: dollars per million tokens; max_image_price: dollars per image.
        A model whose capability or price is unknown is left out while that filter is on; see
        api_providers.categories for where each value comes from. Bad filter values raise AIError
        before any request is sent."""
        filters = self._filters(category, capabilities, search, sort, max_input_price, max_output_price, max_image_price)
        adapter, _, _ = self._resolve(profile)
        try:
            models = adapter.list_models()
        finally:
            adapter.close()
        return self._select(models, profile, filters)

    def filter_models(self, models, profile=None, *, category=None, capabilities=None, search=None, sort=None,
                      max_input_price=None, max_output_price=None, max_image_price=None, report=None):
        """Filter and sort models already fetched (no request). Same filters as list_models. The
        profile only supplies fallback prices: the approximate price table, or free for Ollama on
        this computer. When `report` is a dict it gets "total", "shown" and "no_data"."""
        filters = self._filters(category, capabilities, search, sort, max_input_price, max_output_price, max_image_price)
        return self._select(models, profile, filters, report)

    @staticmethod
    def _filters(category, capabilities, search, sort, max_input_price, max_output_price, max_image_price):
        try:
            if search is not None and not isinstance(search, str):
                raise ValueError("Search must be text.")
            return {"category": categories.parse_category(category),
                    "capabilities": categories.parse_capabilities(capabilities),
                    "search": search, "sort": categories.parse_sort(sort),
                    "max_input_price": categories.parse_price(max_input_price, "input price"),
                    "max_output_price": categories.parse_price(max_output_price, "output price"),
                    "max_image_price": categories.parse_price(max_image_price, "image price")}
        except ValueError as exc:
            raise AIError(str(exc), "configuration") from exc

    def _price_fallback(self, profile):
        try:
            config = self.store.list_profiles().get(profile or self.store.app_preferences(self.app_id).get("profile"))
        except Exception:
            config = None
        if not config:
            return None
        provider, base = config.get("provider"), config.get("base_url") or DEFAULTS.get(config.get("provider"), "")
        if is_free_endpoint(provider, base):
            return lambda model_id: (0.0, 0.0)
        if provider == "OpenRouter":
            return None  # OpenRouter lists live prices; unknown there means variable
        return lambda model_id: (lambda t: t[:2] if t else None)(table_price(model_id))

    def _select(self, models, profile, filters, report=None):
        plain = (filters["category"] == categories.ALL and not filters["capabilities"] and not filters["search"]
                 and filters["sort"] == "default" and filters["max_input_price"] is None
                 and filters["max_output_price"] is None and filters["max_image_price"] is None)
        if plain:
            models = list(models)
            if isinstance(report, dict):
                report.update(total=len(models), shown=len(models), no_data=0)
            return models
        return categories.select(models, fallback_price=self._price_fallback(profile), report=report, **filters)

    def test_connection(self, profile=None):
        started = time.monotonic()
        try:
            self.list_models(profile)
            return ConnectionResult(True, "Model endpoint reachable; generation access is not tested.",
                                    (time.monotonic() - started) * 1000)
        except AIError as exc:
            return ConnectionResult(False, str(exc), (time.monotonic() - started) * 1000)

    @staticmethod
    def _messages(prompt=None, system="", messages=None):
        from .conversation import validate_messages
        if not isinstance(system, str):
            raise AIError("System instructions must be text.", "configuration")
        if messages is None:
            if not isinstance(prompt, str) or not prompt.strip():
                raise AIError("Prompt cannot be empty.", "configuration")
            history = [{"role": "user", "content": prompt}]
        else:
            if prompt is not None:
                raise AIError("Supply either a prompt or messages, not both.", "configuration")
            history = validate_messages(messages)
            if not history or history[-1]["role"] != "user":
                raise AIError("Conversation must end with a user message.", "configuration")
        return ([{"role": "system", "content": system}] if system else []) + history

    @staticmethod
    def _plan(messages, profile, selected, prefs, max_tokens, context_limit):
        if not selected:
            raise AIError("Select a model in AI Settings.", "configuration")
        limit = configured_limit(prefs, profile or prefs.get("profile"), selected) if context_limit is USE_CONFIGURED_LIMIT else context_limit
        output = max_tokens if max_tokens is not None else prefs.get("max_tokens", 1024)
        return plan_context(messages, output, limit)

    def preview_context(self, prompt=None, *, messages=None, system="", profile=None, model=None,
                        max_tokens=None, context_limit=USE_CONFIGURED_LIMIT):
        """Preview the exact planned messages and estimated budget without API access or secrets."""
        messages = self._messages(prompt, system, messages)
        name, _, selected, prefs = self._target(profile, model)
        return self._plan(messages, name, selected, prefs, max_tokens, context_limit)

    @staticmethod
    def _report_context(plan, callback):
        if callback is not None:
            callback(plan.report)
        elif plan.report.removed_turns:
            warnings.warn(plan.report.summary(), ContextTrimWarning, stacklevel=3)

    def generate(self, prompt=None, *, messages=None, system="", profile=None, model=None, temperature=_DEFAULT,
                 max_tokens=None, context_limit=USE_CONFIGURED_LIMIT, on_context=None):
        messages = self._messages(prompt, system, messages)
        adapter, selected, prefs = self._resolve(profile, model)
        try:
            plan = self._plan(messages, profile, selected, prefs, max_tokens, context_limit)
            self._report_context(plan, on_context)
            return adapter.generate(selected, plan.messages, temperature if temperature is not _DEFAULT else prefs.get("temperature"),
                                    plan.report.reserved_output_tokens)
        finally:
            adapter.close()

    def stream(self, prompt=None, *, messages=None, system="", profile=None, model=None, temperature=_DEFAULT,
               max_tokens=None, cancel=None, context_limit=USE_CONFIGURED_LIMIT, on_context=None):
        messages = self._messages(prompt, system, messages)
        adapter, selected, prefs = self._resolve(profile, model)
        try:
            plan = self._plan(messages, profile, selected, prefs, max_tokens, context_limit)
            self._report_context(plan, on_context)
            yield from adapter.stream(selected, plan.messages, temperature if temperature is not _DEFAULT else prefs.get("temperature"),
                                      plan.report.reserved_output_tokens, cancel)
        finally:
            adapter.close()
