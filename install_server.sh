#!/usr/bin/env bash
# Installs the Nifty bot with Kotak Neo execution on an Ubuntu 22.04/24.04 server with a static IP.
# Run as root from the repository folder:  sudo bash install_server.sh
# Safe to run again after an update: your saved settings and trade history are kept.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run with: sudo bash install_server.sh"; exit 1; }
SRC="$(cd "$(dirname "$0")" && pwd)"
APP=/opt/nifty-bot; DATA=/var/lib/nifty-bot; CONF=/etc/nifty-bot.env

APT=(apt-get -o DPkg::Lock::Timeout=600 -qq)          # a new server may still be updating itself
"${APT[@]}" update
"${APT[@]}" install -y python3 python3-venv ca-certificates >/dev/null
python3 -c 'import sys; sys.exit(sys.version_info < (3,10))' || { echo "Python 3.10+ needed. Use Ubuntu 22.04 or 24.04."; exit 1; }
id niftybot >/dev/null 2>&1 || useradd --system --home "$DATA" --shell /usr/sbin/nologin niftybot
mkdir -p "$APP/tests" "$DATA/state" "$DATA/secrets"
cp "$SRC"/{nifty_options_bot,s3_algo,kotak_live,move_tracker,order_short,uc_long}.py "$APP/"
cp "$SRC"/tests/test_{bot,s3_algo,kotak_live,move_tracker,order_short,uc_long}.py "$APP/tests/"
if [ "$(awk '/MemTotal/{print $2}' /proc/meminfo)" -lt 1500000 ] && [ ! -f /swapfile ]; then
  fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap -q /swapfile && swapon /swapfile && echo "/swapfile none swap sw 0 0" >> /etc/fstab || true
fi
[ -d "$APP/venv" ] || python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" -q install --upgrade requests tzdata pyotp curl_cffi 'kotakneoapi==3.0.13'   # tested with real orders; 3.0.15 changed its internals

if [ "${1:-}" = --prepare ]; then echo "PREPARED. Now run: sudo bash install_server.sh"; exit 0; fi

if [ ! -f "$CONF" ]; then
  echo; echo "Enter your details. Hidden ones do not show while you paste. They stay only on this server."
  ask()  { read -rp  "$1: " V; printf "%s='%s'\n" "$2" "$V" >> "$TMP"; }
  hide() { read -rsp "$1: " V; echo; printf "%s='%s'\n" "$2" "$V" >> "$TMP"; }
  TMP="$(mktemp)"; chmod 600 "$TMP"
  hide "Upstox Analytics token" UPSTOX_ACCESS_TOKEN
  hide "Telegram bot token" TELEGRAM_BOT_TOKEN
  ask  "Telegram chat ID for alerts" TELEGRAM_CHAT_ID
  ask  "Your own Telegram user ID (same as above if alerts go to your private chat)" TELEGRAM_CONTROL_ID
  hide "Kotak Trade API token (consumer key)" KOTAK_CONSUMER_KEY
  ask  "Kotak mobile number, like +919876543210" KOTAK_MOBILE
  ask  "Kotak client code (UCC)" KOTAK_UCC
  hide "Kotak MPIN" KOTAK_MPIN
  echo; echo "REAL MONEY: type YES to place real NIFTY orders. Press Enter for DRY RUN (no orders)."
  read -rp "Live trading: " V; [ "$V" = YES ] || V=NO
  printf "\n# YES = real orders. Anything else = DRY RUN\nLIVE_TRADING='%s'\n" "$V" >> "$TMP"
  cat >> "$TMP" <<'C'

# ---- Kotak login ----
# Empty = the bot asks for the 6-digit code on Telegram each morning.
# Filled with your TOTP setup key = fully automatic login (less safe: anyone who gets into this server can trade).
KOTAK_TOTP_SECRET=''

