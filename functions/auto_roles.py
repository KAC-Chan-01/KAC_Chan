import math
import re

import discord

from functions.database import get_db
from functions.ui import (
    ACCENT_DANGER,
    ACCENT_MUTED,
    ACCENT_PRIMARY,
    ACCENT_SUCCESS,
    ACCENT_WARNING,
    EMOJI_ADD,
    EMOJI_CONFIG,
    EMOJI_DELETE,
    OwnedLayoutView,
    v2_card,
    v2_error,
    v2_info,
    v2_result,
    v2_success,
    v2_warning,
)

MENU_SETTINGS = {
    "basic_roles": {
        "title": "Basic Roles",
        "custom_id": "select_basic_roles",
        "placeholder": "Select your Basic Roles",
        "multi": True,
        "default_color": "#BD0028",
    },
    "anniv_roles": {
        "title": "Anniversary Roles",
        "custom_id": "select_anniv_roles",
        "placeholder": "Select your Anniversary Role (1 max)",
        "multi": False,
        "default_color": "#A53435",
    },
}

MAX_DROPDOWN_OPTIONS = 25
ANNIV_REMOVE_EMOJI = "<:None:1262992717315571744>"


# ==============================================================================
# DATABASE INITIALIZATION & HELPERS
# ==============================================================================

def _get_collection(collection_name: str):
    db = get_db()
    if db is None:
        return None
    return db[collection_name]


async def ensure_role_sections() -> bool:
    """Ensure 'basic_roles' and 'anniv_roles' collections and their sub-sections exist in MongoDB."""
    db = get_db()
    if db is None:
        print("[ROLES] Database not connected — skipping role section check.")
        return False

    created = []
    for col_name, meta in MENU_SETTINGS.items():
        col = db[col_name]

        if await col.find_one({"_id": "config"}) is None:
            await col.insert_one(
                {
                    "_id": "config",
                    "channel_id": None,
                    "message_id": None,
                    "message": "",
                    "color": meta["default_color"],
                }
            )
            created.append(f"{col_name}.config")

        if await col.find_one({"_id": "roles"}) is None:
            await col.insert_one({"_id": "roles", "list": []})
            created.append(f"{col_name}.roles")

    if created:
        print(f"[ROLES] Created missing role DB sub-sections: {', '.join(created)}")
    else:
        print("[ROLES] All role DB sub-sections verified.")
    return True


def parse_hex_color(hex_str: str | None, fallback: str) -> discord.Color:
    raw = (hex_str or "").strip().lstrip("#")
    if re.fullmatch(r"[0-9a-fA-F]{6}", raw):
        return discord.Color(int(raw, 16))
    return discord.Color(int(fallback.lstrip("#"), 16))


def _validate_emoji(emoji: str | None) -> tuple[str | None, str | None]:
    """Return (cleaned_emoji, error_message)."""
    if not emoji or not emoji.strip():
        return None, None
    cleaned = emoji.strip()
    if cleaned.startswith(":") and cleaned.endswith(":"):
        return None, "Discord shortcodes like `:name:` don't work on dropdowns. Use a standard emoji (e.g. `🙂`) or custom format `<:name:id>`."
    return cleaned, None


# ==============================================================================
# MODAL BUILDER (FOR /basic_role_set AND /anniversary_role_set)
# ==============================================================================

def build_role_setup_modal(
    collection_name: str,
    channel: discord.TextChannel,
    reset_roles: bool = False,
) -> discord.ui.Modal:
    meta = MENU_SETTINGS[collection_name]
    modal = discord.ui.Modal(title=f"Set {meta['title']} Message")

    message_input = discord.ui.TextInput(
        label="Role Menu Message",
        style=discord.TextStyle.paragraph,
        placeholder="Type or paste the menu message here (supports # headings and new lines)...",
        max_length=4000,
        required=True,
    )
    color_input = discord.ui.TextInput(
        label="Accent Hex Color (optional)",
        style=discord.TextStyle.short,
        default=meta["default_color"],
        placeholder=meta["default_color"],
        max_length=7,
        required=False,
    )
    modal.add_item(message_input)
    modal.add_item(color_input)

    async def on_submit(interaction: discord.Interaction):
        col = _get_collection(collection_name)
        if col is None:
            return await interaction.response.send_message(
                view=v2_error("Database is not connected."),
                ephemeral=True,
            )

        await ensure_role_sections()
        raw_color = color_input.value.strip() or meta["default_color"]
        if not raw_color.startswith("#"):
            raw_color = f"#{raw_color}"
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", raw_color):
            raw_color = meta["default_color"]

        await col.replace_one(
            {"_id": "config"},
            {
                "_id": "config",
                "channel_id": channel.id,
                "message_id": None,
                "message": message_input.value,
                "color": raw_color,
            },
            upsert=True,
        )

        extra = ""
        if reset_roles:
            await col.replace_one({"_id": "roles"}, {"_id": "roles", "list": []}, upsert=True)
            extra = "\nOld roles list was cleared."

        cmd_prefix = "basic_role" if collection_name == "basic_roles" else "anniversary_role"
        await interaction.response.send_message(
            view=v2_success(
                f"Saved **{meta['title']}** message for {channel.mention} (color `{raw_color}`).{extra}\n"
                f"Use `/{cmd_prefix}_modify` to add or remove roles, then `/{cmd_prefix}_post` to publish.",
                title=f"{meta['title']} Saved",
            ),
            ephemeral=True,
        )

    modal.on_submit = on_submit
    return modal


