import math
import re

import discord

from functions.database import get_db
from functions.state import RoleMenuState, derive_role_menu_state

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
ANNIV_REMOVE_EMOJI = "🚫"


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


def _normalize_hex_color(hex_str: str | None, fallback: str) -> str:
    raw = (hex_str or "").strip() or fallback
    if not raw.startswith("#"):
        raw = f"#{raw}"
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", raw):
        return fallback
    return raw.upper()


def _validate_emoji(emoji: str | None) -> tuple[str | None, str | None]:
    """Return (cleaned_emoji, error_message)."""
    if not emoji or not emoji.strip():
        return None, None
    cleaned = emoji.strip()
    if cleaned.startswith(":") and cleaned.endswith(":"):
        return None, "Discord shortcodes like `:name:` don't work on dropdowns. Use a standard emoji (e.g. `🙂`) or custom format `<:name:id>`."
    return cleaned, None


def _square_grid_cols(count: int) -> int:
    """Return columns per row for the nearest square formation (up to 5x5 = 25 buttons)."""
    if count <= 1:
        return 1
    return min(5, math.ceil(math.sqrt(count)))


def _build_anniv_remove_embed(embed_color: discord.Color) -> discord.Embed:
    return discord.Embed(
        description=(
            "# ✦ Remove your Role.\n"
            "-# Click the 🚫 button below to remove all your anniversary roles. "
            "You can reassign yourself a role at any time."
        ),
        color=embed_color,
    )


# ==============================================================================
# ADMIN CRUD FUNCTIONS (ADD / REMOVE / VIEW)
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
            return False, f"Discord dropdowns support at most {MAX_DROPDOWN_OPTIONS} roles."
        roles_list.append(new_entry)

    await col.update_one({"_id": "roles"}, {"$set": {"list": roles_list}})
    action = "Updated" if updated else "Added"
    return True, f"{action} {role.mention} in **{MENU_SETTINGS[collection_name]['title']}** ({len(roles_list)} total)."


async def remove_menu_roles_by_ids(collection_name: str, role_ids: set[int]) -> tuple[bool, str]:
    col = _get_collection(collection_name)
    if col is None:
        return False, "Database is not connected."

    await ensure_role_sections()
    roles_doc = await col.find_one({"_id": "roles"})
    roles_list: list[dict] = roles_doc.get("list", []) if roles_doc else []

    removed_names = [item.get("label", str(item.get("role_id"))) for item in roles_list if item.get("role_id") in role_ids]
    new_list = [item for item in roles_list if item.get("role_id") not in role_ids]

    if not removed_names:
        return False, f"None of the selected roles were found in **{MENU_SETTINGS[collection_name]['title']}**."

    await col.update_one({"_id": "roles"}, {"$set": {"list": new_list}})
    return True, f"Removed **{', '.join(removed_names)}** ({len(new_list)} remaining)."


