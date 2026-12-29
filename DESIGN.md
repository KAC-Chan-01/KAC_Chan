# KAC Chan — Discord UI & Interaction Design System

This document is the single source of truth for KAC Chan's Discord interface architecture, visual conventions, component patterns, and interaction behavior.

---

## 1. Core Architecture: Components V2

- **Library baseline**: `discord.py >= 2.7.1` (PyPI stable), using `discord.ui.LayoutView` which automatically sets the `IS_COMPONENTS_V2` message flag (`1 << 15`).
- **Unified rendering**: All migrated bot-generated messages, interactive menus, previews, confirmations, status dashboards, error cards, and automated notifications use Components V2 (`LayoutView`, `Container`, `TextDisplay`, `Section`, `Thumbnail`, `Separator`, `MediaGallery`, `ActionRow`).
- **Payload rule**: Components V2 messages never mix `content=`, `embed=`, or `embeds=` with a `LayoutView`. All visible text lives inside `discord.ui.TextDisplay`.
- **Component budget**: Stay well below Discord's 40-component-per-message limit (counting containers, text displays, separators, sections, action rows, and interactive items).
- **Shared primitives**: Centralized in `functions/ui.py` (palette, standardized emojis, `OwnedLayoutView`, `v2_card`, `v2_notice`, `v2_confirm_view`, and recursive component disabling).

---

## 2. Color Palette

Restrained semantic accent colors applied via `Container(accent_color=...)`:

| Role | Constant (`functions/ui.py`) | Color | Usage |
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
- Require confirmation (`Exit` [Red] + `Confirm` [Green]) for consequential or destructive actions: posting public role menus (`/basic roles post`, `/anniversary roles post`), removing birthdays (`/birthday remove`), modifying role lists (`/basic roles modify`, `/anniversary roles modify`), and saving multi-field config panels (`/bday set`, `/birthday modify`).
- Do not add unnecessary confirmations for routine read-only or simple single-step operations.

---

## 6. Interaction Lifecycle, Ownership & Visibility

- **Ownership**: Personal and admin interactive views subclass `OwnedLayoutView(owner_id=interaction.user.id)`. Unauthorized clicks receive an ephemeral V2 error without mutating state.
- **Duplicate-click protection**: Consequential confirm actions guard against concurrent/double submissions (`self._locked`) and disable all interactive items immediately upon completion.
- **Timeouts**: Interactive panels default to `timeout=300` (5 min) or `timeout=180` (3 min) for confirmations. On timeout, `OwnedLayoutView.on_timeout` disables all controls cleanly.
- **Response visibility**:
  - **Ephemeral (`ephemeral=True`)**: Admin panels, config/modify/remove menus, personal `/birthday` checks, `/help`, `/status`, `/ping`, `/getuser`, permission errors, validation errors, and role-toggle feedback.
  - **Public (`ephemeral=False`)**: Posted role menus, `/calendar`, `/level`, `/leaderboard`, `/toss`, `/hello`, `/getuserpic`, birthday announcements, and honeypot kick logs.
- **Error handling**: Return concise, actionable V2 error cards (`ACCENT_DANGER` / `ACCENT_WARNING`). Never expose raw Python tracebacks to users.

---

## 7. Documented Exceptions to Components V2

1. **`/say`**: Intentionally sends raw plain text (`channel.send(message)`) so admins can speak naturally as KAC Chan without card chrome.
2. **Discord Modals** (`discord.ui.Modal`): Native Discord popup form response required for free-text inputs (`/basic roles set`, `/anniversary roles set`, and the `Enter Description` modal inside `/basic roles modify` / `/anniversary roles modify`).
3. **Rank Cards (`/rank`, `/rankcard set`, `/rankcard bg`, `/rankcard reset` in `functions/rank_card.py`)**: Intentionally left untouched per user instruction; may be migrated to Components V2 (`Container` + `MediaGallery`) in a future pass.

---

## 8. Hosting Prerequisites (Proxmox Linux LXC)

One-time setup checklist before hosting or moving KAC Chan onto a fresh Proxmox Linux LXC:

### System Packages & Fonts
- **Rank Card Unicode fallback fonts** (required by Pillow so non-Latin names like Bengali, Hindi/Devanagari, Japanese, Chinese, Korean, Arabic, and symbols don't render as `□` boxes):
  ```bash
  sudo apt update && sudo apt install -y fonts-noto-core fonts-noto-cjk
  ```
- **Recommended baseline packages**: `python3`, `python3-venv`, `python3-pip`, `git`.

### Python Environment
- Create/activate a virtual environment and install dependencies from `requirements.txt`:
  ```bash
  pip install -r requirements.txt
  ```
- Key baseline: `discord.py >= 2.7.1` (for Components V2 `LayoutView`), `pymongo[srv]` (`AsyncMongoClient`), `Pillow` (for `/rank` PNG rendering).

### Configuration & Database
- **Environment variables (`.env`)**: Bot token, `MONGO_URI`, `MONGO_DB`, and `GUILD_ID` (required for instant guild slash-command sync and dynamic `/level`, `/leaderboard`, `/rank` mode switching).
- **MongoDB Atlas**: Ensure the Proxmox LXC's outbound IP is allowlisted in Network Access.
- **Startup**: Run via `run.py` (handles GitHub auto-pull and bot lifecycle). After pulling changes that alter slash command parameters, restart the bot once so Discord syncs the updated command tree.
