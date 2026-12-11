#!/bin/bash
# Pemasangan sekali: update otomatis dari GitHub untuk bot sinyal.
# Jalankan di server:  curl -fsSL https://raw.githubusercontent.com/diannovpamungkas/bot-sinyal/main/setup.sh | bash
set -e
cd /root/bot

# 1) Pastikan SSH menyala dan tetap menyala setelah restart
systemctl enable --now ssh >/dev/null 2>&1 || true

# 2) Swap 2 GB (untuk backtest 90 hari di server 512 MB), jika belum ada
if ! swapon --show | grep -q /swapfile; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# 3) Pastikan HYPE ikut dipantau bila .env menulis daftar koin sendiri
if grep -q '^COINS=' .env 2>/dev/null; then
  sed -i '/^COINS=/{/HYPE/!s/$/,HYPE/}' .env
fi

# 4) Pasang perintah update-bot
curl -fsSL -H "Accept: application/vnd.github.raw" \
  https://api.github.com/repos/diannovpamungkas/bot-sinyal/contents/update.sh -o update.sh
chmod +x update.sh
ln -sf /root/bot/update.sh /usr/local/bin/update-bot

# 5) Jadwal: cek GitHub tiap 10 menit, latih ulang model tiap Minggu 02:00 WIB
CRON_TMP=$(mktemp)
crontab -l 2>/dev/null | grep -v 'update.sh\|backtest.py' > "$CRON_TMP" || true
echo "*/10 * * * * /root/bot/update.sh --auto >> /root/bot/update.log 2>&1" >> "$CRON_TMP"
echo "0 19 * * 6 cd /root/bot && /usr/bin/python3 backtest.py --days 90 > backtest.log 2>&1 && systemctl restart sinyalbot" >> "$CRON_TMP"
crontab "$CRON_TMP"
rm -f "$CRON_TMP"
if crontab -l | grep -q 'update.sh --auto'; then
  echo "✅ Jadwal otomatis terpasang:"
  crontab -l | sed 's/^/   /'
else
  echo "❌ Jadwal otomatis GAGAL terpasang"
  exit 1
fi

echo "✅ Memasang versi terbaru dari GitHub di latar belakang (model dilatih ulang hanya jika perlu)…"
rm -f /root/bot/.last_sha
nohup /root/bot/update.sh --auto >> /root/bot/update.log 2>&1 &
echo "   Pantau dengan:  tail -f /root/bot/update.log   (Ctrl+C untuk berhenti memantau)"
