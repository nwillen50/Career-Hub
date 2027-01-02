# Recommended model setup

The setup Nicholas chose on Oct 21: a free Gemini key for reading public postings, Claude Haiku for
the work that sees your profile, Sonnet only as an escalation, and a local model as the fallback.
Expected cost: a few dollars a month at most (tailoring is about 15 cents).

| Task | Sees | Models, in order |
| --- | --- | --- |
| `extract` (postings into fields) | Public data | `gemini-free`, then `local-8b` |
| `score` (rubric ratings) | Your profile | `claude-haiku`, then `claude-sonnet` |
| `tailor` (resume notes) | Your profile and resume | `claude-haiku`, then `local-8b` |
| `profile_extract` | Your resume and transcript | `claude-haiku`, then `local-8b` |
| `chat` (questions in the conversation panel) | Your saved scores and explanations | `claude-haiku`, then `local-8b` |

Gemini's free tier may train on what you send, so it only ever gets postings. The router refuses to
send anything personal to it, and the settings below never route it there.

## Steps

1. Switch the models on (each asks for the key, hidden, and stores it in the Keychain):
   ```bash
   uv run hub models add anthropic
   uv run hub models add gemini --tier free
   uv run hub models add local
   ```
   The Anthropic key switches on both Haiku and Sonnet. The last command prints the Ollama steps.
2. Copy [`examples/settings.recommended.json`](examples/settings.recommended.json) to
   `~/Library/Application Support/CareerHub/settings.json` (or merge it into yours). It sets the
   routes above and a **$5 monthly budget**.
3. Install Ollama (ollama.com), then `ollama pull llama3.1:8b` and keep it running. A 4-bit 8B model
   uses about 5 GB, which fits the 16 GB MacBook Air M2 alongside normal use. The Air has no fan, so
   a long run slows down instead of getting loud; that is fine overnight.
   **Give it a longer context.** Ollama's default on a Mac of this size is 4k tokens. A long posting or a
   resume doesn't fit, and Ollama cuts it without a word. In Ollama's settings, set the context length
   to 16k (or start it with `OLLAMA_CONTEXT_LENGTH=16384 ollama serve`). `ollama ps` shows what is
   used. It takes more memory; if the Mac gets slow, try 8k.
4. Check: `uv run hub models routes` shows what each task will try, and `uv run hub models list`
   shows prices and when they were last checked.
5. In the Anthropic Console, set a **monthly spend limit** as a hard backstop beyond the app's
   budget. When it is reached, the nightly report says "no credit" for these models.
6. The Mac must be plugged in for the nightly run, and wake for it: see step 7 of
   [`setup.md`](setup.md).

## When something is unavailable

- Gemini's key is missing, or its free-tier rate limit is hit: extraction waits and retries a
  429 once, paces itself to the free tier (12 requests a minute, 500 a day; change them with
  `requests_per_minute` and `requests_per_day`), stops at the daily cap ("daily limit of 500
  requests reached; the rest waits for tomorrow"), and a model that fails 3 calls in a row is
  skipped for 10 minutes, then tried again. When no other model can answer, the run waits for that,
  up to 3 times, so a short outage doesn't end the night. Extraction falls through to the
  next model in the list, the local one, and the nightly report gives the reason, such as "fell back past a model
  (gemini-free: HTTP 429 (busy), 3x)". A model without a key has no line there; `hub models routes` marks it "(no key)".
- Without Ollama running, reading stops at Gemini's daily cap and the rest waits for the next night. To
  have Haiku read them instead (it costs money, and like scoring it goes on to twice
  your monthly budget), change the route in
  `settings.json` to `"extract": ["gemini-free", "claude-haiku", "local-8b"]`.
- Haiku is paused by the monthly budget: tailoring and profile extraction use the local model;
  scoring is essential and keeps running up to twice the budget (ADR-0020).
- The local model is not running: the task reports a problem and is skipped; nothing crashes.

Google no longer publishes its free limits; they are on your dashboard in Google AI Studio. Flash-Lite was
reported at 500 requests a day in December 2026, and Gemini 3.8 Flash at only 20, so `gemini-free` is
Flash-Lite. Google keeps what a new paid project sends for 55 days unless you turn that off in AI Studio.

Model ids and prices live in `src/careerhub/llm/catalog.json` with the date they were checked;
override any of them with `preset_overrides` in settings.
