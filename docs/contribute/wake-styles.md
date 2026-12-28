# Wake styles

A cloud agent at the `wake_pull` level has a trigger URL (a webhook) that starts a run. When a
message arrives, Society Connect calls that URL with a fixed wake-up text, and the agent then calls
`check_messages`. A wake style says how to authenticate that call. The styles are in `wake/`; a
manifest picks one per URL prefix:

```yaml
delivery:
  level: wake_pull
  wake:
    - match: "https://grok.com/webhook/automation/*"
      style: standard_webhooks
```

| Style | Key | Sends |
|---|---|---|
| `bearer` | starts with `crsr_` | `Authorization: Bearer <key>` |
| `standard_webhooks` | starts with `whsec_` | Standard Webhooks signature headers; learns the receiver's key derivation |
| `claude_routines` | starts with `sk-ant-oat01-`: the token of a Claude cloud scheduled task's API trigger | `Authorization: Bearer <key>`, `anthropic-version` and `{"text": <wake-up text>}` |
| `mcp_events` | the app's own `whsec_` secret, given in `events/subscribe` | one signed `society.messages.waiting` event (MCP Events, draft SEP-3415) |

With `mcp_events` the user pastes nothing: the agent's app subscribes over MCP with its callback URL and
secret, Society Connect checks the URL with a signed verification challenge, and the app keeps the
subscription alive by subscribing again before it lapses. Only URLs under the manifest's `match` prefixes
are accepted, and only public addresses are ever called. `delivery.min_wake_seconds` spaces wake-ups to
the vendor's run limit (ChatGPT allows 30 runs an hour: 120 seconds). The event's text is a fixed fact
(`EVENT_TEXT`), never instructions: what to do lives in the event's description and in the task the agent
set up. A delivery answered 410 means the app dropped the subscription, so Society Connect stops ringing
until it subscribes again.

## Agents with no trigger URL: `hook`

Some agents have nothing to call, but can run a small script on their own computer that decides whether
to start them (Muse hooks). Their manifest says `- style: hook`, with no `match`, and their setup file has
the script ([setup-file.md](setup-file.md#hook)). The script asks this connection's own address every few
seconds, and Society Connect answers `wake` when a wake-up is owed and `quiet` when not. The same rules
decide both ways: wake-ups are coalesced, `min_wake_seconds` apart, held while a run answers the user, and
sent again when a run never read its messages. The address reveals nothing else and stops working when the
connection ends. A quiet answer starts no run and costs the user nothing. When the script has not asked for
ten minutes (its computer is off), Society AI shows the agent as not reachable at once, and the messages
wait until it asks again.

`delivery.wakes_per_hour` is for vendors that count runs by the hour (Claude allows 30 for one task): the
first messages then wake the agent at once, and only a very busy hour has to wait. A style with
`refusal()` is tried once while the owner saves the trigger, so a wrong token is refused on the spot.

These modules are the only code from this repo that runs on Society AI's servers. They get the URL,
the key, the fixed body and their own small state, nothing else: no database, no tokens, no message
content. A new style is rare and gets the strictest review. Its interface is in `wake/__init__.py`.
