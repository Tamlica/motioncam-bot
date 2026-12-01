#!/usr/bin/env python3
"""
IP Webcam motion -> Telegram alert bot (runs in Termux on the same phone).

- Polls IP Webcam's motion sensor (/sensors.json?sense=motion_active)
- On motion (armed + cooldown passed): grabs a burst of snapshots, sends to Telegram
- Telegram commands: /snap /arm /disarm /status /help (only from your chat id)
- Alerts you if the camera stream goes down / comes back
- /live: links to the live stream (browser / MJPEG / RTSP) via your Tailscale address
- /clip [sec]: records a short video (needs `pkg install ffmpeg`) and sends it
- Optional short clip after each motion alert (MOTION_CLIP_SEC)
- Config: ~/.motionbot.env (see motionbot.env.example)
"""
import json
import logging
import os
import subprocess
import sys
import threading
import time
from urllib.parse import quote, urlsplit
from logging.handlers import RotatingFileHandler
from pathlib import Path

import requests

# ---------------------------------------------------------------- config
ENV_FILE = Path(os.environ.get("MOTIONBOT_ENV", Path.home() / ".motionbot.env"))
STATE_FILE = Path.home() / ".motionbot.state.json"
LOG_FILE = Path.home() / "motionbot.log"


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env(ENV_FILE)


def cfg(name, default=None, cast=str):
    v = os.environ.get(name, default)
    if v is None or v == "":
        sys.exit(f"Missing required config: {name} (set it in {ENV_FILE})")
    return cast(v)


BOT_TOKEN = cfg("TG_BOT_TOKEN")
CHAT_ID = cfg("TG_CHAT_ID", cast=int)
CAM_URL = cfg("CAM_URL", "http://127.0.0.1:8080").rstrip("/")
CAM_USER = os.environ.get("CAM_USER") or None
CAM_PASS = os.environ.get("CAM_PASS") or None
POLL_INTERVAL = cfg("POLL_INTERVAL", "1.0", float)      # seconds between motion checks
COOLDOWN = cfg("COOLDOWN_SEC", "30", float)             # min seconds between alerts
BURST_FRAMES = cfg("BURST_FRAMES", "3", int)            # snapshots per alert (1-10)
BURST_GAP = cfg("BURST_GAP_SEC", "0.8", float)          # seconds between burst frames
DOWN_AFTER = cfg("CAM_DOWN_AFTER_SEC", "60", float)     # unreachable this long => alert
LIVE_HOST = os.environ.get("LIVE_HOST", "").strip()     # Tailscale IP / MagicDNS name
RTSP_PATH = cfg("CAM_RTSP_PATH", "/h264_ulaw.sdp")      # IP Webcam RTSP endpoint
CLIP_DEFAULT = cfg("CLIP_DEFAULT_SEC", "10", int)
CLIP_MAX = cfg("CLIP_MAX_SEC", "30", int)               # keep short: heat + 50MB bot limit
MOTION_CLIP = cfg("MOTION_CLIP_SEC", "0", int)          # >0: also send a clip after alerts
HEAT_WARN = cfg("HEAT_WARN_C", "43", float)             # battery °C: first warning
HEAT_CRIT = cfg("HEAT_CRIT_C", "46", float)             # battery °C: act now
HEAT_CLEAR = cfg("HEAT_CLEAR_C", "40", float)           # back below this = "cooled" message
HEAT_CHECK = cfg("HEAT_CHECK_SEC", "60", float)         # how often to check
HEAT_REMIND = cfg("HEAT_REMIND_MIN", "30", float) * 60  # repeat while still hot
CHARGE_WARN = cfg("CHARGE_WARN_PCT", "90", int)         # warn if charge >= this (0 = off)

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

# ---------------------------------------------------------------- logging
log = logging.getLogger("motionbot")
log.setLevel(logging.INFO)
_fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
_fh = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3)
_fh.setFormatter(_fmt)
_sh = logging.StreamHandler()
_sh.setFormatter(_fmt)
log.addHandler(_fh)
log.addHandler(_sh)

# ---------------------------------------------------------------- state
_lock = threading.Lock()
state = {"armed": True, "last_alert": 0.0, "last_motion": 0.0, "alerts_sent": 0}
START_TIME = time.time()


