
import os
import discord
from discord import app_commands
from discord.ext import commands

TOKEN = os.getenv("DISCORD_TOKEN")

intents = discord.Intents.default()

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)


@bot.event
async def on_ready():
    await bot.tree.sync()
    print(f"Modark Online: {bot.user}")


# =================================
# حالة تعزيز السيرفر
# =================================

@bot.tree.command(
    name="booststatus",
    description="عرض حالة تعزيز السيرفر"
)
async def booststatus(interaction: discord.Interaction):

    guild = interaction.guild

    boosts = guild.premium_subscription_count or 0
    level = guild.premium_tier

    embed = discord.Embed(
        title="🚀 حالة تعزيز السيرفر",
        color=discord.Color.purple()
    )

    embed.add_field(
        name="عدد التعزيزات",
        value=f"{boosts} Boosts",
        inline=True
    )

    embed.add_field(
        name="مستوى السيرفر",
        value=f"Level {level}",
        inline=True
    )

    embed.set_footer(
        text="Modark Server Booster"
    )

    await interaction.response.send_message(
        embed=embed
    )


# =================================
# دليل تعزيز السيرفر
# =================================

@bot.tree.command(
    name="boost",
    description="طريقة تعزيز السيرفر"
)
async def boost(interaction: discord.Interaction):

    embed = discord.Embed(
        title="💎 عزز سيرفرنا!",
        description=(
            "ساعدنا في رفع مستوى السيرفر!\n\n"
            "1. افتح إعدادات السيرفر.\n"
            "2. اختر Server Boost.\n"
            "3. اضغط Boost This Server.\n"
            "4. أكمل عملية التعزيز الرسمية.\n\n"
            "شكراً لدعمك ❤️"
        ),
        color=discord.Color.blurple()
    )

    await interaction.response.send_message(
        embed=embed
    )


# =================================
# معلومات السيرفر
# =================================

@bot.tree.command(
    name="serverinfo",
    description="معلومات السيرفر"
)
async def serverinfo(interaction: discord.Interaction):

    guild = interaction.guild

    embed = discord.Embed(
        title=f"📊 {guild.name}",
        color=discord.Color.blurple()
    )

    embed.add_field(
        name="الأعضاء",
        value=str(guild.member_count),
        inline=True
    )

    embed.add_field(
        name="التعزيزات",
        value=str(guild.premium_subscription_count or 0),
        inline=True
    )

    embed.add_field(
        name="المستوى",
        value=f"Level {guild.premium_tier}",
        inline=True
    )

    await interaction.response.send_message(
        embed=embed
    )


# =================================
# التشغيل
# =================================

async def main():
    if not TOKEN:
        raise RuntimeError("DISCORD_TOKEN غير موجود")

    async with bot:
        await bot.start(TOKEN)


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
