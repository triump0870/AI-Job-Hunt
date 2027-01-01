# The AI provider: OpenRouter

Every model call goes through `LLMClient.generate_prompt`. Below it, only `app/services/llm/providers/` knows how the
provider is called.

```
worker → LLMClient.generate_prompt     contract check, one correction retry
       → client.py                     the worker's model, its retries and backups, escalation, telemetry
       → providers/
            base.py                    the port: ChatRequest → ChatResponse, EmbedRequest → EmbedResponse, ProviderError
            openrouter.py              chat completions and embeddings
            mock.py                    canned answers, no network
```

## Rules for an adapter

- It translates; it does not decide. Models, backups, escalation and recording belong to `client.py`.
- `check()` refuses what must not be sent: a missing key, or a paid model under the free-only guard.
- What OpenRouter does not report stays `None`. Nothing is guessed.
- Every failure is a `ProviderError` with a kind. `errors.py` maps each kind to the typed error workers handle.
- `RateLimitedCooldown` passes through untouched: nothing was sent.
- HTTP goes through `external_client`.

## Models

A worker names a model from the account's catalog (`ai_models.model_name`), which is its OpenRouter id, or none: then it
follows the default model (`ai_config.default_chain`). The account's key is saved encrypted in Settings → API keys and
never returned. Health and cooldown belong to the model (`MODEL:<name>`); OpenRouter's daily free quota is shared, so it
rests every free model together (`model_health.FREE_QUOTA`).

## Retries and backups

`client.py` asks one model at a time, and no `models` list is sent: OpenRouter never answers from a model nobody chose.
`errors.py` holds the two decisions:

| Failure | Same model again | Next backup |
|---|---|---|
| Timeout, outage (5xx) | yes, up to the worker's retries | yes |
| Rate limited, or its cooldown is running | no | yes |
| Request too large, model missing, refused | no | yes |
| OpenRouter unreachable | yes | no: it serves them all |
| Key refused | no | no |
| An answer that arrived but was bad | no | no |

When nothing answers, the first failure that waiting can cure is raised, so the task is retried. All of it shares one
time limit. An escalated request has no backups.
