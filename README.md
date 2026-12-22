# API Providers 2.0

A reusable Python AI engine, embeddable Tkinter settings panel, and standalone
provider manager. Configure provider credentials once; each app chooses its own
profile and model. The engine has no GUI dependency and never installs packages
or launches windows during import.

## Quick start (Windows)

1. Install Python 3.9+ with Tkinter.
2. Run `launch.bat`. It creates a local virtual environment and installs the package.
3. Name a profile, choose its provider, enter the endpoint and key, then save.
4. Fetch models, select a model, and save again.
5. Run `launch.bat --demo` to test streaming generation.

Alternatively: `python -m pip install -e .`, then `python -m api_providers`.
An installed wheel also supplies `api-providers` and `api-providers-gui` launchers.

## Integrate into another app

Install this package into the host app's environment, pinning its version or Git
commit. Import `AIClient` and create it with a stable application ID such as
`folder-wizard`. Pass that client into app features rather than putting provider
HTTP logic into those features. The complete working host is
[`examples/tkinter_host.py`](examples/tkinter_host.py).

Public API:

| Object / method | Contract |
|---|---|
| `AIClient(app_id, store=None, timeout=60, session=None)` | Per-app client; optional injected store and HTTP session |
| `client.generate(prompt, system="", ...)` | Returns `AIResponse` with text, provider, model, usage and finish reason |
| `client.stream(prompt, cancel=event, ...)` | Yields `StreamEvent` text/usage deltas and a final done event |
| `client.list_models(profile=None, category=None, *, capabilities=None, search=None, sort=None, max_input_price=None, max_output_price=None, max_image_price=None)` | Returns `ModelInfo` items, including original provider metadata, filtered and sorted (see Model types) |
| `client.filter_models(models, profile=None, **same filters, report=None)` | Filters and sorts a list already fetched, with no request |
| `client.test_connection(profile=None)` | Returns `ConnectionResult`; tests model endpoint, not billable generation |
| `ProviderSettingsPanel(parent, client, on_saved=None)` | Embeddable `ttk.Frame`; host owns layout, theme and event loop |
| `open_settings(parent, client, on_saved=None)` | Opens a `Toplevel`; no additional root or nested mainloop |
| `SettingsStore(path=None, secrets=None)` | Shared profiles and isolated app preferences |
| `store.delete_profile(name)` | Removes a profile, its saved key and any app selections that use it |
| `register_provider(name, adapter_class, default_url="")` | Explicit adapter extension hook |

Generation accepts `profile`, `model`, `temperature`, and `max_tokens` overrides.
A caller-supplied HTTP session belongs to the caller and is never closed by the
client; use separate sessions for concurrent requests. The default client opens
and closes a session per operation.

Keep network operations off the GUI thread. The supplied panel and demo use
worker threads and queues, updating widgets only from Tkinter's event loop.
The package does not alter the host's global Tkinter theme or shortcuts.
For Qt or other toolkits, use the same core client and write a toolkit wrapper.


## Model types

Every `ModelInfo` has `types`, its main type first, and `category`, the main type alone:

| Type | Meaning |
|---|---|
| `chat` | Text in, text out |
| `vision` | A chat model that also reads images (always listed with `chat`) |
| `image`, `video` | Image or video generation |
| `tts`, `stt` | Text to speech, speech to text |
| `music` | Music generation |
| `embedding`, `rerank`, `moderation` | Embeddings, rerankers, safety classifiers |
| `other` | Anything else (legacy completion models, unknown outputs) |

A model can have several types: an OpenRouter model that answers in text and pictures is
`("image", "chat", "vision")` and shows under Image generation, Chat / text and Vision.
`"audio"` still works as a filter and means `tts`, `stt` or `music`. Pick one with
`client.list_models(category="image")`; `"all"` or `None` keeps everything, and labels such as
`"Image generation"` work too. The rules live in `api_providers/categories.py`:

1. Provider metadata first: OpenRouter's input and output modalities, a `type` field, an
   Ollama `capabilities` list or a Mistral `capabilities` dict, or an Ollama embedding family.
2. Otherwise words in the model ID: `gpt-image`, `dall-e`, `flux` are image; `sora`, `veo`
   are video; `whisper`, `transcribe` are speech to text; `tts`, `kokoro` are text to speech;
   `realtime` and `audio` are both; `lyria`, `musicgen` are music; `embed`, `bge` are
   embeddings; `rerank` is rerank; `moderation`, `llama-guard` are moderation.
