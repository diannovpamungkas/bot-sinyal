#!/bin/bash
# Ambil versi terbaru bot dari GitHub lalu restart bot.
#   update-bot           -> unduh + latih model (90 hari) + restart
#   update-bot --no-train-> unduh + restart saja
#   update-bot --auto    -> dipakai jadwal otomatis: hanya jalan bila ada versi baru di GitHub;
#                           model dilatih ulang bila backtest.py berubah atau ada koin tanpa model
set -e
cd /root/bot
# Cegah dua update berjalan bersamaan
exec 9>/tmp/bot-update.lock
flock -n 9 || { echo "Update lain sedang berjalan, dilewati."; exit 0; }

# Penjaga SSH: nyalakan lagi bila mati, supaya server selalu bisa dimasuki
if ! ss -tln 2>/dev/null | grep -q ':22 '; then
  systemctl enable --now ssh >/dev/null 2>&1 && echo "$(date '+%F %T') 🔧 SSH mati, dinyalakan kembali."
fi
REPO="diannovpamungkas/bot-sinyal"
API="https://api.github.com/repos/$REPO"
MODE="${1:-full}"
FILES="bot.py backtest.py bayangan.py update.sh"

SHA=$(curl -fsSL "$API/commits/main" | python3 -c "import sys,json;print(json.load(sys.stdin)['sha'])")
if [ "$MODE" = "--auto" ] && [ "$SHA" = "$(cat .last_sha 2>/dev/null)" ]; then
  # Versi sama: berhenti, kecuali ada berkas yang belum pernah terunduh
  MISSING=0
  for f in $FILES; do [ -f "$f" ] || MISSING=1; done
  [ "$MISSING" = "0" ] && exit 0
fi

OLD_BT=$(sha256sum backtest.py 2>/dev/null | cut -d' ' -f1)
for f in $FILES; do
  curl -fsSL -H "Accept: application/vnd.github.raw" "$API/contents/$f?ref=$SHA" -o "$f.new"
done
python3 -m py_compile bot.py.new
python3 -m py_compile backtest.py.new
python3 -m py_compile bayangan.py.new
for f in $FILES; do mv "$f.new" "$f"; done
chmod +x update.sh
echo "$(date '+%F %T') ✅ Versi ${SHA:0:7} dari GitHub dipasang."

TRAIN=0
if [ "$MODE" = "full" ]; then TRAIN=1; fi
if [ "$MODE" = "--auto" ]; then
  [ "$OLD_BT" != "$(sha256sum backtest.py | cut -d' ' -f1)" ] && TRAIN=1
  python3 - <<'PY' || TRAIN=1
import json, sys
import bot
models = json.load(open(bot.WEIGHTS_FILE))["models"]
sys.exit(0 if all(c in models for c in bot.COINS) else 1)
PY
fi
if [ "$TRAIN" = "1" ]; then
  echo "⏳ Melatih model (5–10 menit)…"
  python3 backtest.py --days 90 > backtest.log 2>&1 || echo "❌ Pelatihan gagal, lihat backtest.log"
fi

systemctl restart sinyalbot
echo "$SHA" > .last_sha
sleep 3
if systemctl is-active --quiet sinyalbot; then
  echo "✅ Bot berjalan dengan versi terbaru."
else
  echo "❌ Bot gagal jalan. Lihat: journalctl -u sinyalbot -n 30"
fi