# ==============================================================================
# ADMIN CRUD FUNCTIONS & DYNAMIC MODIFY PANEL (COMPONENTS V2)
# ==============================================================================

async def add_menu_role(
    collection_name: str,
    role: discord.Role,
    description: str,
    emoji: str | None = None,
) -> tuple[bool, str]:
    col = _get_collection(collection_name)
    if col is None:
        return False, "Database is not connected."

    cleaned_emoji, emoji_err = _validate_emoji(emoji)
    if emoji_err:
        return False, emoji_err

    await ensure_role_sections()
    roles_doc = await col.find_one({"_id": "roles"})
    roles_list: list[dict] = roles_doc.get("list", []) if roles_doc else []

    new_entry = {
        "role_id": role.id,
        "label": role.name[:100],
        "description": description.strip()[:100],
        "emoji": cleaned_emoji,
    }

    updated = False
    for idx, item in enumerate(roles_list):
        if item.get("role_id") == role.id:
            roles_list[idx] = new_entry
            updated = True
            break

    if not updated:
        if len(roles_list) >= MAX_DROPDOWN_OPTIONS:
            return False, f"Discord menus support at most {MAX_DROPDOWN_OPTIONS} roles."
        roles_list.append(new_entry)

    await col.update_one({"_id": "roles"}, {"$set": {"list": roles_list}})
    action = "Updated" if updated else "Added"
    return True, f"{action} {role.mention} in **{MENU_SETTINGS[collection_name]['title']}** ({len(roles_list)} total)."