3. Anything else counts as chat. Vision comes from input metadata, else from well-known
   names (`gpt-4o`, `gpt-4.1`, `gpt-5`, `claude`, `gemini`, `llava`, `-vl`, `pixtral`).

### Capability tags, search, sort and price caps

`ModelInfo.capabilities` gives `tools`, `json` (JSON mode / structured output), `reasoning`,
`vision` (image input) and `long_context` (a context window of 100,000 tokens or more), each
`True`, `False` or `None`. `None` means the provider gave no data:

| Tag | Where it comes from |
|---|---|
| tools, json, reasoning | OpenRouter `supported_parameters`; Ollama `capabilities` (tools, thinking); Mistral `function_calling` |
| reasoning (fallback) | Well-known names: `o1`, `o3`, `o4`, `gpt-5`, `r1`, `qwq`, `thinking` |
| vision | Same as the vision type |
| long_context | `context_length`, `context_window`, `max_context_length` or `max_input_tokens` |

`ModelInfo.prices` gives `input` and `output` in dollars per million tokens and `image` in
dollars per generated image (OpenRouter `pricing`, OpenRouter `image_output`, or Together-style
per-million prices). For other providers the approximate price table in `pricing.py` fills
token prices it knows; Ollama on this computer counts as free. `context_length` and `created`
(publish date; for Ollama the date the model was pulled) are there too.

```python
client.list_models(category="chat", capabilities=["tools", "json"], search="gpt mini",
                   sort="price", max_output_price=2.0)
```

* `search`: every word must appear in the model ID or name (any case).
* `sort`: `default` (provider order), `name`, `price` (cheapest output first), `context`
  (largest first) or `newest`. Models without the value go last.
* `max_input_price` / `max_output_price`: dollars per million tokens; `max_image_price`:
  dollars per image.

