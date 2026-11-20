import asyncio
import logging
import os
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import discord
import wavelink
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("manmusic")

PLAYLIST_FILE = BASE_DIR / "playlist.txt"


@dataclass
class Track:
    query: str
    title: str
    duration: float | None = None
    requester: str = ""
    playable: wavelink.Playable | None = None
    announce: bool = True


async def search_playable(query: str) -> wavelink.Playable:
    source = (
        None
        if query.lower().startswith(("http://", "https://"))
        else wavelink.TrackSource.YouTube
    )
    results = await wavelink.Playable.search(query, source=source)
    if not results:
        raise RuntimeError("Nothing found.")
    return results[0]


def update_track(track: Track, playable: wavelink.Playable) -> None:
    track.playable = playable
    track.title = playable.title
    track.duration = playable.length / 1000 if playable.length else None


def fmt_duration(seconds: float | None) -> str:
    if not seconds:
        return "live/unknown"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def short(text: str, limit: int = 70) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


# --------------------------------------------------------------------------
# Per-server player
# --------------------------------------------------------------------------
class GuildPlayer:
    def __init__(self, bot: "ManMusic", guild: discord.Guild):
        self.bot = bot
        self.guild = guild
        self.queue: deque[Track] = deque()
        self.current: Track | None = None
        self.loop = False
        self.stay_247 = False
        self.leaving = False
        self.target_channel_id: int | None = None
        self.text_channel: discord.abc.Messageable | None = None
        self.lock = asyncio.Lock()
        self.voice_lock = asyncio.Lock()
        self.reconnect_lock = asyncio.Lock()
        self.reconnecting = False

    @property
    def vc(self) -> wavelink.Player | None:
        vc = self.guild.voice_client
        return vc if isinstance(vc, wavelink.Player) else None

    async def say(self, text: str) -> None:
        if not self.text_channel:
            return
        try:
            await self.text_channel.send(text)
        except discord.HTTPException:
            log.warning("Could not send message in guild %s", self.guild.id)

    async def track_ended(self, playable: wavelink.Playable, reason: str) -> None:
        async with self.lock:
            if self.reconnecting and self.stay_247:
                return
            track = self.current
            if track is not None and track.playable is not None:
                if track.playable.encoded != playable.encoded:
                    return
                if reason != "finished":
                    self.current = None
        await self.play_next()

    async def track_failed(self, playable: wavelink.Playable, error: str) -> None:
        async with self.lock:
            track = self.current
            if track is None or track.playable is None:
                return
            if track.playable.encoded != playable.encoded:
                return
            log.error("Playback error for %r in guild %s: %s", track.query, self.guild.id, error)
            self.current = None
            await self.say(
                f"Playback failed for **{short(track.title)}**; skipping."
            )
        await self.play_next()

    async def play_next(self) -> None:
        async with self.lock:
            vc = self.vc
            if not vc or not vc.connected or vc.playing or vc.paused:
                return
            while True:
                repeating = self.loop and self.current is not None
                if repeating:
                    track = self.current
                elif self.queue:
                    track = self.queue.popleft()
                else:
                    self.current = None
                    if not self.stay_247:
                        await self._disconnect_if_idle(vc)
                    return

                self.current = track
                track.announce = not repeating
                try:
                    if track.playable is None:
                        update_track(track, await search_playable(track.query))
                    playable = track.playable
                    if self.current is not track or not vc.connected or self.vc is not vc:
                        return
                    if playable is None:
                        raise RuntimeError("The search returned no playable track.")
                    await vc.play(playable)
                except Exception as exc:
                    log.exception("Failed to start %r", track.query)
                    self.current = None
                    await self.say(
                        f"Couldn't start **{short(track.title)}** "
                        f"({type(exc).__name__}: {short(str(exc), 100)}); skipping."
                    )
                    continue
                log.info("Started playback request: %s", track.title)
                return

    async def _disconnect_if_idle(self, vc: wavelink.Player) -> None:
        async with self.voice_lock:
            if self.stay_247 or self.current or self.queue or not vc.connected:
                return
            self.leaving = True
            self.target_channel_id = None
            try:
                await vc.disconnect()
            except Exception:
                self.leaving = False
                raise

    async def stop(self) -> None:
        async with self.lock:
            self.queue.clear()
            self.loop = False
            self.current = None
            vc = self.vc
            if vc and vc.connected:
                await vc.stop(force=True)

    async def skip(self) -> bool:
        async with self.lock:
            vc = self.vc
            if vc is None or not vc.connected or not (vc.playing or vc.paused):
                return False
            self.current = None
            await vc.stop(force=True)
            return True

    async def toggle_loop(self) -> bool:
        async with self.lock:
            self.loop = not self.loop
            return self.loop


