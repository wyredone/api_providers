"""Optional Tkinter integration; host owns styles and the event loop."""
import queue
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from .. import categories
from ..client import AIClient
from ..providers import DEFAULTS, REGISTRY


class ProviderSettingsPanel(ttk.Frame):
    def __init__(self, parent, client, on_saved=None, **kwargs):
        super().__init__(parent, **kwargs)
        self.client, self.on_saved = client, on_saved
        self.results = queue.Queue()
        self.closed = False
        self.busy = False
        self.after_id = None
        self.profile = tk.StringVar(self)
        self.provider = tk.StringVar(self, value="OpenRouter")
        self.url = tk.StringVar(self, value=DEFAULTS["OpenRouter"])
        self.key = tk.StringVar(self)
        self.model = tk.StringVar(self)
        self.category = tk.StringVar(self, value=categories.label(categories.ALL))
        self.models = []
        self.status = tk.StringVar(self, value="Shared credentials; model selection applies to this app.")
        self.profile_box = self._row(0, "Profile name", self.profile, combo=True)
        self.provider_box = self._row(1, "Provider", self.provider, combo=True, values=list(REGISTRY))
        self.provider_box.configure(state="readonly")
        self._row(2, "Base URL", self.url)
        self.key_entry = self._row(3, "API key", self.key)
        self.key_entry.configure(show="*")
        self.category_box = self._row(4, "Model type", self.category, combo=True, values=category_labels())
        self.category_box.configure(state="readonly")
        self.filters = ModelFilters(self, self.filters_changed)
        ttk.Label(self, text="Filters").grid(row=5, column=0, sticky="nw", padx=5, pady=5)
        self.filters.build(self).grid(row=5, column=1, sticky="ew", padx=5, pady=5)
        self.model_box = self._row(6, "Model for this app", self.model, combo=True)
        ttk.Label(self, text="Leave the key blank to keep a saved credential. Local servers may need no key.",
                  wraplength=500).grid(row=7, column=0, columnspan=2, sticky="w", pady=5)
        buttons = ttk.Frame(self)
        buttons.grid(row=8, column=0, columnspan=2, sticky="ew", pady=8)
        self.actions = []
        for label, action in (("Save", self.save), ("Fetch models", self.fetch_models),
                              ("Test", self.test), ("Import", self.import_settings),
                              ("Export", self.export_settings), ("Migrate old settings", self.migrate),
                              ("Delete", self.delete_profile)):
            button = ttk.Button(buttons, text=label, command=action)
            button.pack(side="left", padx=2)
            self.actions.append(button)
        ttk.Label(self, textvariable=self.status, wraplength=560).grid(row=9, column=0, columnspan=2, sticky="w")
        self.columnconfigure(1, weight=1)
        self.profile_box.bind("<<ComboboxSelected>>", self.load)
        self.provider_box.bind("<<ComboboxSelected>>", self.change_provider)
        self.category_box.bind("<<ComboboxSelected>>", self.filters_changed)
        self.refresh()
        self.after_id = self.after(50, self.poll)
        self.bind("<Destroy>", self.destroyed, add=True)

    def _row(self, row, label, variable, combo=False, values=()):
        ttk.Label(self, text=label).grid(row=row, column=0, sticky="w", padx=5, pady=5)
        widget = ttk.Combobox(self, textvariable=variable, values=values) if combo else ttk.Entry(self, textvariable=variable)
        widget.grid(row=row, column=1, sticky="ew", padx=5, pady=5)
        return widget

    def refresh(self):
        try:
            profiles = self.client.store.list_profiles()
            self.profile_box.configure(values=list(profiles))
            prefs = self.client.store.app_preferences(self.client.app_id)
            name = prefs.get("profile")
            if name in profiles:
                self.profile.set(name)
                self.load()
        except Exception as exc:
            self.status.set(str(exc))

    def load(self, event=None):
        # Loading metadata does not expose the key in the UI or require a secret backend.
        profile = self.client.store.list_profiles().get(self.profile.get())
        if profile:
            self.provider.set(profile["provider"])
            self.url.set(profile["base_url"])
            prefs = self.client.store.app_preferences(self.client.app_id)
            self.model.set(prefs.get("model", profile.get("model", "")) if prefs.get("profile") == self.profile.get() else profile.get("model", ""))
            self.key.set("")
            self.set_models([])

    def change_provider(self, event=None):
        self.url.set(DEFAULTS[self.provider.get()])
        self.key.set("")
        self.model.set("")
        self.set_models([])

    def save(self):
        try:
            name = self.profile.get().strip() or self.provider.get()
            if not self.url.get().strip():
                raise ValueError("Base URL is required.")
            # Validate URL without contacting a provider or retrieving secrets.
            adapter = REGISTRY[self.provider.get()](self.provider.get(), self.url.get().strip(),
                                                    api_key=self.key.get().strip())
            adapter.close()
            self.client.store.save_profile(name, self.provider.get(), self.url.get().strip(),
                                           self.key.get().strip() or None)
            self.client.store.set_app_preferences(self.client.app_id, profile=name, model=self.model.get().strip())
            self.profile.set(name)
            self.key.set("")
            self.profile_box.configure(values=list(self.client.store.list_profiles()))
            self.status.set("Saved settings for " + self.client.app_id)
            if self.on_saved:
                self.on_saved(self.client)
            return True
        except Exception as exc:
            self.status.set(str(exc))
            return False

    def delete_profile(self):
        name = self.profile.get().strip()
        if name not in self.client.store.list_profiles():
            self.status.set("Select a saved profile to delete.")
            return
        if not messagebox.askyesno("Delete profile",
                                   "Delete profile '%s' and its saved API key?\n\n"
                                   "Every app that uses this profile will need a new one. "
                                   "This cannot be undone." % name, parent=self):
            return
        try:
            self.client.store.delete_profile(name)
        except Exception as exc:
            self.status.set(str(exc))
            return
        self.profile.set("")
        self.key.set("")
        self.model.set("")
        self.set_models([])
        self.profile_box.configure(values=list(self.client.store.list_profiles()))
        self.status.set("Deleted profile " + name + " and its saved key.")
        if self.on_saved:
            self.on_saved(self.client)

    def run_job(self, work, complete):
        if self.busy:
            return
        self.busy = True
        for button in self.actions:
            button.configure(state="disabled")
        self.status.set("Working...")
        def worker():
            try:
                self.results.put((complete, work(), None))
            except Exception as exc:
                self.results.put((complete, None, str(exc)))
        threading.Thread(target=worker, daemon=True).start()

    def fetch_models(self):
        if self.save():
            name = self.profile.get()
            self.run_job(lambda: self.client.list_models(name), self.models_ready)

    def set_models(self, models):
        self.models = list(models)
        self.filter_models()

    def filter_models(self, event=None):
        """Show only the fetched models that pass the type and filters; a typed model ID is never cleared."""
        wanted = category_from_label(self.category.get())
        self.report = {}
        shown = self.client.filter_models(self.models, self.profile.get().strip() or None, category=wanted,
                                          report=self.report, **self.filters.options())
        ids = [m.id for m in shown]
        self.model_box.configure(values=ids)
        return ids

    def filters_changed(self, event=None):
        ids = self.filter_models()
        if self.models:
            self.status.set("Showing %s of %s models (%s).%s" % (len(ids), len(self.models), self.filter_text(),
                                                                no_data_note(self.report)))

    def filter_text(self):
        """Short description of the active type and filters for status lines."""
        return describe_filters(self.category.get(), self.filters.options())

    def models_ready(self, models):
        self.models = list(models)
        shown = self.filter_models()
        wanted = category_from_label(self.category.get())
        options = self.filters.options()
        if wanted == categories.ALL and not active_filters(options):
            self.status.set("Found %s models. Select one and save." % len(self.models))
        else:
            self.status.set("Found %s models; showing %s (%s). Select one and save.%s"
                            % (len(self.models), len(shown), self.filter_text(), no_data_note(self.report)))

    def test(self):
        if self.save():
            name = self.profile.get()
            self.run_job(lambda: self.client.test_connection(name),
                         lambda result: self.status.set(result.message))

    def poll(self):
        if self.closed:
            return
        try:
            while True:
                complete, value, error = self.results.get_nowait()
                self.busy = False
                for button in self.actions:
                    button.configure(state="normal")
                if error:
                    self.status.set(error)
                else:
                    complete(value)
        except queue.Empty:
            pass
        self.after_id = self.after(50, self.poll)

    def import_settings(self):
        path = filedialog.askopenfilename(parent=self, filetypes=[("Settings JSON", "*.json")])
        if path:
            try:
                self.client.store.import_settings(path)
                self.refresh()
                self.status.set("Imported profiles. Credentials are kept locally.")
            except Exception as exc:
                self.status.set(str(exc))

    def export_settings(self):
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".json", filetypes=[("Settings JSON", "*.json")])
        if path:
            try:
                self.client.store.export_settings(path)
                self.status.set("Exported settings without credentials.")
            except Exception as exc:
                self.status.set(str(exc))

    def migrate(self):
        self.run_job(self.client.store.migrate_legacy, self.migrated)

    def migrated(self, count):
        self.refresh()
        self.status.set("Migrated %s profiles. Original settings retained." % count)

    def destroyed(self, event):
        if event.widget is self:
            self.closed = True
            if self.after_id:
                self.after_cancel(self.after_id)
                self.after_id = None


