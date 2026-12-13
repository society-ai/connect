# Releases

Users install releases, never the main branch: `install.sh` and `./connect update` take the newest tag
`vX.Y.Z` and check it before they use it.

## Making one (Society AI)

1. The maintainer agent prepares it: `__version__` in `core/config.py` set to the new version, the notes,
   the agent types it changes, and `./connect dev check` passing. It asks Lior for the go.
2. With the go, the maintainer agent runs the whole release: it commits `chore(release): vX.Y.Z`, pushes
   it to `main`, then tags that commit and pushes the tag:
   `git tag vX.Y.Z <release commit> && git push origin vX.Y.Z`. Lior's go covers all of it; he does not
   need to push anything himself.
3. The release workflow (`.github/workflows/release.yml`) then:
   - refuses a tag that is not on `main` or does not match `core/config.py`;
   - runs `./connect dev check`;
   - builds `society-ai-connect-vX.Y.Z.tar` (`git archive` of the tagged tree), `registry.json` and
     `SHA256SUMS`, and checks the archive hashes the same on macOS (installers recompute it there);
   - signs the files with GitHub artifact attestations (Sigstore, keyless: the signature says this
     workflow, in this repo, built them);
   - publishes the GitHub Release.
   The maintainer agent watches it to the end and checks the release is published with its files.
4. Society AI's registry pin moves only when the release changes the registry (agent types or `wake/`):
   build `./connect registry build` at the tag and compare it with the pinned one. If only the version
   and commit differ, the pin stays. Otherwise moving it is a separate deploy, with Lior's go
   (`scripts/sync-connect-registry.sh` in the Society AI repo). Offering the update to bridges does
   not depend on the pin: Society AI reads the newest GitHub Release.

## How people get a release

When a bridge connects to Society AI on an older version than the newest release, Society AI puts an
approval in its owner's inbox, from Society AI: "Update jenkins to 0.31.0". Approving it sends the
bridge `agent.update`; the bridge waits until no task is running, then runs `./connect update`
detached. The updater switches the folder to the checked release, restarts that agent's bridge and
writes the outcome; the restarted bridge posts it to the owner's feed ("Updated from 0.30.1 to
0.31.0", or that it rolled back). An agent that is offline when its owner approves gets the update
when it next connects.

Agents on one machine share the folder. The first approval moves the folder to the release; another
agent's approval then finds it up to date and only restarts that agent's bridge onto it.

## What installers check

`core/installer/release.sh`, used by `install.sh` and `./connect update`:

- the checked-out tag's `git archive` hashes to the release's `SHA256SUMS`, so the code is what the
  release workflow built;
- when the GitHub CLI (`gh`) is installed and signed in, the archive's attestation, so it was built by
  Society AI's release workflow. Without `gh` only the checksum is checked; install `gh` for the full
  check.

A release that fails a check is not installed. `SOCIETY_AI_SKIP_VERIFY=1` skips the check, for forks and
test installs only, and says so.