# --------------------------------------------------------------------------
# Bot
# --------------------------------------------------------------------------
class ManMusic(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(
            command_prefix=commands.when_mentioned_or("!"),
            intents=intents,
        )
        self.players: dict[int, GuildPlayer] = {}
        self.lavalink_ready = False

    def player_for(self, guild: discord.Guild) -> GuildPlayer:
        player = self.players.get(guild.id)
        if player is None:
            player = self.players[guild.id] = GuildPlayer(self, guild)
        return player

    async def setup_hook(self) -> None:
        await wavelink.Pool.connect(
            nodes=[
                wavelink.Node(
                    uri="https://lavalinkv4.serenetia.com:443",
                    password="https://dsc.gg/ajidevserver",
                )
            ],
            client=self,
        )
        log.info("Connected to Lavalink.")
        await self.tree.sync()
        log.info("Slash commands synced.")

    async def on_ready(self) -> None:
        log.info("Logged in as %s (%s)", self.user, self.user.id if self.user else "?")


bot = ManMusic()


@bot.event
async def on_wavelink_node_ready(payload: wavelink.NodeReadyEventPayload) -> None:
    bot.lavalink_ready = True
    log.info(
        "Lavalink node %s is ready (resumed=%s)",
        payload.node.identifier,
        payload.resumed,
    )


@bot.event
async def on_wavelink_node_closed(
    node: wavelink.Node, disconnected: list[wavelink.Player]
) -> None:
    bot.lavalink_ready = False
    log.warning(
        "Lavalink node %s closed; disconnected %s player(s)",
        node.identifier,
        len(disconnected),
    )


@bot.event
async def on_wavelink_track_start(payload: wavelink.TrackStartEventPayload) -> None:
    if payload.player is None:
        return
    player = bot.players.get(payload.player.guild.id)
    if player is None or player.current is None:
        return
    track = player.current
    if track.playable is None or track.playable.encoded != payload.track.encoded:
        return
    if track.announce:
        track.announce = False
        await player.say(
            f"Now playing: **{track.title}** [{fmt_duration(track.duration)}]"
        )


@bot.event
async def on_wavelink_track_end(payload: wavelink.TrackEndEventPayload) -> None:
    if payload.player is None:
        return
    player = bot.players.get(payload.player.guild.id)
    if player is not None:
        await player.track_ended(payload.track, payload.reason)


@bot.event
async def on_wavelink_track_exception(
    payload: wavelink.TrackExceptionEventPayload,
) -> None:
    if payload.player is None:
        return
    player = bot.players.get(payload.player.guild.id)
    if player is not None:
        await player.track_failed(payload.track, str(payload.exception))


def command(name: str, description: str):
    def deco(fn):
        fn = commands.guild_only()(fn)
        fn = app_commands.guild_only()(fn)
        return bot.hybrid_command(name=name, description=description)(fn)

    return deco


async def reply(ctx: commands.Context[ManMusic], message: str) -> None:
    await ctx.send(message)


async def ensure_voice(ctx: commands.Context[ManMusic]) -> GuildPlayer | None:
    guild = ctx.guild
    member = ctx.author
    if guild is None or not isinstance(member, discord.Member):
        await reply(ctx, "This command only works in a server.")
        return None
    if not member.voice or not member.voice.channel:
        await reply(ctx, "Join a voice channel first.")
        return None

    channel = member.voice.channel
    bot_member = guild.me
    if bot_member is None:
        await reply(ctx, "I couldn't find the bot's member record in this server.")
        return None
    perms = channel.permissions_for(bot_member)
    if not (perms.view_channel and perms.connect and perms.speak):
        await reply(
            ctx,
            f"I need View Channel, Connect and Speak permissions in **{channel.name}**.",
        )
        return None

    player = bot.player_for(guild)
    player.text_channel = ctx.channel
    try:
        async with player.voice_lock:
            vc = player.vc
            if vc is not None and not vc.connected:
                await vc.disconnect()
                vc = None
            if vc is None:
                await channel.connect(cls=wavelink.Player, self_deaf=True)
            elif vc.channel != channel:
                await vc.move_to(channel)
            player.leaving = False
            player.target_channel_id = channel.id
    except Exception as exc:
        log.exception("Voice connect failed in guild %s", guild.id)
        if isinstance(exc, RuntimeError) and "davey library needed" in str(exc):
            await reply(
                ctx,
                "Voice is unavailable because discord.py could not load `davey`. "
                "Install the voice requirements and restart the bot. If `davey` is "
                "already installed, Windows Application Control may be blocking it; "
                "ask your administrator to allow it.",
            )
        else:
            await reply(
                ctx,
                f"Couldn't connect to the voice channel ({type(exc).__name__}). "
                "Check the bot's Connect and Speak permissions and the application log.",
            )
        return None
    return player


def active_player(ctx: commands.Context[ManMusic]) -> GuildPlayer | None:
    guild = ctx.guild
    if guild is None:
        return None
    player = bot.player_for(guild)
    vc = player.vc
    return player if vc is not None and vc.connected else None


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------
@command("join", "Join your current voice channel")
async def join(ctx: commands.Context[ManMusic]):
    await ctx.defer()
    player = await ensure_voice(ctx)
    if player and player.vc:
        await reply(ctx, f"Joined **{player.vc.channel.name}**.")


@command("play", "Queue a YouTube URL or search for a song")
@app_commands.describe(query="YouTube URL or song name")
async def play(ctx: commands.Context[ManMusic], query: str):
    await ctx.defer()
    query = query.strip()
    if not query:
        await reply(ctx, "Enter a YouTube URL or song name.")
        return

    player = await ensure_voice(ctx)
    if not player:
        return

    try:
        playable = await search_playable(query)
        track = Track(query=query, title=query, requester=ctx.author.display_name)
        update_track(track, playable)
    except Exception:
        log.exception("Track search failed for %r", query)
        await reply(ctx, "Couldn't find or load that track.")
        return

    player.queue.append(track)
    await reply(
        ctx,
        f"Added to queue: **{track.title}** [{fmt_duration(track.duration)}]",
    )
    await player.play_next()


@command("playlist", "Queue every entry from playlist.txt")
async def playlist(ctx: commands.Context[ManMusic]):
    await ctx.defer()
    if not PLAYLIST_FILE.exists():
        await reply(ctx, "`playlist.txt` not found next to main.py.")
        return

    try:
        lines = [
            ln.strip()
            for ln in PLAYLIST_FILE.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
    except (OSError, UnicodeError):
        log.exception("Could not read %s", PLAYLIST_FILE)
        await reply(ctx, "Couldn't read playlist.txt; check its encoding and permissions.")
        return
    if not lines:
        await reply(ctx, "`playlist.txt` has no entries.")
        return

    player = await ensure_voice(ctx)
    if not player:
        return

    for line in lines:
        player.queue.append(
            Track(query=line, title=line, requester=ctx.author.display_name)
        )
    await reply(ctx, f"Queued **{len(lines)}** entries from playlist.txt.")
    await player.play_next()


@command("pause", "Pause playback")
async def pause(ctx: commands.Context[ManMusic]):
    player = active_player(ctx)
    vc = player.vc if player else None
    if vc and vc.playing:
        await vc.pause(True)
        await reply(ctx, "Paused.")
    else:
        await reply(ctx, "Nothing is playing.")


@command("resume", "Resume playback")
async def resume(ctx: commands.Context[ManMusic]):
    player = active_player(ctx)
    vc = player.vc if player else None
    if vc and vc.paused:
        await vc.pause(False)
        await reply(ctx, "Resumed.")
    else:
        await reply(ctx, "Nothing is paused.")


@command("skip", "Skip the current track")
async def skip(ctx: commands.Context[ManMusic]):
    player = active_player(ctx)
    if player and await player.skip():
        await reply(ctx, "Skipped.")
    else:
        await reply(ctx, "Nothing to skip.")


@command("stop", "Stop playback and clear the queue")
async def stop(ctx: commands.Context[ManMusic]):
    guild = ctx.guild
    player = bot.players.get(guild.id) if guild else None
    vc = player.vc if player else None
    if player and ((vc is not None and vc.connected) or player.reconnecting):
        player.leaving = True
        player.stay_247 = False
        player.target_channel_id = None
        await player.stop()
        player.leaving = False
        await reply(ctx, "Stopped and cleared the queue.")
    else:
        await reply(ctx, "I'm not in a voice channel.")


@command("queue", "Show the current track and upcoming tracks")
async def queue_cmd(ctx: commands.Context[ManMusic]):
    player = active_player(ctx)
    if not player or (not player.current and not player.queue):
        await reply(ctx, "The queue is empty.")
        return

    lines = []
    if player.current:
        vc = player.vc
        if vc and (vc.playing or vc.paused):
            state = "Paused" if vc.paused else "Now playing"
            loop_tag = " (looping)" if player.loop else ""
            lines.append(f"**{state}:** {short(player.current.title)}{loop_tag}")
        else:
            lines.append(f"**Starting/reconnecting:** {short(player.current.title)}")
    upcoming = list(player.queue)
    for i, t in enumerate(upcoming[:10], start=1):
        lines.append(f"`{i}.` {short(t.title)}")
    if len(upcoming) > 10:
        lines.append(f"…and {len(upcoming) - 10} more")
    await reply(ctx, "\n".join(lines))


@command("loop", "Toggle repeating the current track")
async def loop_cmd(ctx: commands.Context[ManMusic]):
    player = active_player(ctx)
    if not player:
        await reply(ctx, "I'm not in a voice channel.")
        return
    player.loop = await player.toggle_loop()
    await reply(ctx, f"Loop is now **{'on' if player.loop else 'off'}**.")


@bot.hybrid_command(name="247", description="Toggle automatic reconnection")
@commands.guild_only()
@app_commands.guild_only()
async def stay_247(ctx: commands.Context[ManMusic]) -> None:
    if ctx.guild is None:
        await ctx.send("This command only works in a server.")
        return
    player = bot.player_for(ctx.guild)
    enabled = not player.stay_247
    if enabled:
        vc = player.vc
        if vc is None or not vc.connected or vc.channel is None:
            await ctx.send("Join a voice channel first, then enable 24/7 mode.")
            return
        player.target_channel_id = vc.channel.id
    else:
        player.target_channel_id = None
    player.stay_247 = enabled
    await ctx.send(f"24/7 mode is now **{'on' if enabled else 'off'}**.")


@command("leave", "Stop playback and disconnect")
async def leave(ctx: commands.Context[ManMusic]):
    await ctx.defer()
    guild = ctx.guild
    player = bot.players.get(guild.id) if guild else None
    vc = player.vc if player else None
    if not player or (not (vc and vc.connected) and not player.reconnecting):
        await reply(ctx, "I'm not in a voice channel.")
        return
    player.leaving = True
    player.stay_247 = False
    player.target_channel_id = None
    await player.stop()
    try:
        async with player.voice_lock:
            vc = player.vc
            if vc is not None and vc.connected:
                await vc.disconnect()
    except Exception:
        player.leaving = False
        log.exception("Voice disconnect failed in guild %s", player.guild.id)
        await reply(ctx, "Couldn't disconnect from the voice channel.")
        return
    await reply(ctx, "Disconnected.")


@command("audiotest", "Check Lavalink and voice connection status")
async def audiotest(ctx: commands.Context[ManMusic]):
    await ctx.defer()
    player = await ensure_voice(ctx)
    if not player:
        return

    vc = player.vc
    if not vc or not vc.connected:
        await reply(ctx, "Voice connection is not active.")
        return
    if not bot.lavalink_ready:
        await reply(ctx, "The Lavalink node is not ready yet.")
        return
    if player.current or player.queue or vc.playing or vc.paused:
        await reply(
            ctx,
            "Stop playback and clear the queue before running the connection check.",
        )
        return

    await reply(
        ctx,
        "Lavalink and Discord voice are connected. Use `/play` to verify audio output.",
    )

# --------------------------------------------------------------------------
# 24/7 reconnection
# --------------------------------------------------------------------------
@bot.event
async def on_voice_state_update(
    member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
):
    if bot.user is not None and member.id == bot.user.id:
        if before.channel is None or after.channel is not None:
            return
        player = bot.players.get(member.guild.id)
        if player is None:
            return
        if player.leaving:
            player.leaving = False
            return
        if not player.stay_247:
            player.target_channel_id = None
            await player.stop()
            return

        target_channel_id = player.target_channel_id or before.channel.id
        player.target_channel_id = target_channel_id
        player.reconnecting = True
        async with player.reconnect_lock:
            await asyncio.sleep(3)
            for attempt in range(1, 6):
                if not player.stay_247 or player.leaving:
                    player.reconnecting = False
                    return
                channel = member.guild.get_channel(target_channel_id)
                if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                    log.error("24/7 target voice channel %s is unavailable", target_channel_id)
                    player.reconnecting = False
                    await player.say("Couldn't find the saved voice channel; reconnect manually.")
                    return
                try:
                    async with player.voice_lock:
                        vc = player.vc
                        if vc is not None and vc.connected:
                            player.reconnecting = False
                            return
                        if vc is not None:
                            await vc.disconnect()
                        await channel.connect(cls=wavelink.Player, self_deaf=True)
                    if player.current is not None:
                        async with player.lock:
                            if player.current is not None:
                                player.queue.appendleft(player.current)
                                player.current = None
                    player.reconnecting = False
                    await player.play_next()
                    log.info("Reconnected to %s in guild %s", channel.name, member.guild.id)
                    return
                except Exception:
                    log.exception(
                        "24/7 reconnect attempt %s/5 failed in guild %s",
                        attempt,
                        member.guild.id,
                    )
                    if attempt < 5:
                        await asyncio.sleep(min(attempt * 2, 10))
            player.reconnecting = False
            await player.say(
                "Couldn't reconnect to voice after 5 attempts; check the application log."
            )
        return

    if member.bot or before.channel is None or before.channel == after.channel:
        return
    player = bot.players.get(member.guild.id)
    if player is None or player.stay_247:
        return
    vc = player.vc
    if vc is None or not vc.connected or vc.channel != before.channel:
        return
    if any(not voice_member.bot for voice_member in before.channel.members):
        return

    player.leaving = True
    player.target_channel_id = None
    await player.stop()
    async with player.voice_lock:
        vc = player.vc
        if player.stay_247:
            player.leaving = False
            return
        if vc is None or not vc.connected or vc.channel != before.channel:
            return
        await vc.disconnect()


def main() -> None:
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise SystemExit("DISCORD_TOKEN is missing. Add it to the .env file.")
    bot.run(token, log_handler=None)


if __name__ == "__main__":
    main()
