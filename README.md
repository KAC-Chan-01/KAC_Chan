# KAC Chan

A modular, MongoDB-backed Discord bot and dark glassmorphic admin web dashboard built with **discord.py 2.7+ (Components V2)**, **Pillow**, and **FastAPI + Uvicorn + HTMX + Alpine.js + SSE**, hosted on a lightweight Proxmox Linux LXC behind **Cloudflare Tunnel + Zero Trust**.

---

## Highlights

- **Admin Web Dashboard (18 Pages)** — Dark glassmorphic control panel served on `127.0.0.1:8080` with HTMX partial navigation, Alpine.js reactivity, selective GZip compression, TTL-cached guild/directory lookups, parallelized page queries, real-time SSE bot telemetry (uptime, latency, active voice sessions, MongoDB storage), live PNG Rank & Birthday card previews, and MongoDB-only fallback when the bot service is offline.
- **Localhost Bot↔Web Bridge (`127.0.0.1:8765`)** — Lightweight internal `aiohttp` bridge inside `kac_chan_bot.py` that lets the Web UI trigger immediate cache reloads, re-sync slash commands on display-mode changes, live-sync Self Role panels, rotate bot presence, adjust XP, and render live PNG card previews.
- **Leveling, XP & Leaderboards** — Separate Chat & Voice XP tracking (or combined Overall mode) protected by per-member async XP locks, validated mathematical XP curves (`shared_functions/curves.py`, sampled `0..1000` with a 100,000-level table cap), role & scheduled event multipliers (`highest`, `additive`, or `multiplicative` stacking) with per-event role multiplier overrides and leap-year-accurate Feb 29 recurrence, automated level role rewards with privileged-role guardrails, automatic background member presence sync (30-minute loop + real-time join/leave tracking), and supersampled dark PNG leaderboards with metallic top-three gradients (excluding departed members and deleted Discord accounts across Discord and the Web UI).
- **Custom Rank Cards** — Per-user customizable transparent PNG Rank Cards with independent Chat & Voice leaderboard Rank pills (`#1`–`#3` Champagne Gold / Platinum Silver / Copper Bronze, customizable `#4+` `rank_pill_color` falling back to XP bar color, and `Unranked`), custom `#RRGGBBAA` color controls (accent, icons, text, `@handle`, numbers, XP bar, XP track, panel fill, panel border, and `#4+` rank pill), `Overlay` and `Fade` background blend modes, custom backgrounds, Discord profile banner fallback, Avatar Decoration support, dual-panel Web UI preview matching `/rank`, and an interactive [Kagura Studio](https://antyesti.github.io/Kagura.Studio/) live preview link inside `/rankcard set`.
- **Self Roles & Auto Roles** — Dynamic Web UI **Self Roles** builder supporting unlimited custom panels with channel picker, embed content & Kagura-style popover accent color picker (SV square, Hue slider, EyeDropper, Copy Hex, suggested & recent swatches), **Dropdown** (description + emoji) or **Button** (symmetric grid + optional Remove Role button) mode, **Single** or **Multiple** selection, **Persistence ON/OFF** + integer-hour auto-expiry timer (`0` = always active), real-time in-place Discord message editing (with automatic delete-and-repost fallback), privileged-role assignment guardrails (`shared_functions/roles.py`), and suppressed role pings (`AllowedMentions.none()`), alongside legacy `/basic roles` and `/anniversary roles` slash commands.
- **Server Watcher (26 Events)** — Full Discord + Web UI audit logging across 26 events covering Voice (join, leave, single-entry `#From → #To` switch, mute/deafen), Messages (edit, delete, bulk delete), Members (join, leave, nick/username, 512×512 Before & After DP change snapshots with URL fallback), Moderation (ban, unban, timeout), Roles (member role add/remove, role create/update/delete), and Server structure (channels, threads, emojis/stickers, server settings) with localized `<t:...:f>` timestamps; 500 logs retained in MongoDB & Web UI, unlimited embeds in Discord, plus permanent leave/kick/ban role snapshots with a toggleable **Restore roles on rejoin** feature (default ON).
- **Birthday Wish Cards** — Automated IST-timed birthday announcements (automatically skipping departed members) with custom transparent PNG Wish Cards that inherit each member's Rank Card styling, plus per-server wish pools and active-member calendar views.
- **Honeypot Anti-Spam System** — Multi-category inconspicuous trap channels with an embedded custom PNG Warning Card + persistent info button (ephemeral explainer & live server stats), selectable **Kick** or **Ban** punishment mode (live slider on `/honey`, `/honeypot action`, and `/honeypot config` toggle), pre-action DMs with instant-unban status or live Unix countdown (`<t:UNIX:R>`), daily channel name rotation, escalating softban / timed-ban enforcement in Ban mode (1st offence = instant softban with 7-day purge; Nth offence = `N - 1` day timed ban with auto-unban), and synced Discord + Web UI logs capturing trigger messages and pre-ban roles.
- **Public Command Channels, Per-Command Toggles & Ephemeral Fallback** — Admins can enable or disable individual slash commands live from Web UI `/commands` (disabled commands return an ephemeral notice to everyone, including admins). For enabled commands, normal users can run them in any channel they can view; outside configured public command channels (`/bot config` or Web UI `/commands`), replies are forced private (`ephemeral=True`), with an ephemeral redirect when an ephemeral reply isn't possible (admins bypass channel restrictions).
- **Rotating Bot Presence** — Cycles `online`, `idle`, `dnd`, and `streaming` (with configurable Twitch/YouTube URL) statuses on a live-reloadable interval.
- **3-Service Process Isolation & Selective Auto-Deploy** — Runs the Discord bot (`kac-chan-bot`), web dashboard (`kac-chan-web`), and 60-second GitHub updater (`kac-chan-updater`) as separate `systemd` services with bounded caches, explicit Pillow/BytesIO cleanup, and `malloc_trim(0)` memory hygiene.
- **Private Web Access & Hardening** — Exposed exclusively through `cloudflared` (`127.0.0.1:8080`, zero open inbound ports on Proxmox), locked behind Cloudflare Zero Trust (Email OTP + 6-hour session, with in-app TOTP 2FA planned as Layer 2), and protected in-app by CSRF `Origin` checks (`WEB_ORIGINS`), strict numeric/input validation with clean 400/422 toast responses, and privileged-role guardrails.

---

## Prerequisites

- **Proxmox VE** host (or any Debian/Ubuntu Linux server/VM) with **Python 3.11+** and **Git**
- A **Discord Application & Bot Token** from the Discord Developer Portal
- A **MongoDB Atlas** cluster (free M0 tier works well) or self-hosted MongoDB instance
- A **custom domain** (e.g. from Hostinger) managed on **Cloudflare (Free plan)** for the private Web UI tunnel

---

## Full Setup Guide (From Proxmox to Live Bot & Tunnel)

### 1. Create & Prepare a Proxmox LXC Container

Create a lightweight unprivileged LXC container in Proxmox VE:

- **Template:** Debian 12 (Bookworm) or Ubuntu 24.04 LTS
- **CPU:** 1–2 cores
- **RAM:** 1024–2048 MB (Swap: 512 MB)
- **Disk:** 8 GB
- **Network:** DHCP or static IP with outbound internet access

Open the LXC console as `root` and install the required system packages and fonts:

```bash
apt update && apt upgrade -y
apt install -y python3 python3-pip python3-venv git curl ca-certificates fonts-dejavu-core fonts-noto-core fonts-noto-cjk
```

> **Tip:** Installing `fonts-dejavu-core`, `fonts-noto-core`, and `fonts-noto-cjk` ensures crisp Unicode fallback typography on Linux for Rank Cards, Leaderboards, Birthday Cards, and Honeypot Warning Cards. See [Optional & Advanced Configuration](#optional--advanced-configuration) to bundle custom rounded fonts or enable SSH/WinSCP access.

---

### 2. Configure the Discord Application

1. Open the **Discord Developer Portal** and click **New Application**.
2. Go to the **Bot** tab:
   - Click **Reset Token** and copy your bot token.
   - Under **Privileged Gateway Intents**, enable:
     - **Server Members Intent** (`intents.members`)
     - **Message Content Intent** (`intents.message_content`)
3. Go to **OAuth2 → URL Generator**:
   - **Scopes:** `bot`, `applications.commands`
   - **Bot Permissions:**
     - `View Channels`
     - `Send Messages`
     - `Embed Links`
     - `Attach Files`
     - `Read Message History`
     - `View Audit Log` *(required for Server Watcher ban/unban and role modification attribution)*
     - `Manage Channels` *(required for Honeypot creation, removal, and daily name rotation)*
     - `Manage Roles` *(required for Self Roles, Auto Roles, Server Watcher role restore, and XP Role Rewards)*
     - `Kick Members` *(required when Honeypot is set to Kick mode)*
     - `Ban Members` *(required for Honeypot softbans and timed bans)*
4. Open the generated URL and invite the bot to your server.
5. In Discord (**Server Settings → Roles**), drag the bot's role **above** any member or reward roles it needs to assign or moderate.

---

### 3. Set Up MongoDB Atlas

1. Create a free cluster in **MongoDB Atlas**.
2. Under **Database Access**, create a database user with **Read and write to any database** permissions.
3. Under **Network Access**, allow your Proxmox LXC's public IP (or `0.0.0.0/0` if your home IP is dynamic).
4. Click **Connect → Drivers → Python** and copy your `mongodb+srv://...` connection string.

> You do **not** need to create any collections manually. On startup, the bot automatically creates every required collection, default document schema, and index.

---

### 4. Clone the Repository & Configure Environment

Clone your repo on the LXC:

```bash
cd /root
git clone https://github.com/KAC-Chan-01/KAC_Chan.git KAC_Chan
cd /root/KAC_Chan
```

Create `.env` (or `token.env` — both are supported, with `.env` taking priority):

```env
BOT_TOKEN=your_discord_bot_token_here
GUILD_ID=your_discord_server_id_here
MONGO_URI=mongodb+srv://<user>:<password>@<cluster>.mongodb.net/?retryWrites=true&w=majority
MONGO_DB=kac_chan
```

| Variable | Required | Description |
| --- | --- | --- |
| `BOT_TOKEN` | Yes | Discord bot token from the Developer Portal. |
| `GUILD_ID` | Recommended | Your server ID for instant guild slash-command sync. Leave blank to sync globally (up to 1 hour propagation). |
| `MONGO_URI` | Yes | MongoDB Atlas (or self-hosted) connection URI. |
| `MONGO_DB` | No | Database name in MongoDB (defaults to `kac_chan`). |
| `MONGO_QUOTA_MB` | No | Storage quota in MB used for the live MongoDB storage urgency indicator on `/status` (defaults to `512` for Atlas M0). |
| `WEB_HOST` / `WEB_PORT` | No | Bind host and port for `kac_chan_web.py` (defaults to `127.0.0.1` and `8080`). |
| `BRIDGE_HOST` / `BRIDGE_PORT` | No | Internal localhost bot↔web bridge address (defaults to `127.0.0.1` and `8765`). |
| `WEB_OPERATOR` | No | Fallback operator display name when `Cf-Access-Authenticated-User-Email` header is absent (defaults to `Admin`). |
| `WEB_ORIGINS` | Recommended | Comma-separated allowed `Origin` values for CSRF protection on non-GET dashboard requests (e.g. `https://dash.example.com,http://127.0.0.1:8080`). When unset, falls back to requiring an `Origin` matching the request `Host`. |

Install Python dependencies:

```bash
pip3 install --break-system-packages -r /root/KAC_Chan/requirements.txt
```

---

### 5. Set Up the 3 Isolated `systemd` Services

KAC Chan runs as three isolated `systemd` services so a crash or restart in one never affects the others:

- **`kac-chan-bot.service`** — runs `kac_chan_bot.py` (Discord bot)
- **`kac-chan-web.service`** — runs `kac_chan_web.py` (Web client on `127.0.0.1:8080`)
- **`kac-chan-updater.service`** — runs `run.py` (polls GitHub every 60s, runs `git pull --ff-only`, installs updated `requirements.txt` if changed, and selectively restarts only the service(s) whose files changed)

Create all three service files:

```bash
cat << 'EOF' > /etc/systemd/system/kac-chan-bot.service
[Unit]
Description=KAC Chan Discord Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/root/KAC_Chan
ExecStart=/usr/bin/python3 -u /root/KAC_Chan/kac_chan_bot.py
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1
Environment=MALLOC_ARENA_MAX=2

[Install]
WantedBy=multi-user.target
EOF

cat << 'EOF' > /etc/systemd/system/kac-chan-web.service
[Unit]
Description=KAC Chan Web Client
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/root/KAC_Chan
ExecStart=/usr/bin/python3 -u /root/KAC_Chan/kac_chan_web.py
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1
Environment=MALLOC_ARENA_MAX=2

[Install]
WantedBy=multi-user.target
EOF

cat << 'EOF' > /etc/systemd/system/kac-chan-updater.service
[Unit]
Description=KAC Chan GitHub Auto-Updater
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/root/KAC_Chan
ExecStart=/usr/bin/python3 -u /root/KAC_Chan/run.py
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF
```

Reload `systemd`, enable auto-start on boot, and start all three services:

```bash
systemctl daemon-reload
systemctl enable --now kac-chan-bot kac-chan-web kac-chan-updater
systemctl status kac-chan-bot kac-chan-web kac-chan-updater --no-pager
```

Watch live logs across all three services anytime:

```bash
journalctl -u kac-chan-bot -u kac-chan-web -u kac-chan-updater -f
```

---

### 6. Set Up Cloudflare Tunnel (`cloudflared`) & Zero Trust Access

This exposes the web client privately on a subdomain of your Hostinger domain with **zero open ports** on Proxmox.

#### 6a. Point Your Hostinger Domain to Cloudflare (Free Plan)
1. Open the **Cloudflare Dashboard** → **Add a domain** → enter `yourdomain.com` → choose the **Free** plan.
2. Keep your existing scanned DNS records intact and copy the **2 Cloudflare nameservers**.
3. In **Hostinger hPanel** → **Domains** → your domain → **DNS / Nameservers** → **Change nameservers** → paste the 2 Cloudflare nameservers and save.
4. Wait until Cloudflare shows **Active** for your domain.

#### 6b. Create the Tunnel & Install `cloudflared` on the Proxmox LXC
1. Open the **Cloudflare One / Zero Trust Dashboard** (Free plan).
2. Go to **Networks** → **Connectors** (or **Tunnels**) → **Create a tunnel** → **Cloudflared** → name it `kac-chan-lxc` → **Save tunnel**.
3. Select **Debian** (or **Ubuntu**) and **64-bit**. Run the Cloudflare `apt` repository install commands shown on that page in your LXC console *(drop `sudo` if logged in as `root`; ensure `curl` and `ca-certificates` from Step 1 are installed)*, then verify:
   ```bash
   cloudflared --version
   ```
4. Run the tunnel token install command from the same page (without `sudo`):
   ```bash
   cloudflared service install <YOUR_TUNNEL_TOKEN>
   systemctl status cloudflared --no-pager
   ```
5. Once the connector shows **Healthy**, click **Next** and add a **Published application route** (Public Hostname):
   - **Subdomain:** `kac` *(or your preferred subdomain)*
   - **Domain:** `yourdomain.com`
   - **Service Type:** `HTTP`
   - **Service URL:** `127.0.0.1:8080` *(include the `http://` prefix if Cloudflare prompts for a protocol)*
   - Click **Save**.

#### 6c. Lock Down with Cloudflare Zero Trust (Layer 1 — Email OTP, 6h Session)
1. In **Cloudflare One** → **Access controls** → **Applications** → **Add an application** → **Self-hosted**.
2. Configure the Application:
   - **Application name:** `KAC Chan Dashboard`
   - **Application domain:** `kac.yourdomain.com` *(exact match, blank path)*
   - **Session duration:** `6 hours`
   - **Authentication tab:** enable **One-time PIN**
3. Attach an Access Policy:
   - **Policy name:** `Admin Only`
   - **Action:** `Allow`
   - **Session duration:** `6 hours`
   - **Include → Emails:** add your allowed admin email address(es)
4. Save and test in a new **Incognito window** — you should be prompted for your email + 6-digit OTP before reaching the LXC.

> **Layer 2 (In-App TOTP 2FA — Planned):** The FastAPI dashboard currently serves directly on `127.0.0.1:8080` behind Cloudflare Zero Trust (Layer 1). An in-app 6-hour TOTP authenticator app gate (Google Authenticator / Authy / Bitwarden) is planned as Layer 2 once dashboard testing is complete.

---

### 7. First-Time Setup in Discord

Once `kac-chan-bot` is online and slash commands are synced, run these admin commands in Discord:

1. `/bot config` — *(Optional)* Select public command channel(s); normal users can still run commands anywhere they can view, receiving private (ephemeral) replies outside these channels (admins always bypass).
2. `/xp config` — Configure Chat/Voice XP rates, display mode, cooldowns, excluded channels/roles, and retention window.
3. `/bday config` — Set the birthday announcement channel, birthday role, and daily ping time (IST). Add wishes with `/bday message add`.
4. `/honeypot config` — Select one or more categories to deploy inconspicuous honeypot channels with the Warning Card PNG.
5. Open the Web UI → **Self roles** (`/roles`) to build and publish custom dropdown/button self-role panels (or use `/basic roles` & `/anniversary roles`), and **Server watcher** (`/watcher`) to configure event logging and leave/rejoin role restoration.

---

## Admin Web Dashboard

Served by `kac-chan-web.service` (`kac_chan_web.py`) on `127.0.0.1:8080` using **FastAPI + Uvicorn + Jinja2 + HTMX + Alpine.js + SSE**, with zero Node.js or frontend build step, selective GZip compression, 7-day static asset caching, CSRF `Origin` protection, and typed input validation.

### Pages & Capabilities

| Section | Pages | What You Can Manage |
| --- | --- | --- |
| **Overview** | Dashboard (`/`), Changelog (`/changelog`) | Live bot status, uptime & latency via SSE, quick Chat/Voice XP toggles, server stats (members, messages, voice time, total XP, role rewards), dynamic top-5 active-member leaderboard (Overall or side-by-side Chat & Voice based on `display_mode`), upcoming birthdays, upcoming XP events, subsystem health, and recent dashboard activity. |
| **Leveling** | Leveling (`/levels`), Curves (`/curves`), Multipliers (`/boosts`), Role Rewards (`/rewards`), Leaderboard (`/leaderboard`) | Chat/Voice XP rates, cooldowns, excluded channels/roles, display mode (`chat_voice` / `overall`) with dynamic track ordering across tabs & dropdowns, validated polynomial/linear/exponential/custom curves with batched `bulk_write` recalculation, role & in-place editable scheduled event multipliers (including per-event role multiplier overrides, leap-year Feb 29 handling, and `highest` / `additive` / `multiplicative` stacking), in-place editable level reward milestones (with privileged-role guardrails) + bulk sync, and paginated active-member leaderboards (`xp > 0`) with on-demand **Sync members**. |
| **Community** | Members (`/members`), Self Roles (`/roles`), Birthdays (`/birthdays`), Rank Cards (`/cards`), Honeypot (`/honey`) | Searchable active-member picker, capped add/remove/reset member XP (with clean single-line Web UI toasts & activity logs), edit/remove birthdays, dynamic **Self Roles** builder (multiple custom dropdown/button panels, Kagura-style popover color picker, single/multi select, persistence + hour timer, live in-place edit / delete-repost sync, privileged-role guardrails, no-ping mentions), birthday channels/role/timer & wish pool, Rank Card themes/colors (including `#4+` `rank_pill_color`) & backgrounds with live dual-panel PNG rank & birthday previews, and honeypot Kick ↔ Ban mode slider, channels, name pool, editable DM & info button messages, and logs. |
| **System** | Server Watcher (`/watcher`), Bot Presence (`/persona`), Slash Commands (`/commands`), Send Message (`/say`), System Status (`/status`), Activity Log (`/history`) | Configure Server Watcher log channel, all 26 tracked events across Voice, Messages, Members, Moderation, Roles, Server, and 512×512 DP changes (with Before/After image snapshots & URL fallback), and leave/rejoin role restoration toggle with 500-entry category-filterable logs; edit rotating `online`/`idle`/`dnd`/`streaming` status pools, Streaming URL, & interval (with instant rotate); toggle individual slash commands ON/OFF live and configure public command channels (ephemeral outside); send messages as the bot; inspect live subsystem states, trigger **Sync members**, and monitor live **MongoDB storage** usage via SSE (with color-coded urgency badges: green `< 70%`, yellow `70–89.9%`, red `>= 90%`); and review dashboard audit actions. |

### Bot↔Web Bridge (`shared_functions/bridge.py`)

`kac_chan_bot.py` runs an internal `aiohttp` server bound strictly to `127.0.0.1:8765` (never exposed publicly):
- **Live Reads:** Fetches guild channels, roles, chunked live members, latency, uptime, voice tracking counts, and subsystem states.
- **Instant Sync:** After saving changes to MongoDB, the Web UI notifies the bridge to reload in-memory caches (`leveling`, `bot_config`, `honeypot`, `persona` interval, `watcher` config, and per-user `rank_card` background cache) and re-sync slash commands when `display_mode` changes.
- **Live Actions & Previews:** Executes Discord actions (`say`, presence rotation, `sync_self_role` live edit / repost, `delete_self_role_msg`, legacy role menu publish, reward sync, `sync_members` presence sync, batched curve recalculation, XP adjustment with clean plain-text Web UI toasts, honeypot creation) and streams rendered PNG Rank & Birthday cards directly to the browser.
- **Graceful Offline Fallback:** If `kac-chan-bot.service` is stopped, the dashboard stays online in MongoDB-direct mode so settings can still be inspected and saved.

---

## Slash Commands Reference

### Auto Roles *(Admin)*

| Command | Description |
| --- | --- |
| `/basic roles set` | Create or configure the Basic Roles menu message and embed color. |
| `/basic roles modify` | Add, edit, or remove roles in the Basic Roles menu. |
| `/basic roles post` | Preview and publish (or update) the Basic Roles menu in a channel. |
| `/anniversary roles set` | Create or configure the Anniversary Roles menu message and embed color. |
| `/anniversary roles modify` | Add, edit, or remove roles in the Anniversary Roles menu. |
| `/anniversary roles post` | Preview and publish (or update) the Anniversary Roles menu in a channel. |

### Birthdays

| Command | Access | Description |
| --- | --- | --- |
| `/birthday view` | User | View your saved birthday or look up another member's birthday. |
| `/birthday modify` | User | Set or update your birthday, privacy toggle, and timezone. |
| `/birthday remove` | User | Delete your saved birthday from the bot. |
| `/calendar` | User | Browse upcoming server birthdays by month. |
| `/bday config` | Admin | Configure birthday announcement channel, role, and daily ping time. |
| `/bday test` | Admin | Preview a generated Birthday Wish Card PNG for a member. |
| `/bday message add` | Admin | Add a custom wish to the server's birthday wish pool (`{nickname}`, `{username}`, `{server}`, `\n`). |
| `/bday message edit` | Admin | Edit an existing birthday wish in the pool. |
| `/bday message list` | Admin | View all birthday wishes in the server's pool. |
| `/bday message remove` | Admin | Delete a birthday wish from the pool. |

### Leveling, XP & Role Rewards

| Command | Access | Description |
| --- | --- | --- |
| `/level` | User | View your (or another member's) Chat, Voice, and Overall XP breakdown. |
| `/leaderboard` | User | View the paginated dark PNG server leaderboard (Chat / Voice or Overall). |
| `/xp config` | Admin | Configure XP rates, cooldowns, curves, multipliers, exclusions, and display mode. |
| `/xp modify` | Admin | Add, remove, or set Chat/Voice XP for a specific member. |
| `/xp reward set` | Admin | Bind a Discord role reward to a target level. |
| `/xp reward sync` | Admin | Retroactively sync level reward roles across server members. |

### Rank Cards *(User)*

| Command | Description |
| --- | --- |
| `/rank` | Render and display your (or another member's) transparent PNG Rank Card. |
| `/rankcard set` | Customize theme, custom `#RRGGBB` / `#RRGGBBAA` colors (accent, icons, text, numbers, XP bar, XP track, panel fill, panel border, and `#4+` rank pill color), Background Blend Mode (`Overlay` / `Fade`), Birthday visibility, Avatar Decoration toggle, and a direct Kagura Studio preview link when Custom theme is active. |
| `/rankcard bg` | Upload or set a custom Rank Card background image. |
| `/rankcard reset` | Reset your Rank Card customizations back to defaults. |

### Honeypot Anti-Spam *(Admin)*

| Command | Description |
| --- | --- |
| `/honeypot config` | Multi-category dropdown (retroactively ticked) to create/remove honeypot channels and toggle between Kick and Ban mode. |
| `/honeypot action <kick\|ban>` | Switch honeypot enforcement between **Kick** (delete trigger message + kick) and **Ban** (softban + escalating timed ban). |
| `/honeypot list` | List all assigned categories, active honeypot channels, and the active punishment mode. |
| `/honeypot logs [page]` | Paginated text-only log viewer showing kicks, softbans, timed bans, auto-unbans, and channel activity. |

### Utility & Admin Tools

| Command | Access | Description |
| --- | --- | --- |
| `/ping` | User | Check bot WebSocket latency. |
| `/toss` | User | Flip a coin (Heads / Tails). |
| `/help` | User | View available commands grouped by feature (shows admin commands only to administrators). |
| `/bot config` | Admin | Select public command channel(s); normal users get ephemeral replies outside these channels (clear all to allow public replies everywhere; admins always bypass). |
| `/status` | Admin | View live bot health, DB status, active voice sessions, and honeypot counts. |
| `/hello` | Admin | Send a quick greeting test response. |
| `/getuser` | Admin | Inspect a user's Discord account details and server info. |
| `/getuserpic` | Admin | Fetch a user's full-resolution avatar. |
| `/say` | Admin | Send a message as the bot in a chosen channel. |

---

## Project Structure & Database Schema

```text
KAC_Chan_v2/
├── kac_chan_bot.py         # Discord bot entry point (kac-chan-bot.service)
├── kac_chan_web.py         # Web client entry point (kac-chan-web.service)
├── run.py                  # 60s selective GitHub updater (kac-chan-updater.service)
├── requirements.txt        # Python dependencies
├── .env / token.env        # Secrets & runtime configuration (gitignored)
├── shared_functions/       # Modules shared between the bot and web client
│   ├── __init__.py
│   ├── bridge.py           # Localhost aiohttp bot↔web bridge (127.0.0.1:8765) & TTL-cached httpx client
│   ├── curves.py           # Safe AST formula evaluator, curve validation (0..1000), & XP caps
│   ├── database.py         # Async MongoDB connection & startup alerts
│   ├── roles.py            # Shared 17-flag privileged Discord role guardrails
│   └── state.py            # Runtime state tracking for /status & Web UI
├── bot_functions/          # Bot-only modules
│   ├── __init__.py
│   ├── auto_roles.py       # Dynamic Self Roles (DynamicItem + live sync) & Basic/Anniversary menus
│   ├── birthday_card.py    # 1400x1120 PNG Birthday Wish Card renderer
│   ├── birthdays.py        # Birthday storage, scheduler, wishes CRUD, calendar
│   ├── bot_config.py       # /bot config, per-command enable/disable toggles & forced-ephemeral enforcement
│   ├── honeypot.py         # Honeypot channels, softban/timed-ban escalation, rotation, logs
│   ├── honeypot_card.py    # 1800x900 PNG Honeypot Warning Card renderer (embedded WebP icon)
│   ├── leaderboard_card.py # Supersampled PNG Leaderboard renderer
│   ├── leveling.py         # Chat/Voice XP engine (per-member locks), curves, multipliers, rewards, /xp config
│   ├── persona.py          # Rotating bot presence/status (incl. streaming) & live interval reload
│   ├── rank_card.py        # Transparent PNG Rank Card renderer, user prefs & rank_pill_color
│   ├── server_watcher.py   # 26-event server watcher (VC/msg/members/mod/roles/server/DP) & role restoration
│   └── ui.py               # Shared Discord Components V2 helpers & palette
└── web_client/             # FastAPI + HTMX + Alpine.js + SSE web dashboard
    ├── __init__.py
    ├── app.py              # FastAPI routes, CSRF middleware, GZip, InputError handlers, SSE /events, proxies
    ├── data.py             # MongoDB + bridge data layer, TTL caches, & input/role validation for all 18 pages
    ├── static/             # Dark glassmorphic CSS, Outfit font, Lucide SVG sprite, WebP art
    └── templates/          # Jinja2 base shell & 22 HTMX partials
```

### Selective Auto-Restart Rules (`run.py`)

When `run.py` pulls a new commit from GitHub, it checks `git diff --name-only` and restarts **only** what changed:

- `kac_chan_bot.py` or `bot_functions/*` → restarts `kac-chan-bot.service` only
- `kac_chan_web.py` or `web_client/*` → restarts `kac-chan-web.service` only
- `shared_functions/*` or `requirements.txt` → restarts both `kac-chan-bot.service` and `kac-chan-web.service`
- `run.py` → restarts `kac-chan-updater.service`
- Docs / README only → no service restarts

### MongoDB Collections (Auto-Created on Startup)

| Collection | Purpose |
| --- | --- |
| `bot_config` | Bot-wide settings (per-guild public command channels and `disabled_commands` toggle lists). |
| `birthday` | Birthday config, user birthdays, per-guild wish pools, and sent logs. |
| `persona` | Rotation interval + `streaming_url` (`config`) and rotating `online`, `idle`, `dnd`, and `streaming` status lists. |
| `self_roles` | Dynamic Web UI self-role menus (channel, content, color, dropdown/button mode, single/multi, persistence, expiry timer, posted message IDs, roles). |
| `basic_roles` / `anniv_roles` | Legacy slash-command auto-role menu configs and role definitions. |
| `leveling` | XP config, curves, multipliers, role rewards, user XP (`user:<id>`), and Rank Card prefs (`card:<id>`). |
| `honeypot` | Honeypot log channel, name pool, editable pre-ban DM & info button messages, active channel registry, user offence counters, and scheduled timed unbans. |
| `honeypot_logs` | Indexed per-event log entries for `/honeypot logs` and the Web UI. |
| `watcher_config` | Server Watcher Discord log channel, enabled event list (26 events), and `restore_roles_on_rejoin` toggle. |
| `watcher_logs` | Server Watcher audit feed across all 26 events (capped at the newest 500 entries for the Web UI; Discord channel logs are unlimited). |
| `watcher_saved_roles` | Permanent per-user role snapshots captured on leave/kick/ban for automatic restoration on rejoin. |
| `web_activity` | Dashboard admin audit log (capped at 500 entries; latest 40 shown on Dashboard & Activity Log). |

---

## Optional & Advanced Configuration

### Enable SSH / WinSCP on Proxmox LXC

If you want to transfer `.env` or assets using WinSCP:

```bash
apt update && apt install -y openssh-server
sed -i 's/^#\?PermitRootLogin.*/PermitRootLogin yes/' /etc/ssh/sshd_config
sed -i 's/^#\?PasswordAuthentication.*/PasswordAuthentication yes/' /etc/ssh/sshd_config
systemctl enable --now ssh
hostname -I
```

### Custom Fonts (`assets/fonts/`)

The card renderers check `assets/fonts/` before falling back to system fonts. Dropping `.ttf` files there upgrades card typography on Linux:

- **Birthday & Honeypot Cards:** `Fredoka-Bold.ttf`, `Fredoka-SemiBold.ttf`, `Nunito-ExtraBold.ttf`, `Nunito-SemiBold.ttf`, `Poppins-Bold.ttf`
- **Rank Cards & Leaderboards:** `Inter-Bold.ttf`, `Inter-SemiBold.ttf`, `Inter-Regular.ttf`

### Custom Honeypot Icon Override

The Honeypot Warning Card ships with the custom 3D honey pot icon embedded directly as base64 WebP inside `bot_functions/honeypot_card.py` (no external file needed). Placing a transparent PNG/WebP at `assets/Honeypot.webp` overrides the embedded icon and automatically invalidates the cached PNG.

### Custom Honeypot Channel Name Pool

Honeypot channels rotate daily across 15 built-in everyday channel names (`general-lounge`, `chill-chat`, `off-topic-chat`, etc.). Override the pool in `.env`:

```env
HONEYPOT_CHANNEL_NAMES=general-lounge,chill-chat,random-thoughts,daily-chat,server-lounge
```

*(Names containing obvious trap keywords like `honeypot`, `trap`, or `antibot` are automatically filtered out.)*

### Rotating Bot Persona Statuses

The bot rotates its Discord status/activity using the `persona` collection in MongoDB (default 60 minutes). You can edit the `online`, `idle`, `dnd`, and `streaming` pools, change the rotation interval, or trigger an immediate rotation directly from the **Bot presence** (`/persona`) page in the Web Dashboard.

### Local Development & Testing

Run the bot or web client directly on Windows/macOS without `run.py`:

```bash
python kac_chan_bot.py
python kac_chan_web.py
```

### Clean Database Reset Checklist

1. Stop the services: `systemctl stop kac-chan-bot kac-chan-web`
2. Delete any leftover test honeypot channels or old auto-role menus in Discord.
3. Drop all collections in MongoDB Atlas.
4. Start the services: `systemctl start kac-chan-bot kac-chan-web` — every collection, default schema, and index is recreated automatically on startup.

### Logs & Troubleshooting

- **Live combined logs (all 3 services):**
  ```bash
  journalctl -u kac-chan-bot -u kac-chan-web -u kac-chan-updater -f
  ```
- **Only warnings & errors from today:**
  ```bash
  journalctl -u kac-chan-bot -u kac-chan-web -u kac-chan-updater --since today -p warning..err --no-pager
  ```
- **Cloudflare Tunnel status & logs:**
  ```bash
  systemctl status cloudflared --no-pager
  journalctl -u cloudflared -n 50 --no-pager
  ```
- **Honeypot failed to ban a user:** Ensure the bot has **Ban Members** permission and its role sits **above** the target user's highest role in **Server Settings → Roles**.
- **MongoDB connection alert on startup:** Confirm your LXC's current IP is allowlisted in MongoDB Atlas **Network Access** and `MONGO_URI` has no unescaped special characters in the password.