async def build_role_modify_panel(
    collection_name: str,
    owner_id: int,
) -> tuple[bool, discord.ui.LayoutView | str]:
    """Build an ephemeral Components V2 dynamic panel combining Add/Update and Remove."""
    col = _get_collection(collection_name)
    if col is None:
        return False, "Database is not connected."

    await ensure_role_sections()
    roles_doc = await col.find_one({"_id": "roles"}) or {}
    roles_list: list[dict] = roles_doc.get("list", [])
    existing_by_id = {int(item["role_id"]): item for item in roles_list if "role_id" in item}
    meta = MENU_SETTINGS[collection_name]

    state: dict = {
        "mode": None,
        "role": None,
        "description": "",
        "emoji": None,
        "selected_ids": [],
    }

    view = OwnedLayoutView(owner_id=owner_id, timeout=300)

    def _build_layout(
        status_note: str | None = None,
        accent: discord.Color = ACCENT_PRIMARY,
        done: bool = False,
    ) -> None:
        view.clear_items()
        container = discord.ui.Container(accent_color=accent)

        if state["mode"] == "add":
            role_text = state["role"].mention if state["role"] is not None else "*Not selected*"
            desc_text = state["description"] if state["description"] else "*Not set*"
            emoji_text = state["emoji"] if state["emoji"] else "*None*"
            header_text = (
                f"## {EMOJI_CONFIG} Modify {meta['title']} — Add / Update\n"
                "Pick a role from the dropdown, click **Enter Description** to set its description, then click **Confirm**.\n\n"
                f"**Selected Role:** {role_text}\n"
                f"**Emoji (optional):** {emoji_text}\n"
                f"**Description:** {desc_text}"
            )
        elif state["mode"] == "remove":
            if not roles_list:
                header_text = (
                    f"## {EMOJI_CONFIG} Modify {meta['title']} — Remove\n"
                    f"No roles are currently saved in **{meta['title']}** to remove."
                )
            else:
                if state["selected_ids"]:
                    sel_lines = []
                    for rid in state["selected_ids"]:
                        item = existing_by_id.get(rid, {})
                        desc = item.get("description") or ""
                        sel_lines.append(f"• <@&{rid}>" + (f" — {desc}" if desc else ""))
                    selected_text = "\n".join(sel_lines)
                else:
                    selected_text = "*None selected*"
                header_text = (
                    f"## {EMOJI_CONFIG} Modify {meta['title']} — Remove\n"
                    "Select the role(s) to remove from the dropdown below, then click **Confirm**.\n\n"
                    f"**Selected for Removal:**\n{selected_text}"
                )
        else:
            header_text = (
                f"## {EMOJI_CONFIG} Modify {meta['title']}\n"
                "Choose **Add / Update Role** or **Remove Role(s)** from the dropdown below.\n\n"
                f"**Currently Saved Roles:** `{len(roles_list)}` role(s)"
            )

        container.add_item(discord.ui.TextDisplay(header_text))
        if status_note:
            container.add_item(discord.ui.TextDisplay(f"-# {status_note}"))

        if done:
            view.add_item(container)
            return

        container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

        # Action mode dropdown
        mode_select = discord.ui.Select(
            placeholder="Choose an action (Add or Remove)...",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label="Add / Update Role",
                    value="add",
                    description="Add a new role or edit an existing role's description",
                    emoji=EMOJI_ADD,
                    default=(state["mode"] == "add"),
                ),
                discord.SelectOption(
                    label="Remove Role(s)",
                    value="remove",
                    description="Remove one or more saved roles from the list",
                    emoji=EMOJI_DELETE,
                    default=(state["mode"] == "remove"),
                ),
            ],
        )

        async def on_mode_select(interaction: discord.Interaction):
            state["mode"] = mode_select.values[0]
            _build_layout()
            await interaction.response.edit_message(view=view)

        mode_select.callback = on_mode_select
        container.add_item(discord.ui.ActionRow(mode_select))

        async def on_exit(interaction: discord.Interaction):
            view.stop()
            _build_layout("Exited without saving changes.", accent=ACCENT_MUTED, done=True)
            await interaction.response.edit_message(view=view)

        if state["mode"] == "add":
            role_select = discord.ui.RoleSelect(
                placeholder="Select a role to add or update...",
                min_values=1,
                max_values=1,
            )

            async def on_role_select(interaction: discord.Interaction):
                picked = role_select.values[0]
                state["role"] = picked
                if picked.id in existing_by_id:
                    prev = existing_by_id[picked.id]
                    state["description"] = prev.get("description", "")
                    state["emoji"] = prev.get("emoji")
                    note = "Loaded existing role — edit description or click Confirm."
                else:
                    note = "Role selected — click Enter Description, then Confirm."
                _build_layout(note)
                await interaction.response.edit_message(view=view)

            role_select.callback = on_role_select
            container.add_item(discord.ui.ActionRow(role_select))

            desc_btn = discord.ui.Button(label="Enter Description", style=discord.ButtonStyle.secondary)

            async def on_enter_description(interaction: discord.Interaction):
                modal = discord.ui.Modal(title=f"{meta['title']} Description")
                desc_input = discord.ui.TextInput(
                    label="Role Description",
                    style=discord.TextStyle.short,
                    placeholder="Short description shown in the menu...",
                    default=state["description"],
                    max_length=100,
                    required=True,
                )
                emoji_input = discord.ui.TextInput(
                    label="Emoji (optional)",
                    style=discord.TextStyle.short,
                    placeholder="e.g. 🙂 or <:name:id>",
                    default=state["emoji"] or "",
                    max_length=64,
                    required=False,
                )
                modal.add_item(desc_input)
                modal.add_item(emoji_input)

                async def on_modal_submit(modal_interaction: discord.Interaction):
                    cleaned_emoji, emoji_err = _validate_emoji(emoji_input.value)
                    if emoji_err:
                        _build_layout(emoji_err, accent=ACCENT_WARNING)
                        return await modal_interaction.response.edit_message(view=view)
                    state["description"] = desc_input.value.strip()[:100]
                    state["emoji"] = cleaned_emoji
                    _build_layout("Unsaved changes — click Confirm to save.")
                    await modal_interaction.response.edit_message(view=view)

                modal.on_submit = on_modal_submit
                await interaction.response.send_modal(modal)

            desc_btn.callback = on_enter_description
            container.add_item(discord.ui.ActionRow(desc_btn))

            # Standard order: Red left (Exit) -> Green right (Confirm)
            exit_btn = discord.ui.Button(label="Exit", style=discord.ButtonStyle.danger)
            confirm_btn = discord.ui.Button(label="Confirm", style=discord.ButtonStyle.success)

            async def on_confirm_add(interaction: discord.Interaction):
                if view._locked:
                    return
                if state["role"] is None:
                    _build_layout("Please select a role from the dropdown first.", accent=ACCENT_WARNING)
                    return await interaction.response.edit_message(view=view)
                if not state["description"]:
                    _build_layout("Please click Enter Description first.", accent=ACCENT_WARNING)
                    return await interaction.response.edit_message(view=view)
                view._locked = True
                ok, msg = await add_menu_role(collection_name, state["role"], state["description"], state["emoji"])
                view.stop()
                _build_layout(msg, accent=ACCENT_SUCCESS if ok else ACCENT_DANGER, done=True)
                await interaction.response.edit_message(view=view)

            exit_btn.callback = on_exit
            confirm_btn.callback = on_confirm_add
            container.add_item(discord.ui.ActionRow(exit_btn, confirm_btn))

        elif state["mode"] == "remove":
            if roles_list:
                chosen_set = {str(rid) for rid in state["selected_ids"]}
                options = []
                for item in roles_list[:MAX_DROPDOWN_OPTIONS]:
                    val = str(item["role_id"])
                    opt_kwargs = {
                        "label": str(item.get("label", item["role_id"]))[:100],
                        "value": val,
                        "description": (item.get("description") or "")[:100] or None,
                        "default": val in chosen_set,
                    }
                    if item.get("emoji"):
                        opt_kwargs["emoji"] = item["emoji"]
                    options.append(discord.SelectOption(**opt_kwargs))

                remove_select = discord.ui.Select(
                    placeholder="Select role(s) to remove...",
                    min_values=0,
                    max_values=len(options),
                    options=options,
                )

                async def on_remove_select(interaction: discord.Interaction):
                    state["selected_ids"] = [int(v) for v in remove_select.values]
                    note = f"{len(state['selected_ids'])} role(s) selected — click Confirm to remove." if state["selected_ids"] else None
                    _build_layout(note)
                    await interaction.response.edit_message(view=view)

                remove_select.callback = on_remove_select
                container.add_item(discord.ui.ActionRow(remove_select))

                # Standard order: Red left (Exit) -> Green right (Confirm)
                exit_btn = discord.ui.Button(label="Exit", style=discord.ButtonStyle.danger)
                confirm_btn = discord.ui.Button(label="Confirm", style=discord.ButtonStyle.success)

                async def on_confirm_remove(interaction: discord.Interaction):
                    if view._locked:
                        return
                    if not state["selected_ids"]:
                        _build_layout("Select at least one role to remove first.", accent=ACCENT_WARNING)
                        return await interaction.response.edit_message(view=view)
                    view._locked = True
                    remove_set = set(state["selected_ids"])
                    fresh_doc = await col.find_one({"_id": "roles"}) or {}
                    fresh_list = fresh_doc.get("list", [])
                    new_list = [item for item in fresh_list if int(item.get("role_id", -1)) not in remove_set]
                    removed_count = len(fresh_list) - len(new_list)
                    await col.update_one({"_id": "roles"}, {"$set": {"list": new_list}})
                    view.stop()
                    _build_layout(
                        f"Removed {removed_count} role(s) from {meta['title']} ({len(new_list)} remaining).",
                        accent=ACCENT_SUCCESS,
                        done=True,
                    )
                    await interaction.response.edit_message(view=view)

                exit_btn.callback = on_exit
                confirm_btn.callback = on_confirm_remove
                container.add_item(discord.ui.ActionRow(exit_btn, confirm_btn))
            else:
                exit_btn = discord.ui.Button(label="Exit", style=discord.ButtonStyle.danger)
                exit_btn.callback = on_exit
                container.add_item(discord.ui.ActionRow(exit_btn))
        else:
            exit_btn = discord.ui.Button(label="Exit", style=discord.ButtonStyle.danger)
            exit_btn.callback = on_exit
            container.add_item(discord.ui.ActionRow(exit_btn))

        view.add_item(container)

    _build_layout()
    return True, view


