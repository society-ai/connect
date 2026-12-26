"""A Claude cloud scheduled task (formerly routine) with an API trigger: claude.ai/code/routines.

The owner adds an API trigger to the task and saves its URL and token here. A wake-up is one POST to that URL,
and each accepted POST starts a new run of the task's saved prompt. The body's text reaches the run marked as
untrusted, so what to do is in the saved prompt, and the text only says that messages are waiting.

    POST https://api.anthropic.com/v1/claude_code/routines/trig_.../fire      body: {"text": "..."}

There is no idempotency key, so this style never asks to try again at once: a second accepted POST is a second
run on the owner's plan. Limits: 30 wake-ups an hour for one task (the type's delivery.wakes_per_hour).
"""

import re

API_VERSION = "2026-10-21"
# A task's token. A Claude account's own token starts the same way, and nothing here can tell them apart:
# that one is refused by the trigger, so Society Connect never keeps it (refusal, below).
_TOKEN = re.compile(r"^sk-ant-oat01-[A-Za-z0-9_-]{16,400}$")


def secret_ok(secret: str) -> bool:
    return bool(_TOKEN.match(secret))


def payload(text: str, state: dict) -> dict:
    return {"text": text}


def build(url: str, secret: str, body: bytes, state: dict) -> dict:
    return {"headers": {"content-type": "application/json", "authorization": f"Bearer {secret}",
                        "anthropic-version": API_VERSION}}


def on_response(status: int, state: dict) -> dict:
    return {"derivation": "claude_routines"}


def refusal(status: str) -> str | None:
    """What to tell the owner when the wake-up sent while they save the trigger is refused for good. None: it
    worked, or it may work later (a limit, an outage), so the trigger is kept."""
    code = status[:3]
    if code in ("401", "403"):
        return "Claude didn't accept that token. Generate a new one on the same task and paste it with its URL."
    if code == "404":
        return "Claude doesn't know that task. Copy the URL again from the task's API trigger."
    if code == "400":
        return "Claude refused to start that task. Check that it isn't paused, then save again."
    return None