async def view_role_menu(collection_name: str, guild: discord.Guild) -> tuple[bool, list[discord.Embed] | str]:
    """Build a full preview (exact embed + config/roles summary) for ephemeral display."""
    col = _get_collection(collection_name)
    if col is None:
        return False, "Database is not connected."

    await ensure_role_sections()
    config_doc = await col.find_one({"_id": "config"}) or {}
    roles_doc = await col.find_one({"_id": "roles"}) or {}

    meta = MENU_SETTINGS[collection_name]
    channel_id = config_doc.get("channel_id")
    color_hex = config_doc.get("color") or meta["default_color"]
    embed_color = parse_hex_color(color_hex, meta["default_color"])
    message_text = (config_doc.get("message") or "").strip()
    roles_list = roles_doc.get("list", [])

    # 1. Exact live embed preview (full 4,096-char description)
    preview_embed = discord.Embed(
        description=message_text or "*Embed message not set yet.*",
        color=embed_color,
    )
    if guild.icon:
        preview_embed.set_footer(text=guild.name, icon_url=guild.icon.url)
    else:
        preview_embed.set_footer(text=guild.name)

    # 2. Config & roles summary embed
    summary_embed = discord.Embed(
        title=f"{meta['title']} — Config & Saved Roles",
        color=embed_color,
    )
    menu_state = derive_role_menu_state(config_doc, roles_list)
    state_labels = {
        RoleMenuState.UNCONFIGURED: "⚪ Unconfigured (run _set)",
        RoleMenuState.NEEDS_ROLES: "🟡 Needs roles (add below)",
        RoleMenuState.READY: "🔵 Ready to post (run _post)",
        RoleMenuState.PUBLISHED: "🟢 Published",
    }
    channel_str = f"<#{channel_id}>" if channel_id else "*Not set*"
    mode_str = "Multi-select dropdown" if meta["multi"] else "Square button grid (1 max) + 🚫 Remove button"
    summary_embed.add_field(name="Status", value=state_labels[menu_state], inline=False)
    summary_embed.add_field(name="Channel", value=channel_str, inline=True)
    summary_embed.add_field(name="Color", value=f"`{color_hex}`", inline=True)
    summary_embed.add_field(name="Mode", value=mode_str, inline=True)

    embeds = [preview_embed, summary_embed]

    if roles_list:
        role_lines = []
        for idx, item in enumerate(roles_list, start=1):
            emoji_prefix = f"{item['emoji']} " if item.get("emoji") else ""
            desc = item.get("description") or "*No description*"
            role_lines.append(f"`{idx}.` {emoji_prefix}<@&{item['role_id']}> — {desc}")

        first_chunk = role_lines[:5]
        summary_embed.add_field(
            name=f"Roles ({len(roles_list)}/{MAX_DROPDOWN_OPTIONS})",
            value="\n".join(first_chunk),
            inline=False,
        )

        for start in range(5, len(role_lines), 5):
            chunk = role_lines[start : start + 5]
            embeds.append(discord.Embed(description="\n".join(chunk), color=embed_color))
    else:
        summary_embed.add_field(
            name=f"Roles (0/{MAX_DROPDOWN_OPTIONS})",
            value="*No roles added yet*",
            inline=False,
        )

    return True, embeds


# ==============================================================================
# INTERACTIVE MODALS & VIEWS (CONSOLIDATED _set, _remove, _post)
# ==============================================================================

async def _build_embed_edit_modal(
    collection_name: str,
    admin_user_id: int,
    on_saved_view_factory,
    channel: discord.TextChannel | None = None,
    reset_roles: bool = False,
) -> discord.ui.Modal:
    """Modal for setting/updating the embed description & hex color, pre-filled with saved values."""
    meta = MENU_SETTINGS[collection_name]
    col = _get_collection(collection_name)
    existing_cfg = await col.find_one({"_id": "config"}) if col is not None else {}
    existing_cfg = existing_cfg or {}

    modal = discord.ui.Modal(title=f"Set {meta['title']} Message")
    message_input = discord.ui.TextInput(
        label="Embed Message (describe what each role does)",
        style=discord.TextStyle.paragraph,
        default=(existing_cfg.get("message") or "")[:4000],
        placeholder="Type or paste the embed message here (supports # headings and new lines)...",
        max_length=4000,
        required=True,
    )
    color_input = discord.ui.TextInput(
        label="Embed Hex Color (optional)",
        style=discord.TextStyle.short,
        default=existing_cfg.get("color") or meta["default_color"],
        placeholder=meta["default_color"],
        max_length=7,
        required=False,
    )
    modal.add_item(message_input)
    modal.add_item(color_input)

    async def on_submit(interaction: discord.Interaction):
        db_col = _get_collection(collection_name)
        if db_col is None:
            return await interaction.response.send_message("Database is not connected.", ephemeral=True)

        await ensure_role_sections()
        cur_cfg = await db_col.find_one({"_id": "config"}) or {}
        target_channel_id = channel.id if channel is not None else cur_cfg.get("channel_id")
        if not target_channel_id:
            return await interaction.response.send_message(
                "Please specify a target `channel` the first time you run this command.",
                ephemeral=True,
            )

        raw_color = _normalize_hex_color(color_input.value, meta["default_color"])
        # Preserve message_id only if channel didn't change
        preserved_msg_id = cur_cfg.get("message_id") if target_channel_id == cur_cfg.get("channel_id") else None

        await db_col.replace_one(
            {"_id": "config"},
            {
                "_id": "config",
                "channel_id": target_channel_id,
                "message_id": preserved_msg_id,
                "remove_message_id": cur_cfg.get("remove_message_id") if target_channel_id == cur_cfg.get("channel_id") else None,
                "message": message_input.value,
                "color": raw_color,
            },
            upsert=True,
        )

        status_note = f"Saved **{meta['title']}** message for <#{target_channel_id}> (`{raw_color}`)."
        if reset_roles:
            await db_col.replace_one({"_id": "roles"}, {"_id": "roles", "list": []}, upsert=True)
            status_note += " Old roles list was cleared."

        ok, result = await view_role_menu(collection_name, interaction.guild)
        if not ok:
            return await interaction.response.send_message(result, ephemeral=True)

        view = await on_saved_view_factory(collection_name, admin_user_id)
        if interaction.message is not None:
            await interaction.response.edit_message(content=status_note, embeds=result, view=view)
        else:
            await interaction.response.send_message(content=status_note, embeds=result, view=view, ephemeral=True)

    modal.on_submit = on_submit
    return modal