def category_labels():
    """Combobox choices: "All types", every type, and "Audio (any)" next to the audio types."""
    return [categories.label(c) for c in categories.FILTERS]


def sort_labels():
    return [categories.SORT_LABELS[s] for s in categories.SORTS]


def filter_options(caps, search="", sort_label="", max_price="", max_image=""):
    """Keyword filters for AIClient.filter_models from widget values. A price box that is not a
    number, or an unknown sort, is ignored rather than raising."""
    def price(text):
        try:
            return categories.parse_price(text)
        except ValueError:
            return None
    try:
        sort = categories.parse_sort(sort_label)
    except ValueError:
        sort = "default"
    return {"capabilities": [t for t in categories.CAPABILITIES if caps.get(t)],
            "search": (search or "").strip() or None, "sort": sort,
            "max_output_price": price(max_price), "max_image_price": price(max_image)}


def active_filters(options):
    """True when any filter other than the type is set (sorting alone does not count)."""
    return bool(options.get("capabilities") or options.get("search") or options.get("max_output_price") is not None
                or options.get("max_image_price") is not None)


def describe_filters(category_label, options):
    """For example "Chat / text, needs Tools + JSON mode, matching 'gpt', output <= $2/M"."""
    parts = [category_label or categories.label(categories.ALL)]
    if options.get("capabilities"):
        parts.append("needs " + " + ".join(categories.CAPABILITY_LABELS[t] for t in options["capabilities"]))
    if options.get("search"):
        parts.append("matching %r" % options["search"])
    if options.get("max_output_price") is not None:
        parts.append("output <= $%g/M" % options["max_output_price"])
    if options.get("max_image_price") is not None:
        parts.append("<= $%g/image" % options["max_image_price"])
    return ", ".join(parts)


