# AGENTS.md

Guidance for AI agents (and the people steering them) contributing to this repository. Read this before opening an issue or pull request. Human contributors are welcome to follow it too.

## What this project is

`synology-scripts` is a collection of standalone helper scripts for Synology NAS devices: checking and deploying SSL certificates, fixing DSM reverse proxy entries, inspecting Docker containers, networks, and ports, and a few housekeeping jobs.

Most users copy one script onto their NAS, edit the variables at the top, and run it over SSH or as a root Task Scheduler job. They are not shell experts. Several scripts replace certificates, rewrite nginx config, restart DSM services, or delete files so that a mistake can take down their reverse proxy, HTTPS, or data. Judge every change from their point of view.

## Scope

**In scope:**

- Fixes and improvements to the existing scripts and their docs
- New small, standalone scripts for Synology NAS administration, agreed on in an issue first

**Out of scope:**

- Updating Docker Engine or Compose beyond what `update_docker_compose.sh` already does. Use `synology-docker` for that.
- Shared libraries, frameworks, or installers that tie the scripts together. Each script stands alone.
- Anything that adds new setup steps for users, such as extra tools to install

If you are unsure whether something is in scope, open an issue and ask before writing code.

## Rules for pull requests

1. **One script, one change per PR.** One bug fix or one feature in one script. Don't touch several scripts in one PR, even for the same kind of fix. Large PRs will be sent back to be split, not reviewed.
2. **Keep it small.** Prefer the smallest change that fixes the problem. Do not refactor, rename, reformat, or "modernize" code you didn't need to touch.
3. **No new tools, languages, or dependencies without asking first.** These are Bash scripts. Don't add Python, Node, CI jobs, linters, or package manifests unless an issue is open and a maintainer has agreed.
4. **No style-only churn.** Do not mix formatting changes into behavior changes.
5. **Don't change user-facing behavior silently.** If a change alters a script's options, defaults, exit codes, or what it touches, say so plainly in the PR description and in its docs.
6. **Don't rename or move scripts.** Users run them from Task Scheduler by name, and the docs link to their download URLs.
7. **Link an issue.** Reference the issue the PR fixes (`Fixes #123`). A new script always needs an agreed issue first.
8. **Use conventional commit titles** with the script as the scope, such as `fix(check_certs): ...`, `feat(showports): ...`, `docs(copy_SSL_certs): ...`, `ci: ...`. Release notes are generated from PR titles (`.github/release.yml`), so write a clear PR title.

## What users rely on

Don't change any of these without an agreed issue.

- **Defaults stay safe.** `check_certs.sh` only checks unless given `--update`, and `--dry-run` changes nothing. Keep that pattern, and use it for new scripts that change things.
- **Exit codes are part of the interface.** `copy_SSL_certs.sh` exits `0` when nothing changed, `1` when it copied a new certificate (on purpose, so Task Scheduler emails the user), and `2` on error. Don't change these.
- **Settings stay at the top.** Scripts that need user settings keep them as clearly marked variables at the top of the file (or in the existing config file, such as `cert_config.json`).

## Writing the scripts

- Every script starts with its `#!` line on the first line.
- Stay compatible with the Bash DSM ships (Bash 4.4 on DSM 7). Generated `/bin/sh` snippets must stay POSIX `sh`.
- Use only tools DSM ships (`jq`, `curl`, `openssl`, `docker`, `synosystemctl`, and so on). Don't assume GNU-only options or extra packages.
- Quote variables and paths. Many NAS paths contain spaces.
- Match the indentation of the file you are editing.
- Scripts you change must pass ShellCheck with no new warnings.
- Scripts live in a folder by area: `certs/`, `docker/`, `hyper_backup/` or `misc/`. A new script goes in the folder that fits, and its docs sit next to it.
- A new script gets an entry in `README.md`, and a `.md` file of its own if it needs more than a few lines of explanation.

## Safety rules

These scripts usually run as root on someone's NAS.

- **Fail closed.** If a lookup, copy, check, or write fails, stop with a clear error. Never carry on after a failed step.
- **Back up before you change DSM files.** Before overwriting a certificate, nginx config, or other system file, keep a copy and say where it is. Never overwrite an existing backup.
- **Deletes must be narrow and visible.** Show what will be deleted first, limit deletes to the configured path, and never delete outside it. Don't widen what an existing script deletes without agreement.
- **Don't touch files you didn't create**, beyond the files the script exists to manage.
- **Keep secrets out of the repo and logs.** Never commit real passwords, private keys, certificates, hostnames, or IPs, and never print passwords or keys. Examples use obvious placeholders.

## Output for users

- Messages should say what happened and what to do next, in plain words.
- Any command the script prints for users to copy must work when pasted as-is: quote paths and values.
- Keep output short. Don't add banners, promotional links, or extra links without maintainer agreement.

## Testing

There is no automated test suite. Test changes by hand:

- Run ShellCheck on the script you changed.
- Run it on a NAS, or on a Linux machine with stand-ins for the DSM paths and tools it uses. For scripts that change things, run the check-only or `--dry-run` mode first, then a real run, and confirm the result (for example, that the new certificate is served, or that DSM's reverse proxy still works).
- Never test destructive scripts against real data. Point them at a copy.

## Being honest about testing

- A script that runs on a Linux machine has not been tested on DSM. Never claim DSM compatibility you haven't verified on real hardware.
- In the PR description, say exactly what you ran: ShellCheck, the NAS model and DSM version, the options you used, and what you didn't test.

## AI disclosure

- Tick the AI box in the PR template and say which tool you used and how.
- Say what a human actually checked: what was read, what was run, and what was not.
- Non-maintainers may have only one AI-assisted PR open at a time.
- An agent must not approve or merge its own PR.

## Before you open a PR

- [ ] It's in scope, and it's one change to one script
- [ ] There's an agreed issue, and the PR links it
- [ ] Defaults, options, exit codes, and script names are unchanged, unless agreed
- [ ] No new tools, languages, or dependencies, unless agreed
- [ ] ShellCheck passes on the changed script
- [ ] Run on a NAS (or say plainly that it wasn't)
- [ ] The script's docs and `README.md` are updated if users will notice the change
- [ ] The PR description says what changed, why, how it was tested, and how AI was used