# ---- NIFTY trading rules ----
# starting fund in rupees; profit and loss are added to it automatically
KOTAK_FUND='100000'
# money up to this amount: one alert may use all of it. Above it: the share below
KOTAK_FULL_UPTO='80000'
# buy at most this far above the alert price (0.05 = 5%), and keep looking this many seconds
KOTAK_MAX_ABOVE='0.05'
KOTAK_WATCH_SECONDS='10'
# widest bid-ask spread allowed when buying (0.03 = 3%)
KOTAK_MAX_SPREAD='0.03'
# share of the money for a normal alert (0.5 = half)
KOTAK_SINGLE_SHARE='0.5'
# this many same-side alerts together = burst: nearest ATM with all free money
KOTAK_BURST_MIN='4'
# no new trades after this many stop-losses in a day
KOTAK_MAX_STOPS='3'
KOTAK_PRODUCT='NRML'
# brokerage per order in rupees, used only in the profit figures
KOTAK_BROKERAGE='0'

# ---- Do not change ----
KOTAK_ENABLED='true'
RUN_ALL_DAY='true'
GIT_STATE='false'
ENABLE_KRONOS='false'
STATE_DIR='/var/lib/nifty-bot/state'
KOTAK_SESSION_FILE='/var/lib/nifty-bot/secrets/kotak_session.json'
NEO_SCRIP_CACHE_DIR='/var/lib/nifty-bot/scrip_cache'
NEO_LOG_FILE_ENABLED='false'
NEO_LOG_LEVEL='NOLOG'
C
  mv "$TMP" "$CONF"; chown root:root "$CONF"; chmod 600 "$CONF"
  printf '\033[H\033[2J\033[3J'; echo "Details saved on this server only. Screen cleared."
fi

# ---- Order-win gap-up short (order_short.py): added once to an existing settings file ----
if ! grep -q '^ORDER_SHORT_ENABLED=' "$CONF"; then
  cat >> "$CONF" <<'C'

# ---- ORDER-WIN GAP-UP SHORT (intraday stock short, its own fund) ----
# true = the strategy runs (dry run unless ORDER_SHORT_LIVE is YES)
ORDER_SHORT_ENABLED='true'
# YES = real Kotak orders for this strategy. Anything else = DRY RUN (no orders, Telegram reports only)
ORDER_SHORT_LIVE='YES'
# fund and bar for withdrawals, in rupees
ORDER_SHORT_FUND='100000'
# position size = fund x this (split equally when several stocks qualify)
ORDER_SHORT_LEVERAGE='3'
# stop-loss above entry (0.03 = 3%), half booked at this fall (0.01 = 1%)
ORDER_SHORT_STOP='0.03'
ORDER_SHORT_HALF='0.01'
# buy back everything left at this time (Kotak closes MIS around 15:15-15:20)
ORDER_SHORT_EXIT='15:10'
# opening gap allowed, in %
ORDER_SHORT_GAP_MIN='2'
ORDER_SHORT_GAP_MAX='9.5'
# no new trades after this many stop-losses in a row, until you send START
ORDER_SHORT_MAX_CONSEC_STOPS='2'
C
  echo "Order-short settings added to $CONF (dry run). Set ORDER_SHORT_LIVE='YES' there for real orders."
fi
# ---- UC buy (uc_long.py): added once to an existing settings file ----
if ! grep -q '^UC_LONG_ENABLED=' "$CONF"; then
  cat >> "$CONF" <<'C'

