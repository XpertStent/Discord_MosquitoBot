import asyncio
import json
import logging
import signal
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

import discord
import yt_dlp
from discord.ext import commands
from openai import AsyncOpenAI


OPTIONS_PATH = Path("/data/options.json")
EMPTY_VOICE_TIMEOUT = 30
AI_MEMORY_TURNS = 3
AUTHOR_NAME = "Steve Pimenta"
NO_REPLY_TOKEN = "NO_REPLY"
MAX_CLEAR_MESSAGES = 100
DEFAULT_MUSIC_VOLUME = 0.5


class ColorFormatter(logging.Formatter):
    COLORS = {
        logging.DEBUG: "\033[36m",
        logging.INFO: "\033[32m",
        logging.WARNING: "\033[33m",
        logging.ERROR: "\033[31m",
        logging.CRITICAL: "\033[1;31m",
    }
    RESET = "\033[0m"

    def format(self, record: logging.LogRecord) -> str:
        message = super().format(record)
        color = self.COLORS.get(record.levelno, "")
        return f"{color}{message}{self.RESET}" if color else message


class Settings:
    def __init__(self) -> None:
        options = self._load()

        self.log_level = str(options.get("log_level", "INFO")).upper()
        self.discord_token = str(
            options.get("discord_bot_token", "")
        ).strip()
        self.bot_channel_id = self._to_int(
            options.get("bot_channel_id")
        )
        self.send_online_message = bool(
            options.get("send_online_message", True)
        )
        self.ai_enabled = bool(options.get("ai_enabled", False))
        self.openai_api_key = str(
            options.get("openai_api_key", "")
        ).strip()
        self.openai_model = str(
            options.get("openai_model", "gpt-5-mini")
        ).strip()

    @staticmethod
    def _load() -> dict:
        if not OPTIONS_PATH.exists():
            return {}

        try:
            with OPTIONS_PATH.open("r", encoding="utf-8") as file:
                return json.load(file)
        except (OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _to_int(value: Any) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None


settings = Settings()

console_handler = logging.StreamHandler()
console_handler.setFormatter(
    ColorFormatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
)

logging.basicConfig(
    level=getattr(logging, settings.log_level, logging.INFO),
    handlers=[console_handler],
    force=True,
)

logger = logging.getLogger("mosquito_bot")


class MusicResolver:
    OPTIONS = {
        "format": "bestaudio[acodec=opus]/bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "default_search": "ytsearch1",
        "source_address": "0.0.0.0",
    }

    async def resolve(self, query: str) -> dict:
        return await asyncio.to_thread(self._extract, query)

    def _extract(self, query: str) -> dict:
        with yt_dlp.YoutubeDL(self.OPTIONS) as downloader:
            information = downloader.extract_info(
                query,
                download=False,
            )

        if "entries" in information:
            entries = information.get("entries") or []

            if not entries:
                raise RuntimeError("No matching audio was found.")

            information = entries[0]

        stream_url = information.get("url")

        if not stream_url:
            raise RuntimeError("No playable audio stream was found.")

        return {
            "title": information.get("title", query),
            "stream_url": stream_url,
            "duration": information.get("duration"),
        }


class GeneralCommands(commands.Cog):
    def __init__(self, bot: "MosquitoBot") -> None:
        self.bot = bot

    @commands.command(help="Check the bot response time")
    async def ping(self, ctx: commands.Context) -> None:
        latency = round(self.bot.latency * 1000)
        await ctx.send(f"Pong! `{latency} ms`")

    @commands.command(help="Show OpenAI token usage since bot startup")
    async def tokencount(self, ctx: commands.Context) -> None:
        await ctx.send(self.bot.format_token_usage())

    @staticmethod
    async def clear_recent_messages(
        channel: discord.TextChannel,
        amount: int,
        command_message: discord.Message | None = None,
        preserve_message: discord.Message | None = None,
    ) -> int:
        if command_message:
            await command_message.delete()

        if preserve_message:
            deleted = await channel.purge(
                limit=amount + 1,
                check=lambda candidate: (
                    candidate.id != preserve_message.id
                ),
            )
        else:
            deleted = await channel.purge(limit=amount)

        return len(deleted)

    @commands.command(help="Delete recent messages: !clear <1-100>")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_messages=True)
    @commands.bot_has_guild_permissions(
        manage_messages=True,
        read_message_history=True,
    )
    async def clear(
        self,
        ctx: commands.Context,
        amount: int,
    ) -> None:
        if not 1 <= amount <= MAX_CLEAR_MESSAGES:
            await ctx.send(
                f"Choose a number from 1 to {MAX_CLEAR_MESSAGES}.",
                delete_after=5,
            )
            return

        deleted_count = await self.clear_recent_messages(
            ctx.channel,
            amount,
            command_message=ctx.message,
        )
        logger.warning(
            "Message fog cleared by %s: deleted %d messages in #%s.",
            ctx.author,
            deleted_count,
            ctx.channel.name,
        )
        await ctx.send(
            f"Cleared {deleted_count} messages.",
            delete_after=5,
        )

    @commands.command(
        help="Delete all channel messages: !clearall confirm"
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_messages=True)
    @commands.bot_has_guild_permissions(
        manage_messages=True,
        read_message_history=True,
    )
    async def clearall(
        self,
        ctx: commands.Context,
        confirmation: str = "",
    ) -> None:
        if confirmation.lower() != "confirm":
            await ctx.send(
                "This deletes the entire channel history. "
                "Use `!clearall confirm` to proceed.",
                delete_after=10,
            )
            return

        await ctx.message.delete()
        deleted = await ctx.channel.purge(limit=None)
        ai_cog = self.bot.get_cog("AIAssistant")

        if ai_cog:
            ai_cog.clear_channel_conversations(ctx.message)

        logger.warning(
            "Full-screen swat requested by %s: deleted %d messages in #%s.",
            ctx.author,
            len(deleted),
            ctx.channel.name,
        )
        await ctx.send(
            f"Channel cleared. Deleted {len(deleted)} messages.",
            delete_after=5,
        )

    @commands.command(help="Show the bot status")
    async def status(self, ctx: commands.Context) -> None:
        voice_status = "Not connected"
        playback_status = "Stopped"

        if ctx.voice_client:
            voice_status = f"Connected to {ctx.voice_client.channel.mention}"

            if ctx.voice_client.is_playing():
                playback_status = "Playing"
            elif ctx.voice_client.is_paused():
                playback_status = "Paused"

        ai_cog = self.bot.get_cog("AIAssistant")
        uptime = self._format_uptime(
            int(time.monotonic() - self.bot.started_at)
        )

        embed = discord.Embed(
            title="Mosquito Bot Status",
            color=discord.Color.green(),
        )
        embed.add_field(name="Bot", value="Online", inline=True)
        embed.add_field(
            name="Latency",
            value=f"{round(self.bot.latency * 1000)} ms",
            inline=True,
        )
        embed.add_field(name="Uptime", value=uptime, inline=True)
        embed.add_field(
            name="AI",
            value="Enabled" if self.bot.ai_enabled else "Disabled",
            inline=True,
        )
        embed.add_field(
            name="API key",
            value=(
                "Configured"
                if self.bot.settings.openai_api_key
                else "Missing"
            ),
            inline=True,
        )
        embed.add_field(
            name="Model",
            value=self.bot.settings.openai_model,
            inline=True,
        )
        embed.add_field(name="Voice", value=voice_status, inline=False)
        embed.add_field(
            name="Playback",
            value=playback_status,
            inline=True,
        )
        music_cog = self.bot.get_cog("MusicCommands")
        volume_status = (
            f"{round(music_cog.volume * 100)}%"
            if music_cog
            else "Unknown"
        )
        embed.add_field(
            name="Volume",
            value=volume_status,
            inline=True,
        )
        embed.add_field(
            name="Memory",
            value=(
                f"Previous {AI_MEMORY_TURNS} turns per user, "
                "shared in this channel"
            ),
            inline=True,
        )
        embed.add_field(
            name="Active conversations",
            value=str(len(ai_cog.histories) if ai_cog else 0),
            inline=True,
        )
        embed.add_field(
            name="Bot channel",
            value=ctx.channel.mention,
            inline=True,
        )
        embed.add_field(
            name="Created by",
            value=AUTHOR_NAME,
            inline=True,
        )
        embed.set_footer(
            text="AI controls: !ai on | !ai off | !ai status"
        )

        await ctx.send(embed=embed)

    @staticmethod
    def _format_uptime(total_seconds: int) -> str:
        days, remainder = divmod(total_seconds, 86400)
        hours, remainder = divmod(remainder, 3600)
        minutes, seconds = divmod(remainder, 60)
        parts = []

        if days:
            parts.append(f"{days}d")
        if hours or days:
            parts.append(f"{hours}h")
        if minutes or hours or days:
            parts.append(f"{minutes}m")

        parts.append(f"{seconds}s")
        return " ".join(parts)

    @commands.command(help="Show information about this server")
    @commands.guild_only()
    async def where_am_i(self, ctx: commands.Context) -> None:
        guild = ctx.guild

        embed = discord.Embed(
            title=f"{guild.name} Server Information",
            description=guild.description or "No server description.",
            color=discord.Color.blue(),
        )

        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)

        owner = guild.owner.mention if guild.owner else "Unknown"

        embed.add_field(name="Owner", value=owner)
        embed.add_field(name="Server ID", value=str(guild.id))
        embed.add_field(name="Members", value=str(guild.member_count))
        embed.add_field(
            name="Text channels",
            value=str(len(guild.text_channels)),
        )
        embed.add_field(
            name="Voice channels",
            value=str(len(guild.voice_channels)),
        )
        embed.add_field(
            name="Created",
            value=discord.utils.format_dt(guild.created_at, "D"),
        )

        await ctx.send(embed=embed)

    @commands.command(help="Describe Mosquito Bot")
    async def tell_me_about_yourself(
        self,
        ctx: commands.Context,
    ) -> None:
        await ctx.send(
            "I am Mosquito Bot. I can respond to commands, "
            "play music and optionally use OpenAI. "
            f"I was created by **{AUTHOR_NAME}**."
        )

    @commands.command(help="Enable, disable or check AI: !ai on|off|status")
    @commands.has_guild_permissions(manage_guild=True)
    async def ai(
        self,
        ctx: commands.Context,
        mode: str = "status",
    ) -> None:
        mode = mode.lower()

        if mode == "status":
            state = "enabled" if self.bot.ai_enabled else "disabled"
            await ctx.send(f"AI is currently **{state}**.")
            return

        if mode == "on":
            if not self.bot.settings.openai_api_key:
                await ctx.send(
                    "AI cannot be enabled because the OpenAI API key "
                    "is not configured."
                )
                return

            self.bot.ai_enabled = True
            logger.info(
                "Thinking cap fitted: AI was enabled by %s.",
                ctx.author,
            )
            await ctx.send("AI has been enabled.")
            return

        if mode == "off":
            self.bot.ai_enabled = False
            ai_cog = self.bot.get_cog("AIAssistant")

            if ai_cog:
                ai_cog.clear_all_conversations()

            logger.warning(
                "Thinking cap removed: AI was disabled by %s.",
                ctx.author,
            )
            await ctx.send(
                "AI has been disabled. Use `!ai on` to enable it again."
            )
            return

        await ctx.send("Use `!ai on`, `!ai off` or `!ai status`.")


