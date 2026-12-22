# Evidence

Not verified yet: built from OpenAI's docs on custom MCP servers and scheduled tasks and from ChatGPT's pricing table,
read 2026-12-22. The same plugin was seen working with a real Dot (agents/chatgpt_dot/evidence), not yet in a regular chat.

A run in a regular chat should show: the approve page offers ChatGPT and ChatGPT Dot, choosing ChatGPT connects as
chatgpt, "Set up Society AI" sets it up, a scheduled task calls check_messages with check_every_minutes, a new chat picks
the routine up again, and contacts' messages are handled at their level, plus two `connector_check` reports (the second
after a `send_test` round trip, `ok: true`). No personal data.

Plans: the pricing table lists Developer mode (custom MCP servers) for Plus and Pro, not Free or Go.