async def _build_add_role_modal(
    collection_name: str,
    role: discord.Role,
    admin_user_id: int,
) -> discord.ui.Modal:
    """Modal for entering a role's dropdown description & optional emoji when adding/updating."""
    meta = MENU_SETTINGS[collection_name]
    col = _get_collection(collection_name)
    existing_desc = ""
    existing_emoji = ""
    if col is not None:
        roles_doc = await col.find_one({"_id": "roles"}) or {}
        for item in roles_doc.get("list", []):
            if item.get("role_id") == role.id:
                existing_desc = item.get("description") or ""
                existing_emoji = item.get("emoji") or ""
                break

    modal = discord.ui.Modal(title=f"Configure @{role.name[:32]}")
    desc_input = discord.ui.TextInput(
        label="What does this role do? (dropdown description)",
        style=discord.TextStyle.short,
        default=existing_desc[:100],
        placeholder="Short description shown under the role in the dropdown...",
        max_length=100,
        required=True,
    )
    emoji_input = discord.ui.TextInput(
        label="Emoji (optional — 🙂 or <:name:id>)",
        style=discord.TextStyle.short,
        default=existing_emoji[:64],
        placeholder="Leave blank for no emoji",
        max_length=64,
        required=False,
    )
    modal.add_item(desc_input)
    modal.add_item(emoji_input)

    async def on_submit(interaction: discord.Interaction):
        ok_add, msg = await add_menu_role(collection_name, role, desc_input.value, emoji_input.value)
        ok_view, embeds_or_err = await view_role_menu(collection_name, interaction.guild)
        view = await build_role_set_view(collection_name, admin_user_id)
        if ok_view:
            prefix = "✅ " if ok_add else "⚠️ "
            await interaction.response.edit_message(content=f"{prefix}{msg}", embeds=embeds_or_err, view=view)
        else:
            await interaction.response.send_message(msg, ephemeral=True)

    modal.on_submit = on_submit
    return modal


async def build_role_set_view(collection_name: str, admin_user_id: int) -> discord.ui.View:
    """Interactive ephemeral view shown after submitting _set modal: add roles, edit message, or finish."""
    view = discord.ui.View(timeout=300)

    role_select = discord.ui.RoleSelect(
        placeholder="Pick a role to add or update its description...",
        min_values=1,
        max_values=1,
        row=0,
    )

    async def on_role_pick(interaction: discord.Interaction):
        if interaction.user.id != admin_user_id or not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("Only the admin who started this session can edit.", ephemeral=True)
        picked_role = role_select.values[0]
        modal = await _build_add_role_modal(collection_name, picked_role, admin_user_id)
        await interaction.response.send_modal(modal)

    role_select.callback = on_role_pick
    view.add_item(role_select)

    edit_btn = discord.ui.Button(label="Edit Embed Description", style=discord.ButtonStyle.secondary, emoji="✏️", row=1)

    async def on_edit_msg(interaction: discord.Interaction):
        if interaction.user.id != admin_user_id or not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("Only the admin who started this session can edit.", ephemeral=True)
        modal = await _build_embed_edit_modal(collection_name, admin_user_id, build_role_set_view)
        await interaction.response.send_modal(modal)

    edit_btn.callback = on_edit_msg
    view.add_item(edit_btn)

    done_btn = discord.ui.Button(label="Done (View Final Preview)", style=discord.ButtonStyle.success, emoji="✅", row=1)

    async def on_done(interaction: discord.Interaction):
        if interaction.user.id != admin_user_id:
            return await interaction.response.send_message("Only the admin who started this session can close it.", ephemeral=True)
        ok, result = await view_role_menu(collection_name, interaction.guild)
        cmd_prefix = "basic_role" if collection_name == "basic_roles" else "anniv_role"
        if ok:
            await interaction.response.edit_message(
                content=f"Done! Here is your saved **{MENU_SETTINGS[collection_name]['title']}** preview. Run `/{cmd_prefix}_post` when ready to publish.",
                embeds=result,
                view=None,
            )
        else:
            await interaction.response.edit_message(content=result, view=None)

    done_btn.callback = on_done
    view.add_item(done_btn)
    return view


