<p align="center"><img src="https://raw.githubusercontent.com/acidvegas/kanopy/main/static/icons/favicon.svg" width="96" alt=""></p>
<h1 align="center">kanopy</h1>
<p align="center">The self-hosted kanban board built for AI agents and the people they work with.</p>
<p align="center"><a href="https://acidvegas.github.io/kanopy">Website</a> · <a href="https://acidvegas.github.io/kanopy/docs.html">Documentation</a> · <a href="https://github.com/acidvegas/kanopy">GitHub</a></p>

![An agent filing, claiming and finishing a task](https://raw.githubusercontent.com/acidvegas/kanopy/main/.screens/agent.gif)

kanopy keeps your projects, todos and ideas on one board, and lets the agents you work with read and update it the same way you do. Claude Code, OpenCode, Codex, Cursor or anything else that speaks [MCP](https://modelcontextprotocol.io) can file tasks, claim them, move them through To-Do, Doing and Done and leave progress notes. Every change is logged with who made it, person or agent.

- 🤖 **Built for agents:** MCP built in, claims so two agents never take the same task, session briefings, and every change names its agent
- 🪙 **Cheap on tokens:** 6,610 tokens per agent session, against 23,020 for Gitea's MCP server, 28,617 for GitHub's and 46,386 for Vikunja *(same 50 tasks)*
- 👥 **Made for teams:** sign in with GitHub, Google or any OpenID Connect provider; projects shared with people or teams; task updates posted to Slack, Discord, Microsoft Teams or Google Chat
- 🗂️ **A real board:** nested projects, drag and drop, a calendar, checklists, comments, links, history, live updates and 10 themes

## 🏷️ Tags

| Tag      | What it is               |
|----------|--------------------------|
| `latest` | The newest release       |
| `1.8`    | The newest 1.8.x release |
| `1.8.7`  | One exact release        |

Images are built for `linux/amd64` and `linux/arm64`, and the same image is on GitHub as `ghcr.io/acidvegas/kanopy`.

## 🚀 Quick start

```sh
mkdir -p kanopy/data && cd kanopy
docker run -d --name kanopy -p 8000:8000 -e KANOPY_HOST=0.0.0.0 -v "$PWD/data:/app/data" --user "$(id -u):$(id -g)" acidvegas/kanopy
docker logs kanopy
```

On first start kanopy prints a one-time setup link in the logs: open it to create the admin account. Everyone after that joins through an invite link, or signs up on their own if the admin opens signup.

The image never runs as root. Without `--user` it runs as UID 1000, so the `data` folder must be writable by that user.

### Docker Compose

```yaml
services:
  kanopy:
    image: acidvegas/kanopy
    restart: unless-stopped
    ports:
      - "8000:8000"
    environment:
      KANOPY_HOST: 0.0.0.0
      KANOPY_URL: https://kanopy.example.com # your public address, behind a reverse proxy
    volumes:
      - ./data:/app/data
```

## ⚙️ Configuration

| Variable              | Default          | Purpose                                                                      |
|-----------------------|------------------|------------------------------------------------------------------------------|
| `KANOPY_HOST`         | `127.0.0.1`      | Address to listen on *(the image sets `0.0.0.0`)*                            |
| `KANOPY_PORT`         | `8000`           | Port to listen on                                                            |
| `KANOPY_URL`          |                  | Public address when behind a reverse proxy                                   |
| `KANOPY_DATABASE`     | `data/kanban.db` | A `postgresql://user:pass@host/db` URL to use PostgreSQL instead of SQLite   |
| `KANOPY_UPDATE_CHECK` | `1`              | `0` stops the check for new releases                                         |
| `KANOPY_GITHUB_ID`    |                  | GitHub OAuth client id, with `KANOPY_GITHUB_SECRET`, for sign-in with GitHub |
| `KANOPY_GOOGLE_ID`    |                  | Google OAuth client id, with `KANOPY_GOOGLE_SECRET`, for sign-in with Google |
| `KANOPY_OIDC_ISSUER`  |                  | OpenID Connect issuer, with `KANOPY_OIDC_ID` and `KANOPY_OIDC_SECRET`        |
| `KANOPY_OIDC_LABEL`   | `OpenID Connect` | Provider name on the sign-in button, like `Gitea`                            |
| `KANOPY_PASSWORDS`    | `1`              | `0` turns off password sign-in, leaving the providers                        |

Everything else is set on the Settings page. The PostgreSQL driver is already in the image.

## 💾 Data and upgrades

Everything kanopy stores lives in `/app/data`: the SQLite database, attachments and daily backups *(SQLite only; use `pg_dump` for PostgreSQL)*. To upgrade, pull the new image and recreate the container; the database is upgraded on start.

```sh
docker pull acidvegas/kanopy
docker rm -f kanopy
# then the same docker run as above
```

## 🔌 Connecting an agent

Create an API token under **Settings, Teams & tokens**, then point your MCP client at `http://HOST:8000/mcp` with the `X-Key` header. For Claude Code:

```sh
claude mcp add --transport http -s user kanopy http://HOST:8000/mcp --header "X-Agent: claude" --header "X-Key: $TOKEN"
```

Setup for OpenCode, the session briefing hook, every MCP tool and the REST API are in the [documentation](https://acidvegas.github.io/kanopy/docs.html).
