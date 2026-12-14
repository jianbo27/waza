# Models

Pick a model with `-m provider/model`, the `WAZA_MODEL` environment variable, `model` in `~/.config/waza/config.json`, or `Agent(model=...)`. The default is `anthropic/claude-opus-5-5`. The effort comes from `WAZA_EFFORT`, else `effort` in the same file.

## Providers

waza talks to each provider with your own key; there is no account or service of its own in between. Connect one in the terminal UI, or from the shell:

```sh
/connect                                      # interactive picker: connected providers, + Custom API endpoint, built-in presets
/connect deepseek                             # a preset: asks for the key, without showing it
/connect https://relay.example.com/v1         # custom endpoint: prompts for name, protocol (openai/anthropic), and API key
/connect myllm http://host:8000/v1            # OpenAI-compatible server by name
/connect myclaude https://relay.example.com anthropic  # Anthropic-compatible custom endpoint
/connect e2b                                  # E2B cloud sandbox API key (optional extra: waza[e2b])
/connect daytona                              # Daytona cloud sandbox API key (optional extra: waza[daytona])
/disconnect deepseek                          # forget it
waza connect deepseek                          # the same, from the shell (waza disconnect, waza models)
```

The presets are `anthropic`, `openai` and [`magpie`](magpie.md), and these OpenAI-compatible services: `deepseek`, `openrouter`, `moonshot` (Kimi), `zhipu` (GLM), `qwen` (DashScope), `groq`, `mistral`, `xai`, `gemini`, `together`, and `ollama` and `lmstudio` on this computer, which take no key. Custom endpoints can use either the `openai` (default) or `anthropic` API protocol. A connected provider's models are named `<provider>/<model>`: `deepseek/deepseek-chat`, `myllm/my-model`.

In the terminal UI, `/connect` alone opens a list: connected providers first (`$ANTHROPIC_API_KEY`, `sk-…cdef · host`), then `+ Custom API endpoint`, then the built-in presets to add. Type to filter; Enter connects one (allowing an optional custom URL override) and goes on to its models. On a connected one, Enter lists its models, Ctrl-K edits its URL or API key, and Ctrl-X disconnects it.

The key is asked for and never taken as an argument, so it stays out of your shell and chat history. When the model waza would start with has no connected provider, waza starts anyway, says so and runs nothing until you `/connect` one; `waza -p` stops with the same advice.

Saved providers go in `~/.config/waza/keys.json`, readable only by you and kept outside every project, since `./.waza` can be shared through git. Sandboxed code can't read the file, and it isn't in the worker's environment. Sub-agents started by `swarm` use the same providers.

A key and its endpoint always come from the same place, in this order:

1. a key given in Python: `Anthropic(model, api_key=..., base_url=...)` or `OpenAI(model, api_key=..., base_url=...)` from `waza.models`, passed as `Agent(model=...)`;
2. the provider's environment variables: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL` or `ANTHROPIC_PROFILE`; `OPENAI_API_KEY` or `OPENAI_BASE_URL`; for a preset, `<NAME>_API_KEY`, such as `DEEPSEEK_API_KEY`, sent only to the preset's own URL; a provider you named reads none;
3. what you saved with `/connect`;
4. for Anthropic, an `ant auth login` profile.

When any of anthropic's or openai's variables is set, the saved key isn't used, so a saved key is never sent to an endpoint from the environment. `/connect` says which one is in use.

## Picking a model and its effort

```sh
/model                             # the model and its effort, and the models of every connected provider
/model deepseek/deepseek-chat      # switch; the conversation starts over, the namespace stays
/model magpie/claude/claude-opus-5-5 max   # switch, at an effort
/model low                         # the effort alone, from the next request; the conversation goes on
```

In the terminal UI, `/model` alone opens one list of the connected providers' models, under each provider's name, the current one marked ●. Each row shows the efforts the model takes, such as `low–max`; on the row under the cursor ←→ pick one (`‹ high ›`), and Enter uses the model at that effort. Picking only another effort for the model in use keeps the conversation.

Tab completes the models of the connected providers and the efforts. The effort is one of `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` and `ultra`; a model that doesn't take the one asked for gets the nearest it takes below it. `/model` remembers both in `~/.config/waza/config.json`, so the next `waza` starts with them. `waza models` prints every connected provider's models, one per line, for `-m`.

## Anthropic

```sh
waza -m anthropic/claude-opus-5-5
waza -m anthropic/claude-sonnet-5-5
```

Requests go through the official `anthropic` SDK, which uses `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` or an `ant auth login` profile, or the key you saved with `/connect anthropic`. Each turn:

