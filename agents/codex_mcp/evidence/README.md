# Evidence

Not verified yet. Seen on 2026-12-13 with the ChatGPT desktop app (Plugins, MCPs, Add MCP server, Streamable HTTP):
Codex signs in as a native OAuth client named "Codex" with the client ID metadata document
`https://chatgpt.com/oauth/codex/<id>/client.json`, which registers `http://127.0.0.1/callback/<id>` and
`http://localhost/callback/<id>` and returns on a port chosen at sign-in. Its MCP requests carry the user agent
`codex-mcp-client`. The sign-in completed and Society Connect issued tokens.

A verifying run should show: the server connects and is matched to codex_mcp (not chatgpt_dot or generic_mcp),
Codex sets itself up, `check_messages` handles a contact's message at the chosen level, and a `connector_check`
report. No personal data.
