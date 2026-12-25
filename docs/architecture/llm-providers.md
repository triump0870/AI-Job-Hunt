# LLM providers

Every model call goes through `LLMClient.generate_prompt`. Below it, only `app/services/llm/providers/` knows how a
provider is called.

```
worker → LLMClient.generate_prompt     contract check, one correction retry
       → client.py                     the worker's model, its retries and backups, escalation, telemetry
       → providers/                    one adapter per way of talking to a provider
            base.py                    the port: ChatRequest → ChatResponse, EmbedRequest → EmbedResponse, ProviderError
            presets.py                 what differs between OpenAI-compatible providers, as data
            openai_compatible.py       OpenAI and OpenRouter
            litellm.py                 a LiteLLM proxy
            anthropic.py, gemini.py    their own APIs
            mock.py                    canned answers, no network
```

## Rules for an adapter

- It translates; it does not decide. Models, backups, escalation and recording belong to `client.py`.
- `check()` refuses what must not be sent: a missing key, or a paid model under the free-only guard.
- What a provider does not report stays `None`. Nothing is guessed.
- Every failure is a `ProviderError` with a kind. `errors.py` maps each kind to the typed error workers handle.
- `RateLimitedCooldown` passes through untouched: nothing was sent.
- HTTP goes through `external_client`. An SDK call runs inside the `external_operation` that `client.py` opens.

## Retries and backups

`client.py` asks one model at a time; an adapter is never told about backups on the LiteLLM route. `errors.py` holds
the two decisions:

| Failure | Same model again | Next backup |
|---|---|---|
| Timeout, outage (5xx) | yes, up to the worker's retries | yes |
| Rate limited, or its cooldown is running | no | yes |
| Request too large, model missing, refused | no | yes |
| Provider unreachable | yes | no: every model behind it fails the same way |
| Key refused, or an answer that arrived but was bad | no | no |

When nothing answers, the first failure that waiting can cure is raised, so the task is retried. All of it shares one
time limit. An escalated request has no backups.

## Adding a provider

1. **It speaks OpenAI's chat completions:** add a `Preset` to `presets.py`.
   **It does not:** add an adapter with `name`, `enforcement()`, `check()` and `chat()`, and return it from
   `providers.direct`.
2. Add it to the fakes in `tests/test_llm_providers.py`, so it passes the same tests as the others.
3. Add its key and model settings (`app/settings.py`, `ai_config.py`, `user_settings.py`).

## Not there yet

- The LiteLLM and direct routes are still two paths in `client.py`. Health, pacing, retries and app-side backups apply only
  to LiteLLM; OpenRouter still falls back inside its own request. Joining them is the next step, and lets step 3 above become a saved connection.
- OpenAI and OpenRouter use the OpenAI SDK, which retries inside one recorded call. They move to `external_client` when
  the shared path does the retrying.
- Gemini becomes a preset once its OpenAI-compatible endpoint has been checked with a real key for JSON output and usage.