# ==============================================================================
# EPHEMERAL POST PREVIEW (COMPONENTS V2)
# ==============================================================================

async def send_role_post_preview(
    client: discord.Client,
    interaction: discord.Interaction,
    collection_name: str,
) -> None:
    """Show the final Components V2 preview ephemerally with Don't Post (red) and Post (green) buttons."""
    col = _get_collection(collection_name)
    if col is None:
        return await interaction.followup.send(view=v2_error("Database is not connected."), ephemeral=True)

    await ensure_role_sections()
    config_doc = await col.find_one({"_id": "config"}) or {}
    roles_doc = await col.find_one({"_id": "roles"}) or {}

    channel_id = config_doc.get("channel_id")
    message_text = (config_doc.get("message") or "").strip()
    roles_list = roles_doc.get("list", [])
    cmd_prefix = "basic_role" if collection_name == "basic_roles" else "anniversary_role"

    if not channel_id or not message_text:
        return await interaction.followup.send(
            view=v2_warning(f"Run `/{cmd_prefix}_set` first to set the channel and message."),
            ephemeral=True,
        )
    if not roles_list:
        return await interaction.followup.send(
            view=v2_warning(f"Add at least one role with `/{cmd_prefix}_modify` before posting."),
            ephemeral=True,
        )

    guild = interaction.guild
    meta = MENU_SETTINGS[collection_name]
    accent_color = parse_hex_color(config_doc.get("color"), meta["default_color"])

    extra_info = ""
    if collection_name == "anniv_roles":
        count = min(len(roles_list), MAX_DROPDOWN_OPTIONS)
        cols = _square_grid_cols(count)
        rows = math.ceil(count / cols)
        extra_info = f" • Button grid: `{rows}×{cols}`"

    option_lines = []
    for idx, item in enumerate(roles_list[:MAX_DROPDOWN_OPTIONS], start=1):
        emoji_prefix = f"{item['emoji']} " if item.get("emoji") else ""
        role_id = item.get("role_id")
        desc = (item.get("description") or "").strip()
        line = f"`{idx}.` {emoji_prefix}<@&{role_id}>"
        if desc:
            line += f" — {desc}"
        option_lines.append(line)

    view = OwnedLayoutView(owner_id=interaction.user.id, timeout=180)

    # Header text above preview containers
    view.add_item(
        discord.ui.TextDisplay(
            f"**Preview — {meta['title']}** → <#{channel_id}> ({len(roles_list)} role(s){extra_info})"
        )
    )

    # Container 1: Main role menu preview
    main_container = discord.ui.Container(accent_color=accent_color)
    main_container.add_item(discord.ui.TextDisplay(message_text))
    main_container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
    main_container.add_item(discord.ui.TextDisplay(f"-# {guild.name}"))
    view.add_item(main_container)

    # Container 2 (Anniversary only): Remove your Role preview
    if collection_name == "anniv_roles":
        remove_container = discord.ui.Container(accent_color=accent_color)
        remove_container.add_item(
            discord.ui.TextDisplay(
                "# ✦ Remove your Role.\n"
                "-# This will remove your anniversary role, "
                "but you can reassign yourself a role at any time."
            )
        )
        view.add_item(remove_container)

    # Container 3: Numbered options list
    options_title = "Dropdown Options" if collection_name == "basic_roles" else "Button Options"
    options_container = discord.ui.Container(accent_color=accent_color)
    options_container.add_item(
        discord.ui.TextDisplay(f"### {options_title} ({len(option_lines)})\n" + "\n".join(option_lines))
    )
    view.add_item(options_container)

    # Standard order: Red left (Don't Post) -> Green right (Post)
    dont_post_btn = discord.ui.Button(label="Don't Post", style=discord.ButtonStyle.danger)
    post_btn = discord.ui.Button(label="Post", style=discord.ButtonStyle.success)

    async def on_dont_post(btn_interaction: discord.Interaction):
        view.stop()
        await btn_interaction.response.edit_message(
            view=v2_card("Cancelled — nothing was posted.", title=f"### {meta['title']} Preview", accent=ACCENT_MUTED),
        )

    async def on_post(btn_interaction: discord.Interaction):
        if view._locked:
            return
        if not isinstance(btn_interaction.user, discord.Member) or not btn_interaction.user.guild_permissions.administrator:
            return await btn_interaction.response.send_message(
                view=v2_error("Only an administrator can post this role menu."),
                ephemeral=True,
            )
        view._locked = True
        await btn_interaction.response.defer(ephemeral=True)
        ok, reply = await post_role_menu(client, btn_interaction.guild, collection_name)
        view.stop()
        await btn_interaction.edit_original_response(view=v2_result(ok, reply, title=meta["title"]))

    dont_post_btn.callback = on_dont_post
    post_btn.callback = on_post
    view.add_item(discord.ui.ActionRow(dont_post_btn, post_btn))

    msg = await interaction.followup.send(view=view, ephemeral=True, wait=True)
    view.message = msg


