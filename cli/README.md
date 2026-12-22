# ai-providers

Shared CLI for calling external AI model APIs (OpenRouter, OpenAI, Anthropic, Google Gemini, Ollama, Strata, Custom) from the box.
Provider list, base URLs and protocols are vendored from Kevin's repo https://github.com/wyredone/api_providers
(see `providers.json`, which records the source commit). Stdlib-only Python 3. The skill text is the shared
"ai-api-providers" skill (`/home/box/agent-data/workflows/ai-api-providers/SKILL.md`).

    python3 /home/box/shared/ai-providers/aip.py providers
    python3 /home/box/shared/ai-providers/aip.py models openrouter --filter deepseek --limit 20
    python3 /home/box/shared/ai-providers/aip.py models openrouter --sort-price --limit 15
    python3 /home/box/shared/ai-providers/aip.py models openai --category image   # chat, vision, image, video, audio, tts, stt, music, embedding, rerank, moderation, other
    python3 /home/box/shared/ai-providers/aip.py models openrouter --cap tools,json --max-price 2 --sort price
    python3 /home/box/shared/ai-providers/aip.py models openrouter --search "gemini flash" --sort newest
    python3 /home/box/shared/ai-providers/aip.py chat openrouter deepseek/deepseek-v4.1-flash-1017 "Summarize: ..." --max-tokens 200 --bot kody
    python3 /home/box/shared/ai-providers/aip.py spend [--days 7] [--live] [--json]
    python3 /home/box/shared/ai-providers/aip.py refresh     # re-pull the repo and rebuild providers.json

`categories.py` (the model-type rules) and `pricing.py` are byte-for-byte copies of the package's files and must sit next to
`aip.py`; `tools/sync_cli.py` checks them. Only `models` needs `categories.py`.

## Safeguards (same as the repo where it has one)
- Redirects are never followed, so a key is never forwarded to another host. Proxy environment variables are ignored for
  loopback addresses.
- Base URLs (including `<NAME>_BASE_URL` overrides) must be HTTP(S) with a host and no credentials, query or fragment.
  A key is only sent over HTTPS or to this computer (`localhost`, `127.x.x.x`, `::1`); a key with an `http://` URL
  for another machine is refused before anything is sent.
