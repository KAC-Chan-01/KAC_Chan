# KAC Chan — Discord UI & Interaction Design System

This document is the single source of truth for KAC Chan's Discord interface architecture, visual conventions, component patterns, and runtime hardening rules.

---

## 1. Core Architecture: Components V2

- **Library baseline**: `discord.py >= 2.7.1` (PyPI stable), using `discord.ui.LayoutView` which automatically sets the `IS_COMPONENTS_V2` message flag (`1 << 15`).
- **Unified rendering**: All migrated bot-generated messages, interactive menus, previews, confirmations, status dashboards, error cards, and automated notifications use Components V2 (`LayoutView`, `Container`, `TextDisplay`, `Section`, `Thumbnail`, `Separator`, `MediaGallery`, `ActionRow`).
- **Payload rule**: Components V2 messages never mix `content=`, `embed=`, or `embeds=` with a `LayoutView`. All visible text lives inside `discord.ui.TextDisplay`.
- **Component budget**: Stay well below Discord's 40-component-per-message limit (counting containers, text displays, separators, sections, action rows, and interactive items).
- **Shared primitives**: Centralized in `bot_functions/ui.py` (palette, standardized emojis, `OwnedLayoutView`, `v2_card`, `v2_notice`, `v2_confirm_view`, and recursive component disabling).

---

## 2. Color Palette

Restrained semantic accent colors applied via `Container(accent_color=...)`:

| Role | Constant (`bot_functions/ui.py`) | Color | Usage |
| :--- | :--- | :--- | :--- |
| **Primary / Brand** | `ACCENT_PRIMARY` | `discord.Color.blurple()` | Interactive setup/modify panels, `/help`, `/level`, general menus |
| **Success** | `ACCENT_SUCCESS` | `discord.Color.green()` | Confirmed saves, completed actions, healthy status |
| **Warning** | `ACCENT_WARNING` | `discord.Color.orange()` | Validation prompts, missing selections, soft warnings |
| **Danger / Alert** | `ACCENT_DANGER` | `discord.Color.red()` | Errors, permission denials, honeypot kick logs, DB alerts |
| **Neutral / Muted** | `ACCENT_MUTED` | `discord.Color.light_grey()` | Cancelled/exited panels, empty states |
| **Highlight / Gold** | `ACCENT_GOLD` | `discord.Color.gold()` | `/leaderboard` |
| **System / Config** | `ACCENT_TEAL` | `discord.Color.teal()` | `/status`, `/xp config` |
| **Celebration** | `ACCENT_BIRTHDAY` | `discord.Color.magenta()` | `/calendar`, `/birthday`, birthday announcements |

Feature-specific custom colors (such as admin-configured hex colors in Basic Roles and Anniversary Roles) are preserved on their respective `Container(accent_color=...)`.

---

## 3. Typography & Visual Hierarchy

- **Headings**: Use `#` for top-level feature titles inside panels/dashboards, `##` for card titles, and `###` for subsections.
- **Metadata / Subtext**: Use Discord subtext (`-# ...`) for footers, counts, privacy tags, and subtle hints rather than repeating labels.
- **Dividers**: Use `discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small)` between logical groups inside a `Container` (e.g., header vs. body vs. controls). Never use ASCII borders or horizontal rules (`---`).
- **Mobile & theme legibility**: Avoid wide code blocks, fixed-width ASCII tables, and whitespace-padded alignment. Keep lines short and scannable on mobile light/dark themes.

---

## 4. Standardized Emoji Usage

| Concept | Emoji |
| :--- | :--- |
| Success / Saved | `✅` |
| Error / Blocked | `❌` |
| Warning / Attention | `⚠️` |
| Cancelled / Exited | `✖️` |
| Add | `➕` |
| Modify / Edit | `✏️` |
| Remove / Delete | `🗑️` |
| Settings / Config | `⚙️` |
| Private / Hidden | `🔒` |
| Public / Visible | `👁️` |
| Birthdays | `🎂` |
| Auto Roles | `🎭` |
| Leveling / XP | `📈` |
| Rank Cards | `🖼️` |
| Honeypot | `🛡️` |
| System Status | `🩺` |

Feature-specific emojis (such as custom emojis on Anniversary Role buttons and `<:None:1262992717315571744>` on the Anniversary Remove button) are preserved.

