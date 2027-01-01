# KAC Chan — Discord UI & Interaction Design System

This document is the single source of truth for KAC Chan's Discord interface architecture, visual conventions, component patterns, and interaction behavior.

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
- **Pagination** (`/leaderboard`): `◀ Previous` (Secondary), disabled `Page X / Y` indicator (Secondary), `Next ▶` (Secondary), updating the existing message in place.

### Confirmations
- Require confirmation (`Exit` [Red] + `Confirm` [Green]) for consequential or destructive actions: posting public role menus (`/basic roles post`, `/anniversary roles post`), removing birthdays (`/birthday remove`), modifying role lists (`/basic roles modify`, `/anniversary roles modify`), and saving multi-field config panels (`/bday config`, `/birthday modify`).
- Do not add unnecessary confirmations for routine read-only or simple single-step operations.

---

## 6. Interaction Lifecycle, Ownership & Visibility

- **Ownership**: Personal and admin interactive views subclass `OwnedLayoutView(owner_id=interaction.user.id)`. Unauthorized clicks receive an ephemeral V2 error without mutating state.
- **Duplicate-click protection**: Consequential confirm actions guard against concurrent/double submissions (`self._locked` / revision guards in `RankCardSetView`) and disable all interactive items immediately upon completion.
- **Dynamic persistent views (`discord.ui.DynamicItem`)**: Web-UI-managed **Self Roles** use `SelfRoleSelect`, `SelfRoleButton`, and `SelfRoleRemoveButton` registered once at startup so any number of posted panels survive restarts without per-menu view memory accumulation. Non-persistent menus (`persistence=False`) remain active only for the current bot session, and timed menus (`timer_hours > 0`) enforce `expires_at` cleanly on interaction.
- **No-ping policy**: Self-role panels, auto-role panels, `/say` messages, and Server Watcher audit logs always pass `allowed_mentions=discord.AllowedMentions.none()` so role or user mentions never trigger push notifications.
- **Timeouts**: Interactive panels default to `timeout=300` (5 min) or `timeout=180` (3 min) for confirmations. On timeout, `OwnedLayoutView.on_timeout` disables all controls cleanly.
- **Per-Command Toggles, Public Command Channels & Forced Ephemeral (`bot_functions/bot_config.py`)**:
  - Admins can enable or disable individual slash commands per guild (`disabled_commands` in `bot_config.settings`, toggled live from Web UI `/commands`). `check_command_channel_allowed()` enforces the disabled-command check **before** the admin bypass and returns an ephemeral V2 warning (`Command Disabled — /<cmd> has been turned off by a server administrator.`).
  - For enabled commands, normal users can invoke slash commands in any channel they have `view_channel` access to. Inside configured public command channels (or when none are configured, or for admins), commands use their normal visibility.
  - Outside configured public command channels, `interaction.extras["force_ephemeral"]` forces responses to `ephemeral=True` via `send_command_response`, `defer_command_response`, and `send_command_followup`. Commands that cannot reply ephemerally automatically send an ephemeral redirect pointing to the configured public command channel(s).
- **Error handling**: Return concise, actionable V2 error cards (`ACCENT_DANGER` / `ACCENT_WARNING`). Never expose raw Python tracebacks to users.

---

## 7. Documented Exceptions to Components V2

1. **`/say`**: Intentionally sends raw plain text (`channel.send(message, allowed_mentions=AllowedMentions.none())`) so admins can speak naturally as KAC Chan without card chrome.
2. **Discord Modals** (`discord.ui.Modal`): Native Discord popup form response required for free-text inputs (`/basic roles set`, `/anniversary roles set`, `/rankcard set` color pickers via `_CardColorModal`, and role description modals).
3. **Server Watcher Event Logs (`bot_functions/server_watcher.py`)**: Uses standard `discord.Embed` across all 26 monitored events with a localized bottom ID + `<t:UNIX:f>` timestamp line (`discord.utils.format_dt`) and attached 512×512 Before/After DP comparison PNGs (`attachment://dp_change.png`, with Discord avatar URL fallback on the Web UI) for compact audit log scannability.

> **Rank Cards (`bot_functions/rank_card.py`)**: Fully on Components V2 (`RankCardSetView`), including `rank_pill_color` (`#4+` pill override) and a **Preview in Kagura Studio** link button (`https://antyesti.github.io/Kagura.Studio/`) when `theme == "custom"`.

---

## 8. Runtime Architecture, Memory Hygiene & Hosting (Proxmox LXC)

### 3-Service Architecture
- **`kac-chan-bot.service`** (`kac_chan_bot.py`): Discord bot + internal localhost `aiohttp` bridge (`127.0.0.1:8765`).
- **`kac-chan-web.service`** (`kac_chan_web.py`): 18-page FastAPI + Uvicorn + HTMX + Alpine.js + SSE admin dashboard (`127.0.0.1:8080`), exposed privately via `cloudflared` + Cloudflare Zero Trust.
- **`kac-chan-updater.service`** (`run.py`): 60-second GitHub poller that selectively restarts only the service(s) affected by changed files.

