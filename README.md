# motioncam-bot

Turns an old Android phone into a motion camera that sends alerts to Telegram.
[IP Webcam](https://play.google.com/store/apps/details?id=com.pas.webcam) detects motion, and `motion_bot.py` (running in Termux on the same phone) sends you a burst of snapshots on Telegram.

## Features

- Sends snapshots to Telegram when motion is detected while armed, with a cooldown between alerts
- Telegram commands, accepted only from your chat ID: `/snap` `/clip [sec]` `/live` `/arm` `/disarm` `/status` `/help`
- Tells you when the camera stops responding and when it comes back
- Warns when the battery gets too hot or stays charged too high
- `/clip` records a short MP4. It copies the RTSP stream when it can and re-encodes the MJPEG stream otherwise.
- `/live` sends live-stream links that work over Tailscale

## Setup (on the phone)

1. Install **IP Webcam**, turn on its motion detection, and start the server.
2. Install **Termux** (and **Termux:Boot** if you want the bot to start at boot), then run:
   ```sh
   pkg install python ffmpeg
   pip install requests
   ```
3. Create a bot with [@BotFather](https://t.me/BotFather) and copy its token.
4. Configure:
   ```sh
   cp motionbot.env.example ~/.motionbot.env
   chmod 600 ~/.motionbot.env
   # set TG_BOT_TOKEN and TG_CHAT_ID (the file explains how to find the chat ID)
   ```
5. Run it:
   ```sh
   cp motion_bot.py ~/
   python ~/motion_bot.py
   ```

### Start on boot

```sh
mkdir -p ~/.termux/boot
cp start-motionbot.sh ~/.termux/boot/
chmod +x ~/.termux/boot/start-motionbot.sh
```

The script takes a wake lock, waits 30 seconds for Wi-Fi and IP Webcam to come up, and restarts the bot if it crashes.

## Configuration

All settings live in `~/.motionbot.env`. Set `MOTIONBOT_ENV` to use a different path. `motionbot.env.example` lists the main options.
Heat and charge thresholds have defaults and can be overridden: `HEAT_WARN_C` (43), `HEAT_CRIT_C` (46), `HEAT_CLEAR_C` (40), `HEAT_CHECK_SEC` (60), `HEAT_REMIND_MIN` (30), `CHARGE_WARN_PCT` (90, set to 0 to turn off).

## Files the bot writes

| Path | What |
|------|------|
| `~/motionbot.log` | Log file, rotated automatically |
| `~/motionbot.out` | stdout/stderr when started by the boot script |
| `~/.motionbot.state.json` | Armed state and alert counters, kept across restarts |
