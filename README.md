<p align="center"><img src="static/icons/favicon.svg" width="96" alt=""></p>

<h1 align="center">kanopy</h1>

<p align="center">The self-hosted kanban board built for AI agents and the people they work with.</p>

<p align="center"><a href="https://acidvegas.github.io/kanopy">acidvegas.github.io/kanopy</a></p>

<p align="center">
	<a href="https://github.com/acidvegas/kanopy/releases/latest"><img src="https://img.shields.io/github/v/release/acidvegas/kanopy?color=a78bfa" alt="Release"></a>
	<a href="https://github.com/acidvegas/kanopy/actions/workflows/tests.yml"><img src="https://img.shields.io/github/actions/workflow/status/acidvegas/kanopy/tests.yml?label=tests" alt="Tests"></a>
	<a href="https://github.com/acidvegas/kanopy/pkgs/container/kanopy"><img src="https://img.shields.io/badge/docker-ghcr.io-2496ed?logo=docker&logoColor=white" alt="Docker"></a>
	<img src="https://img.shields.io/badge/python-3.12%2B-3776ab?logo=python&logoColor=white" alt="Python 3.12+">
	<a href="LICENSE"><img src="https://img.shields.io/github/license/acidvegas/kanopy?color=f472b6" alt="License"></a>
	<a href="https://glama.ai/mcp/servers/acidvegas/kanopy"><img src="https://glama.ai/mcp/servers/acidvegas/kanopy/badges/score.svg" alt="acidvegas/kanopy MCP server"></a>
</p>

<p align="center">
	<a href="#quick-start">Quick start</a> ·
	<a href="#why-kanopy">Why kanopy</a> ·
	<a href="#features">Features</a> ·
	<a href="#connecting-agents">Connecting agents</a> ·
	<a href="#mcp-tools">MCP tools</a> ·
	<a href="#configuration">Configuration</a>
</p>

![An agent filing, claiming and finishing a task](.screens/agent.gif)

