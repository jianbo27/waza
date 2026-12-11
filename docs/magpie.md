# magpie

[magpie](https://github.com/yetone/magpie) puts every plan and key you have (Claude, ChatGPT, Copilot, coding plans, API keys, local models) behind one local gateway, with routing groups that move on to another model when a quota runs out. You don't need it to use waza. If you have it, connect it once, like any other provider; there is nothing else to set up.

## Using it

```sh
waza connect magpie                          # once: checks the gateway on this computer answers
waza models                                  # every connected provider's models, magpie's among them
waza -m magpie/claude/claude-opus-5-5        # a model of magpie's
waza -m magpie/group/daily-coding            # a routing group
```

In the terminal UI, `/model` lists magpie's models with the other providers', and `/model magpie/` completes them with Tab; `/model magpie/<id> max` picks the effort too. A model of magpie's is named `magpie/` followed by its id in magpie, the id `waza models` and magpie's own model picker show.

## What waza does with it

- **Finds the gateway** at `127.0.0.1` on the port in magpie's `settings.json` (`~/.config/magpie`, or `$XDG_CONFIG_HOME/magpie`), else the port of `MAGPIE_ADDR`, else 3425. It reads that file and never writes it.
- **Names itself** with the key `magpie-waza` and the User-Agent `waza/<version>`, so magpie's Usage page, request log and agent rules show its calls as waza's.
- **Reads the catalog** (`/v1/models`) for each model's context window, which sets when waza compacts the conversation; its reply limit; and its reasoning levels. The effort you ask for (`WAZA_EFFORT`, default `high`) goes out as the model's nearest level at or below it, or its lowest when none is below; a model with no levels gets none.
- **Speaks the model's API.** Claude models go in Anthropic Messages, with prompt caching and adaptive thinking; the rest go in Chat Completions, with the stop sequence that ends a reply at its first code block. magpie translates for whatever serves the model.
- **Keeps a conversation together.** Each request carries `X-Magpie-Session`, the same for the whole conversation and new after `/clear` or `/model`, so magpie can see the conversation as one session.
- **Says who answered.** When a routing group sends a turn to one of its members, the status bar shows it: `magpie/group/daily-coding → deepseek/deepseek-v4-pro`.
- **Leaves you alone otherwise.** magpie is never used by default: not as the default model, and not until you connect it. waza looks for a gateway only when `~/.config/magpie` exists or you connected one; without either, waza never contacts it, and `/connect` doesn't list it. With magpie installed and running, `/connect` lists it as *running on this computer*.

`swarm` sub-agents find the gateway the same way and use the same model.

## A magpie on another computer

To use a magpie that shares its gateway on your network (Settings → Network and sharing), save its address with one of its gateway keys:

```sh
/connect magpie http://desktop.local:3425   # asks for the gateway key, without showing it
/connect                                    # shows the gateway waza uses
/disconnect magpie                          # back to this computer's
```

The key is kept with your other providers in `~/.config/waza/keys.json`. See [providers](models.md#providers).

## Picking waza's model from magpie

waza starts with the model in `~/.config/waza/config.json`, unless `-m` or `WAZA_MODEL` names another:

```json
{"model": "magpie/claude/claude-opus-5-5", "effort": "high"}
```

Optional keys in `config.json` also include `theme` and `auto_learn`; any other fields are ignored, so a program can set the model by editing `model` alone and put back what was there. This is the file an adapter for magpie's Agents page would edit (see magpie's [integrating guide](https://github.com/yetone/magpie/blob/main/docs/integrating.md)):

| | |
|---|---|
| Installed | the `waza` command on `PATH` |
| Config | `~/.config/waza/config.json`, a JSON object |
| `model` field | `magpie/<id>` for a model of magpie's; absent for waza's default |
| `effort` field | `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` or `ultra`; absent for `high` |
| Provider | connected once with `waza connect magpie`; waza reaches the gateway by itself, with the key `magpie-waza` |
| User-Agent | `waza/<version>` |
| When a change takes effect | the next `waza` started; a running session keeps its model until `/model` |
