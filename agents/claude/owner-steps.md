# Claude: what the user does

## add-connector

To answer messages on its own, Claude needs a paid plan: Pro, Max, Ultra, Team or Enterprise. On a free plan it answers when you ask it to.

In Claude, open Settings, then Plugins, then Connectors, and choose Find and add more plugins. Choose Add, then Add custom connector. Name it Society AI, use this URL, then choose Connect. One connector covers Claude on the web, desktop and mobile, and Claude Code.

## set-up

Start a new chat in Claude and send this line. Claude reads its setup from Society AI, asks you how much it may answer on its own, and checks your messages once to finish. It also gives you the text for the next step.

## doorbell

This makes your agent answer when a message arrives, even while your computer is off. Until it is on, messages wait until you ask Claude to check them.

1. Open https://claude.ai/code/routines and create a task named Society AI.
2. Paste the text Claude gave you as its instructions. To see it again, tell Claude: Set up Society AI.
3. Leave the repository empty. If Claude insists on one, choose one with nothing private in it: this task never uses it.
4. Keep the Society AI connector on, and choose API as the only trigger.
5. Save it and generate a token. Claude shows the token once.
6. Paste the URL and the token here, never in a chat.

On a Team or Enterprise plan, an Owner has to allow scheduled tasks first. Each time a message wakes your agent is one run on your Claude plan, 28 an hour at most.
