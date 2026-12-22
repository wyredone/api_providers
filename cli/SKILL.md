---
name: ai-api-providers
description: >-
  Use when you need to call OpenRouter or another external AI model API (OpenAI,
  Anthropic, Google Gemini, Ollama, Strata, custom endpoint) from the box, list
  which models a provider offers and what they cost, get a second opinion from a
  different model, offload a cheap summarizing or review job, or add a new
  provider's API key. Uses Kevin's repo wyredone/api_providers for provider
  definitions.
---
# AI API providers

Shared CLI: `python3 /home/box/shared/ai-providers/aip.py` (stdlib Python 3, no installs). Provider definitions come from
https://github.com/wyredone/api_providers (vendored in `providers.json`, with the source commit recorded).

## Commands
- `aip.py providers`: each provider, protocol, env var name, and whether the key is `set` / `not set` (values never shown).
- `aip.py models <provider> [--category KIND] [--cap TAG] [--search words] [--sort KEY] [--max-price N] [--max-input-price N]
  [--max-image-price N] [--limit N] [--json] [--timeout S]`: live model list with each model's types (main type first, joined with +:
  chat, vision, image, video, tts, stt, music, embedding, rerank, moderation, other) and its capability tags (tools, json, reasoning,
  vision, long_context). `--category image` (or `--type`) keeps one type; `audio` means tts, stt or music; a model with several types
  shows under each. `--cap tools,json` (repeatable) keeps models that have every tag. `--search` (or `--filter`) needs every word in
  the ID or name. `--sort` is default, name, price, context or newest (`--sort-price` = `--sort price`); unknown values go last.
  `--max-price` caps output $/M tokens, `--max-input-price` input $/M, `--max-image-price` $/image. A model whose tag or price the
  provider doesn't give is hidden while that filter is on (a stderr note counts them). `--json` adds `aip_category`, `aip_types`,
  `aip_capabilities`, `aip_price` and `aip_context` to each record. For OpenRouter it lists every output type and shows context
  length and price per million tokens (in/out).
