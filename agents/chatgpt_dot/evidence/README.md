# Evidence

Not verified yet: built from OpenAI's MCP Events guide (developers.openai.com/plugins/build/mcp-events) and the dots docs
(learn.chatgpt.com/docs/dots), read 2026-12-12. Released before a run with a real Dot, so the owner can test it.

A run with a real Dot should show: the plugin connects and is matched to chatgpt_dot (not generic_mcp), the
Dot sets itself up, an events/subscribe call passes verification (and from which callback host: Society
Connect logs the host of a refused callback, so the wake URL prefixes in agent.yaml can be corrected), a
message wakes it, and contacts' messages are handled at their level, plus two `connector_check` reports
(the second after a `send_test` round trip, `ok: true`). No personal data.