def no_data_note(report):
    """" N more have no data ..." when models were hidden only because a value was unknown."""
    count = (report or {}).get("no_data", 0)
    if not count:
        return ""
    return " %s more hidden: the provider gives no data for a chosen capability or price." % count


class ModelFilters:
    """Capability tags, search, sort and price caps shared by model pickers. Every change calls on_change."""
    def __init__(self, master, on_change=None):
        self.caps = {tag: tk.BooleanVar(master, value=False) for tag in categories.CAPABILITIES}
        self.search = tk.StringVar(master)
        self.sort = tk.StringVar(master, value=categories.SORT_LABELS["default"])
        self.max_price = tk.StringVar(master)
        self.max_image = tk.StringVar(master)
        self.on_change = on_change
        for var in list(self.caps.values()) + [self.search, self.sort, self.max_price, self.max_image]:
            var.trace_add("write", self._changed)

    def _changed(self, *args):
        if self.on_change:
            self.on_change()

    def build(self, parent):
        """Two rows of controls in a frame the caller places."""
        frame = ttk.Frame(parent)
        tags = ttk.Frame(frame)
        tags.pack(fill="x")
        ttk.Label(tags, text="Needs").pack(side="left")
        for tag in categories.CAPABILITIES:
            ttk.Checkbutton(tags, text=categories.CAPABILITY_LABELS[tag], variable=self.caps[tag]).pack(side="left", padx=3)
        row = ttk.Frame(frame)
        row.pack(fill="x", pady=(4, 0))
        ttk.Label(row, text="Search").pack(side="left")
        self.search_entry = ttk.Entry(row, textvariable=self.search, width=18)
        self.search_entry.pack(side="left", padx=(3, 8))
        ttk.Label(row, text="Sort").pack(side="left")
        ttk.Combobox(row, textvariable=self.sort, values=sort_labels(), state="readonly", width=21).pack(side="left", padx=(3, 8))
        ttk.Label(row, text="Max $/M out").pack(side="left")
        ttk.Entry(row, textvariable=self.max_price, width=7).pack(side="left", padx=(3, 8))
        ttk.Label(row, text="Max $/image").pack(side="left")
        ttk.Entry(row, textvariable=self.max_image, width=7).pack(side="left", padx=3)
        return frame

    def options(self):
        return filter_options({tag: var.get() for tag, var in self.caps.items()}, self.search.get(),
                              self.sort.get(), self.max_price.get(), self.max_image.get())


def category_from_label(text):
    """Category for a combobox label; anything unrecognised shows all models."""
    try:
        return categories.parse_category(text)
    except ValueError:
        return categories.ALL


def open_settings(parent, client=None, on_saved=None):
    """Open a child window; never create a root or start a nested mainloop."""
    client = client if client is not None else AIClient()
    window = tk.Toplevel(parent)
    window.title("AI Settings — " + client.app_id)
    ProviderSettingsPanel(window, client, on_saved).pack(fill="both", expand=True, padx=12, pady=12)
    return window