# ==============================================================================
# DROPDOWN & BUTTON HANDLERS + PERSISTENT COMPONENTS V2 LAYOUTS
# ==============================================================================

async def handle_role_dropdown(interaction: discord.Interaction, collection_name: str):
    await interaction.response.defer(ephemeral=True)
    col = _get_collection(collection_name)
    if col is None:
        return await interaction.followup.send(view=v2_error("Database is currently unavailable."), ephemeral=True)

    roles_doc = await col.find_one({"_id": "roles"})
    roles_list = roles_doc.get("list", []) if roles_doc else []
    menu_role_ids = [item["role_id"] for item in roles_list if "role_id" in item]
    selected_ids = {int(v) for v in interaction.data.get("values", []) if str(v).isdigit()}

    added = []
    removed = []

    try:
        for role_id in menu_role_ids:
            role = interaction.guild.get_role(role_id)
            if role is None:
                continue

            if role_id in selected_ids:
                if role not in interaction.user.roles:
                    await interaction.user.add_roles(role, reason=f"Auto-role ({collection_name})")
                    added.append(role.mention)
            else:
                if role in interaction.user.roles:
                    await interaction.user.remove_roles(role, reason=f"Auto-role ({collection_name})")
                    removed.append(role.mention)
    except discord.Forbidden:
        return await interaction.followup.send(
            view=v2_error("I don't have permission to manage one of those roles (make sure my role is above them)."),
            ephemeral=True,
        )

    lines = []
    if added:
        lines.append(f"**Added:** {', '.join(added)}")
    if removed:
        lines.append(f"**Removed:** {', '.join(removed)}")
    if not lines:
        return await interaction.followup.send(view=v2_info("No role changes made."), ephemeral=True)

    await interaction.followup.send(view=v2_success("\n".join(lines)), ephemeral=True)