def load_state():
    try:
        saved = json.loads(STATE_FILE.read_text())
        state["armed"] = bool(saved.get("armed", True))
    except Exception:
        pass


def save_state():
    try:
        STATE_FILE.write_text(json.dumps({"armed": state["armed"]}))
    except Exception as e:
        log.warning("could not save state: %s", e)


# ---------------------------------------------------------------- camera
cam = requests.Session()
if CAM_USER and CAM_PASS:
    cam.auth = (CAM_USER, CAM_PASS)


def motion_active() -> bool:
    """True if IP Webcam currently reports motion."""
    r = cam.get(f"{CAM_URL}/sensors.json", params={"sense": "motion_active"}, timeout=5)
    r.raise_for_status()
    data = (r.json().get("motion_active") or {}).get("data") or []
    if not data:
        return False
    val = data[-1][1]                    # last sample: [timestamp, [value]]
    if isinstance(val, list):
        val = val[0] if val else 0
    return float(val) > 0


def snapshot() -> bytes:
    r = cam.get(f"{CAM_URL}/shot.jpg", timeout=10)
    r.raise_for_status()
    return r.content


def cam_url_with_auth(scheme: str, path: str) -> str:
    """Build a camera URL for ffmpeg, embedding the login if one is set."""
    parts = urlsplit(CAM_URL)
    auth = f"{quote(CAM_USER, safe='')}:{quote(CAM_PASS, safe='')}@" if CAM_USER and CAM_PASS else ""
    return f"{scheme}://{auth}{parts.netloc}{path}"


CLIP_DIR = Path.home() / ".motionbot_tmp"
_clip_lock = threading.Lock()


def record_clip(seconds: int):
    """Record a clip. Tries RTSP stream copy first (no re-encode = cool phone),
    falls back to re-encoding the MJPEG stream. Returns mp4 bytes or None."""
    seconds = max(1, min(seconds, CLIP_MAX))
    CLIP_DIR.mkdir(exist_ok=True)
    out = CLIP_DIR / "clip.mp4"
    attempts = [
        ["ffmpeg", "-y", "-loglevel", "error", "-rtsp_transport", "tcp",
         "-i", cam_url_with_auth("rtsp", RTSP_PATH),
         "-t", str(seconds), "-an", "-c:v", "copy", "-movflags", "+faststart", str(out)],
        ["ffmpeg", "-y", "-loglevel", "error",
         "-i", cam_url_with_auth("http", "/video"),
         "-t", str(seconds), "-an", "-vf", "scale=-2:720", "-r", "15",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p",
         "-movflags", "+faststart", str(out)],
    ]
    with _clip_lock:
        for cmd in attempts:
            out.unlink(missing_ok=True)
            try:
                p = subprocess.run(cmd, capture_output=True, text=True, timeout=seconds + 40)
                if out.exists() and out.stat().st_size > 10_000:
                    data = out.read_bytes()
                    out.unlink(missing_ok=True)
                    return data
                log.warning("clip attempt failed (rc=%s): %s", p.returncode, p.stderr.strip()[-300:])
            except FileNotFoundError:
                log.error("ffmpeg not found – run: pkg install ffmpeg")
                return None
            except subprocess.TimeoutExpired:
                log.warning("clip attempt timed out")
    return None


def live_links() -> str:
    if not LIVE_HOST:
        return ("Set LIVE_HOST in ~/.motionbot.env to the phone's Tailscale IP "
                "or MagicDNS name, then restart the bot.")
    port = urlsplit(CAM_URL).port or 8080
    base = f"{LIVE_HOST}:{port}"
    return (
        "📺 Live view (your viewing device must be on Tailscale):\n"
        f"Browser: http://{base}/\n"
        f"MJPEG (any browser/app): http://{base}/video\n"
        f"RTSP (VLC): rtsp://{base}{RTSP_PATH}"
    )


# ---------------------------------------------------------------- telegram
tg = requests.Session()


def tg_call(method, data=None, files=None, timeout=30):
    for attempt in range(3):
        try:
            r = tg.post(f"{TG_API}/{method}", data=data, files=files, timeout=timeout)
            body = r.json()
            if body.get("ok"):
                return body.get("result")
            log.warning("telegram %s error: %s", method, body)
            if r.status_code == 429:  # rate limited
                time.sleep(body.get("parameters", {}).get("retry_after", 5))
                continue
            return None
        except requests.RequestException as e:
            log.warning("telegram %s failed (try %d): %s", method, attempt + 1, e)
            time.sleep(2 * (attempt + 1))
    return None


