import re

import discord

from functions.database import get_db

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


SEED_DATA = {
    "basic_roles": {
        "config": {
            "channel_id": None,
            "message_id": None,
            "message": (
                "# Basic Roles\n"
                "# ✦ Select your Roles.\n"
                "-# Please choose the roles you require from the dropdown menu below and deselect them when no longer needed.\n"
                "- Updates\n"
                "-# To accommodate everyone's preferences regarding announcements, we will discontinue the use of @everyone pings going forward. Please select this role to receive future updates.\n"
                "- Games\n"
                "-# To obtain the Games role, please select it below to unlock access to the games channel. This role will also be used to notify you about any games being played on the server.\n"
                "- Waifu\n"
                "-# You may also select this if you wish to receive notifications for Harem Collector. This will assign you a new role dedicated to updates related to those channels.\n"
                "- Paimon\n"
                "-# Select this role to receive the Paimon role, which includes Hoyoverse-related pings such as gift codes and updates."
            ),
            "color": "#BD0028",
        },
        "roles": [
            {"role_id": 673276401037606961, "label": "Updates", "description": "No more @everyone pings. Choose role for updates.", "emoji": "🙂"},
            {"role_id": 668556934252593152, "label": "Games", "description": "For games channel access and game notifications.", "emoji": "🎮"},
            {"role_id": 683406500412260374, "label": "Waifu", "description": "Harem Collector notifications.", "emoji": "💗"},
            {"role_id": 748601760813416528, "label": "Paimon", "description": "Hoyoverse pings, gift codes, updates.", "emoji": "🔱"},
        ],
    },
    "anniv_roles": {
        "config": {
            "channel_id": None,
            "message_id": None,
            "remove_message_id": None,
            "message": (
                "# 5th Anniversary Roles\n"
                "# ✦ Select your Role.\n"
                "-# Each icon is color-coded to represent a specific role. You can have only one anniversary role at a time. "
                "Selecting a different role will remove your current role and assign the new one."
            ),
            "color": "#A53435",
        },
        "roles": [
            {"role_id": 860659579061796874, "label": "Windborne Bard", "description": "5th Anniversary Role", "emoji": "<:WindborneBard:1263891213036294174>"},
            {"role_id": 860659766341664798, "label": "Vigilant Yaksha", "description": "5th Anniversary Role", "emoji": "<:VigilantYaksha:1263891204718858251>"},
            {"role_id": 860659805684236298, "label": "Spindrift Knight", "description": "5th Anniversary Role", "emoji": "<:SpindriftKnight:1263891150029459498>"},
            {"role_id": 860660150688022538, "label": "Her Majesty Tsaritsa", "description": "5th Anniversary Role", "emoji": "<:HerMajestyTsaritsa:1263891056420847758>"},
            {"role_id": 860660179904626699, "label": "Cinder Of Two Worlds Flames", "description": "5th Anniversary Role", "emoji": "<:CinderOfTwoWorldsFlames:1263890908781219881>"},
            {"role_id": 860659627670634496, "label": "Deus Auri", "description": "5th Anniversary Role", "emoji": "<:DeusAuri:1263890929459400852>"},
            {"role_id": 860659677992976394, "label": "Narukami Ogosho", "description": "5th Anniversary Role", "emoji": "<:NarukamiOgosho:1263891101140389899>"},
            {"role_id": 860659882437246986, "label": "Lady Of Fire", "description": "5th Anniversary Role", "emoji": "<:LadyOfFire:1263891072220790856>"},
            {"role_id": 860659914643996672, "label": "Shouki No Kami", "description": "5th Anniversary Role", "emoji": "<:ShoukiNoKami:1263891121562452019>"},
            {"role_id": 860660111809576990, "label": "Valley Orchid", "description": "5th Anniversary Role", "emoji": "<:ValleyOrchid:1263891192668618805>"},
            {"role_id": 860659454080057375, "label": "Helm Of The Radiant Rose", "description": "5th Anniversary Role", "emoji": "<:HelmOfTheRadiantRose:1263890947582722079>"},
            {"role_id": 860659532992741406, "label": "Queen Aranyani", "description": "5th Anniversary Role", "emoji": "<:QueenAranyani:1263891110267191297>"},
            {"role_id": 860659838761959446, "label": "Usurper Of Many Waters", "description": "5th Anniversary Role", "emoji": "<:UsurperOfManyWaters:1263891168790581279>"},
            {"role_id": 860659953777508413, "label": "Devourer Of Divinity", "description": "5th Anniversary Role", "emoji": "<:DevourerOfDivinity:1263890938372030708>"},
            {"role_id": 860660067904520214, "label": "Twilight Sword", "description": "5th Anniversary Role", "emoji": "<:TwilightSword:1263891159269376043>"},
        ],
    },
}


