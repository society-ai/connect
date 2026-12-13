# Evidence

Not verified yet: built from OpenAI's MCP Events guide (developers.openai.com/plugins/build/mcp-events) and the dots docs
(learn.chatgpt.com/docs/dots), read 2026-12-12. Released before a run with a real Dot, so the owner can test it.

A run with a real Dot should show: the plugin connects and is matched to chatgpt_dot (not generic_mcp), the
Dot sets itself up, an events/subscribe call passes verification (and from which callback host: Society
Connect logs the host of a refused callback, so the wake URL prefixes in agent.yaml can be corrected), a
message wakes it, and contacts' messages are handled at their level, plus two `connector_check` reports
(the second after a `send_test` round trip, `ok: true`). No personal data.

## 2026-12-13, first run with a real Dot (owner's account, ChatGPT Plus)

- The Dot gets Society AI only when it is added on chatgpt.com (Plugins, Add, Add custom MCP server). The desktop
  app's MCPs tab connects local Codex, which the cloud Dot does not inherit (now the codex_mcp type).
- Web sign-in: tokens via `openai-connectors-oauth/1.0`, MCP via `openai-mcp/1.0.0`: server/discover, tools/list
  and events/list right after connecting, then get_setup_instructions, list_contacts, connector_check.
- events/subscribe sent its callback on `connectors.api.openai.com`, which the first wake list did not include, so
  Society Connect refused it (logged). Added `https://connectors.api.openai.com/` to `wake`. A subscription that
  passes verification and a message that wakes the Dot are still to be seen.