---

## 5. Interactive Component Conventions

### Buttons
- **Standard button ordering**: **Red left → Green right** across all confirmation and action panels:
  - Destructive / Cancel / Exit (`ButtonStyle.danger`) on the **left** (`Exit`, `Don't Post`).
  - Confirm / Save / Post (`ButtonStyle.success`) on the **right** (`Confirm`, `Post`).
  - Secondary navigation (`ButtonStyle.secondary`, e.g., `← Back`, `Enter Description`) sits cleanly in its own logical slot or beside the pair without breaking Red-left / Green-right.
- **Button styles**:
  - `ButtonStyle.success` — Confirm, Post, Save
  - `ButtonStyle.danger` — Exit, Don't Post, Cancel
  - `ButtonStyle.secondary` — Neutral utilities (`Enter Description`, `← Back`, pagination, emoji-only anniversary role buttons)
  - `ButtonStyle.primary` — Primary non-confirm CTA when needed
- **Labels**: Concise, descriptive action verbs (`Confirm`, `Exit`, `Post`, `Don't Post`, `Enter Description`, `← Back`). Exception: Anniversary Role menu buttons intentionally remain sleek emoji-only buttons (`label=None`) per user specification.

### Select Menus & Pagination
- Keep every `Select` within Discord's 25-option cap; paginate long ranges in-place (e.g., Day `1–20` / `21–31`, Year `2027–1900` in descending pages of 22).
- **Pagination** (`/leaderboard`): `◀ Previous` (Secondary) and `Next ▶` (Secondary) hidden on single-page results, updating the existing message in place while preserving the selected image/text display mode even on transient image render failures.

### Confirmations
- Require confirmation (`Exit` [Red] + `Confirm` [Green]) for consequential or destructive actions: posting public role menus (`/basic roles post`, `/anniversary roles post`), removing birthdays (`/birthday remove`), modifying role lists (`/basic roles modify`, `/anniversary roles modify`), adjusting XP (`/xp modify`, deferring before DB writes), and saving multi-field config panels (`/bday config`, `/birthday modify`, `/xp config`).
- Do not add unnecessary confirmations for routine read-only or simple single-step operations.

---

## 6. Interaction Lifecycle, Ownership & Visibility

- **Ownership**: Personal and admin interactive views subclass `OwnedLayoutView(owner_id=interaction.user.id)`. Unauthorized clicks receive an ephemeral V2 error without mutating state.
- **Duplicate-click protection**: Consequential confirm actions guard against concurrent/double submissions (`self._locked` / revision guards in `RankCardSetView`) and disable all interactive items immediately upon completion.
- **Dynamic persistent views (`discord.ui.DynamicItem`)**: Web-UI-managed **Self Roles** use `SelfRoleSelect`, `SelfRoleButton`, and `SelfRoleRemoveButton` registered once at startup so any number of posted panels survive restarts without per-menu view memory accumulation. Non-persistent menus (`persistence=False`) remain active only for the current bot session, and timed menus (`timer_hours > 0`) enforce `expires_at` cleanly on interaction. Menu posting and syncing persist/clean up message IDs safely to prevent orphaned Discord messages.
- **Mention hygiene**: Self-role panels, auto-role panels, `/say` messages, and Server Watcher audit logs pass `allowed_mentions=discord.AllowedMentions.none()`. Birthday announcements scope mentions strictly to the celebrated member (`users=[member], roles=False, everyone=False`).
- **Timeouts**: Interactive panels default to `timeout=300` (5 min) or `timeout=180` (3 min) for confirmations. On timeout, `OwnedLayoutView.on_timeout` disables all controls cleanly.
- **Per-Command Toggles, Public Command Channels & Forced Ephemeral (`bot_functions/bot_config.py`)**:
  - Admins can enable or disable individual slash commands per guild (`disabled_commands` in `bot_config.settings`, toggled live from Web UI `/commands`). `check_command_channel_allowed()` enforces the disabled-command check **before** the admin bypass and returns an ephemeral V2 warning (`Command Disabled — /<cmd> has been turned off by a server administrator.`).
  - For enabled commands, normal users can invoke slash commands in any channel they have `view_channel` access to. Inside configured public command channels (or when none are configured, or for admins), commands use their normal visibility.
  - Outside configured public command channels, `interaction.extras["force_ephemeral"]` forces responses to `ephemeral=True` via `send_command_response`, `defer_command_response`, and `send_command_followup`. Commands that cannot reply ephemerally automatically send an ephemeral redirect pointing to the configured public command channel(s).