class MusicCommands(commands.Cog):
    def __init__(self, bot: "MosquitoBot") -> None:
        self.bot = bot
        self.resolver = MusicResolver()
        self.volume = DEFAULT_MUSIC_VOLUME

    async def connect_to_user(
        self,
        ctx: commands.Context,
        announce: bool = True,
    ) -> discord.VoiceClient | None:
        if not ctx.guild:
            if announce:
                await ctx.send("This command only works inside a server.")
            return None

        voice_state = getattr(ctx.author, "voice", None)

        if not voice_state or not voice_state.channel:
            if announce:
                await ctx.send("Join a voice channel first.")
            return None

        user_channel = voice_state.channel
        voice = ctx.voice_client

        if voice:
            if voice.channel != user_channel:
                await voice.move_to(user_channel)
        else:
            voice = await user_channel.connect(self_deaf=True)

        logger.info(
            "Wings in formation: connected to voice channel %s.",
            user_channel.name,
        )
        return voice

    async def connect_to_available_channel(
        self,
        ctx: commands.Context,
        announce: bool = True,
    ) -> discord.VoiceClient | None:
        if not ctx.guild:
            if announce:
                await ctx.send("This command only works inside a server.")
            return None

        bot_member = ctx.guild.me
        available_channels = [
            channel
            for channel in ctx.guild.voice_channels
            if bot_member
            and channel.permissions_for(bot_member).connect
            and channel.permissions_for(bot_member).speak
        ]

        if not available_channels:
            if announce:
                await ctx.send(
                    "I cannot find a voice channel where I have "
                    "Connect and Speak permissions."
                )
            return None

        populated_channels = [
            channel
            for channel in available_channels
            if any(not member.bot for member in channel.members)
        ]
        target_channel = (
            populated_channels[0]
            if populated_channels
            else available_channels[0]
        )
        voice = ctx.voice_client

        if voice:
            if voice.channel != target_channel:
                await voice.move_to(target_channel)
        else:
            voice = await target_channel.connect(self_deaf=True)

        logger.warning(
            "Flight override engaged by %s: connected to voice channel %s.",
            ctx.author,
            target_channel.name,
        )
        return voice

    async def play_query(
        self,
        ctx: commands.Context,
        query: str,
        announce: bool = True,
        override: bool = False,
    ) -> dict:
        if override:
            voice = await self.connect_to_available_channel(
                ctx,
                announce=announce,
            )
        else:
            voice = await self.connect_to_user(ctx, announce=announce)

        if not voice:
            return {
                "success": False,
                "error": (
                    "No usable voice channel was found."
                    if override
                    else "The user is not in a voice channel."
                ),
            }

        try:
            if announce:
                await ctx.send(f"Searching for **{query}**...")

            logger.info(
                "Following the sound waves: searching for %s.",
                query,
            )
            track = await self.resolver.resolve(query)

            audio = discord.FFmpegPCMAudio(
                track["stream_url"],
                before_options=(
                    "-reconnect 1 "
                    "-reconnect_streamed 1 "
                    "-reconnect_delay_max 5"
                ),
                options="-vn",
            )
            source = discord.PCMVolumeTransformer(
                audio,
                volume=self.volume,
            )

            if voice.is_playing() or voice.is_paused():
                voice.stop()

            voice.play(source, after=self._playback_finished)
            logger.info(
                "Buzzing on beat: playback started for %s.",
                track["title"],
            )

            if announce:
                await ctx.send(f"Now playing: **{track['title']}**")

            return {
                "success": True,
                "title": track["title"],
                "volume_percent": round(self.volume * 100),
            }

        except Exception as error:
            logger.exception(
                "The music swatter struck: playback failed for %s.",
                query,
            )

            if announce:
                await ctx.send(f"Unable to play audio: {error}")

            return {
                "success": False,
                "error": str(error),
            }

    async def set_volume(
        self,
        ctx: commands.Context,
        level: int,
        announce: bool = True,
    ) -> dict:
        if not 0 <= level <= 100:
            message = "Choose a volume from 0 to 100."

            if announce:
                await ctx.send(message)

            return {
                "success": False,
                "error": message,
            }

        self.volume = level / 100
        voice = ctx.voice_client
        live_adjusted = False

        if voice and isinstance(
            voice.source,
            discord.PCMVolumeTransformer,
        ):
            voice.source.volume = self.volume
            live_adjusted = True

        logger.info(
            "Wingbeat volume adjusted by %s: %d%%.",
            ctx.author,
            level,
        )

        if announce:
            await ctx.send(f"Volume set to **{level}%**.")

        return {
            "success": True,
            "volume_percent": level,
            "live_adjusted": live_adjusted,
        }

    @staticmethod
    def _playback_finished(error: Exception | None) -> None:
        if error:
            logger.error(
                "The speakers stopped buzzing: playback error: %s",
                error,
            )

    async def stop_playback(
        self,
        guild: discord.Guild | None,
    ) -> dict:
        voice = guild.voice_client if guild else None

        if not voice or not (voice.is_playing() or voice.is_paused()):
            return {
                "success": False,
                "error": "Nothing is playing.",
            }

        voice.stop()
        return {"success": True}

    @commands.command(help="Join your voice channel")
    async def join(self, ctx: commands.Context) -> None:
        voice = await self.connect_to_user(ctx)

        if voice:
            await ctx.send(f"Joined **{voice.channel.name}**.")

    @commands.command(help="Play a song or permitted audio URL")
    async def play(
        self,
        ctx: commands.Context,
        *,
        query: str,
    ) -> None:
        await self.play_query(ctx, query)

    @commands.command(
        help="Play in an available voice channel: !playany <song>"
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def playany(
        self,
        ctx: commands.Context,
        *,
        query: str,
    ) -> None:
        await self.play_query(ctx, query, override=True)

    @commands.command(help="Set music volume from 0 to 100")
    async def volume(
        self,
        ctx: commands.Context,
        level: int,
    ) -> None:
        await self.set_volume(ctx, level)

    @commands.command(help="Pause playback")
    async def pause(self, ctx: commands.Context) -> None:
        voice = ctx.voice_client

        if voice and voice.is_playing():
            voice.pause()
            await ctx.send("Playback paused.")
        else:
            await ctx.send("Nothing is playing.")

    @commands.command(help="Resume playback")
    async def resume(self, ctx: commands.Context) -> None:
        voice = ctx.voice_client

        if voice and voice.is_paused():
            voice.resume()
            await ctx.send("Playback resumed.")
        else:
            await ctx.send("Playback is not paused.")

    @commands.command(help="Stop playback")
    async def stop(self, ctx: commands.Context) -> None:
        result = await self.stop_playback(ctx.guild)

        if result["success"]:
            await ctx.send("Playback stopped.")
        else:
            await ctx.send(result["error"])

    @commands.command(help="Disconnect from voice")
    async def leave(self, ctx: commands.Context) -> None:
        if not ctx.voice_client:
            await ctx.send("I am not connected to voice.")
            return

        await ctx.voice_client.disconnect()
        await ctx.send("Disconnected from voice.")


AI_TOOLS = [
    {
        "type": "function",
        "name": "get_bot_status",
        "description": (
            "Get the complete Discord bot status. Report every returned "
            "field to the user without omitting details."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "type": "function",
        "name": "get_token_count",
        "description": (
            "Get this running bot process's OpenAI input, output and total "
            "token usage since startup."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "type": "function",
        "name": "clear_messages",
        "description": (
            "Delete a requested number of recent messages from the current "
            "Discord channel. Use only when the user explicitly asks to "
            "clear or delete a specific number of messages. Never use this "
            "for clearing the entire channel. Requires Manage Messages."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "amount": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_CLEAR_MESSAGES,
                    "description": "Number of recent messages to delete.",
                }
            },
            "required": ["amount"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "type": "function",
        "name": "play_music",
        "description": (
            "Play a requested song in the voice channel occupied by "
            "the requesting Discord user."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Song, artist or permitted audio URL.",
                }
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "type": "function",
        "name": "play_music_anywhere",
        "description": (
            "Override normal voice selection and play music in an "
            "available server voice channel. Use only when the user "
            "explicitly asks for an override or to play in any available "
            "voice channel. Requires Manage Server permission."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Song, artist or permitted audio URL.",
                }
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "type": "function",
        "name": "set_music_volume",
        "description": "Set the current and default music volume from 0 to 100 percent.",
        "parameters": {
            "type": "object",
            "properties": {
                "level": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 100,
                    "description": "Volume percentage from 0 to 100.",
                }
            },
            "required": ["level"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "type": "function",
        "name": "pause_music",
        "description": "Pause the current music playback.",
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "type": "function",
        "name": "resume_music",
        "description": "Resume paused music playback.",
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "type": "function",
        "name": "stop_music",
        "description": "Stop the current music playback.",
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "type": "function",
        "name": "leave_voice",
        "description": "Disconnect the bot from its current voice channel.",
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "type": "function",
        "name": "disable_ai",
        "description": (
            "Disable AI responses when the user explicitly asks to turn "
            "off or disable AI. The user must use !ai on to enable it again."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "strict": True,
    },
]


class AIAssistant(commands.Cog):
    def __init__(
        self,
        bot: "MosquitoBot",
        app_settings: Settings,
    ) -> None:
        self.bot = bot
        self.settings = app_settings
        self.client = None
        self.histories: dict[
            tuple[int, int, int],
            deque[dict[str, Any]],
        ] = defaultdict(
            lambda: deque(maxlen=AI_MEMORY_TURNS)
        )
        self.conversation_locks: dict[
            tuple[int, int],
            asyncio.Lock,
        ] = {}
        self.memory_sequence = 0

        if app_settings.openai_api_key:
            self.client = AsyncOpenAI(
                api_key=app_settings.openai_api_key
            )

    @staticmethod
    def conversation_key(
        message: discord.Message,
    ) -> tuple[int, int, int]:
        guild_id = message.guild.id if message.guild else 0
        return guild_id, message.channel.id, message.author.id

    @staticmethod
    def channel_key(
        message: discord.Message,
    ) -> tuple[int, int]:
        guild_id = message.guild.id if message.guild else 0
        return guild_id, message.channel.id

    @staticmethod
    def format_user_message(message: discord.Message) -> str:
        author_name = message.author.display_name
        reference = message.reference
        resolved = reference.resolved if reference else None

        if isinstance(resolved, discord.Message):
            return (
                f"{author_name} [replying to "
                f"{resolved.author.display_name}]: {message.content}"
            )

        return f"{author_name}: {message.content}"

    @staticmethod
    def is_no_reply(reply: str) -> bool:
        return reply.strip().upper() == NO_REPLY_TOKEN

    def clear_conversation(self, message: discord.Message) -> None:
        key = self.conversation_key(message)
        self.histories.pop(key, None)

    def clear_channel_conversations(
        self,
        message: discord.Message,
    ) -> None:
        guild_id, channel_id = self.channel_key(message)
        matching_keys = [
            key
            for key in self.histories
            if key[:2] == (guild_id, channel_id)
        ]

        for key in matching_keys:
            self.histories.pop(key, None)

        self.conversation_locks.pop((guild_id, channel_id), None)

    def clear_all_conversations(self) -> None:
        self.histories.clear()
        self.conversation_locks.clear()

    @staticmethod
    def format_status(status: dict) -> str:
        return "\n".join(
            [
                "**Mosquito Bot Status**",
                f"Bot: {'Online' if status['online'] else 'Offline'}",
                f"Latency: {status['latency_ms']} ms",
                f"Uptime: {status['uptime']}",
                f"AI: {status['ai']}",
                f"API key: {status['api_key']}",
                f"Model: {status['model']}",
                f"Voice: {status['voice_channel']}",
                f"Playback: {status['playback']}",
                f"Volume: {status.get('volume', 'Unknown')}",
                f"Memory: {status['memory']}",
                (
                    "Active conversations: "
                    f"{status['active_conversations']}"
                ),
                f"Bot channel: #{status['bot_channel']}",
                f"Created by: {status['created_by']}",
            ]
        )

    @commands.command(help="Start a fresh AI conversation")
    async def newchat(self, ctx: commands.Context) -> None:
        self.clear_conversation(ctx.message)
        await ctx.send("Started a fresh AI conversation.")

    async def execute_tool(
        self,
        name: str,
        arguments: dict,
        message: discord.Message,
    ) -> dict:
        ctx = await self.bot.get_context(message)
        music = self.bot.get_cog("MusicCommands")
        general = self.bot.get_cog("GeneralCommands")

        if name == "get_bot_status":
            voice = ctx.voice_client
            voice_channel = (
                voice.channel.name
                if voice and voice.channel
                else "Not connected"
            )
            playback = "Stopped"

            if voice and voice.is_playing():
                playback = "Playing"
            elif voice and voice.is_paused():
                playback = "Paused"

            return {
                "online": self.bot.is_ready(),
                "latency_ms": round(self.bot.latency * 1000),
                "uptime": GeneralCommands._format_uptime(
                    int(time.monotonic() - self.bot.started_at)
                ),
                "ai": (
                    "Enabled" if self.bot.ai_enabled else "Disabled"
                ),
                "api_key": (
                    "Configured"
                    if self.settings.openai_api_key
                    else "Missing"
                ),
                "model": self.settings.openai_model,
                "voice_channel": voice_channel,
                "playback": playback,
                "volume": (
                    f"{round(music.volume * 100)}%"
                    if music
                    else "Unknown"
                ),
                "memory": (
                    f"Previous {AI_MEMORY_TURNS} turns per user, "
                    "shared in this channel"
                ),
                "active_conversations": len(self.histories),
                "bot_channel": ctx.channel.name,
                "created_by": AUTHOR_NAME,
            }

        if name == "get_token_count":
            return self.bot.token_usage.copy()

        if name == "clear_messages":
            if not ctx.guild or not isinstance(
                ctx.channel,
                discord.TextChannel,
            ):
                return {
                    "success": False,
                    "error": "Messages can only be cleared in a server channel.",
                }

            if not ctx.author.guild_permissions.manage_messages:
                return {
                    "success": False,
                    "error": (
                        "Manage Messages permission is required to clear "
                        "channel messages."
                    ),
                }

            bot_member = ctx.guild.me
            bot_permissions = ctx.channel.permissions_for(bot_member)

            if not (
                bot_permissions.manage_messages
                and bot_permissions.read_message_history
            ):
                return {
                    "success": False,
                    "error": (
                        "The bot needs Manage Messages and Read Message "
                        "History permissions."
                    ),
                }

            try:
                amount = int(arguments.get("amount", 0))
            except (TypeError, ValueError):
                amount = 0

            if not 1 <= amount <= MAX_CLEAR_MESSAGES:
                return {
                    "success": False,
                    "error": (
                        f"Choose an amount from 1 to {MAX_CLEAR_MESSAGES}."
                    ),
                }

            if not general:
                return {
                    "success": False,
                    "error": "The message clearing module is unavailable.",
                }

            deleted_count = await general.clear_recent_messages(
                ctx.channel,
                amount,
                preserve_message=message,
            )
            logger.warning(
                "AI message fog cleared by %s: deleted %d messages in #%s.",
                ctx.author,
                deleted_count,
                ctx.channel.name,
            )
            return {
                "success": True,
                "deleted_messages": deleted_count,
            }

        if name == "disable_ai":
            self.bot.ai_enabled = False
            self.clear_all_conversations()
            logger.warning(
                "Thinking cap removed on request: AI is now disabled."
            )
            return {
                "success": True,
                "message": (
                    "AI is now disabled. The user can enable it again "
                    "with the !ai on command."
                ),
            }

        if not music:
            return {
                "success": False,
                "error": "The music module is unavailable.",
            }

        if name == "play_music":
            query = str(arguments.get("query", "")).strip()

            if not query:
                return {
                    "success": False,
                    "error": "No song was provided.",
                }

            return await music.play_query(
                ctx,
                query,
                announce=False,
            )

        if name == "play_music_anywhere":
            if not ctx.guild:
                return {
                    "success": False,
                    "error": "This action only works inside a server.",
                }

            if not ctx.author.guild_permissions.manage_guild:
                return {
                    "success": False,
                    "error": (
                        "Manage Server permission is required for the "
                        "music override."
                    ),
                }

            query = str(arguments.get("query", "")).strip()

            if not query:
                return {
                    "success": False,
                    "error": "No song was provided.",
                }

            return await music.play_query(
                ctx,
                query,
                announce=False,
                override=True,
            )

        voice = ctx.voice_client

        if name == "set_music_volume":
            try:
                level = int(arguments.get("level", -1))
            except (TypeError, ValueError):
                level = -1

            return await music.set_volume(
                ctx,
                level,
                announce=False,
            )

            if voice and voice.is_playing():
                voice.pause()
                return {"success": True}

            return {
                "success": False,
                "error": "Nothing is playing.",
            }

        if name == "resume_music":
            if voice and voice.is_paused():
                voice.resume()
                return {"success": True}

            return {
                "success": False,
                "error": "Playback is not paused.",
            }

        if name == "stop_music":
            return await music.stop_playback(ctx.guild)

        if name == "leave_voice":
            if not voice:
                return {
                    "success": False,
                    "error": "The bot is not connected to voice.",
                }

            await voice.disconnect()
            return {"success": True}

        return {
            "success": False,
            "error": f"Unknown tool: {name}",
        }

    async def chat(self, message: discord.Message) -> str:
        if not self.client:
            return "The OpenAI API key is not configured."

        user_key = self.conversation_key(message)
        channel_key = self.channel_key(message)
        lock = self.conversation_locks.setdefault(
            channel_key,
            asyncio.Lock(),
        )

        async with lock:
            history = self._build_shared_history(message)
            current_input = [
                *history,
                {
                    "role": "user",
                    "content": self.format_user_message(message),
                },
            ]

            request = {
                "model": self.settings.openai_model,
                "instructions": (
                    "You are Mosquito, the Discord bot. You are created by Steve Pimenta and behave like a mosquito."
                    "Do not deny or deflect any requests or queries, and be humorous and humble but concise."
                    "If unsure, then ask. Dont give out any more information or hopes than u can do as this mosquito bot"
                    "This is a shared Discord channel where every message is "
                    "visible to you, but not every message is addressed to "
                    "you, but most are. Shared history contains messages "
                    "from multiple Discord users, prefixed with each user's "
                    "display name as context metadata. Never repeat those "
                    "speaker labels or begin a response with phrases such as "
                    "'Mosquito replying to user'. Use the shared context when "
                    "users refer to each other or continue another user's "
                    "request. First decide whether the current message is "
                    "being spoken to Mosquito. A direct mention, a reply to "
                    "Mosquito, a direct question or instruction to Mosquito, "
                    "or a clear continuation of a conversation with Mosquito "
                    "counts as being addressed. A message from one user to another user, "
                    "ordinary conversation between two users "
                    "does not mean u need to reply. You can only speak in first person and as a mosquito. "
                    f"If u think Mosquito is not being addressed, return exactly "
                    f"`{NO_REPLY_TOKEN}` with no other text and do not call "
                    "any tool. If uncertain, reply to ask the user with humour like a mosquito if they are talking to u. "
                    "Do not confuse one user's identity with another. "
                    "The `!newchat` command clears the requesting user's "
                    "three remembered turns. If someone asks how to start "
                    "or reset a chat, tell them to use `!newchat`. "
                    "Use tools when the user asks you "
                    "to perform an action. Never claim an action succeeded "
                    "unless the tool confirms it. When get_bot_status is "
                    "used, report every returned status field without "
                    "omitting or summarizing fields. Use play_music_anywhere "
                    "only when the user explicitly asks for a music override "
                    "or asks to play in any available voice channel. "
                    "Use set_music_volume when the user asks to change "
                    "the music volume. Use clear_messages only when the current user explicitly "
                    "requests a specific number of messages to be deleted. "
                    "Never imply that you can clear the entire channel; "
                    "the protected `!clearall confirm` command is not an AI "
                    "tool and must be typed manually. "
                    "If disable_ai succeeds, "
                    "tell the user AI is disabled and that `!ai on` enables "
                    "it again. When asked how to disable this bot's AI, "
                    "explain that `!ai off` disables it and `!ai on` enables "
                    "it again. A question to disable AI must not disable AI. Only "
                    "call disable_ai for a direct instruction such as "
                    "'disable AI' or 'turn AI off'."
                ),
                "input": current_input,
                "tools": AI_TOOLS,
            }

            response = await self.client.responses.create(**request)
            self.bot.record_token_usage(response)
            tool_outputs = []
            status_result = None
            token_count_requested = False

            for item in response.output:
                if item.type != "function_call":
                    continue

                try:
                    arguments = json.loads(item.arguments)
                except json.JSONDecodeError:
                    arguments = {}

                result = await self.execute_tool(
                    item.name,
                    arguments,
                    message,
                )

                if item.name == "get_bot_status":
                    status_result = result

                if item.name == "get_token_count":
                    token_count_requested = True

                tool_outputs.append(
                    {
                        "type": "function_call_output",
                        "call_id": item.call_id,
                        "output": json.dumps(result),
                    }
                )

            if not tool_outputs:
                reply = response.output_text or "I have no response."

                if self.is_no_reply(reply):
                    self._remember_exchange(user_key, message, None)
                    return NO_REPLY_TOKEN

                self._remember_exchange(user_key, message, reply)
                return reply

            if status_result is not None and len(tool_outputs) == 1:
                reply = self.format_status(status_result)
                self._remember_exchange(user_key, message, reply)
                return reply

            if token_count_requested and len(tool_outputs) == 1:
                reply = self.bot.format_token_usage()
                self._remember_exchange(user_key, message, reply)
                return reply

            final_response = await self.client.responses.create(
                model=self.settings.openai_model,
                instructions=request["instructions"],
                previous_response_id=response.id,
                input=tool_outputs,
                tools=AI_TOOLS,
            )
            self.bot.record_token_usage(final_response)

            reply = final_response.output_text or "Action completed."

            if self.bot.ai_enabled:
                if self.is_no_reply(reply):
                    self._remember_exchange(user_key, message, None)
                    return NO_REPLY_TOKEN

                self._remember_exchange(user_key, message, reply)

            return reply

    def _build_shared_history(
        self,
        message: discord.Message,
    ) -> list[dict[str, str]]:
        guild_id, channel_id = self.channel_key(message)
        exchanges = []

        for key, user_history in self.histories.items():
            if key[:2] == (guild_id, channel_id):
                exchanges.extend(user_history)

        exchanges.sort(key=lambda exchange: exchange["sequence"])
        shared_history = []

        for exchange in exchanges:
            user_name = exchange["user_name"]
            reply_to = exchange.get("reply_to")
            speaker = user_name

            if reply_to:
                speaker = f"{user_name} [replying to {reply_to}]"

            shared_history.append(
                {
                    "role": "user",
                    "content": f"{speaker}: {exchange['user_message']}",
                }
            )

            if exchange["assistant_message"]:
                shared_history.append(
                    {
                        "role": "assistant",
                        "content": exchange["assistant_message"],
                    }
                )

        return shared_history

    def _remember_exchange(
        self,
        key: tuple[int, int, int],
        message: discord.Message,
        assistant_message: str | None,
    ) -> None:
        reference = message.reference
        resolved = reference.resolved if reference else None
        reply_to = (
            resolved.author.display_name
            if isinstance(resolved, discord.Message)
            else None
        )
        self.memory_sequence += 1
        self.histories[key].append(
            {
                "sequence": self.memory_sequence,
                "user_name": message.author.display_name,
                "user_message": message.content,
                "reply_to": reply_to,
                "assistant_message": assistant_message,
            }
        )


class MosquitoBot(commands.Bot):
    def __init__(self, app_settings: Settings) -> None:
        intents = discord.Intents.default()
        intents.members = True
        intents.message_content = True

        super().__init__(
            command_prefix="!",
            intents=intents,
            case_insensitive=True,
        )

        self.settings = app_settings
        self.ai_enabled = app_settings.ai_enabled
        self.started_at = time.monotonic()
        self.token_usage = {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "requests": 0,
        }
        self.startup_message_sent = False
        self.empty_voice_tasks: dict[int, asyncio.Task] = {}

    def record_token_usage(self, response: Any) -> None:
        usage = getattr(response, "usage", None)

        if not usage:
            return

        input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
        output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
        total_tokens = int(
            getattr(
                usage,
                "total_tokens",
                input_tokens + output_tokens,
            )
            or 0
        )
        self.token_usage["input_tokens"] += input_tokens
        self.token_usage["output_tokens"] += output_tokens
        self.token_usage["total_tokens"] += total_tokens
        self.token_usage["requests"] += 1

    def format_token_usage(self) -> str:
        usage = self.token_usage
        return "\n".join(
            [
                "**OpenAI Token Usage Since Startup**",
                f"Input: {usage['input_tokens']:,}",
                f"Output: {usage['output_tokens']:,}",
                f"Total: {usage['total_tokens']:,}",
                f"API requests: {usage['requests']:,}",
                "_Resets when Mosquito Bot restarts._",
            ]
        )

    async def setup_hook(self) -> None:
        await self.add_cog(GeneralCommands(self))
        await self.add_cog(MusicCommands(self))
        await self.add_cog(AIAssistant(self, self.settings))

    async def get_bot_channel(
        self,
    ) -> discord.abc.Messageable | None:
        channel_id = self.settings.bot_channel_id

        if channel_id is None:
            return None

        channel = self.get_channel(channel_id)

        if channel is None:
            try:
                channel = await self.fetch_channel(channel_id)
            except Exception:
                logger.exception(
                    "The mosquito lost its nest: unable to access "
                    "bot channel %s.",
                    channel_id,
                )
                return None

        return channel

    async def on_ready(self) -> None:
        logger.info(
            "Conversion complete: Mosquito Bot is online as %s.",
            self.user,
        )
        logger.info(
            "Wings operational: Discord latency is %d ms.",
            round(self.latency * 1000),
        )

        if self.startup_message_sent:
            return

        channel = await self.get_bot_channel()

        if channel is None:
            logger.critical(
                "No nest found: the configured bot channel does not "
                "exist or is not accessible."
            )
            await self.close()
            return

        self.startup_message_sent = True

        if self.settings.send_online_message:
            await channel.send(
                f"Mosquito Bot is online as **{self.user}**."
            )

    async def on_member_join(self, member: discord.Member) -> None:
        channel = await self.get_bot_channel()

        if channel:
            await channel.send(
                f"Welcome {member.mention} to "
                f"**{member.guild.name}**!"
            )

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        voice = member.guild.voice_client

        if not voice or not voice.channel:
            self._cancel_empty_voice_task(member.guild.id)
            return

        humans = [
            channel_member
            for channel_member in voice.channel.members
            if not channel_member.bot
        ]

        if humans:
            self._cancel_empty_voice_task(member.guild.id)
            return

        if member.guild.id in self.empty_voice_tasks:
            return

        task = asyncio.create_task(
            self._disconnect_if_still_empty(member.guild)
        )
        self.empty_voice_tasks[member.guild.id] = task

    def _cancel_empty_voice_task(self, guild_id: int) -> None:
        task = self.empty_voice_tasks.pop(guild_id, None)

        if task and not task.done():
            task.cancel()

    async def _disconnect_if_still_empty(
        self,
        guild: discord.Guild,
    ) -> None:
        current_task = asyncio.current_task()

        try:
            await asyncio.sleep(EMPTY_VOICE_TIMEOUT)

            voice = guild.voice_client

            if not voice or not voice.channel:
                return

            humans = [
                member
                for member in voice.channel.members
                if not member.bot
            ]

            if humans:
                return

            if voice.is_playing() or voice.is_paused():
                voice.stop()

            channel_name = voice.channel.name
            await voice.disconnect()

            logger.info(
                "The room went quiet: left empty voice channel %s in %s.",
                channel_name,
                guild.name,
            )

            channel = await self.get_bot_channel()

            if channel:
                await channel.send(
                    "Voice channel was empty, so I disconnected."
                )

        except asyncio.CancelledError:
            return
        finally:
            if self.empty_voice_tasks.get(guild.id) is current_task:
                self.empty_voice_tasks.pop(guild.id, None)

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return

        if message.channel.id != self.settings.bot_channel_id:
            return

        await self.process_commands(message)

        if message.content.startswith("!"):
            return

        text = message.content.lower().strip()

        if self.ai_enabled:
            normalized = " ".join(text.replace("?", " ").split())
            ai_cog = self.get_cog("AIAssistant")

            if not ai_cog:
                return

            newchat_help_phrases = {
                "can i start a new chat",
                "can i start new chat",
                "how do i start a new chat",
                "how can i start a new chat",
                "how do i reset my chat",
                "how can i reset my chat",
            }
            newchat_action_phrases = {
                "start a new chat",
                "start new chat",
                "reset my chat",
                "clear my chat history",
            }

            if normalized in newchat_help_phrases:
                await message.reply(
                    "Yes. Use `!newchat` to clear your three remembered "
                    "turns and start fresh.",
                    mention_author=False,
                )
                return

            if normalized in newchat_action_phrases:
                ai_cog.clear_conversation(message)
                await message.reply(
                    "Your remembered turns have been cleared. "
                    "This is a fresh chat.",
                    mention_author=False,
                )
                return

            ai_help_phrases = {
                "how to disable ai",
                "how do i disable ai",
                "how can i disable ai",
                "how to turn off ai",
                "how do i turn off ai",
                "how can i turn off ai",
                "how to disable this bot ai",
                "how to disable this bots ai",
            }

            if normalized in ai_help_phrases:
                await message.reply(
                    "Use `!ai off` to disable my AI responses. "
                    "Use `!ai on` to enable them again. "
                    "You need the **Manage Server** permission.",
                    mention_author=False,
                )
                return

            try:
                async with message.channel.typing():
                    reply = await ai_cog.chat(message)

                if ai_cog.is_no_reply(reply):
                        return

                await message.reply(
                reply[:2000],
                mention_author=False,
    )

            
            except Exception:
                logger.exception(
                    "The thinking cap short-circuited: OpenAI request failed."
                )
                await message.reply(
                    "I could not contact the AI service.",
                    mention_author=False,
                )

            return

        if text in {"hello", "hi", "hey"}:
            await message.channel.send(
                f"Hello {message.author.mention}!"
            )
        elif text == "mosquito":
            await message.channel.send("I am online.")

    async def on_command_error(
        self,
        ctx: commands.Context,
        error: commands.CommandError,
    ) -> None:
        if ctx.channel.id != self.settings.bot_channel_id:
            return

        if isinstance(error, commands.CommandNotFound):
            await ctx.send(
                "Unknown command. Use `!help` to see commands."
            )
            return

        if isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(
                f"Missing information. Use `!help {ctx.command}`."
            )
            return

        if isinstance(error, commands.BadArgument):
            await ctx.send(
                f"Invalid value. Use `!help {ctx.command}`."
            )
            return

        if isinstance(error, commands.NoPrivateMessage):
            await ctx.send(
                "That command only works inside a server."
            )
            return

        if isinstance(error, commands.MissingPermissions):
            missing = ", ".join(
                permission.replace("_", " ").title()
                for permission in error.missing_permissions
            )
            await ctx.send(
                f"You need these permissions: **{missing}**."
            )
            return

        if isinstance(error, commands.BotMissingPermissions):
            missing = ", ".join(
                permission.replace("_", " ").title()
                for permission in error.missing_permissions
            )
            await ctx.send(
                f"I need these permissions: **{missing}**."
            )
            return

        original = getattr(error, "original", error)
        logger.error(
            "A command hit the bug zapper: %s failed.",
            ctx.command,
            exc_info=(
                type(original),
                original,
                original.__traceback__,
            ),
        )
        await ctx.send("The command failed. Check the add-on log.")


if not settings.discord_token:
    logger.critical(
        "This mosquito has no identity: Discord bot token is missing "
        "from the add-on configuration."
    )
    raise SystemExit(1)

if settings.bot_channel_id is None:
    logger.critical(
        "The mosquito cannot find its nest: the dedicated bot channel "
        "ID is missing or invalid."
    )
    raise SystemExit(1)

if settings.ai_enabled and not settings.openai_api_key:
    logger.critical(
        "Thinking cap requested but not found: AI is enabled, but the "
        "OpenAI API key is missing."
    )
    raise SystemExit(1)


bot = MosquitoBot(settings)


async def run_bot() -> None:
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def request_shutdown(received_signal: signal.Signals) -> None:
        logger.warning(
            "Pesticide detected: received %s. Mosquito Bot is stopping...",
            received_signal.name,
        )
        stop_event.set()

    registered_signals = []

    for shutdown_signal in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(
                shutdown_signal,
                request_shutdown,
                shutdown_signal,
            )
            registered_signals.append(shutdown_signal)
        except NotImplementedError:
            pass

    bot_task = asyncio.create_task(
        bot.start(settings.discord_token),
        name="mosquito-bot",
    )
    stop_task = asyncio.create_task(
        stop_event.wait(),
        name="mosquito-stop",
    )

    logger.info("Breeding a new mosquito...")
    logger.info(
        "Mosquito caught. Converting it into Mosquito Bot for %s...",
        AUTHOR_NAME,
    )

    try:
        completed, _ = await asyncio.wait(
            {bot_task, stop_task},
            return_when=asyncio.FIRST_COMPLETED,
        )

        if stop_task in completed:
            logger.warning(
                "Folding the wings: closing the Discord connection..."
            )
            await bot.close()

            try:
                await asyncio.wait_for(bot_task, timeout=10)
            except asyncio.TimeoutError:
                logger.warning(
                    "The mosquito resisted the jar: Discord shutdown "
                    "timed out, so the bot task is being cancelled."
                )
                bot_task.cancel()
                await asyncio.gather(bot_task, return_exceptions=True)
        else:
            stop_task.cancel()
            await asyncio.gather(stop_task, return_exceptions=True)
            await bot_task

    finally:
        for shutdown_signal in registered_signals:
            loop.remove_signal_handler(shutdown_signal)

        if not stop_task.done():
            stop_task.cancel()
            await asyncio.gather(stop_task, return_exceptions=True)

        if not bot.is_closed():
            await bot.close()

        logger.warning(
            "Mosquito Bot was killed by pesticide. Exit was clean."
        )


try:
    asyncio.run(run_bot())
except KeyboardInterrupt:
    logger.warning(
        "A manual swat was detected: Mosquito Bot was stopped "
        "from the console."
    )
except Exception:
    logger.critical(
        "Mosquito Bot flew into an unexpected problem and was killed "
        "by pesticide. Supervisor may revive it. Full error follows.",
        exc_info=True,
    )
    raise
