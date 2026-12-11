#!/bin/bash
# Ambil bot.py & backtest.py terbaru dari GitHub, latih model, lalu restart bot.
#   update-bot             -> unduh + latih model (90 hari) + restart
#   update-bot --no-train  -> unduh + restart saja (cepat, untuk perubahan tampilan)
set -e
cd /root/bot
REPO="diannovpamungkas/bot-sinyal"

for f in bot.py backtest.py update.sh; do
  curl -fsSL -H "Accept: application/vnd.github.raw" \
    "https://api.github.com/repos/$REPO/contents/$f" -o "$f.new"
done
python3 -m py_compile bot.py.new
python3 -m py_compile backtest.py.new
for f in bot.py backtest.py update.sh; do mv "$f.new" "$f"; done
chmod +x update.sh
echo "✅ File terbaru dari GitHub sudah dipasang."

if [ "$1" != "--no-train" ]; then
  echo "⏳ Melatih model (5–10 menit)…"
  python3 backtest.py --days 90
fi

systemctl restart sinyalbot
sleep 3
if systemctl is-active --quiet sinyalbot; then
  echo "✅ Bot berjalan dengan versi terbaru."
else
  echo "❌ Bot gagal jalan. Lihat: journalctl -u sinyalbot -n 30"
fi