- **Error handling**: Return concise, actionable V2 error cards (`ACCENT_DANGER` / `ACCENT_WARNING`). Unhandled slash command exceptions are caught in `KacCommandTree.on_error` and surface an ephemeral `v2_error` card with an 8-character reference ID (`ref: <hex>`). Never expose raw Python tracebacks to users.

---

## 7. Documented Exceptions to Components V2

1. **`/say`**: Intentionally sends raw plain text (`channel.send(message, allowed_mentions=AllowedMentions.none())`) so admins can speak naturally as KAC Chan without card chrome.
2. **Discord Modals** (`discord.ui.Modal`): Native Discord popup form response required for free-text inputs (`/basic roles set`, `/anniversary roles set`, `/rankcard set` color pickers via `_CardColorModal`, and role description modals).
3. **Server Watcher Event Logs (`bot_functions/server_watcher.py`)**: Uses standard `discord.Embed` across all 26 monitored events with a localized bottom ID + `<t:UNIX:f>` timestamp line (`discord.utils.format_dt`) and attached 512×512 Before/After DP comparison PNGs (`attachment://dp_change.png`, with Discord avatar URL fallback and resolved `#channel`/`@member` mentions on the Web UI) for compact audit log scannability.

> **Rank Cards (`bot_functions/rank_card.py`)**: Fully on Components V2 (`RankCardSetView`), including `rank_pill_color` (`#4+` pill override), activity-ranked Chat & Voice rank pills matching `/leaderboard`, and a **Preview in Kagura Studio** link button (`https://antyesti.github.io/Kagura.Studio/`) when `theme == "custom"`.

---

## 8. Runtime Architecture, Reliability & Hosting (Proxmox LXC)

### 3-Service Architecture
- **`kac-chan-bot.service`** (`kac_chan_bot.py`): Discord bot + internal localhost `aiohttp` bridge (`127.0.0.1:8765`, with optional `BRIDGE_SECRET` HMAC header middleware; non-local binds require `BRIDGE_SECRET`).
- **`kac-chan-web.service`** (`kac_chan_web.py`): 18-page FastAPI + Uvicorn + HTMX + Alpine.js + SSE admin dashboard (`127.0.0.1:8080`) with a floating center navigation pill on scroll, exposed privately via `cloudflared` + Cloudflare Zero Trust.
- **`kac-chan-updater.service`** (`run.py`): 60-second GitHub poller that selectively restarts only the service(s) affected by changed files and rolls back via `git reset --hard` if `pip install` fails.

### Concurrency, Activity Ranking, Performance & Security Conventions
- **PyMongo `AsyncMongoClient` & Startup Resilience**: Always iterate cursors with `async for doc in cursor:` (never Motor-style `.to_list(...)`). Use projected reads and 500-document `UpdateOne` + `bulk_write(..., ordered=False)` batches for bulk operations (`recalculate_all_levels()`, `sync_member_presence()`). If MongoDB is unavailable at boot, `_retry_db_startup_loop()` retries subsystem initialization on a 15s → 120s backoff, startup DB alerts redact `mongodb(+srv)://user:pass@` credentials, and `client.tree.sync()` failures never block bridge startup.
- **Background Loop & Write Durability**: `voice_xp_loop`, `birthday_check_loop`, and `honeypot_maintenance_loop` register `PyMongoError` via `add_exception_type` so transient DB errors don't halt loops. Voice XP flushes deduct pending milliseconds only after MongoDB confirms the write; birthday announcements track per-channel delivery (`celebrated_channels`) and only clear `has_role` after removal succeeds or returns `NotFound`; honeypot scheduled unbans are persisted *before* calling `guild.ban(...)` (and cancelled if banning fails or after instant softban unban).
- **Activity-Based Leaderboards & Independent XP Progression (`bot_functions/leveling.py`, `shared_functions/curves.py`)**:
  - **Chat** and **Voice** leaderboards rank active members by `total_messages` and `voice_ms` (backed by compound indexes on `(type, total_messages, user_id)` and `(type, voice_ms, user_id)`) with tie-aware competition ranking (`1, 1, 3`) and ascending `user_id` tie-breaking across `/leaderboard`, `/level`, `/rank`, and the Web UI. **Overall** mode remains ranked by `total_xp`.
  - XP progression, cooldowns, duplicate guards, multipliers, curves, and role rewards remain completely independent of leaderboard sorting. Chat duplicate/cooldown checks run atomically inside per-member `_xp_locks` (recording cooldown/hash only after DB write), `/xp config` writes targeted `$set` diffs instead of full-doc replacements, and `sync_all_rewards()` reports member sync failures truthfully.
  - Curves are validated in `shared_functions/curves.py` by sampling levels `0..1000` (finite, `>= 10` XP/level) before saving, cumulative tables cap at `100,000` levels (`MAX_XP_CAP = 10**12`), and admin XP adjustments cap at `±100,000,000`.
