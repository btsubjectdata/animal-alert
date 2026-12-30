#!/bin/bash
# Animal Alert installer for a stand-alone Ubuntu mini PC (22.04 or newer).
# Usage:  git clone <this repo> ~/animal-alert && sudo bash ~/animal-alert/install.sh
# Safe to run again: it updates the code and keeps your settings. Starts in DRY RUN (nothing is sent to a
# phone) until /opt/bird-alert/bird-alert.env has the keys and DRY_RUN is set to 0.
set -euo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
D=/opt/bird-alert; U=birdalert; QUICK=0; [ "${1:-}" = "--quick" ] && QUICK=1
say() { echo; echo "== $*"; }
[ "$(id -u)" = 0 ] || { echo "Run with sudo."; exit 1; }

if [ $QUICK = 0 ]; then
  say "Packages"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq git python3-venv python3-pip ffmpeg libgl1 libglib2.0-0 >/dev/null   # libgl1+glib: OpenCV (pulled in by ultralytics) needs them even headless
fi

say "User and folders in $D"
id $U >/dev/null 2>&1 || useradd --system --home-dir $D --shell /usr/sbin/nologin $U
install -d -m 755 -o $U -g $U $D $D/hits $D/logs $D/models
install -d -m 755 $D/app
install -m 644 "$SRC/bird_alert.py" "$SRC/requirements.txt" $D/app/
echo "$SRC" > $D/source-path

say "Python environment (CPU-only PyTorch; about 1 GB and a few minutes the first time)"
[ -x $D/venv/bin/python ] || sudo -u $U python3 -m venv $D/venv
if [ $QUICK = 0 ] || ! cmp -s "$SRC/requirements.txt" $D/venv/requirements.installed 2>/dev/null; then
  sudo -u $U $D/venv/bin/pip install -q --upgrade pip
  sudo -u $U $D/venv/bin/pip install -q --extra-index-url https://download.pytorch.org/whl/cpu -r $D/app/requirements.txt
  sudo -u $U cp $D/app/requirements.txt $D/venv/requirements.installed
fi

say "Settings"
if [ ! -f $D/bird-alert.env ]; then
  install -m 600 -o $U -g $U "$SRC/bird-alert.env.example" $D/bird-alert.env
  echo "Created $D/bird-alert.env - fill it in with: sudo bird edit"
else
  echo "$D/bird-alert.env already exists; left alone."
fi

if [ $QUICK = 0 ]; then
  say "Model download + self-test (one time, cached in $D/models)"
  sudo -u $U env HOME=$D TORCH_HOME=$D/models YOLO_CONFIG_DIR=$D/models $D/venv/bin/python - <<'PY' || echo "Model self-test failed; the service will retry when it starts."
import sys, numpy as np
sys.path.insert(0, "/opt/bird-alert/app")
import bird_alert as b
b.load_cfg(); d = b.Detector(b.CFG["DET_MODEL"], b.i("DET_IMGSZ")); d.load()
print(f"MegaDetector ready (blank frame -> {len(d.animals(np.zeros((720, 1280, 3), dtype=np.uint8)))} animals)")
PY
fi

say "Service, helper command and log rotation"
install -m 644 "$SRC/bird-alert.service" /etc/systemd/system/bird-alert.service
install -m 644 "$SRC/bird-alert@.service" /etc/systemd/system/bird-alert@.service
install -d -m 750 -o $U -g $U $D/cameras
install -m 755 "$SRC/bird" /usr/local/sbin/bird
cat > /etc/logrotate.d/bird-alert <<LR
$D/logs/*.log {
  weekly
  rotate 8
  compress
  missingok
  notifempty
  copytruncate
}
LR
systemctl daemon-reload
systemctl enable -q bird-alert
systemctl restart bird-alert
for c in $(ls $D/cameras 2>/dev/null | sed -n 's/\.env$//p'); do systemctl restart "bird-alert@$c"; done   # extra cameras
sleep 8; systemctl is-active bird-alert && tail -5 $D/logs/bird-alert.log || true

[ $QUICK = 1 ] && { echo; echo "Updated and restarted."; exit 0; }
cat <<EOT

Installed. Next:
  1. sudo bird edit              (camera SOURCE_URL, Pushover token + user keys, Anthropic API key)
  2. sudo bird snapshot          (checks the camera; saves $D/snapshot.jpg with the watch area outlined)
  3. sudo bird test              (sends a test notification)
  4. set DRY_RUN="0" with 'sudo bird edit' when you are happy
  5. sudo bash $SRC/remote-access.sh   (remote access from home, if not done yet)
EOT