async def build_role_setup_modal(
    collection_name: str,
    admin_user_id: int,
    channel: discord.TextChannel | None = None,
    reset_roles: bool = False,
) -> discord.ui.Modal:
    """Entry-point modal for /basic_role_set and /anniv_role_set."""
    return await _build_embed_edit_modal(
        collection_name=collection_name,
        admin_user_id=admin_user_id,
        on_saved_view_factory=build_role_set_view,
        channel=channel,
        reset_roles=reset_roles,
    )


async def build_role_remove_view(collection_name: str, admin_user_id: int) -> discord.ui.View:
    """Interactive ephemeral view for /basic_role_remove and /anniv_role_remove."""
    view = discord.ui.View(timeout=300)
    col = _get_collection(collection_name)
    roles_doc = await col.find_one({"_id": "roles"}) if col is not None else {}
    roles_list: list[dict] = (roles_doc or {}).get("list", [])

    if roles_list:
        options = []
        for item in roles_list[:MAX_DROPDOWN_OPTIONS]:
            opt_kwargs = {
                "label": item["label"][:100],
                "value": str(item["role_id"]),
                "description": (item.get("description") or "No description")[:100],
            }
            if item.get("emoji"):
                opt_kwargs["emoji"] = item["emoji"]
            options.append(discord.SelectOption(**opt_kwargs))

        remove_select = discord.ui.Select(
            placeholder="Select role(s) to remove...",
            min_values=1,
            max_values=len(options),
            options=options,
            row=0,
        )

        async def on_remove_pick(interaction: discord.Interaction):
            if interaction.user.id != admin_user_id or not interaction.user.guild_permissions.administrator:
                return await interaction.response.send_message("Only the admin who started this session can edit.", ephemeral=True)
            chosen_ids = {int(v) for v in remove_select.values if str(v).isdigit()}
            ok_rem, msg = await remove_menu_roles_by_ids(collection_name, chosen_ids)
            ok_view, embeds_or_err = await view_role_menu(collection_name, interaction.guild)
            new_view = await build_role_remove_view(collection_name, admin_user_id)
            if ok_view:
                prefix = "🗑️ " if ok_rem else "⚠️ "
                await interaction.response.edit_message(content=f"{prefix}{msg}", embeds=embeds_or_err, view=new_view)
            else:
                await interaction.response.edit_message(content=msg, view=None)

        remove_select.callback = on_remove_pick
        view.add_item(remove_select)

    edit_btn = discord.ui.Button(label="Edit Embed Description", style=discord.ButtonStyle.secondary, emoji="✏️", row=1)

    async def on_edit_msg(interaction: discord.Interaction):
        if interaction.user.id != admin_user_id or not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("Only the admin who started this session can edit.", ephemeral=True)
        modal = await _build_embed_edit_modal(collection_name, admin_user_id, build_role_remove_view)
        await interaction.response.send_modal(modal)

    edit_btn.callback = on_edit_msg
    view.add_item(edit_btn)

    done_btn = discord.ui.Button(label="Done (View Final Preview)", style=discord.ButtonStyle.success, emoji="✅", row=1)

    async def on_done(interaction: discord.Interaction):
        if interaction.user.id != admin_user_id:
            return await interaction.response.send_message("Only the admin who started this session can close it.", ephemeral=True)
        ok, result = await view_role_menu(collection_name, interaction.guild)
        cmd_prefix = "basic_role" if collection_name == "basic_roles" else "anniv_role"
        if ok:
            await interaction.response.edit_message(
                content=f"Done! Here is your updated **{MENU_SETTINGS[collection_name]['title']}** preview. Run `/{cmd_prefix}_post` to publish.",
                embeds=result,
                view=None,
            )
        else:
            await interaction.response.edit_message(content=result, view=None)

    done_btn.callback = on_done
    view.add_item(done_btn)
    return view


