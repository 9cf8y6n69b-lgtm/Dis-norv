
import os
import random
import asyncio
import logging
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

# ==========================================
# CONFIGURATION
# ==========================================

TOKEN = os.getenv("DISCORD_TOKEN")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

logger = logging.getLogger("ModarkBot")

intents = discord.Intents.default()

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)

# ==========================================
# PERMISSIONS
# ==========================================

def is_admin(interaction: discord.Interaction):
    return interaction.user.guild_permissions.manage_guild


async def admin_check(interaction):
    if not is_admin(interaction):
        await interaction.response.send_message(
            "You need Manage Server permission.",
            ephemeral=True
        )
        return False

    return True


# ==========================================
# EVENTS
# ==========================================

@bot.event
async def on_ready():
    logger.info("Logged in as %s", bot.user)

    try:
        synced = await bot.tree.sync()
        logger.info("Synced %s commands", len(synced))
    except Exception:
        logger.exception("Command sync failed")


@bot.event
async def on_guild_join(guild):
    logger.info("Joined server: %s", guild.name)


@bot.event
async def on_guild_remove(guild):
    logger.info("Left server: %s", guild.name)


# ==========================================
# POST COMMAND
# ==========================================

@bot.tree.command(
    name="post",
    description="Create a Discord announcement"
)
@app_commands.describe(
    title="Announcement title",
    content="Announcement content",
    channel="Target channel"
)
async def post(
    interaction: discord.Interaction,
    title: str,
    content: str,
    channel: discord.TextChannel = None
):
    if not await admin_check(interaction):
        return

    target = channel or interaction.channel

    embed = discord.Embed(
        title=title,
        description=content,
        color=discord.Color.blurple(),
        timestamp=datetime.now(timezone.utc)
    )

    embed.set_author(
        name=interaction.guild.name,
        icon_url=interaction.guild.icon.url
        if interaction.guild.icon else None
    )

    embed.set_footer(
        text=f"Posted by {interaction.user}"
    )

    try:
        await target.send(embed=embed)

        await interaction.response.send_message(
            f"Announcement sent to {target.mention}",
            ephemeral=True
        )

    except discord.Forbidden:
        await interaction.response.send_message(
            "I don't have permission to post there.",
            ephemeral=True
        )


# ==========================================
# EMBED COMMAND
# ==========================================

@bot.tree.command(
    name="embed",
    description="Create a custom embed"
)
@app_commands.describe(
    title="Embed title",
    description="Embed description",
    color="blue, red, green, purple, gold"
)
async def create_embed(
    interaction: discord.Interaction,
    title: str,
    description: str,
    color: str = "blue"
):
    if not await admin_check(interaction):
        return

    colors = {
        "blue": discord.Color.blue(),
        "red": discord.Color.red(),
        "green": discord.Color.green(),
        "purple": discord.Color.purple(),
        "gold": discord.Color.gold()
    }

    embed = discord.Embed(
        title=title,
        description=description,
        color=colors.get(
            color.lower(),
            discord.Color.blurple()
        )
    )

    await interaction.response.send_message(
        embed=embed
    )


# ==========================================
# GIVEAWAY SYSTEM
# ==========================================

class GiveawayView(discord.ui.View):

    def __init__(self, duration, prize):
        super().__init__(timeout=None)
        self.duration = duration
        self.prize = prize
        self.participants = set()
        self.message = None
        self.finished = False

    @discord.ui.button(
        label="Enter Giveaway",
        emoji="🎉",
        style=discord.ButtonStyle.primary,
        custom_id="modark:giveaway:enter"
    )
    async def enter(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        if self.finished:
            await interaction.response.send_message(
                "This giveaway has ended.",
                ephemeral=True
            )
            return

        user_id = interaction.user.id

        if user_id in self.participants:
            self.participants.remove(user_id)

            await interaction.response.send_message(
                "You left the giveaway.",
                ephemeral=True
            )

        else:
            self.participants.add(user_id)

            await interaction.response.send_message(
                "You entered the giveaway!",
                ephemeral=True
            )


async def finish_giveaway(view, channel):
    await asyncio.sleep(view.duration)

    view.finished = True
    view.stop()

    if not view.participants:
        await channel.send(
            f"Giveaway for **{view.prize}** ended with no entries."
        )
        return

    winner_id = random.choice(
        list(view.participants)
    )

    for item in view.children:
        item.disabled = True

    if view.message:
        try:
            await view.message.edit(view=view)
        except discord.HTTPException:
            pass

    await channel.send(
        f"🎉 Congratulations <@{winner_id}>! "
        f"You won **{view.prize}**!"
    )


@bot.tree.command(
    name="giveaway",
    description="Start a giveaway"
)
@app_commands.describe(
    prize="Giveaway prize",
    duration="Duration in minutes"
)
async def giveaway(
    interaction: discord.Interaction,
    prize: str,
    duration: app_commands.Range[int, 1, 10080]
):
    if not await admin_check(interaction):
        return

    embed = discord.Embed(
        title="🎁 GIVEAWAY",
        description=(
            f"**Prize:** {prize}\n\n"
            f"**Duration:** {duration} minutes\n"
            "Press the button below to enter!"
        ),
        color=discord.Color.gold()
    )

    view = GiveawayView(
        duration=duration * 60,
        prize=prize
    )

    await interaction.response.send_message(
        embed=embed,
        view=view
    )

    view.message = await interaction.original_response()

    asyncio.create_task(
        finish_giveaway(view, interaction.channel)
    )


# ==========================================
# NITRO GIVEAWAY
# ==========================================

@bot.tree.command(
    name="nitro",
    description="Host a Discord Nitro giveaway"
)
@app_commands.describe(
    duration="Duration in minutes"
)
async def nitro(
    interaction: discord.Interaction,
    duration: app_commands.Range[int, 1, 10080]
):
    if not await admin_check(interaction):
        return

    embed = discord.Embed(
        title="💎 DISCORD NITRO GIVEAWAY",
        description=(
            "A Discord Nitro subscription is up for grabs!\n\n"
            f"Duration: {duration} minutes\n\n"
            "Click the button to participate."
        ),
        color=discord.Color.purple()
    )

    view = GiveawayView(
        duration=duration * 60,
        prize="Discord Nitro"
    )

    await interaction.response.send_message(
        embed=embed,
        view=view
    )

    view.message = await interaction.original_response()

    asyncio.create_task(
        finish_giveaway(view, interaction.channel)
    )


# ==========================================
# HELP COMMAND
# ==========================================

@bot.tree.command(
    name="help",
    description="Show available bot commands"
)
async def help_command(
    interaction: discord.Interaction
):
    embed = discord.Embed(
        title="MODARK BOT COMMANDS",
        color=discord.Color.blurple()
    )

    commands_list = {
        "/post": "Create an announcement",
        "/embed": "Create a custom embed",
        "/giveaway": "Start a giveaway",
        "/nitro": "Start a Nitro giveaway"
    }

    for command, description in commands_list.items():
        embed.add_field(
            name=command,
            value=description,
            inline=False
        )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )


# ==========================================
# BOT STARTUP
# ==========================================

async def main():
    if not TOKEN:
        raise RuntimeError(
            "DISCORD_TOKEN environment variable is missing!"
        )

    async with bot:
        await bot.start(TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
