#!/bin/sh
# user-level install: systemd user unit + login autostart; prints the one root step
set -e
d=$(cd "$(dirname "$0")" && pwd)
mkdir -p ~/.config/systemd/user ~/.config/autostart
perl -pe "s|\@DIR\@|$d|g" "$d/usbdisplay-tray.service" > ~/.config/systemd/user/usbdisplay-tray.service
perl -pe "s|\@DIR\@|$d|g" "$d/usbdisplay-tray.desktop" > ~/.config/autostart/usbdisplay-tray.desktop
systemctl --user daemon-reload
echo "user unit + autostart installed. As root, once:"
echo "  cp $d/99-usbdisplay.rules /etc/udev/rules.d/ && udevadm control --reload && replug the dongle"