def _build_confirm_post_view(
    client: discord.Client,
    collection_name: str,
    admin_user_id: int,
    row: int = 0,
    base_view: discord.ui.View | None = None,
) -> discord.ui.View:
    view = base_view if base_view is not None else discord.ui.View(timeout=180)

    post_btn = discord.ui.Button(label="Post Menu", style=discord.ButtonStyle.success, emoji="🚀", row=row)

    async def on_confirm_post(interaction: discord.Interaction):
        if interaction.user.id != admin_user_id or not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("Only the admin who opened this preview can post it.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        _, reply = await post_role_menu(client, interaction.guild, collection_name)
        await interaction.edit_original_response(content=reply, embeds=[], view=None)

    post_btn.callback = on_confirm_post
    view.add_item(post_btn)

    cancel_btn = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary, emoji="✖️", row=row)

    async def on_cancel(interaction: discord.Interaction):
        if interaction.user.id != admin_user_id:
            return await interaction.response.send_message("Only the admin who opened this preview can cancel it.", ephemeral=True)
        await interaction.response.edit_message(content="Cancelled — nothing was posted.", embeds=[], view=None)

    cancel_btn.callback = on_cancel
    view.add_item(cancel_btn)
    return view


async def send_role_post_preview(
    client: discord.Client,
    interaction: discord.Interaction,
    collection_name: str,
) -> None:
    """Send an ephemeral exact-look preview with Post / Cancel confirmation buttons."""
    col = _get_collection(collection_name)
    if col is None:
        return await interaction.followup.send("Database is not connected.", ephemeral=True)

    await ensure_role_sections()
    config_doc = await col.find_one({"_id": "config"}) or {}
    roles_doc = await col.find_one({"_id": "roles"}) or {}

    channel_id = config_doc.get("channel_id")
    message_text = (config_doc.get("message") or "").strip()
    roles_list = roles_doc.get("list", [])
    cmd_prefix = "basic_role" if collection_name == "basic_roles" else "anniv_role"

    if not channel_id or not message_text:
        return await interaction.followup.send(
            f"Run `/{cmd_prefix}_set` first to set the channel and embed message.",
            ephemeral=True,
        )
    if not roles_list:
        return await interaction.followup.send(
            f"Add at least one role with `/{cmd_prefix}_set` before posting.",
            ephemeral=True,
        )

    guild = interaction.guild
    meta = MENU_SETTINGS[collection_name]
    embed_color = parse_hex_color(config_doc.get("color"), meta["default_color"])
    main_embed = discord.Embed(description=message_text, color=embed_color)
    if guild.icon:
        main_embed.set_footer(text=guild.name, icon_url=guild.icon.url)
    else:
        main_embed.set_footer(text=guild.name)

    if collection_name == "anniv_roles":
        count = min(len(roles_list), MAX_DROPDOWN_OPTIONS)
        cols = _square_grid_cols(count)
        rows = math.ceil(count / cols)
        buttons_preview = _build_anniv_buttons_view(roles_list, disabled=True)
        remove_embed = _build_anniv_remove_embed(embed_color)
        remove_preview = _build_anniv_remove_view(disabled=True)
        confirm_view = _build_confirm_post_view(client, collection_name, interaction.user.id, row=0)

        await interaction.followup.send(embed=main_embed, view=buttons_preview, ephemeral=True)
        await interaction.followup.send(embed=remove_embed, view=remove_preview, ephemeral=True)
        await interaction.followup.send(
            f"**Preview — {meta['title']}**\n"
            f"Target channel: <#{channel_id}> • Roles: **{count}** (grid: `{rows}×{cols}`)\n"
            "Click **Post Menu** below if everything looks right.",
            view=confirm_view,
            ephemeral=True,
        )
        return

    # Basic roles: single ephemeral preview with disabled dropdown + Post/Cancel buttons
    view = discord.ui.View(timeout=180)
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

    preview_select = discord.ui.Select(
        placeholder=meta["placeholder"],
        min_values=0,
        max_values=len(options),
        options=options,
        disabled=True,
        row=0,
    )
    view.add_item(preview_select)
    _build_confirm_post_view(client, collection_name, interaction.user.id, row=1, base_view=view)

    header = (
        f"**Preview — {meta['title']}**\n"
        f"Target channel: <#{channel_id}> • Roles: **{len(roles_list)}**\n"
        "Click **Post Menu** below if everything looks right."
    )
    await interaction.followup.send(header, embed=main_embed, view=view, ephemeral=True)