def send_text(text):
    tg_call("sendMessage", data={"chat_id": CHAT_ID, "text": text})


def send_photos(images, caption):
    if not images:
        send_text(caption + "\n(snapshot failed)")
        return
    if len(images) == 1:
        tg_call("sendPhoto", data={"chat_id": CHAT_ID, "caption": caption},
                files={"photo": ("shot.jpg", images[0], "image/jpeg")}, timeout=60)
        return
    media, files = [], {}
    for i, img in enumerate(images[:10]):
        key = f"p{i}"
        files[key] = (f"{key}.jpg", img, "image/jpeg")
        item = {"type": "photo", "media": f"attach://{key}"}
        if i == 0:
            item["caption"] = caption
        media.append(item)
    tg_call("sendMediaGroup", data={"chat_id": CHAT_ID, "media": json.dumps(media)},
            files=files, timeout=90)


def send_clip(seconds, caption):
    data = record_clip(seconds)
    if data is None:
        send_text("🎞️ Clip failed – check ~/motionbot.log (is ffmpeg installed?)")
        return
    tg_call("sendVideo",
            data={"chat_id": CHAT_ID, "caption": caption, "supports_streaming": "true"},
            files={"video": ("clip.mp4", data, "video/mp4")}, timeout=180)


def grab_burst(n):
    images = []
    for i in range(max(1, n)):
        try:
            images.append(snapshot())
        except requests.RequestException as e:
            log.warning("snapshot failed: %s", e)
        if i < n - 1:
            time.sleep(BURST_GAP)
    return images


# ---------------------------------------------------------------- device health
def read_int(path):
    try:
        return int(Path(path).read_text().strip())
    except Exception:
        return None


def run_cmd(args, timeout=8):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.stdout if p.returncode == 0 and p.stdout.strip() else None
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None


_bat_skip = set()  # battery sources that failed once – don't retry them every minute
_STATUS_CODES = {"1": "Unknown", "2": "Charging", "3": "Discharging", "4": "Not charging", "5": "Full"}


def battery_info():
    """Battery % / temp / status. Tries sysfs, then Termux:API, then root dumpsys.
    Missing values are None."""
    info = {"pct": None, "temp_c": None, "status": None, "source": None}
    base = Path("/sys/class/power_supply/battery")
    t = read_int(base / "temp")  # tenths of °C
    if t is not None:
        info["temp_c"] = t / 10
    try:
        info["status"] = (base / "status").read_text().strip()
    except Exception:
        pass
    pct = read_int(base / "capacity")
    if pct is not None:
        info.update(pct=pct, source="sysfs")
        return info

    # 2) Termux:API (needs the Termux:API app + `pkg install termux-api`)
    if "termux-api" not in _bat_skip:
        out = run_cmd(["termux-battery-status"], timeout=8)
        try:
            j = json.loads(out) if out else {}
        except ValueError:
            j = {}
        if j.get("percentage") is not None:
            info["pct"] = int(j["percentage"])
            if info["temp_c"] is None and j.get("temperature") is not None:
                info["temp_c"] = float(j["temperature"])
            info["status"] = info["status"] or (j.get("status") or "").title() or None
            info["source"] = "termux-api"
            return info
        _bat_skip.add("termux-api")

    # 3) root: dumpsys battery
    if "dumpsys" not in _bat_skip:
        out = run_cmd(["su", "-c", "dumpsys battery"], timeout=8)
        vals = {}
        for line in (out or "").splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                vals[k.strip()] = v.strip()
        if vals.get("level", "").isdigit():
            info["pct"] = int(vals["level"])
            temp = vals.get("temperature", "")
            if info["temp_c"] is None and temp.lstrip("-").isdigit():
                info["temp_c"] = int(temp) / 10
            info["status"] = info["status"] or _STATUS_CODES.get(vals.get("status"))
            info["source"] = "dumpsys"
            return info
        _bat_skip.add("dumpsys")
    return info