- A reply that carries an error (even with HTTP 200), has no choices/content, or is an empty answer is a failure: exit 1.
- Before every `chat` call the worst-case cost is estimated: input is counted pessimistically for typical text (1 token per 3 ASCII
  characters, 1 token per UTF-8 byte for everything else, so emoji and CJK are not undercounted; dense ASCII such as hex or base64 can
  use more tokens than this, which the daily cap below bounds) plus the full `--max-tokens` as output,
  at the live OpenRouter price (the context tier is applied when the prompt reaches it) or the approximate direct-price table.
  Variable-price routers and unknown models are priced at the dearest model in the live catalog, never below $30/$180 per
  million tokens. Over **$0.25** the call is refused and nothing is sent unless `--approve-cost` is passed (see Kevin's decisions below).
  When `--max-tokens` is not given, the default of 1024 is lowered automatically (down to 16) so that a small call to a router or
  unlisted model fits under the $0.25 guard instead of being refused; an explicit `--max-tokens` is never changed, and the refusal
  message says how far to lower it.
- Free endpoints (Kevin's final policy, Dec 11, 2026): only Ollama on his own computer (a loopback address) is free and skips the
  cost check, for any model. Strata, Custom and every other endpoint, loopback or not, are priced and checked, because a local port
  can front a paid model. There is no list to make other endpoints free.
- **Daily cap (Kevin, Dec 11, 2026): $2.00 per Central calendar day, total across all bots.** It is summed from the shared
  `spend.jsonl` (a row with an unknown cost counts at its worst-case estimate). If today's total plus the estimate for the call would
  go over the cap, the call is refused with one `aip: error:` line and nothing is sent, even with `--approve-cost`. The amount
  is `daily_cap_usd` in `config.json` (missing or invalid means 2.00). The day resets at midnight America/Chicago. Free Ollama calls are
  not blocked. Concurrent upgraded CLI calls reserve their estimates transactionally before sending.
  `aip.py spend` shows how much of the cap is used.
- Every sent call is recorded in the shared spend log `spend.jsonl` (time, bot, provider, model, tokens, cost, status; never
  prompts or keys). Before sending, the tool checks that the log is a writable file with disk room and refuses otherwise.
  Each record is one write under a lock, so several bots can write at once and a failed write leaves no half line.
  If the log cannot be written after a call was sent, the reply is printed and the exit code is 3.
  The log is not append-only in the filesystem sense: it is group-writable (mode 664) so bots in the group can append,
  but it is not tamper-proof. `chattr +a` would need root.
- `AIP_SPEND_LOG=/path` adds a second copy of every record; it can never replace or hide the shared log. `spend` reads
  `AIP_SPEND_LOG` when set, else the shared log. If the override points at the same file as the shared log (hard link, `..`), it is written once.
- `aip.py spend` summarizes the log (rows with a bad, negative or non-finite cost count as unknown cost); `--live` also asks
  OpenRouter for the key's own usage against the $50 limit. Name your bot with `--bot` or `AIP_BOT`.
- Errors are one line (`aip: error: ...`), never a traceback. Keys are redacted, and control characters (ANSI escapes and
  similar) in provider text are escaped.
- `--timeout SECONDS` (default 60, max 3600) is a deadline for the whole request on `models`, `chat` and `spend --live`, error
  bodies included, enforced with a timer signal in the main thread (the CLI); a caller's own outer timer is restored. For `refresh` it
  applies to each git command, and the lock wait is max(2x timeout, 30 s). Inside other threads of an embedding program the request runs in a helper thread and the caller stops waiting at the deadline.
- `--file` and `--system-file` refuse `/proc`, `/sys`, `/dev`, private-secrets, files inside `.ssh`/`.aws`/`.gnupg`/`.kube`/`.docker`, and
  files named like `.env*`, `environ`, `id_*`, `credentials*`, `secret*`, `token*`, `service-account*`, `client_secret*`, `apikey*`, `.netrc`,
  `.npmrc`, `.pgpass`, `.git-credentials`, `.pypirc` or ending `.env .pem .key .p12 .pfx .jks .keystore .kdbx`; also non-regular
  files and anything over 8 MB. It is a name check, not a content scan. Give a prompt argument or `--file`, not both.
- `refresh` takes a lock (parallel runs queue up), fetches and fast-forwards the clone (or re-clones into a temporary folder
  and swaps it in if the clone is damaged or history was rewritten; the two newest set-aside copies `repo.old-<time>-<kind>-<pid>` are
  kept), refuses a symlinked or oversized `providers.py`, and writes `providers.json` atomically. If a provider or base URL changed, or
  `providers.json` is missing or damaged and `providers.lastgood.json` (the last applied definitions) does not cover it, it prints the
  change and applies nothing (exit 3) until you rerun with `--accept-changes`. When a change is applied, the replaced definitions are kept
  in `providers.previous.json` and the change list is printed, so it can be shown to Kevin and rolled back.

## Providers and keys
`gemini` (also `google`, `googlegemini`, `google-gemini`) means Google Gemini; `claude` = Anthropic, `gpt` = OpenAI, `or` = OpenRouter.
Names match exactly first, then by unique prefix.
Keys are read only from env vars (OPENROUTER_API_KEY, OPENAI_API_KEY, ANTHROPIC_API_KEY, GEMINI_API_KEY, OLLAMA_API_KEY,
STRATA_API_KEY, CUSTOM_API_KEY). Never printed, logged or written to a file. Override a base URL with `<NAME>_BASE_URL`
(OPENROUTER_BASE_URL, OPENAI_BASE_URL, ANTHROPIC_BASE_URL, GEMINI_BASE_URL, OLLAMA_BASE_URL, STRATA_BASE_URL, CUSTOM_BASE_URL;
Custom has no default, so CUSTOM_BASE_URL is required). The repo has no env var names (it stores keys in the OS keyring),
so these names are our convention. Other env vars: AIP_BOT (bot name for the log), AIP_SPEND_LOG (see above).

## Kevin's decisions (Dec 11, 2026, 3:08-3:09 PM CT, card in Max's chat)
These are deliberate choices, so reviewers should not flag them as gaps:
- **AIP-4:** only Ollama on his own computer (loopback) is free. Strata and Custom stay priced and checked.
- **AIP-11:** $2.00 per Central day, total across all bots, enforced from `spend.jsonl` (`daily_cap_usd` in `config.json`).
- **AIP-12:** any bot may pass `--approve-cost` for a call over $0.25. There is no approval token on purpose. The $2/day cap still applies,
  and the log records `approved_over_limit` for each such call.
- **AIP-14:** any bot may run `refresh --accept-changes`. There is no gate on purpose. The change list is printed, `providers.lastgood.json`
  and `providers.previous.json` are kept.

## Limits
Text only: image input is not implemented (the repo doesn't have it either). Gemini, Ollama, Strata and Custom are covered
by the offline mock tests but have not been run against real servers (no key / not running on the box). Cost for a call is
shown when the provider reports token counts (or the endpoint is free); the price table is approximate.

## Files
`aip.py` (CLI), `providers.json` (vendored definitions), `providers.lastgood.json` (last applied definitions), `providers.previous.json`
(what the last accepted change replaced; appears after one), `config.json` (daily cap), `spend.jsonl` (shared spend log), `tests/` (offline tests), `repo/` (the clone `refresh` updates; do not edit
it by hand), `SKILL_DRAFT.md` (earlier draft of the skill text; the saved skill is authoritative), `WORKLOG.md`,
`backup-2026-12-11/`, `backup-2026-12-11-r1/` and `backup-2026-12-11-r2/` (versions before the Dec 11 improvement passes).

## Tests
    cd /home/box/shared/ai-providers && python3 -m unittest discover -s tests -v
Needs no internet and no keys (loopback mock servers, a local git origin, dummy keys, temp files). It never writes the shared
spend log.

### Persistent budget reservations

The CLI uses the standard-library SQLite database `spend.jsonl.budget.sqlite3` beside the shared default ledger. A short BEGIN IMMEDIATE transaction checks the daily cap and commits a unique reservation before sending each chat. The network call runs outside the transaction, allowing parallel calls within the available budget. Settlement records the reported or computed cost, or retains the estimate if usage is unknown. Interrupted requests retain their estimate for their original budget day. The JSONL ledger remains for reporting; matching reservation IDs prevent double counting. If JSONL writing fails, the SQLite charge remains accounted for. Keep the database and its journal files with the ledger; do not delete them to reset spending. Upgrade all cooperating CLI processes together. Older CLI versions and the GUI do not participate in this reservation protocol. Estimates are not provider-enforced maximum charges.

### Copies kept in step with the package

In this repository `pricing.py`, `providers.json` and `providers.lastgood.json` are copies of the package
(`src/api_providers/pricing.py` and the provider table in `src/api_providers/providers.py`). Edit the package, then run
`python tools/sync_cli.py --write` from the repository root; the test suite fails if they drift.

### Shared pricing policy

Deploy `pricing.py` alongside `aip.py`; it is a vendored copy of `src/api_providers/pricing.py` and requires only the standard library. The installed package exposes the same pure functions via `api_providers.pricing`. Rates are inherited approximate configuration; no new price verification is implied. Update both copies together; regression tests check exact parity. The CLI still owns its network catalog retrieval and budget authorization.