def _build_dropdown_layout(
    collection_name: str,
    roles_list: list[dict],
    message_text: str = "",
    accent_color: discord.Color | None = None,
    footer_text: str | None = None,
) -> discord.ui.LayoutView:
    meta = MENU_SETTINGS[collection_name]
    view = discord.ui.LayoutView(timeout=None)
    color = accent_color or parse_hex_color(None, meta["default_color"])

    options = []
    for item in roles_list[:MAX_DROPDOWN_OPTIONS]:
        opt_kwargs = {
            "label": item["label"][:100],
            "value": str(item["role_id"]),
            "description": (item.get("description") or "")[:100] or None,
        }
        if item.get("emoji"):
            opt_kwargs["emoji"] = item["emoji"]
        options.append(discord.SelectOption(**opt_kwargs))

    if not options:
        options.append(discord.SelectOption(label="No roles configured yet", value="0"))

    max_vals = len(options) if meta["multi"] else 1
    select = discord.ui.Select(
        custom_id=meta["custom_id"],
        placeholder=meta["placeholder"],
        min_values=0,
        max_values=max_vals,
        options=options,
    )

    async def callback(interaction: discord.Interaction, col_name=collection_name):
        await handle_role_dropdown(interaction, col_name)

    select.callback = callback

    container = discord.ui.Container(accent_color=color)
    if message_text:
        container.add_item(discord.ui.TextDisplay(message_text))
        if footer_text:
            container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
            container.add_item(discord.ui.TextDisplay(f"-# {footer_text}"))
        container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
    container.add_item(discord.ui.ActionRow(select))
    view.add_item(container)
    return view


def _square_grid_cols(count: int) -> int:
    """Pick columns (1-5) for the most symmetric grid with zero missing corners whenever possible."""
    if count <= 1:
        return 1
    best_cols = min(5, count)
    best_score = None
    for cols in range(1, 6):
        rows = math.ceil(count / cols)
        if rows > 5:
            continue
        empty_slots = rows * cols - count
        score = (empty_slots, abs(rows - cols), 0 if cols >= rows else 1)
        if best_score is None or score < best_score:
            best_score = score
            best_cols = cols
    return best_cols


