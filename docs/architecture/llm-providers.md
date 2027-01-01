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
            connections.py             a provider reached through a saved connection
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

## Models and connections

A worker names a model from the account's catalog. The model says who serves it:

| `ai_models` | Goes to |
|---|---|
| `connection_id` empty | the account's LiteLLM, by the catalog name |
| `connection_id` set | that saved connection, as `upstream_model` |

So changing provider means moving models. Workers, tiers, backups and history keep the same names. Moving a model edits
the draft and applies with it; rolling back moves it back. A connection's own address and key are not versioned.

- **Presets:** `openrouter`, `openai`, `anthropic`, `litellm`, and `custom` for any OpenAI-compatible URL (Ollama, Groq, vLLM).
- **Keys** are encrypted and never returned. A connection without a key uses the one in Settings for that provider, but
  only at the provider's own address.
- **Health, cooldown and token window** belong to the catalog model (`MODEL:<name>`). They start again when an apply moves it.
- **Free-only guard:** if any model the request could reach on an OpenRouter connection is paid, nothing is sent.
  That includes backups and escalation.
- **Embeddings** still go through LiteLLM.

| Endpoint (`/api/settings/ai`) | |
|---|---|
| `GET`, `POST /connections` | list, add |
| `PUT`, `DELETE /connections/{id}` | change, remove (409 while a model uses it) |
| `POST /connections/{id}/test` | check address and key, list the provider's models; no model call |
| `PUT /models/{name}/connection` | choose who serves a model, adding it if new |

Accounts use this when the gateway route is on (`llm_provider` = `litellm`, a name that is now too narrow). A LiteLLM
address is not required once a connection is saved.

## One route, one place

A request never mixes sources. `ModelTier`, `WorkerModelConfig` and `AIConfigVersion` carry a `route` (`litellm` or
`openrouter`), and `model_resolution.active_route` picks the setup in use. `ai_model_config.validate` refuses a model of
the other route, and a LiteLLM setup served by more than one place. At runtime `direct_route_for` raises `WrongRoute`
and `LLMClient._refuse_mixed` raises `LLMConfigError`: neither falls back to another model.

## Retries and backups

`client.py` asks one model at a time; an adapter is never told about backups on the LiteLLM route. `errors.py` holds
the two decisions:

| Failure | Same model again | Next backup |
|---|---|---|
| Timeout, outage (5xx) | yes, up to the worker's retries | yes |
| Rate limited, or its cooldown is running | no | yes |
| Request too large, model missing, refused | no | yes |
| Provider unreachable | yes | no: one place serves them all |
| Key refused | no | no |
| An answer that arrived but was bad | no | no |

When nothing answers, the first failure that waiting can cure is raised, so the task is retried. All of it shares one
time limit. An escalated request has no backups.

## Adding a provider

1. **It speaks OpenAI's chat completions:** people can already use it with the `custom` preset. For its own name, default
   address and prices, add a `ConnectionPreset` to `connections.py`.
   **It does not:** add an adapter with `name`, `enforcement()`, `accept()`, `check()` and `chat()`, and return it from
   `connected()`.
2. Cover it in `tests/test_ai_connections.py`.

## Not there yet

- Accounts on a direct provider (Settings → AI) still use the older path in `client.py`: no health, pacing or app-side
  backups, and OpenRouter falls back inside its own request. Moving them changes which model an account calls, so it
  is a step of its own.
- There is no Connections screen yet: connections are managed through the API above.
- Gemini becomes a preset once its OpenAI-compatible endpoint has been checked with a real key for JSON output and usage.
