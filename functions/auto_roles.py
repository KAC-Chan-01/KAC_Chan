import discord

# ==============================================================================
# ROLE CONFIGURATION
# ==============================================================================

# Basic roles (used by both the dropdown and button menus)
# Tip: For custom server emojis on buttons, use "<:name:id>" format instead of ":name:"
BASIC_ROLES = [
    {
        "value": "1",
        "custom_id": "bsrbutton-1",
        "label": "Updates",
        "role_id": 673276401037606961,
        "emoji": "🙂",
        "description": "No more @everyone pings. Choose role for updates.",
    },
    {
        "value": "2",
        "custom_id": "bsrbutton-2",
        "label": "Games",
        "role_id": 668556934252593152,
        "emoji": "🎮",
        "description": "For games channel access and game notifications.",
    },
    {
        "value": "3",
        "custom_id": "bsrbutton-3",
        "label": "Waifu",
        "role_id": 683406500412260374,
        "emoji": "💗",
        "description": "Harem Collector notifications.",
    },
    {
        "value": "4",
        "custom_id": "bsrbutton-4",
        "label": "Paimon",
        "role_id": 748601760813416528,
        "emoji": "🔱",
        "description": "Hoyoverse pings, gift codes, updates.",
    },
]

# 5th Anniversary exclusive roles (3 buttons per row, rows 0-4)
ANNIV_ROLES = [
    {"custom_id": "annivbutton-1",  "row": 0, "role_id": 860659579061796874, "emoji": "<:WindborneBard:1263891213036294174>"},
    {"custom_id": "annivbutton-2",  "row": 0, "role_id": 860659766341664798, "emoji": "<:VigilantYaksha:1263891204718858251>"},
    {"custom_id": "annivbutton-3",  "row": 0, "role_id": 860659805684236298, "emoji": "<:SpindriftKnight:1263891150029459498>"},
    {"custom_id": "annivbutton-4",  "row": 1, "role_id": 860660150688022538, "emoji": "<:HerMajestyTsaritsa:1263891056420847758>"},
    {"custom_id": "annivbutton-5",  "row": 1, "role_id": 860660179904626699, "emoji": "<:CinderOfTwoWorldsFlames:1263890908781219881>"},
    {"custom_id": "annivbutton-6",  "row": 1, "role_id": 860659627670634496, "emoji": "<:DeusAuri:1263890929459400852>"},
    {"custom_id": "annivbutton-7",  "row": 2, "role_id": 860659677992976394, "emoji": "<:NarukamiOgosho:1263891101140389899>"},
    {"custom_id": "annivbutton-8",  "row": 2, "role_id": 860659882437246986, "emoji": "<:LadyOfFire:1263891072220790856>"},
    {"custom_id": "annivbutton-9",  "row": 2, "role_id": 860659914643996672, "emoji": "<:ShoukiNoKami:1263891121562452019>"},
    {"custom_id": "annivbutton-10", "row": 3, "role_id": 860660111809576990, "emoji": "<:ValleyOrchid:1263891192668618805>"},
    {"custom_id": "annivbutton-11", "row": 3, "role_id": 860659454080057375, "emoji": "<:HelmOfTheRadiantRose:1263890947582722079>"},
    {"custom_id": "annivbutton-12", "row": 3, "role_id": 860659532992741406, "emoji": "<:QueenAranyani:1263891110267191297>"},
    {"custom_id": "annivbutton-13", "row": 4, "role_id": 860659838761959446, "emoji": "<:UsurperOfManyWaters:1263891168790581279>"},
    {"custom_id": "annivbutton-14", "row": 4, "role_id": 860659953777508413, "emoji": "<:DevourerOfDivinity:1263890938372030708>"},
    {"custom_id": "annivbutton-15", "row": 4, "role_id": 860660067904520214, "emoji": "<:TwilightSword:1263891159269376043>"},
]

REMOVE_ANNIV_EMOJI = "<:None:1262992717315571744>"


# ==============================================================================
# EMBED BUILDERS
# ==============================================================================

def build_basic_roles_embed(guild: discord.Guild) -> discord.Embed:
    description = (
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
    )
    embed = discord.Embed(description=description, color=discord.Color(0xBD0028))
    if guild.icon:
        embed.set_footer(text=guild.name, icon_url=guild.icon.url)
    else:
        embed.set_footer(text=guild.name)
    return embed


def build_anniv_select_embed() -> discord.Embed:
    description = (
        "# 5th Anniversary Roles\n"
        "# ✦ Select your Role.\n"
        "-# Each icon is color-coded to represent a specific role. You can have only one anniversary role at a time. "
        "Clicking on a different icon will remove your current role and assign the new one."
    )
    return discord.Embed(description=description, color=discord.Color.from_rgb(165, 52, 53))


def build_anniv_remove_embed() -> discord.Embed:
    description = (
        "# ✦ Remove your Role.\n"
        "-# This will remove your anniversary role, but you can reassign yourself a role at any time."
    )
    return discord.Embed(description=description, color=discord.Color.from_rgb(165, 52, 53))


