import os
import discord

TOKEN = os.environ["BOT_TOKEN"]
GUILD_ID = int(os.environ.get("GUILD_ID", "0"))

intents = discord.Intents.default()
intents.members = True

client = discord.Client(intents=intents)

@client.event
async def on_ready():
    print(f"Customer bot online: {client.user}")

@client.event
async def on_member_join(member):
    if GUILD_ID and member.guild.id != GUILD_ID:
        return
    channel = member.guild.system_channel
    if channel:
        await channel.send(f"أهلاً {member.mention} نورت السيرفر!")

client.run(TOKEN)
