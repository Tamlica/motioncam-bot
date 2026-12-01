#!/data/data/com.termux/files/usr/bin/sh
# Put in ~/.termux/boot/ (needs the Termux:Boot app) and chmod +x
termux-wake-lock
sleep 30   # give Wi-Fi and IP Webcam time to come up after boot
while true; do
  python "$HOME/motion_bot.py" >> "$HOME/motionbot.out" 2>&1
  sleep 10   # restart if it crashes
done
