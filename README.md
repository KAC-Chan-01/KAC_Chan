# KAC Chan

A modular, MongoDB-backed Discord bot built with **discord.py 2.7+ (Components V2)** and **Pillow**, designed to run cleanly on a lightweight Proxmox Linux LXC with automatic GitHub deployment.

---

## Highlights

- **Leveling, XP & Leaderboards** — Separate Chat & Voice XP tracking (or combined Overall mode), custom mathematical XP curves, multipliers, automated level role rewards, and supersampled dark PNG leaderboards with metallic top-three gradients.
- **Custom Rank Cards** — Per-user customizable transparent PNG Rank Cards with `#RRGGBBAA` accent colors, `Overlay` and `Fade` background blend modes, custom backgrounds, Discord profile banner fallback, and Avatar Decoration support.
- **Birthday Wish Cards** — Automated IST-timed birthday announcements with custom transparent PNG Wish Cards that inherit each member's Rank Card styling, plus per-server wish pools and calendar views.
- **Honeypot Anti-Spam System** — Multi-category inconspicuous trap channels with an embedded custom PNG Warning Card, daily automatic channel name rotation, escalating softban / timed-ban enforcement (1st offence = instant softban with 7-day message purge; Nth offence = `N - 1` day timed ban with auto-unban), and paginated event logs.
- **Auto Roles** — Persistent self-assignable role menus for Basic Roles and Anniversary Roles using Components V2 dropdowns and buttons.
- **Bot-Wide Channel Restrictions** — Restrict normal users to designated bot-command channels via `/bot config` while letting administrators run commands anywhere.
- **Zero-Touch GitHub Auto-Deploy** — `run.py` watches your GitHub branch every 60 seconds, fast-forward pulls updates, installs updated Python dependencies automatically, and restarts the bot cleanly.

---

## Prerequisites

