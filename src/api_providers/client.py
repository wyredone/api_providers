"""Public AI client with app-specific profile resolution."""
import time
import warnings
from .categories import ALL, parse_category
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

    def list_models(self, profile=None, category=None):
        """Models for a profile. category ("chat", "image", "video", "audio", "embedding", "other"
        or "all") keeps only that kind; see api_providers.categories for how kinds are decided."""
        try:
            wanted = parse_category(category)
        except ValueError as exc:
            raise AIError(str(exc), "configuration") from exc
        adapter, _, _ = self._resolve(profile)
        try:
            models = adapter.list_models()
        finally:
            adapter.close()
        return models if wanted == ALL else [m for m in models if m.category == wanted]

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