- **Privileged Role Guardrails (`shared_functions/roles.py`)**: Self-role panels, legacy auto-role menus, level reward milestones, and Server Watcher rejoin role restoration check `PRIVILEGED_PERMISSION_FLAGS` (17 dangerous Discord permissions) and bot role hierarchy, refusing privileged roles on add/restore (logging skipped roles in Server Watcher for manual review) while never blocking removals.
- **Web UI Security & Responsiveness (`web_client/app.py`, `web_client/data.py`, `shared_functions/bridge.py`)**: Enforce CSRF `Origin` validation via `_origin_check` (`WEB_ORIGINS` allowlist or same-host fallback) on all non-GET/HEAD/OPTIONS routes; validate numeric inputs via `num()` / `InputError` with 400/422 toast responses; disclose offline-bot reload status via `_with_reload_notice()`; write new rank-card backgrounds and update MongoDB before unlinking old files; compress non-SSE responses with `_SelectiveGZipMiddleware` and serve `/static/` with 7-day `Cache-Control`; cache `fetch_bot_guild()` (10s TTL) and `get_guild_directory()` (15s TTL) and parallelize independent queries with `asyncio.gather()`.
- **Automatic Member Presence Sync**: `member_presence_sync_loop` runs on startup and every 30 minutes (paired with real-time `on_member_remove` / `on_member_join` handlers and guild chunking), marking departed/deleted accounts with `left_at` and clearing it on rejoin so leaderboards, `/calendar`, birthday announcements, and offline Web UI views stay accurate.
- **Live MongoDB Storage Telemetry**: `web_client/data.py` caches `dbStats` (15s) and streams `db_storage` over SSE `/events` to **System Status** (`/status`) using `MONGO_QUOTA_MB` (default `512`) with urgency badges (`< 70%` green, `70–89.9%` yellow, `>= 90%` red).
- **Pillow & HTTP Hygiene**: Reuse bounded `aiohttp.ClientSession` instances (closed in `_graceful_close()`), stream downloads with upfront size caps, save leaderboard PNGs without `optimize=True` and cache negative nameplate lookups, close every `Image` and `BytesIO` in `finally:` blocks, and call `gc.collect()` + Linux `libc.malloc_trim(0)` after heavy card renders (paired with `MALLOC_ARENA_MAX=2` in systemd).
- **Bounded Storage**: Cap runtime dedup/metadata caches (16-byte `blake2b` hashes in `leveling.py`, 512-entry TTL cache in `leaderboard_card.py`), retain up to 500 docs in `watcher_logs` (unlimited embeds in Discord) and `web_activity`, and prune `data/watcher_avatars/` to the newest 100 PNGs. Leave `watcher_saved_roles` unpruned so role restoration works indefinitely.

### System Packages & Fonts
- **Unicode fallback fonts** (required by Pillow for Bengali, Hindi/Devanagari, Japanese, Chinese, Korean, Arabic, and symbols):
  ```bash
  apt update && apt install -y python3 python3-pip python3-venv git curl ca-certificates fonts-dejavu-core fonts-noto-core fonts-noto-cjk
  ```
- **Python baseline**: `discord.py >= 2.7.1`, `pymongo[srv]` (`AsyncMongoClient`), `Pillow`, `fastapi`, `uvicorn[standard]`, `aiohttp`, `httpx`.