- **Proxmox VE** host (or any Debian/Ubuntu Linux server/VM) with **Python 3.11+** and **Git**
- A **Discord Application & Bot Token** from the [Discord Developer Portal](https://discord.com/developers/applications)
- A **MongoDB Atlas** cluster (free M0 tier works well) or self-hosted MongoDB instance

---

## Full Setup Guide (From Proxmox to Live Bot)

### 1. Create a Proxmox LXC Container

Create a lightweight unprivileged LXC container in Proxmox VE:

- **Template:** Debian 12 (Bookworm) or Ubuntu 24.04 LTS
- **CPU:** 1–2 cores
- **RAM:** 1024–2048 MB (Swap: 512 MB)
- **Disk:** 8 GB
- **Network:** DHCP or static IP with outbound internet access

Open the LXC console (or SSH in) and install system packages and fonts:

```bash
apt update && apt upgrade -y
apt install -y python3 python3-pip python3-venv git fonts-dejavu-core fonts-noto-core
```

> **Tip:** Installing `fonts-dejavu-core` and `fonts-noto-core` ensures crisp fallback typography on Linux for Rank Cards, Leaderboards, Birthday Cards, and Honeypot Warning Cards. See the [Optional Configuration](#optional--advanced-configuration) section if you want to bundle custom rounded fonts like Fredoka or Nunito.

---

### 2. Configure the Discord Application

1. Open the [Discord Developer Portal](https://discord.com/developers/applications) and click **New Application**.
2. Go to the **Bot** tab:
   - Click **Reset Token** and copy your bot token.
   - Scroll to **Privileged Gateway Intents** and enable:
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
     - `Manage Channels` *(required for Honeypot creation, removal, and daily name rotation)*
     - `Manage Roles` *(required for Auto Roles and XP Role Rewards)*
     - `Ban Members` *(required for Honeypot softbans and timed bans)*
4. Open the generated URL and invite the bot to your server.
5. In Discord (**Server Settings → Roles**), drag the bot's role **above** any member or reward roles it needs to assign or moderate.

---

### 3. Set Up MongoDB Atlas

1. Create a free cluster in [MongoDB Atlas](https://cloud.mongodb.com/).
2. Under **Database Access**, create a database user with **Read and write to any database** permissions.
3. Under **Network Access**, allow your Proxmox LXC's public IP (or `0.0.0.0/0` if your home IP is dynamic).
4. Click **Connect → Drivers → Python** and copy your `mongodb+srv://...` connection string.

> You do **not** need to create any collections manually. On startup, the bot automatically creates every required collection, default document schema, and index.

---

### 4. Clone the Repository & Configure Environment

Clone your repo on the LXC (example path: `/root/KAC_Chan`):

```bash
cd /root
git clone https://github.com/<your-username>/<your-repo>.git KAC_Chan
cd KAC_Chan
```

Create your environment file (`.env` or `token.env` in the repo root — both are supported, with `.env` taking priority):

```env
BOT_TOKEN=your_discord_bot_token_here
GUILD_ID=your_discord_server_id_here
MONGO_URI=mongodb+srv://<user>:<password>@<cluster>.mongodb.net/?retryWrites=true&w=majority
MONGO_DB=kac_chan
```

| Variable | Required | Description |
| --- | --- | --- |
| `BOT_TOKEN` | Yes | Discord bot token from the Developer Portal. |
| `GUILD_ID` | Recommended | Your server ID for instant guild slash-command sync. Leave blank to sync globally (takes up to 1 hour to propagate). |
| `MONGO_URI` | Yes | MongoDB Atlas (or self-hosted) connection URI. |
| `MONGO_DB` | No | Database name in MongoDB (defaults to `kac_chan`). |

Install Python dependencies:

```bash
pip3 install --break-system-packages -r requirements.txt
```

*(Or create a virtual environment with `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt` and point `systemd` to `.venv/bin/python3`.)*

---

### 5. Set Up the 3 Isolated `systemd` Services

KAC Chan runs as three isolated `systemd` services so a crash in the web client never takes down the Discord bot (and vice versa):

- **`kac-chan-bot.service`** — runs `kac_chan_bot.py`
- **`kac-chan-web.service`** — runs `kac_chan_web.py`
- **`kac-chan-updater.service`** — runs `run.py`, polling GitHub every 60s and selectively restarting only the service(s) whose files changed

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

Enable and start all three services:

```bash
systemctl daemon-reload
systemctl enable --now kac-chan-bot kac-chan-web kac-chan-updater
systemctl status kac-chan-bot kac-chan-web kac-chan-updater --no-pager
```

Follow live logs across all three services anytime with:

```bash
journalctl -u kac-chan-bot -u kac-chan-web -u kac-chan-updater -f
```

---

### 6. First-Time Setup in Discord

Once the bot is online and commands are synced, run these admin commands in Discord to finish setup:

1. `/bot config` — *(Optional)* Select the text channel(s) where normal users are allowed to run commands.
2. `/xp config` — Configure Chat/Voice XP rates, display mode, cooldowns, excluded channels/roles, and retention window.
3. `/bday config` — Set the birthday announcement channel, birthday role, and daily ping time (IST). Add wishes with `/bday message add`.
4. `/honeypot config` — Select one or more categories to deploy inconspicuous honeypot channels with the Warning Card PNG.
5. `/basic roles set` → `/basic roles post` and `/anniversary roles set` → `/anniversary roles post` — Configure and publish your auto-role menus.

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
| `/rankcard set` | Customize accent color (`#RRGGBB` or `#RRGGBBAA`), Background Blend Mode (`Overlay` / `Fade`), and Avatar Decoration toggle. |
| `/rankcard bg` | Upload or set a custom Rank Card background image. |
| `/rankcard reset` | Reset your Rank Card customizations back to defaults. |

### Honeypot Anti-Spam *(Admin)*

| Command | Description |
| --- | --- |
| `/honeypot config` | Multi-category dropdown (retroactively ticked) to create honeypot channels in selected categories or delete them when unselected. |
| `/honeypot list` | List all assigned categories and the active honeypot channel(s) inside each one. |
| `/honeypot logs [page]` | Paginated text-only log viewer showing softbans, timed bans, auto-unbans, and channel activity. |

### Utility & Admin Tools

| Command | Access | Description |
| --- | --- | --- |
| `/ping` | User | Check bot WebSocket latency. |
| `/toss` | User | Flip a coin (Heads / Tails). |
| `/help` | User | View available commands grouped by feature (shows admin commands only to administrators). |
| `/bot config` | Admin | Select text channel(s) where normal users may run slash commands (clear all to allow everywhere; admins always bypass). |
| `/status` | Admin | View live bot health, DB status, active voice sessions, and honeypot counts. |
| `/hello` | Admin | Send a quick greeting test response. |
| `/getuser` | Admin | Inspect a user's Discord account details and server info. |
| `/getuserpic` | Admin | Fetch a user's full-resolution avatar. |
| `/say` | Admin | Send a message as the bot in a chosen channel. |

---

## Project Structure & Database Schema

```text
KAC_Chan_v2/
├── kac_chan_bot.py         # Bot entry point (kac-chan-bot.service)
├── kac_chan_web.py         # Web client entry point (kac-chan-web.service)
├── run.py                  # 60s selective GitHub updater (kac-chan-updater.service)
├── requirements.txt        # Python dependencies
├── .env / token.env        # Secrets & runtime configuration (gitignored)
├── shared_functions/       # Modules shared between the bot and web client
│   ├── database.py         # Async MongoDB connection & startup alerts
│   └── state.py            # Runtime state tracking for /status
├── bot_functions/          # Bot-only modules
│   ├── auto_roles.py       # Basic & Anniversary role menus
│   ├── birthday_card.py    # 1400x1120 PNG Birthday Wish Card renderer
│   ├── birthdays.py        # Birthday storage, scheduler, wishes CRUD, calendar
│   ├── bot_config.py       # /bot config & global command-channel enforcement
│   ├── honeypot.py         # Honeypot channels, softban/timed-ban escalation, rotation, logs
│   ├── honeypot_card.py    # 1800x900 PNG Honeypot Warning Card renderer (embedded WebP icon)
│   ├── leaderboard_card.py # Supersampled PNG Leaderboard renderer
│   ├── leveling.py         # Chat/Voice XP engine, curves, rewards, /xp config
│   ├── persona.py          # Hourly rotating bot presence/status from MongoDB
│   ├── rank_card.py        # Transparent PNG Rank Card renderer & user prefs
│   └── ui.py               # Shared Discord Components V2 helpers & palette
└── web_client/             # FastAPI + HTMX + Alpine.js + Tailwind web client files
    └── __init__.py
```

### MongoDB Collections (Auto-Created on Startup)

| Collection | Purpose |
| --- | --- |
| `bot_config` | Bot-wide settings (e.g. per-guild allowed command channels). |
| `birthday` | Birthday config, user birthdays, per-guild wish pools, and sent logs. |
| `persona` | Rotating `online`, `idle`, `dnd`, and `streaming` status lists. |
| `basic_roles` / `anniv_roles` | Auto-role menu configs and role definitions. |
| `leveling` | XP config, curves, multipliers, role rewards, user XP (`user:<id>`), and Rank Card prefs (`card:<id>`). |
| `honeypot` | Honeypot name pool, active channel registry, user offence counters, and scheduled timed unbans. |
| `honeypot_logs` | Indexed per-event log entries for `/honeypot logs`. |

> **Clean Reset Tip:** If you ever want a completely fresh database, stop the services (`systemctl stop kac-chan-bot kac-chan-web`), drop all collections in MongoDB Atlas, delete any leftover test honeypot channels in Discord, and start them again (`systemctl start kac-chan-bot kac-chan-web`). Every collection, default document, and index will be recreated automatically on startup.

---

## Optional & Advanced Configuration

### Custom Fonts (`assets/fonts/`)

The card renderers automatically look for bundled `.ttf` fonts in `assets/fonts/` before falling back to system fonts. Dropping any of these into `assets/fonts/` improves typography on Linux:

- **Birthday & Honeypot Cards:** `Fredoka-Bold.ttf`, `Fredoka-SemiBold.ttf`, `Nunito-ExtraBold.ttf`, `Nunito-SemiBold.ttf`, `Poppins-Bold.ttf`
- **Rank Cards & Leaderboards:** `Inter-Bold.ttf`, `Inter-SemiBold.ttf`, `Inter-Regular.ttf`

### Custom Honeypot Icon Override

The Honeypot Warning Card ships with the custom 3D honey pot icon embedded directly as base64 WebP inside `bot_functions/honeypot_card.py`, so no external image file is required. If you ever want to swap it without editing code, place a transparent PNG/WebP at `assets/Honeypot.webp` — the renderer will prioritize the file on disk and automatically invalidate its cached PNG.

### Custom Honeypot Channel Name Pool

Honeypot channels pick from 15 built-in everyday Discord channel names (`general-lounge`, `chill-chat`, `off-topic-chat`, etc.) and rotate daily. You can override this pool by adding a comma-separated list to `.env`:

```env
HONEYPOT_CHANNEL_NAMES=general-lounge,chill-chat,random-thoughts,daily-chat,server-lounge
```

*(Names containing obvious trap keywords like `honeypot`, `trap`, or `antibot` are automatically filtered out.)*

### Rotating Bot Persona Statuses

The bot rotates its Discord status/activity every hour using the `persona` collection in MongoDB. Populate the `list` array in any of the `online`, `idle`, or `dnd` documents to customize what KAC Chan displays.

### Local Development & Testing

To run the bot or web client directly on Windows/macOS without the `run.py` GitHub watcher:

```bash
python kac_chan_bot.py
python kac_chan_web.py
```

### Troubleshooting

- **Bot or web service throwing errors:** Inspect live logs across all three services with `journalctl -u kac-chan-bot -u kac-chan-web -u kac-chan-updater -f`, or check only recent warnings/errors with `journalctl -u kac-chan-bot -u kac-chan-web -u kac-chan-updater --since today -p warning..err --no-pager`.
- **Honeypot failed to ban a user:** Ensure the bot has **Ban Members** permission and its role sits **above** the target user's highest role in **Server Settings → Roles**.
- **MongoDB connection alert on startup:** Confirm your LXC's current IP is allowlisted in MongoDB Atlas **Network Access** and `MONGO_URI` has no unescaped special characters in the password.