async def handle_anniv_role_button(interaction: discord.Interaction, target_role_id: int):
    """Assign the clicked anniversary role (1 max), removing any other anniversary role."""
    await interaction.response.defer(ephemeral=True)
    col = _get_collection("anniv_roles")
    if col is None:
        return await interaction.followup.send(view=v2_error("Database is currently unavailable."), ephemeral=True)

    roles_doc = await col.find_one({"_id": "roles"}) or {}
    anniv_role_ids = [item["role_id"] for item in roles_doc.get("list", []) if "role_id" in item]

    target_role = interaction.guild.get_role(target_role_id) if interaction.guild else None
    if target_role is None:
        return await interaction.followup.send(
            view=v2_error("That role no longer exists in this server."),
            ephemeral=True,
        )

    other_roles = [
        r for r in interaction.user.roles
        if r.id in anniv_role_ids and r.id != target_role_id
    ]
    already_has = target_role in interaction.user.roles

    try:
        if other_roles:
            await interaction.user.remove_roles(*other_roles, reason="Auto-role (anniv_roles switch)")
        if not already_has:
            await interaction.user.add_roles(target_role, reason="Auto-role (anniv_roles)")
    except discord.Forbidden:
        return await interaction.followup.send(
            view=v2_error("I don't have permission to manage one of those roles (make sure my role is above them)."),
            ephemeral=True,
        )

    if already_has and not other_roles:
        return await interaction.followup.send(
            view=v2_info(f"You already have {target_role.mention}. Click the {ANNIV_REMOVE_EMOJI} button below to remove it."),
            ephemeral=True,
        )
    if other_roles:
        removed_str = ", ".join(r.mention for r in other_roles)
        return await interaction.followup.send(
            view=v2_success(f"Switched to {target_role.mention} (removed {removed_str})."),
            ephemeral=True,
        )
    await interaction.followup.send(view=v2_success(f"Added: {target_role.mention}"), ephemeral=True)


async def handle_anniv_remove_button(interaction: discord.Interaction):
    """Remove all anniversary roles when a member clicks the remove button."""
    await interaction.response.defer(ephemeral=True)
    col = _get_collection("anniv_roles")
    if col is None:
        return await interaction.followup.send(view=v2_error("Database is currently unavailable."), ephemeral=True)

    roles_doc = await col.find_one({"_id": "roles"}) or {}
    anniv_role_ids = {item["role_id"] for item in roles_doc.get("list", []) if "role_id" in item}
    roles_to_remove = [r for r in interaction.user.roles if r.id in anniv_role_ids]

    if not roles_to_remove:
        return await interaction.followup.send(
            view=v2_info("You don't have any anniversary roles to remove."),
            ephemeral=True,
        )

    try:
        await interaction.user.remove_roles(*roles_to_remove, reason="Anniversary role removal via button")
    except discord.Forbidden:
        return await interaction.followup.send(
            view=v2_error("I don't have permission to remove one of those roles (make sure my role is above them)."),
            ephemeral=True,
        )

    removed_str = ", ".join(r.mention for r in roles_to_remove)
    await interaction.followup.send(view=v2_success(f"Removed: {removed_str}"), ephemeral=True)


def _build_anniv_buttons_layout(
    roles_list: list[dict],
    message_text: str = "",
    accent_color: discord.Color | None = None,
    footer_text: str | None = None,
) -> discord.ui.LayoutView:
    """Arrange anniversary role buttons in the most symmetric grid (up to 5x5) inside a Components V2 LayoutView."""
    view = discord.ui.LayoutView(timeout=None)
    color = accent_color or parse_hex_color(None, MENU_SETTINGS["anniv_roles"]["default_color"])
    items = roles_list[:MAX_DROPDOWN_OPTIONS]
    cols = _square_grid_cols(len(items))

    container = discord.ui.Container(accent_color=color)
    if message_text:
        container.add_item(discord.ui.TextDisplay(message_text))
        if footer_text:
            container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
            container.add_item(discord.ui.TextDisplay(f"-# {footer_text}"))
        container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

    # Group buttons into symmetric ActionRows (max 5 buttons per row)
    for row_start in range(0, len(items), cols):
        row_items = items[row_start : row_start + cols]
        row_buttons = []
        for item in row_items:
            role_id = int(item["role_id"])
            btn_kwargs = {
                "style": discord.ButtonStyle.secondary,
                "custom_id": f"anniv_role_btn:{role_id}",
            }
            if item.get("emoji"):
                btn_kwargs["label"] = None
                btn_kwargs["emoji"] = item["emoji"]
            else:
                btn_kwargs["label"] = item["label"][:80]

            btn = discord.ui.Button(**btn_kwargs)

            async def callback(interaction: discord.Interaction, rid=role_id):
                await handle_anniv_role_button(interaction, rid)

            btn.callback = callback
            row_buttons.append(btn)
        container.add_item(discord.ui.ActionRow(*row_buttons))

    view.add_item(container)
    return view


