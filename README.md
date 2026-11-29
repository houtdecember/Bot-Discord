# DCMusic guide

ManMusic is a Discord music bot that uses Wavelink to send playback requests to a public Lavalink v4 node. It keeps a separate queue for each server and supports slash commands and `!` prefix commands.

## Requirements

- Python 3.10 or newer
- A Discord application and bot account
- Internet access to Discord and the configured public Lavalink node

The bot does not need local FFmpeg for playback.

## Discord setup

1. Create a Discord application in the [Discord Developer Portal](https://discord.com/developers/applications), add a bot, and copy its token.
2. Under **Bot → Privileged Gateway Intents**, enable **Message Content Intent**. This is required for commands such as `!play` and `!stop`.
3. Invite the bot to your server with the `bot` and `applications.commands` scopes. Grant it permission to send messages and to view, connect to, and speak in the intended voice channels.

## Install and configure

From PowerShell in the project directory:

```powershell
Copy-Item .\_.env.example .\.env
notepad .\.env
py -m pip install -r .\requirements.txt
```

In `.env`, replace the example value with your bot token:

```dotenv
DISCORD_TOKEN=your-discord-bot-token
```

Keep the token private. Do not commit `.env` or share its contents.

## Start the bot

```powershell
py .\main.py
```

On startup, ManMusic connects to the Lavalink v4 node configured in `main.py` and syncs its slash commands. The node address and password are currently configured in the source; no local Lavalink server is required. Because this is a public node, its availability and supported sources can change independently of the bot.

## Commands

All commands below are available as slash commands (for example, `/play`) and with the `!` prefix (for example, `!play`).

| Command | What it does |
| --- | --- |
| `/join` | Join your current voice channel. |
| `/play <query>` | Play a YouTube or SoundCloud URL, or search YouTube for a song. |
| `/playlist` | Add the entries in `playlist.txt` to the server's queue. |
| `/pause` | Pause the current track. |
| `/resume` | Resume a paused track. |
| `/skip` | Skip the current track. |
| `/stop` | Stop playback and clear the queue. |
| `/queue` | Show the current and upcoming tracks. |
| `/loop` | Toggle repeating the current track. |
| `/247` | Toggle 24/7 standby mode. The bot must already be in a voice channel to enable it. |
| `/leave` | Stop playback and disconnect from voice. |
| `/audiotest` | Check Lavalink and Discord voice connection status. It does not play a test tone. |

Use the command name after `!` for the prefix form, such as `!stop` or `!247`. Prefix commands are server-only.

## Playlist file

Edit `playlist.txt` with one YouTube URL or search query per line. Blank lines and lines beginning with `#` are ignored. `/playlist` queues one matching track for each remaining line.

## 24/7 standby

Join a voice channel with `/join`, then run `/247` (or `!247`) to enable standby. While enabled, the bot stays in voice when the queue is empty and when people leave the channel. If it is unexpectedly disconnected, it waits briefly, reconnects to its saved channel, and resumes the active track when possible.

Run `/247` again to disable standby. `/leave` and `/stop` also disable standby so the bot will not automatically rejoin after an intentional stop or disconnect. With standby off, the bot disconnects when the queue finishes or the voice channel becomes empty.

## Troubleshooting

- **Slash commands are missing:** Confirm the bot was invited with the `applications.commands` scope, then restart it so the command tree syncs. Discord may take a short time to display newly synced global commands.
- **`!` commands do not respond:** Enable Message Content Intent in the Developer Portal, restart the bot, and make sure the command starts with `!` (for example, `!stop`).
- **Voice connection fails:** Check the bot's View Channel, Connect, and Speak permissions in that voice channel. Review the terminal output for the specific connection error.
- **A track cannot be found or played:** Check that the Lavalink node logged that it is ready. The configured public node may be temporarily unavailable or may not support that source or URL.
- **`/audiotest` reports a connection but no sound is heard:** The command only checks connection status. Use `/play` or `!play` to test actual audio playback.