# ==============================================================================
# ROLE ACTION HANDLERS (PLAIN FUNCTIONS)
# ==============================================================================

async def handle_basic_dropdown(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    selected_values = set(interaction.data.get("values", []))

    added = []
    removed = []

    for item in BASIC_ROLES:
        role = interaction.guild.get_role(item["role_id"])
        if role is None:
            continue

        if item["value"] in selected_values:
            if role not in interaction.user.roles:
                await interaction.user.add_roles(role)
                added.append(role.mention)
        else:
            if role in interaction.user.roles:
                await interaction.user.remove_roles(role)
                removed.append(role.mention)

    lines = []
    if added:
        lines.append(f"Added: {', '.join(added)}")
    if removed:
        lines.append(f"Removed: {', '.join(removed)}")
    if not lines:
        lines.append("No role changes made.")

    await interaction.followup.send("\n".join(lines), ephemeral=True)


async def handle_basic_button(interaction: discord.Interaction, role_id: int):
    role = interaction.guild.get_role(role_id)
    if role is None:
        return await interaction.response.send_message("That role wasn't found in this server.", ephemeral=True)

    if role in interaction.user.roles:
        await interaction.user.remove_roles(role)
        await interaction.response.send_message(f"Removed role: {role.mention}", ephemeral=True, delete_after=5)
    else:
        await interaction.user.add_roles(role)
        await interaction.response.send_message(f"Added role: {role.mention}", ephemeral=True, delete_after=5)


async def handle_anniv_button(interaction: discord.Interaction, role_id: int):
    target_role = interaction.guild.get_role(role_id)
    if target_role is None:
        return await interaction.response.send_message("That role wasn't found in this server.", ephemeral=True)

    anniv_ids = {item["role_id"] for item in ANNIV_ROLES}
    roles_to_remove = [r for r in interaction.user.roles if r.id in anniv_ids and r.id != target_role.id]

    if roles_to_remove:
        await interaction.user.remove_roles(*roles_to_remove)
    if target_role not in interaction.user.roles:
        await interaction.user.add_roles(target_role)

    await interaction.response.send_message(
        f"Currently selected role: {target_role.mention}",
        ephemeral=True,
        delete_after=5,
    )


async def handle_remove_anniv(interaction: discord.Interaction):
    anniv_ids = {item["role_id"] for item in ANNIV_ROLES}
    roles_to_remove = [r for r in interaction.user.roles if r.id in anniv_ids]

    if not roles_to_remove:
        return await interaction.response.send_message(
            "You don't currently have an anniversary role.",
            ephemeral=True,
            delete_after=5,
        )

    await interaction.user.remove_roles(*roles_to_remove)
    removed_text = ", ".join(r.mention for r in roles_to_remove)
    await interaction.response.send_message(
        f"{removed_text} has been removed from you.",
        ephemeral=True,
        delete_after=5,
    )


# ==============================================================================
# PERSISTENT VIEW BUILDERS (NO SUBCLASSES NEEDED)
# ==============================================================================

def build_basic_roles_dropdown() -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    options = [
        discord.SelectOption(
            label=item["label"],
            value=item["value"],
            description=item["description"],
            emoji=item["emoji"],
        )
        for item in BASIC_ROLES
    ]
    select = discord.ui.Select(
        custom_id="select_roles",
        placeholder="Select Roles down here",
        min_values=0,
        max_values=len(BASIC_ROLES),
        options=options,
    )
    select.callback = handle_basic_dropdown
    view.add_item(select)
    return view


def build_basic_roles_buttons() -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for item in BASIC_ROLES:
        button = discord.ui.Button(
            label=item["label"],
            custom_id=item["custom_id"],
            style=discord.ButtonStyle.grey,
            emoji=item["emoji"],
        )

        async def callback(interaction: discord.Interaction, rid=item["role_id"]):
            await handle_basic_button(interaction, rid)

        button.callback = callback
        view.add_item(button)
    return view


def build_anniv_roles_buttons() -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for item in ANNIV_ROLES:
        button = discord.ui.Button(
            label=None,
            custom_id=item["custom_id"],
            row=item["row"],
            style=discord.ButtonStyle.grey,
            emoji=item["emoji"],
        )

        async def callback(interaction: discord.Interaction, rid=item["role_id"]):
            await handle_anniv_button(interaction, rid)

        button.callback = callback
        view.add_item(button)
    return view


def build_remove_anniv_button() -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    button = discord.ui.Button(
        label=None,
        custom_id="rmanniv",
        style=discord.ButtonStyle.grey,
        emoji=REMOVE_ANNIV_EMOJI,
    )
    button.callback = handle_remove_anniv
    view.add_item(button)
    return view


def register_role_views(client: discord.Client):
    """Register all persistent role views so old menus keep working after restarts."""
    client.add_view(build_basic_roles_dropdown())
    client.add_view(build_basic_roles_buttons())
    client.add_view(build_anniv_roles_buttons())
    client.add_view(build_remove_anniv_button())