- streams the response, with up to 64,000 output tokens;
- uses adaptive thinking, with the effort set by `/model`, `WAZA_EFFORT` or the settings file (`low`, `medium`, `high`, `xhigh` or `max`; default `high`);
- turns on prompt caching. The system prompt stays fixed for the session and earlier turns are not edited until the conversation is compacted;
- sends the assistant content back exactly as it came, thinking blocks included.

For `claude-fable-5-2`, `claude-fable-5-1`, `claude-opus-5-5`, `claude-opus-5` and `claude-sonnet-5-5`, waza turns on server-side refusal fallback: if the model declines a request, the API retries it on a fallback model in the same call. If the whole chain declines, the answer is "(the model declined this request)".

## OpenAI-compatible endpoints

```sh
waza -m openai/<model>
OPENAI_BASE_URL=http://localhost:11434/v1 waza -m openai/<model>
```

Requests go through the `openai` SDK's chat completions (`stream=True` with `stream_options={"include_usage": True}` when supported), which reads `OPENAI_API_KEY` and `OPENAI_BASE_URL`, or the key and endpoint saved with `/connect`. Any endpoint that speaks that API works: local servers, routers and hosted providers. waza sends a per-session `prompt_cache_key` (persisted across `/resume`, disabled automatically if an endpoint rejects it). When `WAZA_EFFORT` or `effort` in `~/.config/waza/config.json` is set, it is sent as `reasoning_effort`; it isn't sent otherwise, since not every endpoint accepts it.

Each request carries a stop sequence that ends the reply where its first code block closes, so a model can't write block after block in one reply. When that cuts a reply inside a block that isn't Python (an example in an answer), waza asks again without it. An endpoint that refuses stop sequences gets requests without them from then on.

## Every provider

- `WAZA_MAX_TOKENS` caps the output tokens of each reply (Anthropic's default is 64,000; OpenAI-compatible endpoints use their own unless it is set).
- `WAZA_CACHE_TTL` sets optional prompt-cache TTL (`5m` or `1h` on Anthropic, `24h` on OpenAI).
- `WAZA_PREDICT=0` disables background next-sentence suggestions after each answer.
- Failed requests are retried with backoff, 4 times by default (`WAZA_RETRIES`): rate limits, overload and dropped connections.
- One request may take 1,800 seconds (`WAZA_REQUEST_TIMEOUT`), since a reply at maximum effort can take many minutes.
- Token counts include cached input where the provider reports it.

## magpie

```sh
waza -m magpie/claude/claude-opus-5-5
waza models
```

A model of the [magpie](https://github.com/yetone/magpie) gateway, by its id in magpie. waza finds the gateway, names itself to it, and reads each model's window and reasoning levels from its catalog. See [magpie](magpie.md).

## Mock

```sh
waza -m mock/replies.jsonl -p "test task"
waza -m mock//tmp/replies.jsonl -p "test task"   # an absolute path
```

Replays fixed replies from a JSONL file with one JSON string per line, for offline runs and tests. `-m mock` alone reads the path from `WAZA_MOCK`.

## Your own

In Python, `model` can be any callable `fn(messages) -> str`, or one that returns `waza.Reply` to pass back provider content and token counts. See [embedding](embedding.md#custom-models).

## Context budget

waza compacts the conversation as it nears a token budget (see [long sessions](getting-started.md#long-sessions)). The budget is `WAZA_CONTEXT` if set, else the model's context window up to 200,000 tokens. waza knows the window of Claude models; for `openai/` models it assumes 128,000, so set `WAZA_CONTEXT` for a model with a smaller window. A request that the provider rejects as too long is compacted and sent once more.

## What the model sees

One system prompt per session: how to act (reply with a Python block, answer without one or with `submit(value)`), what the sandbox allows, how to make tools, and the tool list. Only the first ```` ```python ```` (or ```` ```py ````) block in a reply runs; the rest of the reply is dropped from the conversation and the model is told, so it can't go on to invent the block's output. A reply with no block is the answer, unless it is a tool call in a model's native format: DeepSeek's DSML, an XML `<invoke>`, Qwen's `<function=...>` or a JSON `<tool_call>`. When such a call names a function in the namespace, waza runs it as that Python call and shows the model the Python form; otherwise it reminds the model to use a block. Each block's output comes back as a user message starting with `Output:`. When a sandbox setting changes mid-session, waza tells the model in the conversation and keeps the system prompt as it was, so the prompt cache still holds; the sandbox description there is brought up to date when the conversation is next summarized. Switching between a local and a cloud sandbox is the exception: the functions available differ, so waza rebuilds the system prompt then.