def _build_anniv_remove_layout(accent_color: discord.Color | None = None) -> discord.ui.LayoutView:
    """Persistent Components V2 Remove your Role card with sleek emoji-only remove button."""
    view = discord.ui.LayoutView(timeout=None)
    color = accent_color or parse_hex_color(None, MENU_SETTINGS["anniv_roles"]["default_color"])
    btn = discord.ui.Button(
        label=None,
        emoji=ANNIV_REMOVE_EMOJI,
        style=discord.ButtonStyle.secondary,
        custom_id="anniv_role_remove_all",
    )

    async def callback(interaction: discord.Interaction):
        await handle_anniv_remove_button(interaction)

    btn.callback = callback

    container = discord.ui.Container(accent_color=color)
    container.add_item(
        discord.ui.TextDisplay(
            "# ✦ Remove your Role.\n"
            "-# This will remove your anniversary role, "
            "but you can reassign yourself a role at any time."
        )
    )
    container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
    container.add_item(discord.ui.ActionRow(btn))
    view.add_item(container)
    return view


async def post_role_menu(
    client: discord.Client,
    guild: discord.Guild,
    collection_name: str,
) -> tuple[bool, str]:
    col = _get_collection(collection_name)
    if col is None:
        return False, "Database is not connected."

    await ensure_role_sections()
    config_doc = await col.find_one({"_id": "config"}) or {}
    roles_doc = await col.find_one({"_id": "roles"}) or {}

    channel_id = config_doc.get("channel_id")
    message_text = (config_doc.get("message") or "").strip()
    roles_list = roles_doc.get("list", [])
    cmd_prefix = "basic_role" if collection_name == "basic_roles" else "anniversary_role"

    if not channel_id or not message_text:
        return False, f"Run `/{cmd_prefix}_set` first to set the channel and message."
    if not roles_list:
        return False, f"Add at least one role with `/{cmd_prefix}_modify` before posting."

    try:
        channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
    except Exception as e:
        return False, f"Could not access channel `{channel_id}`: {e}"

    meta = MENU_SETTINGS[collection_name]
    accent_color = parse_hex_color(config_doc.get("color"), meta["default_color"])

    try:
        if collection_name == "anniv_roles":
            layout = _build_anniv_buttons_layout(roles_list, message_text, accent_color, guild.name)
        else:
            layout = _build_dropdown_layout(collection_name, roles_list, message_text, accent_color, guild.name)
        sent_msg = await channel.send(view=layout)
    except Exception as e:
        return False, f"Failed to post menu (check your emojis or channel permissions): {e}"

    update_fields = {"message_id": sent_msg.id}

    if collection_name == "anniv_roles":
        remove_layout = _build_anniv_remove_layout(accent_color)
        try:
            remove_msg = await channel.send(view=remove_layout)
            update_fields["remove_message_id"] = remove_msg.id
            client.add_view(remove_layout)
        except Exception as e:
            return False, f"Posted role buttons, but failed to post the remove menu: {e}"

    await col.update_one({"_id": "config"}, {"$set": update_fields})
    client.add_view(layout)
    return True, f"Posted **{meta['title']}** menu in {channel.mention}."


async def register_role_views(client: discord.Client):
    """Register persistent Components V2 role layouts on startup using the latest roles in MongoDB."""
    db = get_db()

    basic_roles = []
    if db is not None:
        doc = await db["basic_roles"].find_one({"_id": "roles"})
        if doc:
            basic_roles = doc.get("list", [])
    client.add_view(_build_dropdown_layout("basic_roles", basic_roles))

    anniv_roles = []
    if db is not None:
        doc = await db["anniv_roles"].find_one({"_id": "roles"})
        if doc:
            anniv_roles = doc.get("list", [])
    if anniv_roles:
        client.add_view(_build_anniv_buttons_layout(anniv_roles))
    client.add_view(_build_anniv_remove_layout())
