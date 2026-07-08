import json

import logging

from pathlib import Path

import discord

from discord.ext import commands







BOT_TOKEN = "token here"

CHANNEL_ID = 1515700855892869263

WELCOME_MESSAGE = "Welcome {mention} to {server} 🎉"

ONLINE_MESSAGE = "🟢 Mosquito Bot is online as {bot}"

SEND_ONLINE_MESSAGE = True

def load_log_level():

options_path = Path("/data/options.json")



if not options_path.exists():

    return "INFO"



try:

    with options_path.open("r") as file:

        options = json.load(file)



    return options.get("log_level", "INFO").upper()



except Exception:

    return "INFO"

LOG_LEVEL = load_log_level()

logging.basicConfig(

level=getattr(logging, LOG_LEVEL, logging.INFO),

format="%(asctime)s %(levelname)s %(message)s"

)

logger = logging.getLogger("mosquito_bot")

intents = discord.Intents.default()

intents.members = True

intents.message_content = True

bot = commands.Bot(

command_prefix="!",

intents=intents

)

startup_message_sent = False

async def get_discord_channel():

channel = bot.get_channel(CHANNEL_ID)



if channel is None:

    channel = await bot.fetch_channel(CHANNEL_ID)



return channel

@bot.event

async def on_ready():

global startup_message_sent



logger.info("Mosquito Bot app is online as %s", bot.user)



if startup_message_sent:

    return



startup_message_sent = True



if not SEND_ONLINE_MESSAGE:

    logger.info("Online message disabled in bot.py")

    return



try:

    channel = await get_discord_channel()

    message = ONLINE_MESSAGE.format(bot=str(bot.user))

    await channel.send(message)

    logger.info("Online message sent to channel %s", CHANNEL_ID)



except Exception as error:

    logger.error("Failed to send online message: %s", error)

@bot.event

async def on_member_join(member):

logger.info("New member joined: %s", member)



try:

    channel = await get_discord_channel()



    message = WELCOME_MESSAGE.format(

        mention=member.mention,

        server=member.guild.name,

        username=member.name,

        display_name=member.display_name

    )



    await channel.send(message)

    logger.info("Welcome message sent for %s", member)



except Exception as error:

    logger.error("Failed to send welcome message: %s", error)

@bot.event

async def on_message(message):

if message.author == bot.user:

    return



text = message.content.lower().strip()



if text in ["hello", "hi", "hey"]:

    await message.channel.send(f"Hello {message.author.mention} 👋")



elif text == "mosquito":

    await message.channel.send("Bzzzz 🦟 I am online.")



elif text == "!status":

    await message.channel.send("🟢 Mosquito Bot is running.")



await bot.process_commands(message)

bot.run(BOT_TOKEN)
