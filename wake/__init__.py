"""Wake styles: how Society Connect wakes a cloud agent that pulls its messages (docs/contribute/wake-styles.md).

The only code from this repo that runs on Society AI's servers. Society Connect loads it from a pinned
release, checks the trigger URL against the type's manifest and its own guards, and keeps everything
else (rate limits, coalescing, the hold queue) itself. A style gets no database, no tokens and no
message content: only the trigger URL, the key the user saved, the fixed wake-up body and its own
small state (what it learned from earlier attempts).

Each style module has:

    secret_ok(secret) -> bool                    does the key look like this style's key
    build(url, secret, body, state) -> request   the request to send: {"headers": {...}}
    on_response(status, state) -> state          what to remember; state["retry"] = True asks to try
                                                 again at once (at most MAX_ATTEMPTS per wake-up)
    payload(text, state) -> dict                 optional: the body to send, when the style defines it
                                                 (otherwise Society Connect's fixed wake-up body)
    refusal(status) -> str | None                optional: Society Connect rings once while the owner saves
                                                 the trigger, and this says why it cannot work ("401: ...").
                                                 A refused trigger is not kept

mcp_events also defines verification() and verified(), for the challenge Society Connect sends when an
agent's app subscribes.
"""

from . import bearer, claude_routines, mcp_events, standard_webhooks

STYLES = {"bearer": bearer, "standard_webhooks": standard_webhooks, "mcp_events": mcp_events,
          "claude_routines": claude_routines}
# Not a style we send: a script on the agent's own computer asks Society Connect whether messages wait
# (the setup file's hook), so there is no URL to call and no module here.
HOOK = "hook"
MAX_ATTEMPTS = 4