def cpu_max_temp():
    cpu_max = None
    for z in Path("/sys/class/thermal").glob("thermal_zone*/temp"):
        t = read_int(z)
        if t is None:
            continue
        c = t / 1000 if t > 1000 else t
        if 0 < c < 150:
            cpu_max = c if cpu_max is None else max(cpu_max, c)
    return cpu_max


def temp_label(t):
    if t is None:
        return ""
    if t >= HEAT_CRIT:
        return " 🔥 too hot"
    if t >= HEAT_WARN:
        return " 🌡️ warm"
    return " ✅"


def device_health():
    b = battery_info()
    cpu = cpu_max_temp()
    parts = []
    if b["pct"] is not None:
        parts.append(f"Battery: {b['pct']}% ({b['status'] or '?'})")
    else:
        parts.append("Battery %: unavailable – install the Termux:API app + `pkg install termux-api`")
    if b["temp_c"] is not None:
        parts.append(f"Battery temp: {b['temp_c']:.1f}°C{temp_label(b['temp_c'])}")
    if cpu is not None:
        parts.append(f"Hottest thermal zone: {cpu:.1f}°C")
    parts.append(f"Heat alerts: warn {HEAT_WARN:g}°C, critical {HEAT_CRIT:g}°C")
    return "\n".join(parts)


def heat_loop():
    """Telegram warnings when the battery runs hot, or charges past the cap."""
    level = 0            # 0 ok, 1 warm, 2 critical
    last_sent = 0.0
    last_charge_warn = 0.0
    while True:
        try:
            b = battery_info()
            t, now = b["temp_c"], time.time()
            if t is not None:
                if t >= HEAT_CRIT:
                    new = 2
                elif t >= HEAT_WARN:
                    new = 1
                elif t <= HEAT_CLEAR:
                    new = 0
                else:
                    new = min(level, 1)  # between clear and warn: hold, never escalate
                cpu = cpu_max_temp()
                cpu_txt = f", CPU {cpu:.0f}°C" if cpu is not None else ""
                if new > level:
                    if new == 2:
                        send_text(f"🔥 Battery {t:.1f}°C{cpu_txt} – over {HEAT_CRIT:g}°C.\n"
                                  "Cut the load now: drop IP Webcam to 720p/10fps, MOTION_CLIP_SEC=0, "
                                  "add a fan, check the charge cap.")
                    else:
                        send_text(f"🌡️ Battery {t:.1f}°C{cpu_txt} – above {HEAT_WARN:g}°C.\n"
                                  "Check airflow behind the phone and the charge level.")
                    last_sent = now
                    log.warning("heat level %d at %.1f°C", new, t)
                elif new == 0 and level > 0:
                    send_text(f"✅ Battery cooled to {t:.1f}°C")
                    log.info("heat cleared at %.1f°C", t)
                elif new > 0 and now - last_sent >= HEAT_REMIND:
                    send_text(f"{'🔥' if new == 2 else '🌡️'} Still hot: battery {t:.1f}°C{cpu_txt}")
                    last_sent = now
                level = new

            if (CHARGE_WARN > 0 and b["pct"] is not None and b["pct"] >= CHARGE_WARN
                    and now - last_charge_warn >= 12 * 3600):
                send_text(f"🔋 Battery at {b['pct']}% ({b['status'] or '?'}) – the charge cap "
                          "doesn't seem to be working. Check ACC/AccA (`acc -i`).")
                last_charge_warn = now
        except Exception as e:
            log.exception("heat check failed: %s", e)
        time.sleep(HEAT_CHECK)


def fmt_ago(ts):
    if not ts:
        return "never"
    s = int(time.time() - ts)
    if s < 60:
        return f"{s}s ago"
    if s < 3600:
        return f"{s // 60}m ago"
    return f"{s // 3600}h {(s % 3600) // 60}m ago"


# ---------------------------------------------------------------- commands
HELP = ("/snap – send a snapshot now\n"
        "/live – links to the live stream\n"
        f"/clip [sec] – record a video (default {CLIP_DEFAULT}s, max {CLIP_MAX}s)\n"
        "/arm – enable motion alerts\n"
        "/disarm – pause motion alerts\n"
        "/status – armed state, last motion, battery & temps")