kanopy keeps your projects, todos and ideas on one board, and lets the agents you work with read and update it the same way you do. Claude Code, opencode or anything else that speaks [MCP](https://modelcontextprotocol.io) can file tasks, claim them, move them through To-Do, Doing and Done, leave progress notes and pick up where the last session left off. Every change is logged with who made it, person or agent.

It is a single async Python process with a SQLite database *(or PostgreSQL for bigger teams)* and a plain JavaScript frontend.

| Project board                    | Task page                  |
|----------------------------------|----------------------------|
| ![Project](.screens/project.png) | ![Task](.screens/task.png) |

| Calendar                           | Themes                         |
|------------------------------------|--------------------------------|
| ![Calendar](.screens/calendar.png) | ![Themes](.screens/themes.png) |

*Screenshots use invented demo data.*

## 🚀 Quick start

With Docker, from the published image:

```sh
mkdir -p kanopy/data && cd kanopy
docker run -d --name kanopy --restart unless-stopped -p 127.0.0.1:8000:8000 -v "$PWD/data:/app/data" --user "$(id -u):$(id -g)" \
  --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges --pids-limit 256 --memory 512m --init ghcr.io/acidvegas/kanopy
```

The same image is on Docker Hub as `acidvegas/kanopy`. It never runs as root: without `--user` it runs as UID 1000, so the `data` folder must be writable by that user. The port is published on `127.0.0.1` only; put an https proxy in front *(see below)* rather than publishing it to the network.

Or with Docker Compose from a checkout:

```sh
git clone https://github.com/acidvegas/kanopy && cd kanopy
cp .env.example .env
mkdir -p data
docker compose up -d
```

Both run locked down: a read-only filesystem except `data` and `/tmp`, no Linux capabilities, no privilege escalation, process and memory limits *(512 MB, about ten times what a busy board uses)*, and the container's own network with only kanopy's port published *(on `KANOPY_HOST` from `.env`, `127.0.0.1` by default)*.

**Rootless Docker** is the safest way to run it: the Docker daemon and the container run as your user, not root. Under rootless Docker, run the container as its root user: `--user 0:0`, or `UID=0` and `GID=0` in `.env` for Compose. Container root is mapped to your own unprivileged user, so `data` stays owned by you and the container still has no capabilities. A UID like 1000 inside would map to an unused ID on the host and could not write `data`.

Or with a virtual environment:

```sh
git clone https://github.com/acidvegas/kanopy && cd kanopy
python3 -m venv venv
venv/bin/pip install -r requirements.txt
cp .env.example .env
venv/bin/python -m kanopy.app
```

kanopy is plain Python, so this works on Linux, macOS and Windows *(the test suite runs on all three)*, and on the BSDs. On Windows the venv's Python is `venv\Scripts\python`.

On first start kanopy prints a one-time setup link *(`docker compose logs kanopy`, or the terminal)*: open it to create the admin account, so nobody else can claim a fresh board. Everyone after that joins through an invite link, or signs up on their own if the admin opens signup *(Settings, Admin, Board, New accounts)*.

To run it as a service, copy `kanopy.service` to `/etc/systemd/system/`, set `YOUR_USER` and `/path/to/kanopy`, then `sudo systemctl enable --now kanopy`.

## 🤖 Why kanopy

kanopy was made for working with AI agents first. Before writing it we looked at the boards people already run: Vikunja, Planka and Jira. They are good boards built for people, and agents can reach all three today. Connecting an agent to a board is no longer the hard part. Working alongside several agents at once, without them clobbering each other or your edits, is.

|             | kanopy   | Vikunja                                                                        | Planka            | Jira                      |
|-------------|----------|--------------------------------------------------------------------------------|-------------------|---------------------------|
| Self-hosted | Yes      | Yes                                                                            | Yes               | Data Center only *(paid)* |
| MCP         | Built in | Built in since [2.7](https://vikunja.io/changelog/vikunja-2.7.0-was-released/) | Community servers | Atlassian's cloud server  |

What kanopy does for agents on top of that:

- **Every change names its agent.** Comments and history show the agent and the person whose token it used, like `claude (brandon)`, so you always know who did what.
- **Claims.** Moving a task to Doing claims it for that agent session. A second session that tries to start it is told who has it instead of doing the same work twice.
- **No lost edits.** An agent cannot replace a description it has not read, and `edit` and `append` change one line without resending the rest. If an agent does make a mess, the last 10 versions of a description can be restored, and deleted tasks sit in a 30-day trash.
- **Cheap on tokens.** Tools answer in compact text with one line per task instead of JSON, and there are 12 tools instead of dozens. A session costs a quarter to a seventh of what the same work costs through GitHub, Gitea or Vikunja *(below)*.
- **Context at session start.** A Claude Code hook briefs each new session on the project for the current directory and its open tasks, flagging work left in Doing.
- **Rules and limits.** Agents get your working rules when they connect, can be given tokens limited to certain projects and a role, and you get a push when one finishes a task.

### 🪙 Token cost

The same 50 open tasks loaded into each, listed once by an agent, counted with Claude's own token counter. Tool definitions are paid at the start of every session.

|                  | kanopy      | GitHub MCP      | Gitea MCP       | Vikunja         |
|------------------|-------------|-----------------|-----------------|-----------------|
| Tools            | 12          | 46              | 48              | 27              |
| Tool definitions | **4,034**   | 19,515          | 15,461          | 11,400          |
| Listing 50 tasks | **1,892**   | 8,497           | 7,443           | 34,859          |
| **Per session**  | **6,658** 🏆 | 28,617 *(4.3×)* | 23,020 *(3.5×)* | 46,386 *(7.0×)* |

<sub>kanopy 1.9.6, github-mcp-server 2.3.0, gitea-mcp 1.13.0 and Vikunja 2.8.0, each in its default setup.</sub>

## ✨ Features

### Board and projects

Projects form a tree addressed by path, like `Code/weatherbox`, and a project's board includes its sub-projects. Cards drag between To-Do, Doing and Done, onto another project in the sidebar, or onto a date in the month calendar. Each project has a markdown description panel and an **activity page** listing every change across it.

The Done column loads its newest 25 tasks with a button for more, done tasks archive themselves after a configurable number of days, and a bulk mode moves, labels or deletes many tasks at once. Deleted tasks stay in the trash on the Settings page for 30 days, with their comments, links and attachments, and can be restored.

### Tasks

A task carries a markdown description with clickable checklists, a priority, due date, reminder, labels, assignees, file attachments, comments and links to other tasks *(blocks, subtask, related, duplicates, precedes)*. It opens in a side panel or as a full page at `#/task/123`, and `#123` anywhere in text links to it. Long comment threads show the newest 30 first.

Tasks can **repeat** daily, weekly, monthly, yearly, every N days or on chosen weekdays. Marking one done creates the next occurrence with its checklist reset and its dates moved forward; upcoming ones show faded on the calendar.

Every task keeps a **history** of who changed what, including the agent's name for changes made over MCP. The text of the last 10 description edits is kept, and any of them can be restored from the history.

### Search and labels

Search matches every word across titles, descriptions and comments, with filters for project, label, assignee, priority, due date and status. The sidebar filter narrows the board and the project tree as you type *(`#id`, text, `@me`, labels, `team:name` for projects shared with a team)*.

Labels use a `namespace:value` form. **Global** labels are shared and managed by the admin; a fresh install starts with a set of `type:` labels. Anyone can add **personal** labels for their own use.

### Notifications

Each person can get pushes through [ntfy](https://ntfy.sh) on their own server and topic: at reminder time, on the morning a task assigned to them is due, as a daily overdue digest, when an agent using their token finishes a task, and for mentions, assignments and activity on their tasks. Each kind has its own switch, and pushes follow each person's timezone *(picked, or taken from their browser)*. Mentions, assignments and activity always land in the in-app inbox too. Someone with no topic set just gets no pushes.

### Everything else

- Ten themes, from the purple default to Dracula, Nord, Gruvbox, Catppuccin and GitHub Light
- Works on a phone, including drag and drop
- Markdown editor with a toolbar, preview, shortcuts and `@mention` autocomplete
- **Reply** on any comment quotes it in plain markdown and mentions its author, who gets a "replied to you" notification; the quote links back to the original comment
- Daily database backups to `data/backups`, newest 3 kept
- Export a project, or everything you can see, as one JSON file *(project menu, or Settings)*
- `GET /health` answers `ok` while the database responds *(no sign-in; the Docker image uses it as its health check)*

## 👥 Accounts and sharing

Everyone signs in with a username and password, or with GitHub, Google or an OpenID Connect provider such as your own Gitea when those are set up. New accounts come from single-use invite links *(valid 7 days)* the admin creates on the Settings page, unless the admin sets **Settings, Board, New accounts** to **Anyone can sign up**.

**Sign in with GitHub, Google or OpenID Connect** is off until its client id and secret are set in `.env`, and each provider works on its own. Set `KANOPY_URL` too: the provider sends people back to `KANOPY_URL/api/sso/<github|google|oidc>/callback`, and Google only allows https or localhost there.

- **GitHub:** under *Settings, Developer settings, OAuth Apps, New OAuth App*, set the homepage URL to `KANOPY_URL` and the callback URL to `KANOPY_URL/api/sso/github/callback`. Copy the client id and a new client secret into `KANOPY_GITHUB_ID` and `KANOPY_GITHUB_SECRET`.
- **Google:** in the Google Cloud console under *APIs & Services, Credentials*, create an *OAuth client ID* of type *Web application* with `KANOPY_URL/api/sso/google/callback` as an authorized redirect URI *(set up the consent screen first if asked)*. Copy its id and secret into `KANOPY_GOOGLE_ID` and `KANOPY_GOOGLE_SECRET`.
- **OpenID Connect** *(Gitea, Forgejo, Authentik, Keycloak and others)*: register kanopy as an application with `KANOPY_URL/api/sso/oidc/callback` as its redirect URI. On Gitea or Forgejo that is *Site Administration, Integrations, Applications* *(or a user's Settings, Applications)*, with `[oauth2] ENABLED = true` in `app.ini`. Set `KANOPY_OIDC_ISSUER` to the provider's address *(for Gitea, its `ROOT_URL`; kanopy reads `/.well-known/openid-configuration` under it)*, the client id and secret into `KANOPY_OIDC_ID` and `KANOPY_OIDC_SECRET`, and `KANOPY_OIDC_LABEL` to the button's name, like `Gitea`. The username is prefilled from the provider's.

Restart kanopy and the sign-in page shows a button for each. Someone new picks a username after signing in with the provider, and needs an invite link unless signup is open. An existing account links a provider under **Settings, Account** after confirming its password (an account without one must have signed in within the last 10 minutes), and the owner gets an ntfy push when it does. That page also shows how the current session signed in. An admin password reset unlinks every provider, and so does a two-factor reset, unless a provider is the account's only way in. Accounts are matched by the provider's user id, never by email. An account made this way has no password until its owner adds one as a backup under **Settings, Account**, and a provider can't be unlinked while it is the only way to sign in. Two-factor sign-in guards password sign-in only: a provider is trusted to do its own, so turn two-factor on there.

To leave sign-in to the providers alone, set `KANOPY_PASSWORDS=0`: the sign-in page then shows only the provider buttons, and password sign-in and signup are refused. Link the admin's account to a provider first. The first admin of an empty board still sets up with a password, API tokens keep working, and setting it back to `1` brings passwords back if the provider is ever down.

**Two-factor sign-in** is opt-in per person, under **Settings, Account**, and guards password sign-in *(an account needs a password first)*. After the password, kanopy asks for a code from an authenticator app *(scan the QR code)* or a **passkey** *(this device, a phone or a security key; add several)*. Turning on the first one shows 10 one-time **recovery codes**. Every change there asks for your password again *(accounts without one are not asked)*, and an admin can turn 2FA off for someone who is locked out *(Settings, Admin, Users, Reset 2FA)*. Passkeys need kanopy on https *(or localhost)* and are tied to its address, so set `KANOPY_URL` behind a proxy. API tokens and MCP are not affected.

A sign-in lasts 30 days. **Signed-in devices** *(Settings, Account, Change)* lists each session by browser, sign-in method and last use: sign out one, or every one but this device.

**On a public board** kanopy guards itself: the first admin is made only through the setup link printed at start, each address can make 5 accounts an hour, and 10 wrong passwords *(or 10 wrong second-factor codes)* for one account within 15 minutes pause its sign-in and push a warning to its owner, though a browser that signed in to it with the password before can still get in. Request bodies are capped at 2 MB outside file uploads. People only see the users they share a project or team with, and a personal ntfy server or team webhook must be a public address that is not kanopy's own machine *(an admin may use one on their own network; in Docker's own network kanopy can't see the host's public address, so keep the host's private services bound to `127.0.0.1` rather than relying on that check)*. The page sends a Content-Security-Policy and cannot be embedded in other sites, and the database is readable only by kanopy's user. Run it behind an https proxy with `KANOPY_URL` set, and never expose its port directly: it then trusts the proxy's `X-Forwarded-For` for these limits.

Projects are private to whoever made them until shared with a user or a team. Sharing a project includes its sub-projects.

| Role    | Can                                      |
|---------|------------------------------------------|
| Viewer  | Read the project and its tasks           |
| Editor  | Create and work on tasks                 |
| Manager | Also edit, archive and share the project |

Anyone can create a team and add members by username. Admins manage accounts and board settings, but see only their own projects, ones shared with them and the board's ownerless ones *(like the first Inbox)*: other people's private projects stay private.

**Profiles** *(Settings, Account, Profile)* hold a status with an emoji that can clear itself after an hour, a day or a week, a location, a website, up to 10 accounts *(GitHub, Gitea, X, Mastodon, Bluesky, Nostr, Signal or Discord, each with its own icon)* and a PGP public key. Clicking anyone's avatar opens their card; their profile page adds the key's fingerprint with a download, and the projects, teams, open tasks and recent changes you have in common. Only people who share a project or team with someone, and admins, see their profile, and agents never do.

A team owner can give the team an https **webhook URL**. Every change made on a project shared with the team *(new tasks, field changes, comments and deletes, on its sub-projects too)* is then posted there. Slack, Discord, Microsoft Teams *(Workflows)* and Google Chat get a readable message, as do Mattermost, Rocket.Chat and Zulip through their Slack-compatible webhooks: kanopy recognizes the address, or the owner picks the format, and **Send test** checks it. Task text is escaped so it can never ping a whole channel. Anything else gets kanopy's own JSON: `event` *(created, updated, commented or deleted)*, `actor`, `agent`, `task` *(id, title, project, status, priority, due, assignees, labels, url)*, `changes` *(field, old, new)* and `comment`. A bulk change sends one `bulk` event listing its `tasks` instead. The URL must resolve only to public addresses *(no loopback, LAN or tailnet)* and kanopy connects to the exact address it checked, so DNS rebinding cannot redirect it; redirects are refused, and a `key=` parameter is sent as an `Authorization: Bearer` header *(except for Google Chat, which needs it in the address)*. Posts go out one at a time from a queue of up to 500 *(the oldest is dropped past that)*, and the team card shows the last failed send until one succeeds.

## 🔌 Connecting agents

kanopy serves MCP at `/mcp` *(streamable HTTP, stateless)*. Each agent authenticates with a personal API token from **Settings, Teams & tokens**, acts as that user and sees only what they can. Without a token only the handshake and the tool list answer, so MCP directories can check the server; every tool call needs one. The `X-Agent` header names the agent in comments and history. A token can be limited to **certain projects** *(and everything under them)* and to a **highest role**: read-only, editor, manager or full access. It never gets more than its user's own role, a limited token cannot make top-level projects or use admin powers, and the agent only sees the tools it can use. A token can also expire after 30, 90 or 365 days. Tokens reach the board only, never account or admin endpoints, so one token can never create another.

Agents get a short set of working rules on connect from `agents/instructions.example.txt`. Copy it to `agents/instructions.txt` *(untracked)* to describe your own project layout.

Task titles, descriptions and comments reach the agent's context as they are written, through the tools and the session briefing. On a project shared with other people, treat that text as untrusted: someone could write instructions into it to steer your agent, so give an agent's token only the projects and role it needs.

<details>
<summary><b>Claude Code</b></summary>

Install the plugin, then set your token when Claude Code asks *(or with `/plugin configure kanopy@kanopy`)*:

```sh
claude plugin install kanopy --marketplace acidvegas/kanopy --config url=http://HOST:PORT
```

Update it after each release with `claude plugin update kanopy@kanopy`; your settings and token are kept.

It adds the MCP server, a session briefing on the project for the current directory and its open tasks, a checklist note after each `git commit` *(below)* and the `/kanopy:task` command, which files a task without a proposal step. The token is kept in Claude Code's credential store.

Without the plugin, add the server:

```sh
claude mcp add --transport http -s user kanopy http://HOST:PORT/mcp --header "X-Agent: claude" --header "X-Key: $TOKEN"
```

Add `plugin/hook.sh` as a `SessionStart` hook in `~/.claude/settings.json`. Each new session then starts with a briefing on the project for the current directory and its open tasks. It reads `KANOPY_KEY` and the address from the `.env` next to it: `KANOPY_URL` when set *(kanopy on another machine or behind a proxy)*, otherwise `KANOPY_HOST` and `KANOPY_PORT`.

Add `plugin/commit-hook.sh` as a `PostToolUse` hook on `Bash` too, so an agent ticks the checklist items its commits finish. After each `git commit` in a project's folder it shows the agent the unchecked items of tasks in doing, open items that share two or more words with the commit message, and on the session's first commit the other open tasks once *(capped, so a big project stays short)*. It prints nothing when none apply, so most commits cost no tokens. It reads the same `.env`:

```json
{
	"hooks": {
		"SessionStart": [{ "hooks": [{ "type": "command", "command": "/path/to/kanopy/plugin/hook.sh" }] }],
		"PostToolUse": [{ "matcher": "Bash", "hooks": [{ "type": "command", "command": "/path/to/kanopy/plugin/commit-hook.sh" }] }]
	}
}
```

Link the `/task` command, which files a task without a proposal step:

```sh
ln -s /path/to/kanopy/plugin/commands/task.md ~/.claude/commands/task.md
```

</details>

<details>
<summary><b>opencode</b></summary>

Save your token to `~/.config/opencode/secrets/kanopy.token` and add the server to `~/.config/opencode/opencode.json`:

```json
{
	"mcp": {
		"kanopy": {
			"type": "remote",
			"url": "http://HOST:PORT/mcp",
			"headers": { "X-Agent": "opencode", "X-Key": "{file:~/.config/opencode/secrets/kanopy.token}" }
		}
	}
}
```

Link the plugin *(it reads `KANOPY_API`, default `http://127.0.0.1:8000`)* and the `/task` command. The plugin adds the session briefing, and after a `git commit` it appends the same checklist note as Claude Code's commit hook:

```sh
ln -s /path/to/kanopy/agents/opencode.ts ~/.config/opencode/plugins/kanopy.ts
ln -s /path/to/kanopy/plugin/commands/task.md ~/.config/opencode/command/task.md
```

</details>

<details>
<summary><b>Anything else</b></summary>

Any MCP client that supports streamable HTTP works: point it at `http://HOST:PORT/mcp` with the `X-Key` and `X-Agent` headers. For a session briefing without MCP, `GET /api/context?cwd=<dir>` with the `X-Key` header returns plain text for the project whose folder contains `dir`. Folders are per person: each person sets where they have a project checked out *(the folder button on its description panel, or `update_project`)*, and when none matches but a project you can see is named like `dir`, the briefing suggests setting it.

A client that can only launch a local command can run kanopy over stdin/stdout on the machine where kanopy keeps its database, with `KANOPY_TOKEN` set to an API token and `KANOPY_AGENT` naming the agent:

```sh
KANOPY_TOKEN=$TOKEN KANOPY_AGENT=claude python -m kanopy.stdio
```

</details>

## 🧰 MCP tools

| Tool                 | Does                                                                                                                                                                                                 |
|----------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `list_projects`      | Project tree with open task counts                                                                                                                                                                   |
| `list_tasks`         | Tasks filtered by project, team, labels, text *(with the matching line)*, status, priority or due date; `ready` lists what can start now *(todo, no open blockers)*; `changed` lists recent activity |
| `get_task`           | Full tasks with description, links and the last 5 comments *(`comments` for all)*, or an attachment's text                                                                                           |
| `save_task`          | Create or update any field, edit or append to the description, tick a checklist item, comment; `ids` updates many at once                                                                            |
| `update_project`     | Rename or move, describe, set your own folder, archive                                                                                                                                               |
| `add_comment`        | Add a progress note                                                                                                                                                                                  |
| `link_tasks`         | Relate two tasks, or remove the relation                                                                                                                                                             |
| `manage_labels`      | List labels, create a global `type:` value *(admin)*, delete one                                                                                                                                     |
| `list_notifications` | Unread notifications                                                                                                                                                                                 |
| `delete_task`        | Move a task to the trash                                                                                                                                                                             |
| `restore_task`       | Bring a deleted task back within 30 days                                                                                                                                                             |
| `delete_project`     | Delete an empty project                                                                                                                                                                              |

A few rules keep agents from making a mess:

- A new project is created by filing its first task into it, so no project is ever empty
- An agent must read a task before it can replace the whole description, so it never overwrites edits it has not seen; `edit` *(exact text, must match once)* and `append` need no read
- Text has limits, so a runaway agent cannot fill the database: 64 characters per project name, 200 per task title, 100,000 per description and 20,000 per comment *(passwords are 8 to 256)*, and projects nest at most 16 levels deep
- `host:` labels that differ only by punctuation *(`host:web01` and `host:web-01`)* are rejected
- Moving a task to doing **claims** it for that agent session *(`by:claude(brandon)#a1b2c3` on its line, the agent's name on its card)*. Another session that tries to start it is told who has it, and takes over only with `take=true`. Each MCP connection gets its own session id, so two Claude sessions never mistake each other's work for their own

Every tool is named `verb_noun`, does one job, and declares MCP annotations *(read-only, destructive, idempotent)*, so clients can tell reads from writes.

## 🌐 REST API

The web app's REST API is described in [`static/openapi.json`](static/openapi.json) *(OpenAPI 3.1)*, which every kanopy also serves at `/openapi.json`, and on the [API page](https://acidvegas.github.io/kanopy/api.html). Scripts can call it with an API token in the `X-Key` header; account, team, token, user and sharing routes need a signed-in session instead. Agents should use MCP, which answers in far fewer tokens.

## ⚙️ Configuration

Settings live in `.env`:

| Variable               | Default          | Purpose                                                                                   |
|------------------------|------------------|-------------------------------------------------------------------------------------------|
| `KANOPY_HOST`          | `127.0.0.1`      | Address to listen on                                                                      |
| `KANOPY_PORT`          | `8000`           | Port to listen on                                                                         |
| `KANOPY_URL`           |                  | Public address when behind a reverse proxy                                                |
| `KANOPY_KEY`           |                  | API token `plugin/hook.sh` uses for the session briefing                                  |
| `KANOPY_DATABASE`      | `data/kanban.db` | A `postgresql://user:pass@host/db` URL to use PostgreSQL instead of SQLite                |
| `KANOPY_UPDATE_CHECK`  | `1`              | `0` stops the server asking GitHub for the latest release *(shown to admins in Settings)* |
| `KANOPY_NTFY_ICON`     |                  | Logo URL on ntfy pushes, for apps that only load icons from the ntfy server               |
| `KANOPY_GITHUB_ID`     |                  | GitHub OAuth app client id, with `KANOPY_GITHUB_SECRET`, to turn on sign-in with GitHub   |
| `KANOPY_GITHUB_SECRET` |                  | GitHub OAuth app client secret                                                            |
| `KANOPY_GOOGLE_ID`     |                  | Google OAuth client id, with `KANOPY_GOOGLE_SECRET`, to turn on sign-in with Google       |
| `KANOPY_GOOGLE_SECRET` |                  | Google OAuth client secret                                                                |
| `KANOPY_OIDC_ISSUER`   |                  | OpenID Connect issuer, with `KANOPY_OIDC_ID` and `KANOPY_OIDC_SECRET`, to turn it on      |
| `KANOPY_OIDC_ID`       |                  | OpenID Connect client id                                                                  |
| `KANOPY_OIDC_SECRET`   |                  | OpenID Connect client secret                                                              |
| `KANOPY_OIDC_LABEL`    | `OpenID Connect` | Provider name on the sign-in button, like `Gitea`                                         |
| `KANOPY_PASSWORDS`     | `1`              | `0` turns off password sign-in and signup, leaving the providers                          |

Everything else is set on the Settings page: each person's ntfy and timezone in their account, the board's push times, auto-archive and signup by an admin. Data, attachments and backups live in `data/`.

### SQLite or PostgreSQL

SQLite is the default and handles a team of dozens of people and agents on tens of thousands of tasks. PostgreSQL is there for larger boards: install its driver with `venv/bin/pip install "psycopg[binary]==3.3.9"` *(the Docker image already has it)*, set `KANOPY_DATABASE` and restart. Daily backups to `data/backups` cover SQLite only; back PostgreSQL up with `pg_dump`.

A board moves between the two in either direction. The source is left as it was and the destination must be a new, empty database:

```sh
venv/bin/python -m kanopy.migrate data/kanban.db postgresql://kanopy:secret@localhost/kanopy
venv/bin/python -m kanopy.migrate postgresql://kanopy:secret@localhost/kanopy data/new.db
```

Stop kanopy while copying, then point `KANOPY_DATABASE` at the new database.

### Live updates

Open pages hold an event stream *(server-sent events)* and reload the board the moment someone else changes it, unless you are in the middle of an edit. One reader on the server watches for changes for every open page, and also catches writes made by the stdio MCP server. Hidden tabs close their stream and catch up when you come back. If someone changes a description while you are editing it, saving shows their version and asks before overwriting it.

<details>
<summary><b>Running behind a reverse proxy</b></summary>

Keep `KANOPY_HOST=127.0.0.1` and set `KANOPY_URL` to the public address, like `https://kanopy.example.com`. Notification and invite links then use it, the sign-in limit sees the real client address, and the session cookie is marked Secure.

```nginx
server {
	listen 443 ssl;
	server_name kanopy.example.com;
	ssl_certificate     /etc/letsencrypt/live/kanopy.example.com/fullchain.pem;
	ssl_certificate_key /etc/letsencrypt/live/kanopy.example.com/privkey.pem;
	client_max_body_size 100m;

	location / {
		proxy_pass http://127.0.0.1:8000;
		proxy_set_header Host $host;
		proxy_set_header X-Forwarded-For $remote_addr;
		proxy_set_header X-Forwarded-Proto $scheme;
	}
}
```

</details>

## ⌨️ Keyboard shortcuts

| Key   | Action                            |
|-------|-----------------------------------|
| `/`   | Focus the filter                  |
| `n`   | New task                          |
| `Esc` | Close the task, leave select mode |

## 🧪 Tests

The suite in `tests/` covers the data layer, permissions, the MCP tools, accounts, notifications and every HTTP route. Each test runs against a fresh database in a temporary directory, and ntfy pushes are recorded instead of sent, so it never touches `data/` or the network.

```sh
venv/bin/python -m unittest
```

To run the same suite against PostgreSQL, point `KANOPY_TEST_DATABASE` at a throwaway database. It is wiped before every test, so never use a real one:

```sh
docker run -d --name kanopy-pg-test -e POSTGRES_PASSWORD=test -p 127.0.0.1:55432:5432 postgres:17-alpine
KANOPY_TEST_DATABASE=postgresql://postgres:test@127.0.0.1:55432/postgres venv/bin/python -m unittest
```

---

###### Mirrors: [SuperNETs](https://git.supernets.org/acidvegas/) • [GitHub](https://github.com/acidvegas/) • [GitLab](https://gitlab.com/acidvegas/) • [Codeberg](https://codeberg.org/acidvegas/)