- `aip.py chat <provider> <model> "prompt"` (or `--file path` INSTEAD of a prompt argument, or pipe stdin). Options: `--system "..."` / `--system-file`
  (one of them), `--max-tokens N` (default 1024, lowered automatically to fit the $0.25 guard when you don't give it), `--temperature X`, `--timeout S` (default 60, a deadline for the whole request),
  `--bot NAME` (who is spending; or set `AIP_BOT`), `--approve-cost` (see Cost rules). Reply goes to stdout; the `[estimate]`
  and `[usage] ... cost=` lines go to stderr. `--file` refuses /proc, /sys, /dev, `.env`-style, key and secret files and files over 8 MB.
- `aip.py spend [--days N] [--live] [--json]`: totals from the shared spend log (today, last N days, by model and bot);
  `--live` adds OpenRouter's own usage against the $50 limit.
- `aip.py refresh [--accept-changes]`: pull the repo and rebuild `providers.json`. Locked and atomic, so several bots may run it.
  If a provider or base URL changed (or providers.json is damaged) it prints the change and applies nothing (exit 3). Any bot may then rerun
  with `--accept-changes` (Kevin's deliberate choice, Dec 11, 2026); tell Kevin what changed. The replaced definitions are kept in `providers.previous.json`.
- Provider names: `openrouter`, `openai`, `anthropic`, `gemini` (= Google Gemini; also `google`, `googlegemini`, `google-gemini`),
  `ollama`, `strata`, `custom`. Short aliases: `claude` = anthropic, `gpt` = openai, `or` = openrouter.
- Failures print one line `aip: error: ...` and exit nonzero (1; 2 for bad options; 3 for refresh changes awaiting review, or a call
  that was sent but could not be written to the spend log). A reply with an error body (even HTTP 200), no content, or an empty answer
  counts as a failure. Redirects are refused. Check the exit code.
  Tests: `cd /home/box/shared/ai-providers && python3 -m unittest discover -s tests`.

Examples:
    aip.py models openrouter --filter claude
    aip.py models openrouter --category image --sort-price
    aip.py models openrouter --cap tools --max-price 1 --sort price
    aip.py chat openrouter minimax/minimax-m4 --file /tmp/diff.txt --system "Review this diff for bugs" --max-tokens 800 --bot kody

## Keys (never print them)
- Keys live only in environment variables: OPENROUTER_API_KEY, OPENAI_API_KEY, ANTHROPIC_API_KEY, GEMINI_API_KEY,
  OLLAMA_API_KEY (optional), STRATA_API_KEY (optional), CUSTOM_API_KEY (+ CUSTOM_BASE_URL). Any provider's base URL can be overridden with `<NAME>_BASE_URL`
  (must be plain HTTP(S), no credentials or query). Run `providers` to see which are set. Other env vars: `AIP_BOT` (your bot name in the log) and
  `AIP_SPEND_LOG` (adds a second copy of the log; it cannot replace or hide the shared log).
- Never echo, log, paste or write a key to a file, and never run `env` or `printenv` into chat. Don't put keys in prompts.
- To add a provider key: ask Kevin with a secure secret request card for that exact env var name (from `providers`).
  Never ask him to paste it in chat. New keys appear in new shell processes.

## Cost rules
1. Check price first: `models openrouter --filter <name>` and compare in/out price per million tokens.
2. Keep calls small: set `--max-tokens`, send only the text needed, prefer the cheapest model that fits the job.
3. Reasoning models spend hidden tokens; give them a bigger `--max-tokens` than the visible answer needs.
4. The OpenRouter key has a $50 credit limit. Every sent call is recorded in the shared spend log (group-writable, not append-only or
   tamper-proof); run `aip.py spend --live` to see what all bots spent and how much of the daily cap is used. The `[usage] ... cost=` line shows a
   call's cost when the provider reports token counts (non-OpenRouter costs come from an approximate price table). Only Ollama on Kevin's own
   computer (loopback) is free; Strata and Custom are priced and checked like any paid endpoint (Kevin's final policy, Dec 11, 2026).
5. The tool estimates the worst-case cost (pessimistic input count plus the full `--max-tokens`, with context-tier prices) before each call and
   REFUSES anything over $0.25, sending nothing. Routers and unknown models are priced at the dearest live model (at least $30/$180 per M), and
   the default `--max-tokens` is lowered to fit, so a short prompt still works. For a call that is over $0.25 and worth it, any bot may rerun
   with `--approve-cost` (Kevin's deliberate choice, Dec 11, 2026). Say so in your report.
   **Daily cap: $2.00 per Central day, total across ALL bots (Kevin, Dec 11, 2026).** It is enforced from the spend log and applies even with
   `--approve-cost`; a call that would push past it is refused with an `aip: error:` line until midnight Central. Do not try to get around it.
   Still ask Kevin before any large or batch job or any loop of many calls, even if each call is under the limit.
6. Never send secrets, customer private data, or card/ID numbers to an external model unless Kevin approved it.
7. Model IDs ending in `:batch` are batch-priced variants, and `~name-latest` IDs are moving aliases; prefer plain IDs.

## Model picks by task (approved by Kevin 2026-12-11: cheaper options; prices per million tokens from the live OpenRouter list that day)
| Task | Default model | In / Out | Step up only if the default isn't good enough |
|---|---|---|---|
| Coding review | minimax/minimax-m4 | $0.80 / $3.10 | anthropic/claude-sonnet-5.5 ($2 / $10) |
| Cheap summarizing | deepseek/deepseek-v4.1-flash-1017 | $0.026 / $0.26 | anthropic/claude-haiku-5.5 ($0.10 / $0.50) |
| Long-document reading | openai/gpt-6-luna (1.05M context) | $0.10 / $0.50 | google/gemini-4-hydrogen ($1.50 / $7.50) |
| Second-opinion reasoning | openai/gpt-6.1-terra | $1 / $5 | google/gemini-4-neon ($3 / $15) |
| Image understanding (NOT USABLE YET: the CLI is text-only) | qwen/qwen4-35b-a3b | $0.024 / $0.144 | google/gemini-4-hydrogen ($1.50 / $7.50) |
Second opinion has no cheaper alternative in the suggestions, so GPT-6.1 Terra stays the default.
Note: this CLI sends text only. Image input is not implemented (the repo doesn't support it either), so the image row can't be used until image input is added.
Re-check `models` before relying on these; the list changes often.

## Adding another provider
Providers come from the repo's `DEFAULTS` table in `src/api_providers/providers.py`. If Kevin adds one there, run `aip.py refresh`;
new providers default to OpenAI-compatible chat completions with `Authorization: Bearer`, env var `<NAME>_API_KEY`.