def handle_command(text):
    args = text.strip().split()
    cmd = args[0].split("@")[0].lower()
    if cmd == "/snap":
        send_photos(grab_burst(1), "📸 Manual snapshot")
    elif cmd == "/live":
        send_text(live_links())
    elif cmd == "/clip":
        try:
            secs = int(args[1]) if len(args) > 1 else CLIP_DEFAULT
        except ValueError:
            secs = CLIP_DEFAULT
        secs = max(1, min(secs, CLIP_MAX))
        if _clip_lock.locked():
            send_text("⏳ Already recording a clip, try again shortly")
            return
        send_text(f"🎬 Recording {secs}s…")
        # record in the background so other commands stay responsive
        threading.Thread(target=send_clip, args=(secs, f"🎞️ {secs}s clip"), daemon=True).start()
    elif cmd == "/arm":
        with _lock:
            state["armed"] = True
            save_state()
        send_text("🟢 Armed – motion alerts ON")
    elif cmd == "/disarm":
        with _lock:
            state["armed"] = False
            save_state()
        send_text("⚪ Disarmed – motion alerts OFF")
    elif cmd == "/status":
        with _lock:
            s = dict(state)
        up = int(time.time() - START_TIME)
        send_text(
            f"{'🟢 Armed' if s['armed'] else '⚪ Disarmed'}\n"
            f"Last motion: {fmt_ago(s['last_motion'])}\n"
            f"Alerts sent: {s['alerts_sent']}\n"
            f"Uptime: {up // 3600}h {(up % 3600) // 60}m\n"
            f"{device_health()}"
        )
    elif cmd in ("/help", "/start"):
        send_text(HELP)


def command_loop():
    offset = None
    # skip commands that piled up while the bot was offline
    old = tg_call("getUpdates", data={"timeout": 0, "offset": -1})
    if old:
        offset = old[-1]["update_id"] + 1
    while True:
        params = {"timeout": 50, "allowed_updates": json.dumps(["message"])}
        if offset is not None:
            params["offset"] = offset
        updates = tg_call("getUpdates", data=params, timeout=60) or []
        for u in updates:
            offset = u["update_id"] + 1
            msg = u.get("message") or {}
            if (msg.get("chat") or {}).get("id") != CHAT_ID:
                continue  # ignore everyone else
            text = msg.get("text") or ""
            if text.startswith("/"):
                try:
                    handle_command(text)
                except Exception as e:
                    log.exception("command failed: %s", e)
        if not updates:
            time.sleep(1)


# ---------------------------------------------------------------- main loop
def motion_loop():
    first_fail = None
    down_notified = False
    while True:
        try:
            moving = motion_active()
            if down_notified:
                send_text("✅ Camera back online")
                log.info("camera back online")
            first_fail, down_notified = None, False

            now = time.time()
            if moving:
                with _lock:
                    state["last_motion"] = now
                    should_alert = state["armed"] and now - state["last_alert"] >= COOLDOWN
                    if should_alert:
                        state["last_alert"] = now
                if should_alert:
                    log.info("motion detected -> alert")
                    images = grab_burst(BURST_FRAMES)
                    send_photos(images, f"🚨 Motion at {time.strftime('%H:%M:%S')}")
                    with _lock:
                        state["alerts_sent"] += 1
                    if MOTION_CLIP > 0 and not _clip_lock.locked():
                        threading.Thread(target=send_clip,
                                         args=(MOTION_CLIP, "🎞️ Motion clip"),
                                         daemon=True).start()
        except (requests.RequestException, ValueError) as e:
            now = time.time()
            if first_fail is None:
                first_fail = now
                log.warning("camera unreachable: %s", e)
            if not down_notified and now - first_fail >= DOWN_AFTER:
                send_text(f"⚠️ Camera unreachable for {int(DOWN_AFTER)}s – is IP Webcam running?")
                down_notified = True
        time.sleep(POLL_INTERVAL)


def main():
    load_state()
    log.info("starting; camera=%s armed=%s", CAM_URL, state["armed"])
    threading.Thread(target=command_loop, daemon=True).start()
    threading.Thread(target=heat_loop, daemon=True).start()
    send_text(f"🤖 Motion bot started ({'armed' if state['armed'] else 'disarmed'})\n{HELP}")
    motion_loop()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("stopped")