### Memory, Concurrency, Performance & Security Conventions
- **PyMongo `AsyncMongoClient`**: Always iterate cursors with `async for doc in cursor:` (never Motor-style `.to_list(...)`). Use projected reads and 500-document `UpdateOne` + `bulk_write(..., ordered=False)` batches for bulk operations like `recalculate_all_levels()` and `sync_member_presence()` so large member tables finish in seconds without timing out the localhost bridge.
- **Per-member XP concurrency & curve safety (`bot_functions/leveling.py`, `shared_functions/curves.py`)**: Serialize chat, voice flush, admin adjustment, and reset writes per member with `_xp_locks = defaultdict(asyncio.Lock)`, using `update_one` with `$set` + `upsert=True` (so late voice flushes never erase `left_at`) and calling `sync_member_rewards(member)` after releasing the lock; `recalculate_all_levels()` uses optimistic `chat_xp`/`voice_xp` filters (preserving legacy docs missing either field). All curve types are validated in `shared_functions/curves.py` by sampling levels `0..1000` (finite, `>= 10` XP/level) before saving, cumulative tables are capped at `100,000` levels (`MAX_XP_CAP = 10**12`), and admin XP adjustments are capped at `±100,000,000`.
- **Privileged role guardrails (`shared_functions/roles.py`)**: Self-role panels, legacy auto-role menus, and level reward milestones check `PRIVILEGED_PERMISSION_FLAGS` (17 dangerous Discord permissions) and bot role hierarchy on both Web UI saves (`_validate_safe_role`) and Discord role assignment (`add_roles`), refusing offline/unknown/unassignable/privileged roles on add while never blocking removals.
- **Web UI security & responsiveness (`web_client/app.py`, `web_client/data.py`, `shared_functions/bridge.py`)**: Enforce CSRF `Origin` validation via `_origin_check` (`WEB_ORIGINS` env allowlist or same-host fallback) on all non-GET/HEAD/OPTIONS routes; validate all numeric form inputs via `num()` / `InputError` with 400/422 `_toast_headers` responses (no silent 500s); compress non-SSE responses with `_SelectiveGZipMiddleware` and serve `/static/` with 7-day `Cache-Control`; cache `fetch_bot_guild()` (10s TTL) and `get_guild_directory()` (15s TTL, invalidated on member sync / honeypot changes) and parallelize independent page queries with `asyncio.gather()`.
- **Automatic member presence sync**: `member_presence_sync_loop` runs in the background on startup and every 30 minutes (paired with real-time `on_member_remove` / `on_member_join` handlers and guild chunking via `ensure_guild_members_loaded()`), marking departed members and deleted Discord accounts (`deleted_user_*` / `Deleted User`) with `left_at` and clearing `left_at` on rejoin so leaderboards, `/calendar`, daily birthday announcements, and offline Web UI views stay accurate.
- **Live MongoDB storage telemetry**: `web_client/data.py` runs `dbStats` behind a shared 15-second cache and streams `db_storage` over SSE `/events` to **System Status** (`/status`) for all admins, using `MONGO_QUOTA_MB` (default `512`) with urgency thresholds (`< 70%` green `All good`, `70–89.9%` yellow `Needs attention`, `>= 90%` red `Almost full`).
- **Pillow & HTTP hygiene**: Reuse bounded `aiohttp.ClientSession` instances (closed in `_graceful_close()`), stream downloads with upfront size caps, close every `Image` and `BytesIO` in `finally:` blocks, and call `gc.collect()` + Linux `libc.malloc_trim(0)` after heavy card renders (paired with `MALLOC_ARENA_MAX=2` in systemd).
- **Bounded storage**: Cap runtime dedup/metadata caches (16-byte `blake2b` hashes in `leveling.py`, 512-entry TTL cache in `leaderboard_card.py`), retain up to 500 docs in `watcher_logs` (unlimited embeds in Discord across all 26 events) and `web_activity`, and prune `data/watcher_avatars/` to the newest 100 PNGs. Leave `watcher_saved_roles` unpruned (1 tiny doc per departed user) so role restoration works indefinitely.

### System Packages & Fonts
- **Unicode fallback fonts** (required by Pillow for Bengali, Hindi/Devanagari, Japanese, Chinese, Korean, Arabic, and symbols):
  ```bash
  apt update && apt install -y python3 python3-pip python3-venv git curl ca-certificates fonts-dejavu-core fonts-noto-core fonts-noto-cjk
  ```
- **Python baseline**: `discord.py >= 2.7.1`, `pymongo[srv]` (`AsyncMongoClient`), `Pillow`, `fastapi`, `uvicorn[standard]`, `aiohttp`, `httpx`.
