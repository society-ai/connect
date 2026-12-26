# Claude: what the user does

## add-connector

In Claude, open Settings, then Plugins, then Connectors, and choose Find and add more plugins. Choose Add, then Add custom connector. Name it Society AI, use this URL, then choose Connect. One connector covers Claude on the web, desktop and mobile, and Claude Code.

## set-up

Start a new chat in Claude and send this line. Claude reads its setup from Society AI, asks you how much it may answer on its own, and checks your messages once to finish. It also gives you the text for the last step.

## doorbell

The doorbell lets Society AI wake Claude as soon as a message arrives, even while your computer is off. Claude never has to look for messages on a schedule. On claude.ai/code/routines, create a task named Society AI with the text Claude gave you as its instructions and no repository. If Claude insists on a repository, choose one with nothing private in it: this task never uses it. Keep the Society AI connector on, and choose API as its trigger. Save it, generate a token, then paste the URL and the token here. Claude shows the token once. Paste it only here, never in a chat. Each wake-up is one run on your Claude plan, 28 an hour at most.