# ==============================================================================
# DROPDOWN HANDLER & PERSISTENT VIEW BUILDER
# ==============================================================================

async def handle_role_dropdown(interaction: discord.Interaction, collection_name: str):
    await interaction.response.defer(ephemeral=True)
    col = _get_collection(collection_name)
    if col is None:
        return await interaction.followup.send("Database is currently unavailable.", ephemeral=True)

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
            "I don't have permission to manage one of those roles (make sure my role is above them).",
            ephemeral=True,
        )

    lines = []
    if added:
        lines.append(f"Added: {', '.join(added)}")
    if removed:
        lines.append(f"Removed: {', '.join(removed)}")
    if not lines:
        lines.append("No role changes made.")

    await interaction.followup.send("\n".join(lines), ephemeral=True)


def _build_dropdown_view(collection_name: str, roles_list: list[dict]) -> discord.ui.View:
    meta = MENU_SETTINGS[collection_name]
    view = discord.ui.View(timeout=None)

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

    # Discord requires at least 1 option when registering a persistent view on startup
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
    view.add_item(select)
    return view


async def handle_anniv_role_button(interaction: discord.Interaction, target_role_id: int):
    """Assign the clicked anniversary role (1 max), removing any other anniversary role."""
    await interaction.response.defer(ephemeral=True)
    col = _get_collection("anniv_roles")
    if col is None:
        return await interaction.followup.send("Database is currently unavailable.", ephemeral=True)

    roles_doc = await col.find_one({"_id": "roles"}) or {}
    anniv_role_ids = [item["role_id"] for item in roles_doc.get("list", []) if "role_id" in item]

    target_role = interaction.guild.get_role(target_role_id) if interaction.guild else None
    if target_role is None:
        return await interaction.followup.send("That role no longer exists in this server.", ephemeral=True)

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
            "I don't have permission to manage one of those roles (make sure my role is above them).",
            ephemeral=True,
        )

    if already_has and not other_roles:
        return await interaction.followup.send(
            f"You already have {target_role.mention}. Click the {ANNIV_REMOVE_EMOJI} button below to remove it.",
            ephemeral=True,
        )
    if other_roles:
        removed_str = ", ".join(r.mention for r in other_roles)
        return await interaction.followup.send(
            f"Switched to {target_role.mention} (removed {removed_str}).",
            ephemeral=True,
        )
    await interaction.followup.send(f"Added: {target_role.mention}", ephemeral=True)


async def handle_anniv_remove_button(interaction: discord.Interaction):
    """Remove all anniversary roles when a member clicks the 🚫 button."""
    await interaction.response.defer(ephemeral=True)
    col = _get_collection("anniv_roles")
    if col is None:
        return await interaction.followup.send("Database is currently unavailable.", ephemeral=True)

    roles_doc = await col.find_one({"_id": "roles"}) or {}
    anniv_role_ids = {item["role_id"] for item in roles_doc.get("list", []) if "role_id" in item}
    roles_to_remove = [r for r in interaction.user.roles if r.id in anniv_role_ids]

    if not roles_to_remove:
        return await interaction.followup.send("You don't have any anniversary roles to remove.", ephemeral=True)

    try:
        await interaction.user.remove_roles(*roles_to_remove, reason="Anniversary role removal via 🚫 button")
    except discord.Forbidden:
        return await interaction.followup.send(
            "I don't have permission to remove one of those roles (make sure my role is above them).",
            ephemeral=True,
        )

    removed_str = ", ".join(r.mention for r in roles_to_remove)
    await interaction.followup.send(f"Removed: {removed_str}", ephemeral=True)