# ---- UC BUY (S1 'BUY X for UC' alert before 09:28, intraday long) ----
# true = the strategy runs
UC_LONG_ENABLED='true'
# YES = real Kotak orders. Anything else = DRY RUN (no orders, Telegram reports only)
UC_LONG_LIVE='YES'
# its own fund (bar for withdrawals, same rule as NIFTY); lent to NIFTY after 09:30 on a day without a UC trade
UC_LONG_FUND='100000'
# MIS margin multiple on the fund; if Kotak refuses, the same buy again as CNC with the fund only
UC_LONG_LEVERAGE='3'
# target +5%, stop-loss -3% (an SL order rests at Kotak), pay at most 1% above the alert price
UC_LONG_TARGET='0.05'
UC_LONG_STOP='0.03'
UC_LONG_MAX_ABOVE='0.01'
# only alerts before this time; everything left is sold at UC_LONG_EXIT (intraday only)
UC_LONG_CUTOFF='09:28'
UC_LONG_EXIT='15:10'
C
  echo "UC buy settings added to $CONF (LIVE). Set UC_LONG_LIVE='NO' there for a dry run."
fi
# 2 Jan 2027: owner moved the UC buy cutoff from 09:25 to 09:28 (changes only the old default, never a custom value)
sed -i "s/^UC_LONG_CUTOFF='09:25'$/UC_LONG_CUTOFF='09:28'/" "$CONF"
# 2 Jan 2027: owner split the money: UC Rs 1 lakh at 3x (was all free cash at 5x)
sed -i "s/^UC_LONG_LEVERAGE='5'$/UC_LONG_LEVERAGE='3'/" "$CONF"
# 2 Jan 2027: owner wants every part live (the order-win short was a dry run)
sed -i "s/^ORDER_SHORT_LIVE='NO'$/ORDER_SHORT_LIVE='YES'/" "$CONF"
grep -q '^UC_LONG_FUND=' "$CONF" || sed -i "s/^UC_LONG_LEVERAGE=/UC_LONG_FUND='100000'\nUC_LONG_LEVERAGE=/" "$CONF"
chown -R niftybot:niftybot "$DATA"; chmod 700 "$DATA" "$DATA/secrets"

cat > /etc/systemd/system/nifty-bot.service <<'S'
[Unit]
Description=Nifty S3 bot with Kotak Neo
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0
[Service]
User=niftybot
WorkingDirectory=/opt/nifty-bot
EnvironmentFile=/etc/nifty-bot.env
ExecStart=/opt/nifty-bot/venv/bin/python -u nifty_options_bot.py --mode run
Restart=on-failure
RestartSec=20
KillSignal=SIGINT
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=/var/lib/nifty-bot
[Install]
WantedBy=multi-user.target
S
cat > /etc/systemd/system/nifty-bot.timer <<'S'
[Unit]
Description=Start the Nifty bot on trading mornings
[Timer]
OnCalendar=Mon..Fri 08:45 Asia/Kolkata
Persistent=true
[Install]
WantedBy=timers.target
S
cat > /usr/local/bin/nifty-check <<'S'
#!/usr/bin/env bash
# Tests login, IP, funds and contract lookup. Sends no order.
[ "$(id -u)" = 0 ] || exec sudo "$0"
set -a; . /etc/nifty-bot.env; set +a
export HOME=/var/lib/nifty-bot PYTHONDONTWRITEBYTECODE=1
cd /opt/nifty-bot && exec runuser -u niftybot -- venv/bin/python kotak_live.py --check
S
chmod 755 /usr/local/bin/nifty-check

echo "Running the tests..."
(cd "$APP" && env -i PATH="$PATH" HOME=/tmp NEO_LOG_LEVEL=NOLOG PYTHONDONTWRITEBYTECODE=1 venv/bin/python -m unittest discover -s tests 2>&1 | tail -3)
systemctl daemon-reload
systemctl enable -q nifty-bot.service nifty-bot.timer
systemctl start nifty-bot.timer
systemctl restart nifty-bot.service
echo
echo "INSTALLED. This server's public IP (whitelist it in Kotak Neo > More > Trade API):"
"$APP/venv/bin/python" -c "import requests;print('  ',requests.get('https://api.ipify.org',timeout=10).text)" 2>/dev/null || echo "   could not detect; nifty-check will show it"
echo "Next: run  nifty-check   then see the mode it prints. Settings: $CONF"
