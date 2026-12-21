"""Shared profiles, app preferences, atomic writes, and OS-backed secrets."""
import copy
import json
import os
import tempfile
from pathlib import Path
from typing import Optional
from filelock import FileLock
from .types import AIError


class KeyringSecrets:
    """No plaintext or base64 fallback. Caller may inject another secret backend."""
    def __init__(self, service="api-providers-v2"):
        self.service = service

    def get(self, name):
        import keyring
        try:
            return keyring.get_password(self.service, name) or ""
        except Exception as exc:
            raise AIError("OS credential store unavailable; configure a keyring backend.", "credentials") from exc

    def set(self, name, value):
        import keyring
        try:
            keyring.set_password(self.service, name, value)
        except Exception as exc:
            raise AIError("Cannot save credential to the OS credential store.", "credentials") from exc

    def delete(self, name):
        import keyring
        from keyring.errors import PasswordDeleteError
        try:
            keyring.delete_password(self.service, name)
        except PasswordDeleteError:
            pass  # Already absent: nothing to remove.
        except Exception as exc:
            raise AIError("Cannot remove credential from the OS credential store.", "credentials") from exc


class SettingsStore:
    def __init__(self, path: Optional[Path] = None, secrets=None):
        self.path = Path(path) if path else Path.home() / ".api_provider_manager" / "profiles-v2.json"
        self.secrets = secrets if secrets is not None else KeyringSecrets()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = FileLock(str(self.path) + ".lock", timeout=10)

    def _read(self):
        if not self.path.exists():
            return {"version": 2, "profiles": {}, "apps": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != 2 or not isinstance(data.get("profiles"), dict) or not isinstance(data.get("apps"), dict):
                raise ValueError("Invalid settings schema")
            for name, profile in data["profiles"].items():
                if (not name.strip() or not isinstance(profile, dict)
                        or not all(isinstance(profile.get(k), str) for k in ("provider", "base_url", "model", "credential_ref"))
                        or not profile["credential_ref"]
                        or not isinstance(profile.get("has_key"), bool)):
                    raise ValueError("Invalid profile schema")
            for prefs in data["apps"].values():
                self._validate_preferences(prefs)
            return data
        except (ValueError, TypeError, OverflowError, OSError, AIError) as exc:
            raise AIError("Settings could not be read; existing file was preserved.", "configuration") from exc

    @staticmethod
    def _validate_preferences(prefs):
        from .execution import RequestOptions
        from .context import validate_limits
        if not isinstance(prefs, dict) or not all(isinstance(prefs.get(k, ""), str) for k in ("profile", "model")):
            raise ValueError("Invalid application preferences")
        RequestOptions.from_preferences(prefs)
        validate_limits(prefs.get("context_limits", {}))

    @staticmethod
    def _require_credential_for_change(old, provider, base_url, api_key=None):
        if old.get("has_key") and api_key is None and (old.get("provider") != provider or old.get("base_url") != base_url):
            raise AIError("Provider or endpoint changed; enter its credential explicitly.", "credentials")

    def _write(self, data):
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".profiles-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def list_profiles(self):
        with self.lock:
            return copy.deepcopy(self._read()["profiles"])

    def save_profile(self, name, provider, base_url, api_key=None, model=""):
        if not name.strip():
            raise AIError("Profile name is required.", "configuration")
        if api_key:
            from urllib.parse import urlparse
            from .providers import is_loopback_host
            try:
                parsed = urlparse(base_url)
                insecure = parsed.scheme == "http" and not is_loopback_host(parsed.hostname)
            except ValueError:
                insecure = False  # Malformed URLs are rejected when the profile is used.
            if insecure:
                raise AIError("An API key can only be sent over HTTPS, or over HTTP to this computer "
                              "(localhost). Use an https:// base URL or remove the key.", "configuration")
        with self.lock:
            data = self._read()
            old = data["profiles"].get(name, {})
            # Use a stable account reference; secrets never enter the JSON file.
            self._require_credential_for_change(old, provider, base_url.rstrip("/"), api_key)
            ref = old.get("credential_ref", name)
            if api_key is not None:
                self.secrets.set(ref, api_key)
            data["profiles"][name] = {"provider": provider, "base_url": base_url.rstrip("/"),
                                      "model": model, "credential_ref": ref,
                                      "has_key": bool(api_key) if api_key is not None else old.get("has_key", False)}
            self._write(data)

    def delete_profile(self, name):
        """Remove a profile, its stored credential and any app preferences that point at it.

        The credential is removed first; if that fails nothing else changes. A credential still
        referenced by another profile is kept.
        """
        with self.lock:
            data = self._read()
            profile = data["profiles"].get(name)
            if profile is None:
                raise AIError("Selected profile does not exist.", "configuration")
            ref = profile["credential_ref"]
            shared = any(other.get("credential_ref") == ref for other_name, other in data["profiles"].items() if other_name != name)
            if not shared:
                remove = getattr(self.secrets, "delete", None)
                if remove is None:
                    raise AIError("This credential store cannot remove credentials; profile kept.", "credentials")
                remove(ref)
            del data["profiles"][name]
            for prefs in data["apps"].values():
                if prefs.get("profile") == name:
                    prefs.pop("profile", None)
                    prefs.pop("model", None)
                limits = prefs.get("context_limits")
                if isinstance(limits, dict):
                    limits.pop(name, None)
                    if not limits:
                        prefs.pop("context_limits", None)
            self._write(data)

    def load_profile(self, name):
        profile = self.list_profiles().get(name)
        if profile is None:
            raise AIError("Selected profile does not exist.", "configuration")
        profile["api_key"] = self.secrets.get(profile["credential_ref"]) if profile.get("has_key") else ""
        return profile

    def set_app_preferences(self, app_id, **values):
        allowed = {"profile", "model", "temperature", "max_tokens", "system", "timeout", "streaming", "context_limits"}
        if set(values) - allowed:
            raise AIError("Unsupported application preference.", "configuration")
        with self.lock:
            data = self._read()
            prefs = dict(data["apps"].get(app_id, {}))
            prefs.update(values)
            try:
                self._validate_preferences(prefs)
            except (ValueError, TypeError, OverflowError) as exc:
                raise AIError("Invalid application preferences.", "configuration") from exc
            data["apps"][app_id] = prefs
            self._write(data)

    def set_context_limit(self, app_id, profile, model, limit):
        """Atomically set a model-specific budget; None removes that budget."""
        from .context import validate_limit, validate_limits
        validate_limit(limit)
        if not all(isinstance(value, str) and value.strip() for value in (app_id, profile, model)):
            raise AIError("Application, profile and model are required.", "configuration")
        with self.lock:
            data = self._read()
            if profile not in data["profiles"]:
                raise AIError("Selected profile does not exist.", "configuration")
            prefs = data["apps"].setdefault(app_id, {})
            limits = prefs.setdefault("context_limits", {})
            models = limits.setdefault(profile, {})
            if limit is None:
                models.pop(model, None)
                if not models:
                    limits.pop(profile, None)
                if not limits:
                    prefs.pop("context_limits", None)
            else:
                models[model] = limit
            validate_limits(limits)
            self._write(data)

    def get_context_limit(self, app_id, profile, model):
        from .context import configured_limit
        return configured_limit(self.app_preferences(app_id), profile, model)

    def app_preferences(self, app_id):
        with self.lock:
            return copy.deepcopy(self._read()["apps"].get(app_id, {}))

    def export_settings(self, path):
        with self.lock:
            data = copy.deepcopy(self._read())
        for profile in data["profiles"].values():
            profile.pop("credential_ref", None)
            profile["has_key"] = False
        Path(path).write_text(json.dumps(data, indent=2), encoding="utf-8")

    def import_settings(self, path):
        try:
            incoming = json.loads(Path(path).read_text(encoding="utf-8"))
            if not isinstance(incoming, dict) or incoming.get("version") != 2 or not isinstance(incoming.get("profiles"), dict) or not isinstance(incoming.get("apps"), dict):
                raise ValueError()
            profiles = {}
            for name, profile in incoming["profiles"].items():
                if not isinstance(name, str) or not name.strip() or not isinstance(profile, dict):
                    raise ValueError()
                if not all(isinstance(profile.get(k, ""), str) for k in ("provider", "base_url", "model")):
                    raise ValueError()
                profiles[name] = {k: profile.get(k, "") for k in ("provider", "base_url", "model")}
                profiles[name]["base_url"] = profiles[name]["base_url"].rstrip("/")
            apps = {}
            for name, prefs in incoming["apps"].items():
                if not isinstance(name, str) or not isinstance(prefs, dict):
                    raise ValueError()
                self._validate_preferences(prefs)
                apps[name] = {k: v for k, v in prefs.items() if k in {"profile", "model", "temperature", "max_tokens", "system", "timeout", "streaming", "context_limits"}}
        except (ValueError, TypeError, OverflowError, OSError, AIError) as exc:
            raise AIError("Invalid settings import; no changes made.", "configuration") from exc
        with self.lock:
            data = self._read()
            for name, profile in profiles.items():
                old = data["profiles"].get(name, {})
                self._require_credential_for_change(old, profile["provider"], profile["base_url"])
                profile.update(credential_ref=old.get("credential_ref", name), has_key=old.get("has_key", False))
                data["profiles"][name] = profile
            data["apps"].update(apps)
            self._write(data)

    def migrate_legacy(self, path=None):
        """Explicit migration; keep the original file, never run during import."""
        from .legacy_import import decrypt_key
        legacy = Path(path) if path else self.path.parent / "providers.json"
        try:
            data = json.loads(legacy.read_text(encoding="utf-8"))
            providers = data["providers"]
            if not isinstance(providers, dict):
                raise ValueError()
        except (OSError, ValueError, KeyError) as exc:
            raise AIError("Legacy settings could not be read.", "configuration") from exc
        count = 0
        for name, value in providers.items():
            if name in self.list_profiles():
                continue
            key = decrypt_key(value.get("api_key", "")) if value.get("api_key") else ""
            if value.get("api_key") and key == value["api_key"]:
                raise AIError("Legacy credential could not be decrypted; migrate on the original machine.", "credentials")
            self.save_profile(name, name, value.get("base_url", ""), key or None,
                              value.get("model", ""))
            count += 1
        default = data.get("default_provider")
        if default in self.list_profiles():
            self.set_app_preferences("manager", profile=default)
        return count