def _build_anniv_buttons_view(roles_list: list[dict], *, disabled: bool = False) -> discord.ui.View:
    """Arrange anniversary role buttons in the nearest square formation (up to 5x5)."""
    view = discord.ui.View(timeout=180 if disabled else None)
    items = roles_list[:MAX_DROPDOWN_OPTIONS]
    cols = _square_grid_cols(len(items))

    for idx, item in enumerate(items):
        role_id = int(item["role_id"])
        btn_kwargs = {
            "label": item["label"][:80],
            "style": discord.ButtonStyle.secondary,
            "row": idx // cols,
            "disabled": disabled,
        }
        if not disabled:
            btn_kwargs["custom_id"] = f"anniv_role_btn:{role_id}"
        if item.get("emoji"):
            btn_kwargs["emoji"] = item["emoji"]

        btn = discord.ui.Button(**btn_kwargs)

        if not disabled:
            async def callback(interaction: discord.Interaction, rid=role_id):
                await handle_anniv_role_button(interaction, rid)

            btn.callback = callback
        view.add_item(btn)

    return view


def _build_anniv_remove_view(*, disabled: bool = False) -> discord.ui.View:
    """Single persistent 🚫 button under the Remove your Role embed."""
    view = discord.ui.View(timeout=180 if disabled else None)
    btn_kwargs = {
        "label": "Remove Role",
        "emoji": ANNIV_REMOVE_EMOJI,
        "style": discord.ButtonStyle.danger,
        "disabled": disabled,
    }
    if not disabled:
        btn_kwargs["custom_id"] = "anniv_role_remove_all"

    btn = discord.ui.Button(**btn_kwargs)
    if not disabled:
        async def callback(interaction: discord.Interaction):
            await handle_anniv_remove_button(interaction)

        btn.callback = callback
    view.add_item(btn)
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
    cmd_prefix = "basic_role" if collection_name == "basic_roles" else "anniv_role"

    if not channel_id or not message_text:
        return False, f"Run `/{cmd_prefix}_set` first to set the channel and embed message."
    if not roles_list:
        return False, f"Add at least one role with `/{cmd_prefix}_set` before posting."

    try:
        channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
    except Exception as e:
        return False, f"Could not access channel `{channel_id}`: {e}"

    meta = MENU_SETTINGS[collection_name]
    embed_color = parse_hex_color(config_doc.get("color"), meta["default_color"])
    embed = discord.Embed(description=message_text, color=embed_color)
    if guild.icon:
        embed.set_footer(text=guild.name, icon_url=guild.icon.url)
    else:
        embed.set_footer(text=guild.name)

    try:
        if collection_name == "anniv_roles":
            view = _build_anniv_buttons_view(roles_list)
        else:
            view = _build_dropdown_view(collection_name, roles_list)
        sent_msg = await channel.send(embed=embed, view=view)
    except Exception as e:
        return False, f"Failed to post menu (check your emojis or channel permissions): {e}"

    update_fields = {"message_id": sent_msg.id}

    # Anniversary roles also posts a second embed with a 🚫 button to remove all anniversary roles
    if collection_name == "anniv_roles":
        remove_embed = _build_anniv_remove_embed(embed_color)
        remove_view = _build_anniv_remove_view()
        try:
            remove_msg = await channel.send(embed=remove_embed, view=remove_view)
            update_fields["remove_message_id"] = remove_msg.id
            client.add_view(remove_view)
        except Exception as e:
            return False, f"Posted role buttons, but failed to post the 🚫 remove embed: {e}"

    await col.update_one({"_id": "config"}, {"$set": update_fields})
    client.add_view(view)
    return True, f"Posted **{meta['title']}** menu in {channel.mention}."


async def register_role_views(client: discord.Client):
    """Register persistent role views on startup using the latest roles in MongoDB."""
    db = get_db()

    # Basic Roles: persistent multi-select dropdown
    basic_roles = []
    if db is not None:
        doc = await db["basic_roles"].find_one({"_id": "roles"})
        if doc:
            basic_roles = doc.get("list", [])
    client.add_view(_build_dropdown_view("basic_roles", basic_roles))

    # Anniversary Roles: persistent square-grid buttons + 🚫 remove button
    anniv_roles = []
    if db is not None:
        doc = await db["anniv_roles"].find_one({"_id": "roles"})
        if doc:
            anniv_roles = doc.get("list", [])
    if anniv_roles:
        client.add_view(_build_anniv_buttons_view(anniv_roles))
    client.add_view(_build_anniv_remove_view())