**When a provider gives no data**, a model is hidden while you filter on that tag or price
(it can't be confirmed), and kept when the filter is off. OpenAI, Anthropic and Gemini list
almost no capability or price data, so a Tools or price filter on them shows few models; the
status line says how many were hidden for missing data. Bad filter values raise `AIError`
before anything is sent.

AI Settings has a **Model type** list (starts on All types) and a **Filters** block: tick
boxes for the tags, **Search** (the list narrows as you type), **Sort**, **Max $/M out** and
**Max $/image**. The playground shows the same filter bar under its top bar; it applies to
the top picker and both Model Comparison sides, and each keeps its own **Type** list (start
on Chat / text). A model ID typed by hand is never cleared by the filters.

OpenRouter only lists text models unless asked, so the model list asks it for every output
type (`output_modalities=all`).

## Integration playground

Run `launch.bat --demo` on Windows or `python -m api_providers --demo`.

1. **Chat:** multi-turn context, streaming or complete responses, cancellation,
   New Chat, Clear, Save Chat and Load Chat. Chat JSON contains completed text
   conversations only, never provider credentials. Failed, empty and cancelled
   turns are excluded from future context. Unsaved changes are checked before
   replacing an active chat through New/Clear/Load.
2. **Connection Status:** view the selected provider and endpoint, run an explicit
   connection test, and reload saved profiles. No request is sent at startup.
3. **Request Settings:** system instructions, temperature, output-token limit,
   timeout and streaming controls. All five are saved under the application ID
   with Save request preferences or when sending a chat request.
4. **Activity Log:** local operation status without credentials or chat contents.
   Timestamps use the computer's local timezone.
5. **Model Comparison:** select two saved profiles/model IDs, refresh either model
   list, enter a shared prompt, and explicitly click Run Comparison (2 requests).
   Both requests use the same system instructions, selected task preset, staged
   attachments and generation settings, but no existing chat history. Results appear side by side, with independent errors,
   status, timing and token usage. Cancel both requests with one button. Neither
   result is added to the main chat or changes its selected profile/model.
   Comparison uses independent HTTP sessions, even if the host injected a session.
   Each provider request may incur its own charge; there is no automatic comparison.

The top bar switches saved profiles and models without opening credential
settings. Refresh models retrieves the selected profile's available models;
the Type list beside it shows only one kind of model (it starts on Chat / text,
because the playground sends chat requests). Manual model IDs are also supported. AI Settings edits profiles using the shared
panel. Switching providers retains chat history, so previous completed messages
will be sent to the newly selected provider on the next Send. New Chat resets
context. Generation snapshots profile/model/settings and disables switching
until completion or cancellation. Network work runs on worker threads; queue
results are applied by the UI event loop. Chats are explicitly saved/loaded,
not automatically recovered after closing the window.

For a host app with its own chat UI, `AIClient.generate(messages=history)` and
`AIClient.stream(messages=history)` accept alternating user/assistant text
messages ending in a user message. Pass system instructions separately through
`system=`. Supplying both `prompt` and `messages` raises a configuration error;
existing single-prompt integrations still work unchanged. The `Conversation`
helper in `api_providers.conversation` handles committed turns and chat files.
### Response tools, tasks and attachments

- **Copy Response / Save Response:** copy or export the latest original response
  as Markdown or plain text. Display formatting does not change the saved bytes
  apart from UTF-8 encoding. Partial responses from failed/cancelled requests
  can also be copied or saved. Comparison panels have independent Copy/Save.
- **Retry Last Request:** repeat the latest request's original profile/model,
  generation settings, effective system instructions, context budget and staged
  file contents. Successful retries replace the last answer instead of adding
  a duplicate turn. Failure leaves the prior committed answer intact. Retry is
  reset by New/Clear/Load and is not reconstructed from saved chat files.
- **Format Markdown / Copy Code:** headings, emphasis, lists, quotes, links as
  display text, inline code and fenced code get readable Tkinter styles. Code
  is monospace with horizontal scrolling. Copy Code selects a fenced block and
  copies its original content. This is a basic Markdown renderer, not a full
  HTML renderer: no scripts, remote images, fetched links or code execution.
- **Task preset:** Custom, Summarize, Rewrite, Classify Files, Extract JSON and
  Explain Code. Preset instructions layer onto the user's system instructions
  for the next request; existing custom prompt text is preserved. Extract JSON
  validates completed responses as strict JSON; invalid responses fail the request.
- **Attach Files / Manage Files:** load TXT, Markdown, JSON and CSV as source text,
  preview individual files, and remove staged files. Supports UTF-8 (optional
  BOM) and BOM-marked UTF-16. JSON must parse; CSV reports row/column counts and
  flags uneven rows. Binary/empty/unsupported inputs are rejected. Limits:
  five files, 1 MiB per source file and 2 MiB combined source/decoded text.
  Nothing is silently truncated. Legacy encodings, images, PDF, DOCX and file
  execution are not supported. Filenames are included; absolute paths are not.
- **Preview Request:** inspect the full logical request (effective system text,
  conversation, attached file contents, model and controls) and UTF-8 byte count
  before Send. It contains no API key. Files are loaded locally and sent only on
  Send or Run Comparison. Attachment contents are JSON-escaped user-message data,
  not system messages. Byte counts are not token estimates; provider context
  limits may still reject large requests. Snapshotted file content is preserved
  for retries even if the source file later changes.

Successful chat sends clear staged attachments, while their submitted contents
remain in chat history and explicitly saved chat JSON for later follow-ups.
Failed sends keep attachments staged. Preview/Copy/Save are local actions.
Comparison uses staged attachments without consuming or adding them to chat.

Request statistics show elapsed wall time, time to the first visible text chunk
(streaming only), selected provider/model/profile, reported input/output/total
counts, and completion/error/cancellation status. Elapsed timing includes setup
and network time and is updated while waiting. First-text time is not time to the
first network byte. Missing usage is displayed blank, not estimated as zero.
Totals are provider-reported or a sum of reported input/output counts. Provider
usage snapshots are merged rather than summed across stream chunks; partial
usage on errors/cancellation may be incomplete. No price estimates are made.
For non-streaming responses, first-text timing remains blank. These are client
measurements and are not a benchmark of server-only inference time.

The GUI-independent `api_providers.execution` module exposes `RequestOptions`,
`RequestStats`, `RequestResult`, and `run_request` for other integrations.
Generation settings are validated before requests; callbacks execute on the
calling worker thread and should enqueue UI updates. An explicitly supplied
`temperature=None` now omits temperature (provider default); leaving the argument
out still uses the application's saved temperature. Request timeout is respected
by the runner and cancellation remains cooperative.

### Context window management

Context budgeting is opt-in, scoped to the application ID, profile and exact model
ID. In the demo, open Request Settings and choose **Configure selected model context
limit**. Enter a total token budget, or 0 to disable it. For other apps:

```python
client.store.set_context_limit(client.app_id, "my-profile", "my-model", 8192)
plan = client.preview_context(messages=history, system="Be concise",
                              profile="my-profile", model="my-model", max_tokens=1024)
print(plan.report.summary())
answer = client.generate(messages=history, system="Be concise",
                         profile="my-profile", model="my-model", max_tokens=1024,
                         on_context=lambda report: print(report.summary()))
```

`generate` and `stream` both honor stored limits. Pass `context_limit=<positive
integer>` to override a request or `context_limit=None` to disable it explicitly.
`on_context` receives a `ContextReport` before the provider request; without a
callback, trimmed requests emit `ContextTrimWarning`. `preview_context` makes no
network request and does not read credentials. Request preview and demo statistics
show estimated utilization and omitted turns. Retries retain the original budget;
comparisons use the independent budgets of their selected models.

The planner reserves the full requested output-token budget and removes oldest
complete user/assistant pairs as necessary. It never removes system instructions,
the latest user message (including attachments), or any saved chat history. If
mandatory input and reserved output cannot fit, an `AIError` with category
`context_overflow` is raised before contacting the provider. Estimates use UTF-8
bytes divided by three, rounded up, plus message/request framing overhead; this
is a heuristic, not exact tokenizer usage or a guaranteed upper bound. Choose a
budget with extra headroom if necessary. Actual provider-reported usage remains
separate. With no configured limit, full history is sent as before. Automatic
context-limit discovery and provider-specific tokenizers remain future work.
This feature applies to the reusable Python engine and demo; the standalone CLI
retains its independent request behavior.

## Providers

| Provider | Protocol |
|---|---|
| OpenRouter, OpenAI, Google Gemini | OpenAI-compatible chat completions and model list |
| Anthropic | Native Messages API and paginated Models API |
| Ollama | Native `/api/chat` and `/api/tags`, optional authentication |
| Strata | OpenAI-compatible `/v1` endpoint; default `http://127.0.0.1:8080/v1` |
| Custom | User-supplied OpenAI-compatible endpoint |

The adapters provide text generation and streaming, not every provider feature.
Image inputs, tool execution, automatic capability filtering, model downloading,
Strata `/v1/status` discovery, price estimation and automatic provider fallback
are not implemented in this release. API keys are supplied by the user; this
package does not create provider accounts or purchase API access. Available
models depend on endpoint and account permissions. Some model families do not
support Chat Completions or optional generation parameters; provider errors are
returned without retrying or silently selecting another model.

## Settings and credentials

Default metadata file: `~/.api_provider_manager/profiles-v2.json`.
Each app's profile/model preferences live under its application ID in that file.
Profiles share endpoints and credentials. Profile changes affect every app using
that profile; model preferences remain specific to each app.

Credentials are stored with the OS-backed `keyring` library, not in JSON.
A missing credential backend raises an explicit error. There is no base64 or
plaintext fallback. Local endpoints without keys do not require a credential
backend. For testing, supply a secrets object implementing `get(name)` and
`set(name, value)`. Changing an authenticated endpoint requires re-entering its
credential, preventing accidental reuse at a different address.

Writes use atomic replacement and interprocess file locks. Every operation reads
fresh state inside the lock so independently running apps retain each other's
changes. Corrupt metadata is reported and preserved rather than overwritten.
Configuration import merges profiles and app preferences, preserving local keys
only when the provider and normalized endpoint are unchanged. If an authenticated
profile would change provider or endpoint, the entire import is rejected without
writing settings; change that profile explicitly with its credential first.
Export excludes credentials and credential references. It is not a key backup.
The new engine logs neither authentication headers nor request contents.

Cancellation is cooperative: checked before sending and while receiving stream
chunks. It cannot instantly interrupt a blocked socket read; the configured
request timeout bounds that wait. It does not undo provider usage already billed.
There are no automatic retries or paid cloud fallbacks.

## Existing installations

Click **Migrate old settings** to explicitly import the v1 `providers.json`.
Migration keeps the original file, skips existing profile names, and puts decoded
credentials in the OS credential store. Windows DPAPI credentials must be
migrated under the original Windows user on the original machine. If migration
fails, earlier migrated profiles remain; repeat after correcting the problem.
The standalone manager remembers the old default provider; each host app still
chooses its own profile. Existing legacy backups are not v2 imports.

The former multi-file GUI is no longer part of the installed package. It lives in
`archive/legacy_v1` and opens from the repository folder with
`python -m archive.legacy_v1` (`python -m api_providers --legacy` now prints that
command). It does not write v2 profiles and is not the recommended host
integration. Migration of v1 settings stays in the package
(`api_providers.legacy_import`), so **Migrate old settings** still works.
The former duplicate monolithic application is replaced by a compatibility
launcher. `main.py` remains supported after installation.

## Development and validation

- Install: `python -m pip install -e .`
- Tests: `python -m unittest discover -s tests -v`
- Compile: `python -m compileall -q src examples`
- Wheel: `python -m pip wheel . --no-deps -w dist`
- Demo: `python -m api_providers --demo`

Tests use fake secrets and mocked HTTP responses; no real credentials or paid
requests are required. They cover provider payloads, streams, cancellation,
resource closure, errors, storage isolation, exports, imports and concurrent
writes. Live provider access and Windows credential integration should also be
checked on the target machine. Tool Core can later supply logging and job
conventions without becoming a mandatory dependency.

## Command-line tool: `cli/`

`cli/aip.py` is a stdlib-only command-line client for OpenRouter, OpenAI, Anthropic,
Google Gemini, Ollama, Strata and a custom endpoint. It lists providers and models,
sends chat calls with a cost estimate, a $0.25 approval guard and a daily spend cap,
keeps a spend log, and refreshes its provider list from this repository's
`src/api_providers/providers.py`. See [cli/README.md](cli/README.md) and
[cli/SKILL.md](cli/SKILL.md). Keys are read only from environment variables.

    python3 cli/aip.py providers
    python3 -m unittest discover -s tests -p 'test_aip.py' -v

### Structured output validation

The request runner supports opt-in `OutputPolicy` from `api_providers.structured`.
Set `RequestOptions(output_policy=OutputPolicy('json'))` for strict JSON, or
`OutputPolicy('schema', schema=my_schema)` for JSON Schema Draft 2020-12.
Set `allow_fences=True` to accept a single enclosing JSON Markdown fence.
The Extract JSON task preset enables JSON validation by default. Validation runs
on the complete response, including streamed responses; streamed text is still
visible before validation. Invalid output produces `output_validation` and is
not a successful chat turn. Successful `RequestResult.parsed_output` contains the
parsed value (JSON null is represented by None). Policies are per-request, not
persisted preferences. No automatic repair, paid retry, or remote schema reference
fetching occurs. Direct AIClient calls and the standalone CLI remain unchanged.

### Shared pricing API

`from api_providers import pricing` exposes offline `price_for(provider, base, model, tin=0, catalog=None)`, `estimate_cost(provider, base, model, messages, max_tokens, catalog=None)`, and `calculate_cost(provider, base, model, usage, catalog=None)`. USD rates per million tokens are approximate inherited policy, with optional caller-supplied OpenRouter catalog data. This API does not send requests, fetch live prices, or enforce a spending cap. The standalone CLI vendors an identical module; GUI budget integration is separate.

## Profiles, keys and plain HTTP

**Delete** in the settings panel (or `store.delete_profile(name)`) removes the
profile, its key from the OS credential store, and the profile/model choice of
every app that used it. Other app preferences are kept. If the key cannot be
removed, nothing is changed. A custom secret backend needs a `delete(name)`
method for this to work.

An API key is only sent over HTTPS, or over plain HTTP to this computer
(`localhost`, `127.x.x.x`, `::1`). Saving a key with an `http://` URL for another
machine is refused, and an older profile like that fails before anything is sent.
Local servers on another machine without a key (for example Ollama on the LAN)
still work over HTTP.

## Maintenance tools

- `python tools/live_check.py` lists models for every saved profile using the
  keys already saved (free). Add `--generate` to send one short request (up to 32
  output tokens) per profile; each may be billed a fraction of a cent. Results go
  to `live_check_results.json`, which never contains keys. Use `--profile NAME`
  to check one profile and `--model ID` to override the saved model.
- `python tools/sync_cli.py` checks that the standalone CLI's copies
  (`cli/pricing.py`, `cli/providers.json`, `cli/providers.lastgood.json`) match
  the package; `--write` updates them. The test suite runs this check. Edit the
  package, not the copies.
- The version lives only in `src/api_providers/__init__.py`; `pyproject.toml`
  and the `api_providers.py` launcher read it from there.