async def seed_roles_to_db() -> bool:
    """Phase 1: Copy hardcoded Basic & Anniversary role embeds/roles into MongoDB if empty."""
    db = get_db()
    if db is None:
        print("[ROLES] Database not connected — skipping role DB seed.")
        return False

    seeded = []
    for col_name, data in SEED_DATA.items():
        col = db[col_name]

        config_doc = await col.find_one({"_id": "config"})
        if config_doc is None or not (config_doc.get("message") or "").strip():
            await col.replace_one({"_id": "config"}, {"_id": "config", **data["config"]}, upsert=True)
            seeded.append(f"{col_name}.config")

        roles_doc = await col.find_one({"_id": "roles"})
        if roles_doc is None or not roles_doc.get("list"):
            await col.replace_one({"_id": "roles"}, {"_id": "roles", "list": data["roles"]}, upsert=True)
            seeded.append(f"{col_name}.roles")

    if seeded:
        print(f"[ROLES] Seeded role DB sub-sections: {', '.join(seeded)}")
    else:
        print("[ROLES] Role DB sub-sections already populated.")
    return True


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
# MODAL BUILDER (FOR /basic_role_set AND /anniv_role_set)
# ==============================================================================

def build_role_setup_modal(
    collection_name: str,
    channel: discord.TextChannel,
    reset_roles: bool = False,
) -> discord.ui.Modal:
    meta = MENU_SETTINGS[collection_name]
    modal = discord.ui.Modal(title=f"Set {meta['title']} Message")

    message_input = discord.ui.TextInput(
        label="Embed Message",
        style=discord.TextStyle.paragraph,
        placeholder="Type or paste the embed message here (supports # headings and new lines)...",
        max_length=4000,
        required=True,
    )
    color_input = discord.ui.TextInput(
        label="Embed Hex Color (optional)",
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
            return await interaction.response.send_message("Database is not connected.", ephemeral=True)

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

        cmd_prefix = "basic_role" if collection_name == "basic_roles" else "anniv_role"
        await interaction.response.send_message(
            f"Saved **{meta['title']}** message for {channel.mention} (color `{raw_color}`).{extra}\n"
            f"Use `/{cmd_prefix}_add` to add roles, then `/{cmd_prefix}_post` to publish.",
            ephemeral=True,
        )

    modal.on_submit = on_submit
    return modal


# ==============================================================================
# ADMIN CRUD FUNCTIONS (ADD / REMOVE ROLES)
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


async def remove_menu_role(collection_name: str, role: discord.Role) -> tuple[bool, str]:
    col = _get_collection(collection_name)
    if col is None:
        return False, "Database is not connected."

    await ensure_role_sections()
    roles_doc = await col.find_one({"_id": "roles"})
    roles_list: list[dict] = roles_doc.get("list", []) if roles_doc else []

    new_list = [item for item in roles_list if item.get("role_id") != role.id]
    if len(new_list) == len(roles_list):
        return False, f"{role.mention} is not in **{MENU_SETTINGS[collection_name]['title']}**."

    await col.update_one({"_id": "roles"}, {"$set": {"list": new_list}})
    return True, f"Removed {role.mention} from **{MENU_SETTINGS[collection_name]['title']}** ({len(new_list)} remaining)."


async def view_role_menu(collection_name: str, guild: discord.Guild) -> tuple[bool, list[discord.Embed] | str]:
    """Build a full preview (exact embed + config/roles summary) before posting."""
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
    channel_str = f"<#{channel_id}>" if channel_id else "*Not set*"
    mode_str = "Multi-select dropdown" if meta["multi"] else "Single-select dropdown + 🚫 Remove embed"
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

        # First 5 roles go into the summary embed; every next 5 get a clean continuation embed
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
        return False, f"Add at least one role with `/{cmd_prefix}_add` before posting."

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
        view = _build_dropdown_view(collection_name, roles_list)
        sent_msg = await channel.send(embed=embed, view=view)
    except Exception as e:
        return False, f"Failed to post menu (check your emojis or channel permissions): {e}"

    update_fields = {"message_id": sent_msg.id}

    # Anniversary roles also posts a second embed with a 🚫 reaction to remove all anniversary roles
    if collection_name == "anniv_roles":
        remove_embed = discord.Embed(
            description=(
                "# ✦ Remove your Role.\n"
                "-# React with 🚫 below to remove all your anniversary roles. "
                "You can reassign yourself a role at any time."
            ),
            color=embed_color,
        )
        try:
            remove_msg = await channel.send(embed=remove_embed)
            await remove_msg.add_reaction(ANNIV_REMOVE_EMOJI)
            update_fields["remove_message_id"] = remove_msg.id
        except Exception as e:
            return False, f"Posted dropdown, but failed to post the 🚫 remove embed: {e}"

    await col.update_one({"_id": "config"}, {"$set": update_fields})
    client.add_view(view)
    return True, f"Posted **{meta['title']}** menu in {channel.mention}."


async def handle_anniv_remove_reaction(client: discord.Client, payload: discord.RawReactionActionEvent):
    """Remove all anniversary roles when a member reacts with 🚫 on the remove embed."""
    if client.user is None or payload.user_id == client.user.id:
        return
    if str(payload.emoji) != ANNIV_REMOVE_EMOJI:
        return

    col = _get_collection("anniv_roles")
    if col is None:
        return

    config_doc = await col.find_one({"_id": "config"}) or {}
    if config_doc.get("remove_message_id") != payload.message_id:
        return

    guild = client.get_guild(payload.guild_id) if payload.guild_id else None
    if guild is None:
        return

    try:
        member = payload.member or guild.get_member(payload.user_id) or await guild.fetch_member(payload.user_id)
    except Exception:
        return

    roles_doc = await col.find_one({"_id": "roles"}) or {}
    anniv_role_ids = {item["role_id"] for item in roles_doc.get("list", []) if "role_id" in item}
    roles_to_remove = [r for r in member.roles if r.id in anniv_role_ids]

    if roles_to_remove:
        try:
            await member.remove_roles(*roles_to_remove, reason="Anniversary role removal via 🚫 reaction")
        except discord.Forbidden:
            print("[ROLES] Missing permission to remove anniversary role via 🚫 reaction.")

    # Remove the user's 🚫 reaction so they can click it again later
    try:
        channel = client.get_channel(payload.channel_id) or await client.fetch_channel(payload.channel_id)
        msg = await channel.fetch_message(payload.message_id)
        await msg.remove_reaction(ANNIV_REMOVE_EMOJI, member)
    except Exception:
        pass


async def register_role_views(client: discord.Client):
    """Register persistent dropdown views on startup using the latest roles in MongoDB."""
    db = get_db()
    for col_name in MENU_SETTINGS:
        roles_list = []
        if db is not None:
            roles_doc = await db[col_name].find_one({"_id": "roles"})
            if roles_doc:
                roles_list = roles_doc.get("list", [])
        client.add_view(_build_dropdown_view(col_name, roles_list))
