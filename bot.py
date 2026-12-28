#!/usr/bin/env python3
"""
Bot Sinyal Prediction Market 5 Menit — BTC, ETH, SOL, XRP, HYPE, ZEC
===========================================================================

Baru di versi 7:
  - Peluang dihitung sesuai cara market diselesaikan: rata-rata harga Chainlink
    60 detik (TWAP), bukan harga satu detik.
  - Update ⏳ memakai data harga per detik (harga & volatilitas lebih segar).
  - Sinyal awal dilewati saat pasar bergejolak tiba-tiba dan di sekitar jam
    pergantian funding futures (07:00, 15:00, 23:00 WIB).
  - Peluang dikoreksi otomatis dari hasil nyata di /stats (kalibrasi live).
  - Opsional: dengan WORLD_API_KEY di .env, bot membaca harga batas resmi dan
    persentase Up/Down di market (Phantom/World), memberi tanda ⭐ saat harga
    market di bawah batas masuk, dan mencatat simulasi profit di /stats.
  - Perintah /status untuk cek kondisi bot dari Telegram.

Baru di versi 6:
  - Tampilan pesan Telegram baru: satu blok per koin dengan jarak antar baris,
    sinyal aktif di atas, koin yang dilewati diringkas di bawah.
  - HYPE (Hyperliquid) masuk daftar koin bawaan.

Dari versi 5:
  - Batas masuk ditulis sebagai persentase: "masuk jika di Phantom ≤ 55%".
  - 🎯 Sisi murah (underdog) di setiap update ⏳: peluang wajarnya, batas masuk,
    dan peluang persentasenya naik ke target sebelum jendela selesai.
  - Update ⏳ 3× per jendela (detik 90, 150, 210); hasil sisi murah dicatat di /stats.

Dari versi 4:
  - Update ⏳ memakai model gabungan (jarak ke batas + tekanan pasar) bila
    backtest membuktikan lebih tepat; hasil update ⏳ dicatat di /stats.
  - Ambang per koin lewat .env, mis. XRP_MIN_CONFIDENCE=0.57.

Dari versi 3:
  - XRP (daftar koin bisa diubah lewat COINS di .env).
  - Data pasar futures Binance: tekanan beli agresif di perpetual dan
    selisih harga futures-spot (basis).
  - Tren 30 & 60 menit, dan jam dalam hari.
  - Ambang keyakinan per koin dipilih otomatis oleh backtest; koin yang
    tidak terbukti punya keunggulan dinonaktifkan (tetap dapat update ⏳).

Dari versi 2:
  - Model per koin yang dilatih dari data historis (jalankan backtest.py
    -> menghasilkan weights.json). Tanpa weights.json bot memakai rumus v1.
  - Fitur tambahan: tekanan beli agresif (taker buy), posisi harga dalam
    rentang 30 menit, dan pergerakan BTC sebagai penunjuk untuk ETH/SOL.
  - Order book imbalance (opsional, OB_WEIGHT; tidak bisa di-backtest).
  - "Batas beli": harga Up/Down maksimal yang masih layak dibayar.
  - Perkiraan Price to Beat + update di tengah jendela (peluang dihitung
    dari jarak harga ke batas dan sisa waktu).

Perintah Telegram: /start /stop /now /stats /help
Jalankan:  python3 bot.py   |   python3 bot.py --dry-run

Ini alat bantu, bukan jaminan untung. Lihat /stats sebelum memakai uang.
"""

import hashlib
import json
import re
import math
import os
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


# ---------------------------------------------------------------------------
# Konfigurasi (.env)
# ---------------------------------------------------------------------------

def load_env(path):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'").strip())


load_env(os.path.join(BASE_DIR, ".env"))


def env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_CHAT_IDS = {
    int(x) for x in os.environ.get("TELEGRAM_CHAT_ID", "").replace(" ", "").split(",") if x
}
# Kosong = pakai ambang per koin hasil backtest. Diisi (mis. 0.55) = paksa satu ambang.
MIN_CONF_OVERRIDE = float(os.environ["MIN_CONFIDENCE"]) if os.environ.get("MIN_CONFIDENCE") else None
# Ambang minimum sinyal awal untuk semua koin. Data live: keyakinan <62% hanya ~53–56% benar.
MIN_CONF_FLOOR = env_float("MIN_CONF_FLOOR", "0.62")
# Koin yang terbukti lebih akurat di data live boleh sedikit lebih longgar.
COIN_FLOORS = {"BTC": 0.60, "ETH": 0.60, "HYPE": 0.60}
# Sinyal di bawah ambang tapi ≥ PANTAU_MIN ditampilkan sebagai "👀 Pantau" (bukan rekomendasi masuk).
PANTAU_MIN = env_float("PANTAU_MIN", "0.58")
FORCE_ALL = os.environ.get("FORCE_ALL", "0") == "1"     # 1 = beri sinyal walau koin dinonaktifkan
LEAD_SECONDS = int(env_float("LEAD_SECONDS", "20"))     # kirim N detik sebelum jendela
SEND_RESULTS = os.environ.get("SEND_RESULTS", "1") == "1"
FEE_MARGIN = env_float("FEE_MARGIN", "0.03")           # cadangan biaya/spread untuk batas beli
UNDERDOG_MIN = env_float("UNDERDOG_MIN", "0.08")       # sisi murah ditampilkan bila peluang wajarnya di antara
UNDERDOG_MAX = env_float("UNDERDOG_MAX", "0.45")       #   UNDERDOG_MIN dan UNDERDOG_MAX
TARGET_PP = env_float("TARGET_PP", "0.10")             # target jual: +10 poin persen dari harga wajar
OB_WEIGHT = env_float("OB_WEIGHT", "0")                 # bobot order book (0 = mati)
SKIP_LOW_VOL = os.environ.get("SKIP_LOW_VOL", "0") == "1"
MID_UPDATES = [int(x) for x in os.environ.get("MID_UPDATES", "60,180").replace(" ", "").split(",") if x]

TWAP_SEC = int(env_float("TWAP_SEC", "60"))            # hasil market = rata-rata harga 60 dtk (Chainlink TWAP)
SHOCK_RATIO = env_float("SHOCK_RATIO", "3.0")           # SKIP sinyal awal bila gejolak 3 menit > 3× normal (0 = mati)
FUNDING_SKIP = os.environ.get("FUNDING_SKIP", "1") == "1"
CALIBRATE = os.environ.get("CALIBRATE", "1") == "1"     # koreksi peluang dari hasil nyata
WORLD_API_KEY = os.environ.get("WORLD_API_KEY", "").strip()
WORLD_API = os.environ.get("WORLD_API", "https://api.world.xyz").rstrip("/")
VERSION = "v7.9"

COINS = {c: c + "USDT" for c in
         os.environ.get("COINS", "BTC,ETH,SOL,XRP,HYPE,ZEC").replace(" ", "").upper().split(",") if c}
# Koin bawaan selalu ikut dipantau, ditambah koin lain dari COINS di .env
for _c in ("BTC", "ETH", "SOL", "XRP", "HYPE", "ZEC"):
    COINS.setdefault(_c, _c + "USDT")   # BTC juga dipakai sebagai penunjuk arah
WINDOW = 300
WIB = timezone(timedelta(hours=7))
STATE_FILE = os.path.join(BASE_DIR, "state.json")
WEIGHTS_FILE = os.path.join(BASE_DIR, "weights.json")
DATA_DB = os.path.join(BASE_DIR, "data.db")             # rekaman harga Phantom & hasil resmi World
# 🧪 Model bayangan (bayangan.py): menebak diam-diam di samping model utama, dibandingkan di /resmi.
SHADOW = os.environ.get("SHADOW", "1") == "1"
SHADOW_FILE = os.path.join(BASE_DIR, "weights_bayangan.json")
SHADOW_MIN = env_float("SHADOW_MIN", "0.60")            # keyakinan minimum untuk dihitung sebagai sinyal
SHADOW_NEED = int(env_float("SHADOW_NEED", "1000"))     # jumlah jendela sebelum boleh disimpulkan
# 💎 Sinyal nilai: peluang gabungan bot + harga Phantom, hanya di update sisa 2:00.
# Bobot dilatih dari pesan 18–21 Des 2026, diuji di 22–25 Des 2026.
VALUE_OFF = int(env_float("VALUE_OFF", "180"))
VALUE_EDGE = env_float("VALUE_EDGE", "0.04")            # selisih minimum peluang − harga Phantom
VALUE_W_BOT, VALUE_W_MKT = 0.25, 0.80
VALUE_DELAY = env_float("VALUE_DELAY", "8")             # cek ulang harga N detik setelah pesan terkirim
# Riset diam-diam: direkam di detik ini tanpa mengirim pesan (sisa 1:00 dan 0:30), hasilnya di /resmi
SILENT_OFFS = [int(x) for x in os.environ.get("SILENT_OFFS", "240,270").replace(" ", "").split(",") if x]
# Uji jeda sinyal utama: harga dicek lagi N detik setelah pembacaan pertama (±5 dtk sesudah jendela buka).
# Diam-diam, hasilnya di /resmi. Kosongkan di .env (MAIN_DELAYS=) untuk mematikan.
MAIN_DELAYS = sorted({int(x) for x in os.environ.get("MAIN_DELAYS", "5,10,20").replace(" ", "").split(",") if x})
MAIN_ENTRY = os.environ.get("MAIN_ENTRY", "0") == "1"   # 1 = tampilkan lagi anjuran masuk di sinyal awal
SHOW_UNDERDOG = os.environ.get("SHOW_UNDERDOG", "0") == "1"
WORLD_GAP = env_float("WORLD_GAP", "0.35")              # jeda minimum antar permintaan ke World (detik)
BINANCE_HOSTS = [
    "https://data-api.binance.vision",
    "https://api.binance.com",
    "https://api1.binance.com",
]

FUTURES_HOSTS = ["https://fapi.binance.com"]
HISTORY = 100   # candle 1 menit yang diambil saat sinyal

FEATURES = ["mom1", "mom3", "mom10", "mom30", "mom60", "ema_gap", "rsi", "vol_ratio",
            "taker3", "taker10", "range_pos", "hour_sin", "hour_cos", "btc_mom2",
            "perp_taker3", "perp_taker10", "perp_basis"]
GAP_FEATURES = ["twap_gap", "btc_twap_gap"]             # hanya untuk model bayangan


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

lock = threading.Lock()


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                s = json.load(f)
            for k, v in (("chat_ids", []), ("pending", {}), ("history", []), ("offset", 0),
                         ("mid_pending", {}), ("mid_history", []), ("under_history", []),
                         ("trade_sim", []), ("watch_history", [])):
                s.setdefault(k, v)
            return s
        except Exception:
            pass
    return {"chat_ids": [], "pending": {}, "history": [], "offset": 0, "mid_pending": {}, "mid_history": [], "under_history": [], "trade_sim": [], "watch_history": []}


state = load_state()


def save_state():
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def log(msg):
    print(f"[{datetime.now(WIB):%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# HTTP & Binance
# ---------------------------------------------------------------------------

def http_json(url, data=None, timeout=15):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers={"User-Agent": "signal-bot/2.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def binance(path, params, hosts=None):
    query = urllib.parse.urlencode(params)
    last_err = None
    for host in hosts or BINANCE_HOSTS:
        try:
            return http_json(f"{host}{path}?{query}")
        except Exception as e:
            last_err = e
    raise RuntimeError(f"Binance gagal ({path}): {last_err}")


def parse_kline(k):
    # t, o, h, l, c, v, T, taker_buy_volume
    return [int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]),
            float(k[5]), int(k[6]), float(k[9])]


def fetch_klines(symbol, limit=60, start_ms=None, end_ms=None):
    params = {"symbol": symbol, "interval": "1m", "limit": limit}
    if start_ms is not None:
        params["startTime"] = start_ms
    if end_ms is not None:
        params["endTime"] = end_ms
    return [parse_kline(k) for k in binance("/api/v3/klines", params)]


def fetch_perp_klines(symbol, limit=60, start_ms=None, end_ms=None):
    """Candle 1 menit kontrak perpetual (futures) Binance."""
    params = {"symbol": symbol, "interval": "1m", "limit": limit}
    if start_ms is not None:
        params["startTime"] = start_ms
    if end_ms is not None:
        params["endTime"] = end_ms
    return [parse_kline(k) for k in binance("/fapi/v1/klines", params, FUTURES_HOSTS)]


SEC_OK = {"ok": None}


def fetch_1s(symbol, start_ms, limit=1000):
    """Candle 1 detik (harga & volatilitas paling segar untuk update ⏳)."""
    rows = [parse_kline(k) for k in binance("/api/v3/klines",
                                            {"symbol": symbol, "interval": "1s", "limit": limit,
                                             "startTime": start_ms})]
    SEC_OK["ok"] = True
    return rows


def fetch_orderbook_imbalance(symbol, band=0.001):
    """(bid - ask) / (bid + ask) untuk volume dalam ±0,1% dari harga tengah."""
    ob = binance("/api/v3/depth", {"symbol": symbol, "limit": 100})
    bids = [(float(p), float(q)) for p, q in ob["bids"]]
    asks = [(float(p), float(q)) for p, q in ob["asks"]]
    if not bids or not asks:
        return 0.0
    mid = (bids[0][0] + asks[0][0]) / 2
    b = sum(q for p, q in bids if p >= mid * (1 - band))
    a = sum(q for p, q in asks if p <= mid * (1 + band))
    return (b - a) / (b + a) if b + a else 0.0


# ---------------------------------------------------------------------------
# Fitur & model
# ---------------------------------------------------------------------------

def ema(values, n):
    k = 2 / (n + 1)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1 - k)
    return e


def rsi(closes, n=14):
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    if len(gains) < n:
        return 50.0
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        ag = (ag * (n - 1) + g) / n
        al = (al * (n - 1) + l) / n
    return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)


def clip(x, lo, hi):
    return max(lo, min(hi, x))


def stdev_logret(closes):
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
    m = sum(rets) / len(rets)
    return math.sqrt(sum((r - m) ** 2 for r in rets) / len(rets)) or 1e-9


def compute_features(closes, vols, tbvs, window_start, btc_closes=None, perp=None):
    """
    closes : harga penutupan candle 1m yang SUDAH selesai + harga saat ini (elemen terakhir),
             minimal 62 nilai
    vols, tbvs : volume & taker-buy volume candle yang sudah selesai
    window_start : detik unix awal jendela (untuk fitur jam)
    btc_closes : seperti closes, untuk BTC (dipakai koin selain BTC)
    perp : (closes, vols, tbvs) kontrak perpetual dengan susunan yang sama, atau None
    Mengembalikan (dict fitur, volatilitas 1 menit). Fitur yang datanya tidak ada
    tidak dimasukkan; model lalu menganggapnya netral.
    """
    c = closes[-62:]
    vol = stdev_logret(c[-31:])
    f = {}
    f["mom1"] = clip(math.log(c[-1] / c[-2]) / vol, -4, 4)
    f["mom3"] = clip(math.log(c[-1] / c[-4]) / (vol * math.sqrt(3)), -4, 4)
    f["mom10"] = clip(math.log(c[-1] / c[-11]) / (vol * math.sqrt(10)), -4, 4)
    f["mom30"] = clip(math.log(c[-1] / c[-31]) / (vol * math.sqrt(30)), -4, 4)
    f["mom60"] = clip(math.log(c[-1] / c[-61]) / (vol * math.sqrt(60)), -4, 4)
    e_slow = ema(c[-41:], 20)
    f["ema_gap"] = clip((ema(c[-41:], 5) - e_slow) / e_slow / vol, -4, 4)
    f["rsi"] = (rsi(c[-41:], 14) - 50) / 50
    hour = (window_start % 86400) / 3600
    f["hour_sin"] = math.sin(2 * math.pi * hour / 24)
    f["hour_cos"] = math.cos(2 * math.pi * hour / 24)
    base = sum(vols[-23:-3]) / 20
    recent = sum(vols[-3:]) / 3
    f["vol_ratio"] = clip(math.log((recent + 1e-9) / (base + 1e-9)), -3, 3)
    v3, v10 = sum(vols[-3:]), sum(vols[-10:])
    f["taker3"] = (sum(tbvs[-3:]) / v3 - 0.5) if v3 else 0.0
    f["taker10"] = (sum(tbvs[-10:]) / v10 - 0.5) if v10 else 0.0
    w = c[-31:]
    hi, lo = max(w), min(w)
    f["range_pos"] = ((c[-1] - lo) / (hi - lo) - 0.5) if hi > lo else 0.0
    if btc_closes:
        b = btc_closes[-31:]
        bvol = stdev_logret(b)
        f["btc_mom2"] = clip(math.log(b[-1] / b[-3]) / (bvol * math.sqrt(2)), -4, 4)
    if perp:
        pc, pv, ptb = perp
        p3, p10 = sum(pv[-3:]), sum(pv[-10:])
        if p3 and p10:
            f["perp_taker3"] = sum(ptb[-3:]) / p3 - 0.5
            f["perp_taker10"] = sum(ptb[-10:]) / p10 - 0.5
        n = min(len(pc), len(c), 60)
        if n >= 10:
            basis = [pc[-i] / c[-i] - 1 for i in range(1, n + 1)]
            f["perp_basis"] = clip((basis[0] - sum(basis) / n) / vol, -4, 4)
    return f, vol


# Rumus v1 dinyatakan sebagai model linear (dipakai bila weights.json belum ada)
V1_MODEL = {
    "bias": 0.0,
    "mean": {k: 0.0 for k in FEATURES},
    "std": {k: 1.0 for k in FEATURES},
    "w": {"mom3": 0.1225, "mom10": 0.0875, "ema_gap": 0.14},
    "vol_p20": None,
    "threshold": 0.56,
    "enabled": True,
}


def load_models():
    if os.path.exists(WEIGHTS_FILE):
        try:
            with open(WEIGHTS_FILE, encoding="utf-8") as f:
                data = json.load(f)
            models = {c: data["models"].get(c, V1_MODEL) for c in COINS}
            missing = [c for c in COINS if c not in data["models"]]
            if missing:
                log(f"Belum ada model untuk {', '.join(missing)}; jalankan backtest.py lagi")
            return models, data.get("trained_at", "?")
        except Exception as e:
            log(f"weights.json tidak terbaca ({e}), memakai rumus v1")
    return {c: V1_MODEL for c in COINS}, None


MODELS, TRAINED_AT = load_models()


def predict(model, f):
    z = model["bias"]
    for k, w in model["w"].items():
        x = f.get(k)
        if x is None:          # data tidak tersedia -> netral
            continue
        sd = model["std"].get(k, 1.0) or 1.0
        z += w * (x - model["mean"].get(k, 0.0)) / sd
    return 1 / (1 + math.exp(-clip(z, -30, 30)))


def entry_limit(fair):
    """Persentase maksimal yang masih layak dibayar di Phantom untuk peluang wajar `fair`."""
    return max(0.0, fair - max(0.01, min(FEE_MARGIN, fair * 0.2)))


def eff_seconds(seconds_left):
    """
    Detik 'efektif' ketidakpastian yang tersisa bila hasil akhir = rata-rata harga
    TWAP_SEC detik terakhir. Rata-rata meredam gerak di menit terakhir, jadi
    ketidakpastiannya lebih kecil daripada sisa waktu apa adanya.
    """
    w = TWAP_SEC
    if w <= 0:
        return max(seconds_left, 1.0)
    if seconds_left >= w:
        return max(seconds_left - 2.0 * w / 3.0, 1.0)
    return max(seconds_left ** 3 / (3.0 * w * w), 0.01)


def norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def dist_z(price, ptb, vol_1m, seconds_left, known_avg=None):
    """Jarak perkiraan harga akhir (TWAP) ke Price to Beat, dalam satuan gerak wajar sisa waktu."""
    mean = price
    w = TWAP_SEC
    if w > 0 and 0 < seconds_left < w and known_avg:
        k = w - seconds_left
        mean = (known_avg * k + price * seconds_left) / w
    sigma = vol_1m * math.sqrt(eff_seconds(seconds_left) / 60)
    return clip(math.log(mean / ptb) / (sigma or 1e-9), -8, 8)


MID_FEATURES = ["dist_z", "mom1", "mom3", "taker3", "perp_taker3", "perp_taker10", "perp_basis", "btc_mom2"]


def second_stats(rows, boundary):
    """
    Dari candle 1 detik: (harga saat sinyal dikirim, rata-rata menit batas yang sudah terbentuk saat itu,
    harga batas = rata-rata TWAP_SEC detik sebelum `boundary`). None bila datanya kurang.
    Dua angka pertama hanya memakai detik yang sudah selesai saat sinyal dikirim.
    """
    span = TWAP_SEC or 60
    send_at = boundary - LEAD_SECONDS
    sec = [(k[0] // 1000, k[4]) for k in rows if boundary - span <= k[0] // 1000 < boundary]
    part = [c for t, c in sec if t < send_at]
    if len(sec) < 0.9 * span or len(part) < 0.8 * (span - LEAD_SECONDS) or not part:
        return None
    return part[-1], sum(part) / len(part), sum(c for _, c in sec) / len(sec)


def gap_features(vol, sec, btc_sec=None, btc_vol=None):
    """Harga saat sinyal dibanding bagian harga batas yang sudah terbentuk, dalam satuan gejolak 1 menit."""
    f = {"twap_gap": clip(math.log(sec[0] / sec[1]) / vol, -4, 4)}
    if btc_sec and btc_vol:
        f["btc_twap_gap"] = clip(math.log(btc_sec[0] / btc_sec[1]) / btc_vol, -4, 4)
    return f


def shadow_predict(model, f):
    a, b = model.get("scale") or (1.0, 0.0)
    p = clip(predict(model, f), 1e-6, 1 - 1e-6)
    return 1 / (1 + math.exp(-clip(a * math.log(p / (1 - p)) + b, -30, 30)))


def prob_up_from_distance(price, ptb, vol_1m, seconds_left, known_avg=None):
    """Peluang harga akhir (TWAP) >= Price to Beat, dari jarak saat ini & sisa waktu."""
    if seconds_left <= 0:
        return 1.0 if (known_avg or price) >= ptb else 0.0
    return norm_cdf(dist_z(price, ptb, vol_1m, seconds_left, known_avg))


def touch_prob(price, ptb, vol_1m, seconds_left, side_up, target, step=10, sims=1500, seed=None,
               known_avg=None):
    """
    Peluang persentase sisi pilihan (Up bila side_up) MENCAPAI `target` kapan saja
    sebelum jendela selesai, termasuk bila akhirnya menang (persentase -> 100%).
    Simulasi harga acak dengan volatilitas saat ini; hasil akhir = rata-rata TWAP.
    """
    import random
    rnd = random.Random(seed)
    n = max(1, int(seconds_left // step))
    sd = vol_1m * math.sqrt(step / 60)
    x0 = math.log(price / ptb)
    w = TWAP_SEC
    k0 = math.log(known_avg / ptb) if known_avg else None
    known_w = (w - seconds_left) / w if (w > 0 and seconds_left < w and known_avg) else 0.0
    hit = 0
    for _ in range(sims):
        x = x0
        in_win = []
        reached = False
        for k in range(1, n + 1):
            x += rnd.gauss(0, sd)
            rem = seconds_left - k * step
            if w > 0 and rem < w:
                in_win.append(x)
            if rem <= 0:
                if w > 0 and in_win:
                    final = sum(in_win) / len(in_win)
                    if known_w:
                        final = known_w * k0 + (1 - known_w) * final
                else:
                    final = x
                reached = (final >= 0) == side_up
                break
            kavg = ptb * math.exp(sum(in_win) / len(in_win)) if in_win else None
            p_up = norm_cdf(dist_z(ptb * math.exp(x), ptb, vol_1m, rem, kavg))
            if (p_up if side_up else 1 - p_up) >= target:
                reached = True
                break
        hit += reached
    return hit / sims


# ---------------------------------------------------------------------------
# Kalibrasi live: koreksi peluang dari hasil nyata yang tercatat
# ---------------------------------------------------------------------------

CALIB = {"mid": {}, "sig": {}}


def _bucket(conf):
    return min(9, max(0, int((conf - 0.5) * 20)))


def rebuild_calibration():
    for kind, rows, key in (("mid", state.get("mid_history", []), "conf"),
                            ("sig", state.get("history", []), "confidence")):
        b = {}
        for r in rows[-6000:]:
            c = r.get(key)
            if c is None:
                continue
            x = b.setdefault(_bucket(c), [0, 0, 0.0])
            x[0] += 1
            x[1] += 1 if r.get("win") else 0
            x[2] += c
        CALIB[kind] = b


def calibrate(kind, conf):
    """Geser peluang ke arah hasil nyata pada tingkat keyakinan serupa (butuh ≥50 contoh)."""
    if not CALIBRATE:
        return conf
    n, w, s_ = CALIB.get(kind, {}).get(_bucket(conf), (0, 0, 0.0))
    if n < 50:
        return conf
    weight = n / (n + 150.0)
    return clip(conf + weight * (w / n - s_ / n), 0.5, 0.995)


# ---------------------------------------------------------------------------
# World (penyedia market di Phantom) — aktif bila WORLD_API_KEY diisi
# ---------------------------------------------------------------------------

WORLD = {"ok": None, "err": "", "cache": {}, "miss": {}}
_world_lock = threading.Lock()
_world_next = [0.0]


def world_get(path, params=None, tries=3):
    """GET ke World dengan jeda antar permintaan; bila kena 429 menunggu lalu mencoba lagi."""
    url = WORLD_API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    for attempt in range(tries):
        with _world_lock:
            slot = max(time.time(), _world_next[0])
            _world_next[0] = slot + WORLD_GAP
        time.sleep(max(0, slot - time.time()))
        req = urllib.request.Request(url, headers={"x-api-key": WORLD_API_KEY, "Accept": "application/json",
                                                   "User-Agent": "signal-bot/7"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == tries - 1:
                raise
            try:
                wait = float(e.headers.get("Retry-After") or 0)
            except ValueError:
                wait = 0
            wait = min(5.0, max(wait, 1.0 * (attempt + 1)))
            with _world_lock:
                _world_next[0] = max(_world_next[0], time.time() + wait)


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _prob(x):
    """Harga market -> 0..1 (menerima format 0.54 maupun 54)."""
    v = _num(x)
    if v is None:
        return None
    if v > 1.5:
        v /= 100.0
    return v if 0 < v < 1.0001 else None


def _walk(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def _secs(x):
    v = _num(x)
    if v is None:
        return None
    return v / 1000 if v > 1e11 else v


def world_market(coin, window_start):
    """Market 5 menit World untuk koin & jendela ini (atau None)."""
    if not WORLD_API_KEY:
        return None
    cache, key = WORLD["cache"], (coin, window_start)
    if key in cache:
        return cache[key][1]
    if time.time() - WORLD["miss"].get(key, 0) < 45:
        return None
    series_t = f"WX{coin}5M"
    # Jendela berikutnya biasanya masih "initialized"; yang sedang berjalan "active".
    order = ("initialized", "active") if window_start > time.time() else ("active", "initialized")
    try:
        for status in order:
            data = world_get("/api/v1/events", {"seriesTicker": series_t, "status": status,
                                                "withNestedMarkets": "true", "limit": 20,
                                                "sortOrder": "asc"})
            for d in _walk(data):
                t = d.get("ticker")
                if isinstance(t, str) and t.startswith(series_t + "-") and t.count("-") >= 2:
                    ot = _secs(d.get("openTime"))
                    if ot is not None:
                        # simpan semua jendela yang ikut terkirim, supaya tidak perlu bertanya lagi
                        cache[(coin, int(round(ot / WINDOW)) * WINDOW)] = (time.time(), d)
            if key in cache:
                break
        found = key in cache
        WORLD.update(ok=True, err="" if found else f"market {series_t} untuk jendela ini belum ditemukan")
        if not found:
            WORLD["miss"][key] = time.time()
    except Exception as e:
        WORLD.update(ok=False, err=str(e)[:120])
        WORLD["miss"][key] = time.time()
        log(f"World API: {e}")
    for store in (cache, WORLD["miss"]):
        for k in [k for k in list(store) if k[1] < time.time() - 3600]:
            store.pop(k, None)
    return cache[key][1] if key in cache else None


def world_open_price(market, ref_price):
    """Price to Beat resmi dari World; diterima hanya bila masuk akal (±3% dari harga Binance)."""
    cands = []
    for d in _walk(market):
        for k in ("open_price", "openPrice"):
            v = _num(d.get(k))
            if v:
                cands.append(v / 1e11 if v > 1e7 else v)
    sub = market.get("yesSubTitle") or ""
    m = re.search(r"\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)", sub)
    if m:
        cands.append(float(m.group(1).replace(",", "")))
    for v in cands:
        if ref_price and abs(v / ref_price - 1) < 0.03:
            return v
    return None


def world_quotes(market):
    """Harga beli (ask) Up & Down di market, 0..1."""
    t = market.get("ticker")
    up = down = None
    bids = {}
    try:
        ob = world_get(f"/api/v1/market/{urllib.parse.quote(t)}/orderbook")
        yes, no = ob.get("yes") or {}, ob.get("no") or {}
        up, down = _prob(yes.get("ask")), _prob(no.get("ask"))
        bids = {"UP_BID": _prob(yes.get("bid")), "DOWN_BID": _prob(no.get("bid"))}
        if down is None and _prob(yes.get("bid")) is not None:
            down = 1 - _prob(yes.get("bid"))
        if up is None and _prob(no.get("bid")) is not None:
            up = 1 - _prob(no.get("bid"))
        WORLD.update(ok=True, err="")
    except Exception as e:
        WORLD.update(ok=False, err=str(e)[:120])
        log(f"World orderbook {t}: {e}")
    # Tanpa harga langsung = tanpa harga (yesAsk/noAsk di daftar event bisa sudah basi).
    return {"UP": up, "DOWN": down, **bids}


# ---------------------------------------------------------------------------
# Perekam data: harga Phantom, bacaan bot, dan hasil resmi World
# ---------------------------------------------------------------------------

def db():
    con = sqlite3.connect(DATA_DB, timeout=30)
    con.execute("""CREATE TABLE IF NOT EXISTS quotes(
        window INTEGER, coin TEXT, kind TEXT, ts REAL, up_ask REAL, down_ask REAL, up_bid REAL, down_bid REAL,
        price REAL, ptb REAL, p_up REAL, conf REAL, side TEXT, tier TEXT, lim REAL, version TEXT,
        PRIMARY KEY(window, coin, kind))""")
    con.execute("""CREATE TABLE IF NOT EXISTS official(
        window INTEGER, coin TEXT, ticker TEXT, open REAL, close REAL, outcome TEXT, raw_result TEXT,
        status TEXT, binance TEXT, tries INTEGER DEFAULT 0, PRIMARY KEY(window, coin))""")
    con.execute("""CREATE TABLE IF NOT EXISTS bayangan(
        window INTEGER, coin TEXT, p_up REAL, skip INTEGER, model TEXT, PRIMARY KEY(window, coin))""")
    return con


def db_run(fn):
    """Jalankan fn(koneksi); perekaman tidak boleh mengganggu sinyal, jadi galat cukup dicatat."""
    try:
        con = db()
        try:
            with con:
                return fn(con)
        finally:
            con.close()
    except Exception as e:
        log(f"Perekam data: {e}")
        return None


def record_quote(window_start, coin, kind, market, quotes, price=None, ptb=None, p_up=None,
                 conf=None, side=None, tier=None, lim=None):
    if not market:
        return
    row = (window_start, coin, kind, time.time(), quotes.get("UP"), quotes.get("DOWN"), quotes.get("UP_BID"),
           quotes.get("DOWN_BID"), price, ptb, p_up, conf, side, tier, lim, VERSION)

    def run(con):
        con.execute("INSERT OR IGNORE INTO official(window, coin, ticker) VALUES(?,?,?)",
                    (window_start, coin, market.get("ticker")))
        con.execute("INSERT OR REPLACE INTO quotes VALUES(" + ",".join("?" * 16) + ")", row)
    db_run(run)


def official_result(m):
    """(open, close, 'UP'/'DOWN'/None) dari market World yang sudah selesai."""
    meta = m.get("metadata") if isinstance(m.get("metadata"), dict) else {}
    o, c = _num(meta.get("open_price")), _num(meta.get("close_price"))
    o, c = (o / 1e11 if o else None), (c / 1e11 if c else None)
    if m.get("status") not in ("determined", "finalized"):
        return o, c, None
    res = str(m.get("result") or "").strip().lower()
    if res in ("yes", "no"):
        return o, c, "UP" if res == "yes" else "DOWN"
    if o and c:
        return o, c, "UP" if c >= o else "DOWN"
    return o, c, None


def settle_official():
    """Ambil hasil resmi untuk jendela yang sudah tutup tetapi belum punya hasil."""
    now = time.time()
    rows = db_run(lambda con: con.execute(
        "SELECT window, coin, ticker FROM official WHERE outcome IS NULL AND window < ? AND window > ? "
        "AND tries < 20 ORDER BY tries, window DESC LIMIT 12",
        (now - WINDOW - 45, now - 2 * 86400)).fetchall()) or []
    for w, coin, ticker in rows:
        try:
            m = world_get(f"/api/v1/market/{urllib.parse.quote(ticker)}")
            m = next((d for d in _walk(m) if d.get("ticker") == ticker), {})
            o, c, out = official_result(m)
        except Exception as e:
            log(f"Hasil resmi {ticker}: {e}")
            if getattr(e, "code", None) == 429:
                return          # coba lagi di jendela berikutnya
            m, o, c, out = {}, None, None, None
        db_run(lambda con: con.execute(
            "UPDATE official SET open=?, close=?, outcome=?, raw_result=?, status=?, tries=tries+1 "
            "WHERE window=? AND coin=?", (o, c, out, str(m.get("result")), m.get("status"), w, coin)))


def official_text():
    """Ringkasan /resmi: dinilai dengan hasil resmi World, bukan Binance."""
    rows = db_run(lambda con: con.execute(
        "SELECT q.kind, q.side, q.tier, q.lim, q.up_ask, q.down_ask, q.p_up, o.outcome, o.binance "
        "FROM quotes q JOIN official o USING(window, coin) WHERE o.outcome IS NOT NULL").fetchall()) or []
    n_all = (db_run(lambda con: con.execute(
        "SELECT COUNT(*), SUM(outcome IS NOT NULL), MIN(window) FROM official").fetchone()) or (0, 0, None))
    out = ["<b>🏛 HASIL RESMI PHANTOM/WORLD</b>", "",
           f"Terekam: {n_all[0]} market · hasil resmi: {n_all[1] or 0}"]
    if n_all[2]:
        out.append(f"Sejak: {datetime.fromtimestamp(n_all[2], WIB):%d %b %Y %H:%M} WIB")
    if not rows:
        return "\n".join(out + ["", "Belum ada hasil resmi. Tunggu beberapa jendela."])
    same = db_run(lambda con: con.execute(
        "SELECT COUNT(*), SUM(outcome = binance) FROM official "
        "WHERE outcome IS NOT NULL AND binance IS NOT NULL").fetchone())
    if same and same[0]:
        out.append(f"Penilaian Binance cocok: {100 * same[1] / same[0]:.1f}% (n={same[0]})")
    out += ["", "<pre>", "Sinyal utama:"]
    sig = [r for r in rows if r[0] == "awal" and r[2] == "utama"]
    if sig:
        out.append(f"  benar {100 * sum(r[1] == r[7] for r in sig) / len(sig):.0f}%  (n={len(sig)})")
        buy = [(r[4] if r[1] == "UP" else r[5], r[1] == r[7], r[3]) for r in sig]
        buy = [(a, w) for a, w, lim in buy if a and lim and a <= lim]
        if buy:
            pnl = sum(1 / a - 1 if w else -1 for a, w in buy)
            out += [f"  masuk di bawah batas: {len(buy)}",
                    f"  menang {100 * sum(w for _, w in buy) / len(buy):.0f}% · harga rata2 "
                    f"{100 * sum(a for a, _ in buy) / len(buy):.0f}%",
                    f"  simulasi $1/posisi: {pnl:+.2f}$"]
    else:
        out.append("  belum ada")
    out += delay_lines() + shadow_lines()
    left_of = lambda off: f"{(WINDOW - off) // 60}:{(WINDOW - off) % 60:02d}"

    def value_lines(off, kind2, label2):
        hit = [(value_pick(r[6], {"UP": r[4], "DOWN": r[5]}), r[7]) for r in rows
               if r[0] == f"u{off}" and r[6] is not None]
        first = [(h[2], h[0] == res, h[3]) for h, res in hit if h]
        again = [((r[4] if r[1] == "UP" else r[5]), r[1] == r[7], r[3]) for r in rows if r[0] == kind2]
        res_ = []
        for z, label in ((first, "saat terdeteksi"), (again, label2)):
            ok = [(a, w) for a, w, lim in z if a and lim and a <= lim + 1e-9]
            res_.append(f"  {label}:")
            if ok:
                pnl = sum(1 / a - 1 if w else -1 for a, w in ok)
                res_ += [f"   bisa dibeli {len(ok)}/{len(z)} · menang {100 * sum(w for _, w in ok) / len(ok):.0f}%",
                         f"   harga rata2 {100 * sum(a for a, _ in ok) / len(ok):.0f}% · $1/posisi {pnl:+.2f}$"]
            else:
                res_.append(f"   belum ada yang bisa dibeli ({len(z)} sinyal)")
        return res_

    out += ["", f"💎 Sinyal nilai (sisa {left_of(VALUE_OFF)}):"]
    out += value_lines(VALUE_OFF, "nilai2", f"±{VALUE_DELAY:.0f} dtk setelah pesan")
    for off in SILENT_OFFS:
        out += ["", f"🔬 Riset, tanpa pesan (sisa {left_of(off)}):"]
        out += value_lines(off, f"cek{off}", f"±{min(VALUE_DELAY, 5):.0f} dtk kemudian")
    out += ["", "Siapa lebih tepat? (galat, kecil=baik)", "Saat       bot    Phantom   n"]
    kinds = [("awal", "awal")] + [(f"u{x}", f"sisa {(WINDOW - x) // 60}:{(WINDOW - x) % 60:02d}") for x in MID_UPDATES + SILENT_OFFS]
    for kind, label in kinds:
        z = [(r[6], (r[4] + 1 - r[5]) / 2, r[7] == "UP") for r in rows
             if r[0] == kind and r[6] is not None and r[4] and r[5]]
        if z:
            eb = sum((p - y) ** 2 for p, _, y in z) / len(z)
            em = sum((m - y) ** 2 for _, m, y in z) / len(z)
            out.append(f"{label:<10}{eb:.3f}  {em:.3f}  {len(z):>6}")
    out += ["</pre>", "<i>Simulasi belum memotong fee/slippage. Tunggu ratusan sinyal sebelum menyimpulkan.</i>"]
    return "\n".join(out)


def delay_lines():
    """Uji jeda sinyal utama: sinyal yang sama dinilai pada harga pertama dan beberapa detik sesudahnya."""
    if not MAIN_DELAYS:
        return []
    out = ["", "⏱ Uji jeda sinyal utama (≤ batas):"]
    kinds = ["awal"] + [f"masuk{d}" for d in MAIN_DELAYS]
    rows = db_run(lambda con: con.execute(
        "SELECT q.window, q.coin, q.kind, q.ts, q.side, q.lim, q.up_ask, q.down_ask, q.up_bid, q.down_bid, o.outcome "
        "FROM quotes q JOIN official o USING(window, coin) WHERE o.outcome IS NOT NULL AND q.tier = 'utama' "
        "AND q.kind IN (" + ",".join("?" * len(kinds)) + ")", kinds).fetchall()) or []
    group = {}
    for w, coin, kind, ts, side, lim, up, down, ub, db_, res in rows:
        if kind == "awal" and all(x is None for x in (up, down, ub, db_)):
            continue                    # harga pertama gagal dibaca
        group.setdefault((w, coin), {})[kind] = (ts - w, up if side == "UP" else down, lim, side == res)
    # Hanya sinyal yang lengkap di semua titik waktu, supaya tiap baris membandingkan sinyal yang sama.
    full = [g for g in group.values() if all(k in g for k in kinds)]
    if not full:
        return out + ["  belum ada data"]
    for k in kinds:
        z = [g[k] for g in full]
        ok = [(a, won) for _, a, lim, won in z if a and lim and a <= lim + 1e-9]
        out.append(f"  {sum(x[0] for x in z) / len(z):.0f} dtk setelah jendela buka:")
        if not ok:
            out.append(f"   bisa dibeli 0/{len(z)}")
            continue
        win, avg = sum(won for _, won in ok) / len(ok), sum(a for a, _ in ok) / len(ok)
        pnl = sum(1 / a - 1 if won else -1 for a, won in ok)
        out += [f"   bisa dibeli {len(ok)}/{len(z)} · menang {100 * win:.0f}%",
                f"   harga rata2 {100 * avg:.0f}% · $1/posisi {pnl:+.2f}$",
                f"   untung/kontrak {100 * (win - avg):+.1f}¢ (sebelum biaya)"]
    return out


def shadow_lines():
    """🧪 Model bayangan vs model lama di market yang sama, dinilai dengan hasil resmi."""
    if not SHADOW:
        return []
    out = ["", "🧪 Model bayangan (tanpa pesan):"]
    if not shadow_models():
        return out + ["  model sedang dilatih"]
    rows = db_run(lambda con: con.execute(
        "SELECT q.window, q.p_up, q.side, q.tier, q.lim, q.up_ask, q.down_ask, b.p_up, b.skip, o.outcome "
        "FROM bayangan b JOIN quotes q ON q.window = b.window AND q.coin = b.coin AND q.kind = 'awal' "
        "JOIN official o ON o.window = b.window AND o.coin = b.coin "
        "WHERE o.outcome IS NOT NULL AND q.p_up IS NOT NULL AND q.up_ask > 0 AND q.down_ask > 0").fetchall()) or []
    if not rows:
        return out + ["  belum ada data"]
    err, diff, old, new = [0.0, 0.0, 0.0], {}, [], []
    for w, po, side, tier, lim, up, down, pn, skip, res in rows:
        y = res == "UP"
        e = [(p - y) ** 2 for p in (po, pn, (up + 1 - down) / 2)]
        err = [a + b for a, b in zip(err, e)]
        diff.setdefault(w, []).append(e[0] - e[1])
        if tier == "utama":
            old.append((up if side == "UP" else down, lim, side == res))
        conf = max(pn, 1 - pn)
        if conf >= SHADOW_MIN and not skip:
            new.append((up if pn >= 0.5 else down, entry_limit(conf), (pn >= 0.5) == y))
    n = len(rows)
    out += [f"  market sama: {n} ({len(diff)} jendela)",
            f"  galat: lama {err[0] / n:.3f} · bayangan {err[1] / n:.3f} · Phantom {err[2] / n:.3f}"]
    for name, z in (("lama", old), ("bayangan", new)):
        if not z:
            out.append(f"  {name}: belum ada sinyal")
            continue
        out.append(f"  {name}: benar {100 * sum(x[2] for x in z) / len(z):.0f}% (n={len(z)})")
        ok = [(a, won) for a, lim, won in z if lim and a <= lim + 1e-9]
        if ok:
            pnl = sum(1 / a - 1 if won else -1 for a, won in ok)
            each = sum(won - a for a, won in ok) / len(ok)
            out.append(f"   ≤ batas: {len(ok)} posisi · {pnl:+.2f}$ · {100 * each:+.1f}¢/kontrak")
    # Koin dalam satu jendela bergerak bersama, jadi ketidakpastian dihitung per jendela.
    d = [sum(x) / len(x) for x in diff.values()]
    if len(d) < SHADOW_NEED:
        return out + [f"  → belum cukup data ({len(d)}/{SHADOW_NEED} jendela)"]
    m = sum(d) / len(d)
    se = math.sqrt(sum((x - m) ** 2 for x in d) / (len(d) - 1) / len(d))
    word = "belum jelas bedanya" if abs(m) < 2.5 * se else "bayangan lebih tepat" if m > 0 else "model lama lebih tepat"
    return out + [f"  → {word}"]


def mix_up(p_up, quotes):
    """Peluang Up gabungan bot + harga Phantom; None bila harga tidak lengkap/janggal."""
    up, down = quotes.get("UP"), quotes.get("DOWN")
    if not up or not down or not 0.98 <= up + down <= 1.08:
        return None
    lg = lambda p: math.log(clip(p, 0.01, 0.99) / (1 - clip(p, 0.01, 0.99)))
    return 1 / (1 + math.exp(-(VALUE_W_BOT * lg(p_up) + VALUE_W_MKT * lg((up + 1 - down) / 2))))


def value_pick(p_up, quotes):
    """(sisi, peluang, harga, batas) bila harga Phantom cukup di bawah peluang gabungan; selain itu None."""
    m = mix_up(p_up, quotes)
    if m is None:
        return None
    edge, side, p = max((m - quotes["UP"], "UP", m), (1 - m - quotes["DOWN"], "DOWN", 1 - m))
    ask = quotes[side]
    if edge < VALUE_EDGE or not 0.10 <= ask <= 0.90:
        return None
    return side, p, ask, p - VALUE_EDGE


def silent_record(window_start, off):
    """Rekam bacaan bot & harga Phantom tanpa mengirim pesan; harga dicek lagi beberapa detik kemudian."""
    picks = []
    for coin, sym in COINS.items():
        if time.time() > window_start + WINDOW - 10:
            break                       # terlalu dekat penutupan
        market = world_market(coin, window_start)
        if not market:
            continue
        try:
            spot = fetch_klines(sym, limit=HISTORY)
            btc = spot if coin == "BTC" else fetch_klines(COINS["BTC"], limit=HISTORY)
            perp = None
            if PERP_OK["ok"]:
                try:
                    perp = fetch_perp_klines(sym, limit=HISTORY)
                except Exception:
                    perp = None
            snap = mid_snapshot(coin, window_start, int(time.time() * 1000), spot, btc, perp)
        except Exception as e:
            log(f"rekam {coin}: {e}")
            continue
        q = world_quotes(market)
        record_quote(window_start, coin, f"u{off}", market, q, price=snap["price"], ptb=snap["ptb"],
                     p_up=snap["p_up"], tier="diam")
        pick = value_pick(snap["p_up"], q)
        if pick:
            picks.append((coin, market, snap["p_up"], pick))
    if picks:
        later(time.time() + min(VALUE_DELAY, 5), recheck_value, window_start, picks, f"cek{off}")


def recheck_value(window_start, picks, kind="nilai2"):
    """Harga yang masih bisa dibeli beberapa detik setelah pesan 💎 terkirim (ukuran yang jujur)."""
    if time.time() > window_start + WINDOW - 2:
        return
    for coin, market, p_up, (side, p, _, lim) in picks:
        record_quote(window_start, coin, kind, market, world_quotes(market), p_up=p_up,
                     conf=p, side=side, tier="nilai", lim=lim)


def market_tag(ask, limit):
    """Teks harga Phantom + ⭐ bila di bawah batas masuk."""
    if ask is None:
        return ""
    return f" · Phantom {fmt_pct(ask)}" + (" ⭐" if ask <= limit else "")


# ---------------------------------------------------------------------------
# Sinyal
# ---------------------------------------------------------------------------

def series(candles, now_ms):
    closed = [k for k in candles if k[6] < now_ms]
    closes = [k[4] for k in closed]
    if candles and candles[-1][6] >= now_ms:
        closes.append(candles[-1][4])          # harga saat ini (candle berjalan)
    return closes, [k[5] for k in closed], [k[7] for k in closed]


def shock_ratio(closes):
    """Gejolak 3 menit terakhir dibanding normal 30 menit (≥3 = lonjakan tiba-tiba, mis. berita)."""
    c = closes[-34:]
    if len(c) < 34:
        return 0.0
    base = stdev_logret(c[:-3])
    r = [math.log(c[i] / c[i - 1]) for i in range(len(c) - 3, len(c))]
    return math.sqrt(sum(x * x for x in r) / 3) / base


def near_funding(window_start, minutes=5):
    """Jendela dekat pergantian funding futures (00:00, 08:00, 16:00 UTC = 07:00, 15:00, 23:00 WIB)."""
    m = (window_start % 86400) / 60
    return min(abs(m - f) for f in (0, 480, 960, 1440)) <= minutes


def make_signal(coin, candles, btc_candles, window_start, now_ms=None, ob_imb=None, perp_candles=None):
    now_ms = now_ms or int(time.time() * 1000)
    closes, vols, tbvs = series(candles, now_ms)
    if len(closes) < 62 or len(vols) < 23:
        return None
    btc_closes = series(btc_candles, now_ms)[0] if (coin != "BTC" and btc_candles) else None
    perp = series(perp_candles, now_ms) if perp_candles else None
    f, vol = compute_features(closes, vols, tbvs, window_start, btc_closes, perp)
    model = MODELS[coin]
    p_up = predict(model, f)
    if ob_imb is not None and OB_WEIGHT:
        z = math.log(p_up / (1 - p_up)) + OB_WEIGHT * ob_imb * 5
        p_up = 1 / (1 + math.exp(-z))
    direction = "UP" if p_up >= 0.5 else "DOWN"
    conf = max(p_up, 1 - p_up)
    coin_env = os.environ.get(f"{coin}_MIN_CONFIDENCE")
    if coin_env:
        threshold = float(coin_env)
    elif coin in COIN_FLOORS and "MIN_CONF_FLOOR" not in os.environ:
        threshold = COIN_FLOORS[coin]        # terbukti di data live; dipakai apa adanya
    else:
        threshold = max(MIN_CONF_OVERRIDE or model.get("threshold", 0.55), MIN_CONF_FLOOR)
    reason = ""
    if not model.get("enabled", True) and not FORCE_ALL:
        direction, reason = "SKIP", "nonaktif"
    elif conf < threshold:
        direction, reason = "SKIP", "lemah"
    elif SKIP_LOW_VOL and model.get("vol_p20") and vol < model["vol_p20"]:
        direction, reason = "SKIP", "pasar sepi"
    elif SHOCK_RATIO and shock_ratio(closes) > SHOCK_RATIO:
        direction, reason = "SKIP", "bergejolak"
    elif FUNDING_SKIP and near_funding(window_start):
        direction, reason = "SKIP", "jam funding"
    shown = calibrate("sig", conf)
    return {
        "direction": direction, "lean": "UP" if p_up >= 0.5 else "DOWN", "threshold": threshold,
        "confidence": round(conf, 4), "p_up": round(p_up, 4),
        "shown": round(shown, 4), "max_buy": round(entry_limit(shown), 2), "price": closes[-1],
        "vol": vol, "reason": reason, "ob": None if ob_imb is None else round(ob_imb, 3),
        "features": {k: round(v, 3) for k, v in f.items()},
        "raw": f, "btc_vol": stdev_logret(btc_closes[-31:]) if btc_closes else None,
        "risky": bool((SHOCK_RATIO and shock_ratio(closes) > SHOCK_RATIO)
                      or (FUNDING_SKIP and near_funding(window_start))),
    }


PERP_OK = {"ok": True, "since": 0}


def compute_all(window_start=None):
    now_ms = int(time.time() * 1000)
    window_start = window_start or (now_ms // 1000 // WINDOW + 1) * WINDOW
    raw, perp = {}, {}
    for coin, sym in COINS.items():
        try:
            raw[coin] = fetch_klines(sym, limit=HISTORY)
        except Exception as e:
            log(f"{coin}: {e}")
            raw[coin] = None
        # Data futures opsional; jika diblokir, coba lagi 1 jam kemudian
        if PERP_OK["ok"] or time.time() - PERP_OK["since"] > 3600:
            try:
                perp[coin] = fetch_perp_klines(sym, limit=HISTORY)
                PERP_OK["ok"] = True
            except Exception as e:
                if PERP_OK["ok"]:
                    log(f"Data futures tidak tersedia ({e}); fitur futures dianggap netral")
                PERP_OK.update(ok=False, since=time.time())
    signals = {}
    for coin, sym in COINS.items():
        if not raw[coin]:
            signals[coin] = None
            continue
        ob = None
        if OB_WEIGHT:
            try:
                ob = fetch_orderbook_imbalance(sym)
            except Exception as e:
                log(f"order book {coin}: {e}")
        try:
            signals[coin] = make_signal(coin, raw[coin], raw.get("BTC"), window_start,
                                        now_ms, ob, perp.get(coin))
        except Exception as e:
            log(f"sinyal {coin}: {e}")
            signals[coin] = None
    return signals


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def tg(method, timeout=15, **params):
    return http_json(f"https://api.telegram.org/bot{TOKEN}/{method}", data=params, timeout=timeout)


def send(chat_id, text):
    try:
        tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
           disable_web_page_preview="true")
    except urllib.error.HTTPError as e:
        log(f"Gagal kirim ke {chat_id}: {e.code} {e.read()[:200]!r}")
    except Exception as e:
        log(f"Gagal kirim ke {chat_id}: {e}")


def broadcast(text):
    with lock:
        ids = list(state["chat_ids"])
    for cid in ids:
        send(cid, text)


# ---------------------------------------------------------------------------
# Format pesan
# ---------------------------------------------------------------------------

ICON = {"UP": "🟢", "DOWN": "🔴", "SKIP": "⚪"}
WORD = {"UP": "NAIK", "DOWN": "TURUN", "SKIP": "SKIP"}
SIDE = {"UP": "Up", "DOWN": "Down"}


def fmt_price(p):
    if p >= 1000:
        return f"${p:,.0f}"
    if p >= 10:
        return f"${p:,.2f}"
    return f"${p:,.4f}"


def fmt_pct(x):
    return f"{x*100:.0f}%"


def fmt_window(start_ts):
    a = datetime.fromtimestamp(start_ts, WIB)
    return f"{a:%H:%M} – {a + timedelta(seconds=WINDOW):%H:%M} WIB"


def fmt_change(x):
    """Perubahan persen dengan koma desimal, mis. −0,15%."""
    return f"{x * 100:+.2f}%".replace(".", ",").replace("-", "−")


SEP = "─────────────"
def coin_title(coin):
    return f"<b>{coin}</b>"


def is_watch(s):
    return bool(s) and s["direction"] == "SKIP" and s.get("reason") == "lemah" and s["confidence"] >= PANTAU_MIN


def format_signals(window_start, signals, title="⏱ SINYAL 5 MENIT"):
    lines = [f"<b>{title}</b>", f"🕐 {fmt_window(window_start)}", ""]
    active = [(c, s) for c, s in signals.items() if s and s["direction"] != "SKIP"]
    skipped = [(c, s) for c, s in signals.items() if not s or s["direction"] == "SKIP"]

    if active:
        for coin, s in active:
            d = s["direction"]
            lines += [
                SEP,
                f"{ICON[d]} {coin_title(coin)} · <b>{WORD[d]}</b>",
                f"Keyakinan bot: {fmt_pct(s.get('shown', s['confidence']))}",
                f"👉 Masuk <b>{SIDE[d]}</b> jika di Phantom <b>≤ {fmt_pct(s['max_buy'])}</b>"
                + market_tag(s.get("ask"), s["max_buy"]) if MAIN_ENTRY else
                "ℹ️ <i>Info arah saja — belum terbukti untung, tunggu 💎</i>",
                "",
            ]
    else:
        lines += [SEP, "😴 <b>Tidak ada sinyal utama</b> — lewati jendela ini.", ""]

    watch = [(c, s) for c, s in signals.items() if is_watch(s)]
    if watch:
        lines += [SEP, "👀 <b>Pantau</b> <i>(belum cukup kuat — bukan rekomendasi masuk)</i>"]
        for coin, s in watch:
            lines.append(f"   {coin} — {WORD[s['lean']]} {fmt_pct(s['confidence'])}"
                         f" (ambang {fmt_pct(s['threshold'])})")
        lines.append("")
    skipped = [(c, s) for c, s in skipped if not is_watch(s)]

    if skipped:
        lines += [SEP, "⚪ <b>Lewati</b>"]
        for coin, s in skipped:
            if not s:
                lines.append(f"   {coin} — data gagal")
            elif s["reason"] == "nonaktif":
                lines.append(f"   {coin} — nonaktif")
            elif s["reason"] in ("bergejolak", "jam funding", "pasar sepi"):
                lines.append(f"   {coin} — {s['reason']}")
            else:
                lines.append(f"   {coin} — lemah ({fmt_pct(s['confidence'])})")
        lines.append("")

    lines.append(f"<i>{'Model: rumus v1 (belum di-backtest)' if not TRAINED_AT else f'Model dilatih {TRAINED_AT}'}</i>")
    if not PERP_OK["ok"]:
        lines.append("⚠️ <i>Data futures Binance tidak tersedia; akurasi bisa lebih rendah.</i>")
    return "\n".join(lines)


def stats_text():
    with lock:
        hist = list(state["history"])
        mids = list(state["mid_history"])
        unders = list(state["under_history"])
    if not hist and not mids:
        return "Belum ada sinyal yang selesai dinilai. Tunggu beberapa jendela 5 menit."
    now = time.time()

    def summ(rows):
        n = len(rows)
        w = sum(1 for r in rows if r["win"])
        return n, (w / n * 100 if n else 0)

    out = ["<b>📊 Akurasi sinyal awal (SKIP tidak dihitung)</b>", "<pre>",
           f"{'Koin':<5}{'24 jam':>13}{'Semua':>14}"]
    for coin in list(COINS) + ["ALL"]:
        rows = [r for r in hist if coin == "ALL" or r["coin"] == coin]
        day = [r for r in rows if now - r["window"] < 86400]
        n1, p1 = summ(day)
        n2, p2 = summ(rows)
        a = f"{p1:.0f}% ({n1})" if n1 else "-"
        b = f"{p2:.0f}% ({n2})" if n2 else "-"
        out.append(f"{coin:<5}{a:>13}{b:>14}")
    vers = []
    for r in hist:
        v = r.get("v", "lama")
        if v not in vers:
            vers.append(v)
    if len(vers) > 1 or vers[:1] != ["lama"]:
        out += ["", "Per versi bot:"]
        for v in vers[-4:]:
            n, p_ = summ([r for r in hist if r.get("v", "lama") == v])
            out.append(f"  {v:<6} {p_:4.0f}%  (n={n})")
    with lock:
        wh = list(state["watch_history"])
    if wh:
        n, p_ = summ(wh)
        out += ["", f"👀 Pantau ({fmt_pct(PANTAU_MIN)}–ambang): {p_:.0f}%  (n={n})"]
    out += ["", "Per keyakinan (semua koin):"]
    for lo, hi in [(0.50, 0.55), (0.55, 0.58), (0.58, 0.62), (0.62, 1.01)]:
        rows = [r for r in hist if lo <= r["confidence"] < hi]
        n, p = summ(rows)
        label = f"{lo*100:.0f}–{min(hi, 1)*100:.0f}%"
        out.append(f"  {label:<8} {p:4.0f}%  (n={n})" if n else f"  {label:<8}    -")
    out.append("</pre>")
    if mids:
        out += ["<b>⏳ Ketepatan update tengah jendela</b>", "<pre>",
                "Keyakinan  janji  nyata   n"]
        for lo, hi in [(0.5, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 1.01)]:
            rows = [r for r in mids if lo <= r["conf"] < hi]
            if rows:
                avg = sum(r["conf"] for r in rows) / len(rows) * 100
                n, p = summ(rows)
                out.append(f"{lo*100:.0f}–{min(hi,1)*100:.0f}%   {avg:4.0f}%  {p:4.0f}%  {n}")
        out += ["", "Per koin (60–90%, rentang yang biasa dipakai):"]
        for coin in COINS:
            rows = [r for r in mids if r["coin"] == coin and 0.6 <= r["conf"] < 0.9]
            if rows:
                avg = sum(r["conf"] for r in rows) / len(rows) * 100
                n, p = summ(rows)
                out.append(f"  {coin:<4} janji {avg:3.0f}% · nyata {p:3.0f}% (n={n})")
        out.append("</pre>")
        out.append("<i>Jika 'nyata' ≈ 'janji', angka di pesan ⏳ bisa dipercaya.</i>")
    if unders:
        out += ["<b>🎯 Sisi murah (underdog)</b>", "<pre>", "Menang di akhir:", "Wajar     janji  nyata   n"]
        for lo, hi in [(0.05, 0.15), (0.15, 0.25), (0.25, 0.35), (0.35, 0.46)]:
            rows = [r for r in unders if lo <= r["p"] < hi]
            if rows:
                avg = sum(r["p"] for r in rows) / len(rows) * 100
                act = sum(r["win"] for r in rows) / len(rows) * 100
                out.append(f"{lo*100:.0f}–{min(hi,0.45)*100:.0f}%   {avg:4.0f}%  {act:4.0f}%  {len(rows)}")
        out += ["", "Naik ke target (bisa dijual):", "Peluang   janji  nyata   n"]
        for lo, hi in [(0, 0.2), (0.2, 0.4), (0.4, 0.6), (0.6, 0.8), (0.8, 1.01)]:
            rows = [r for r in unders if lo <= r["t"] < hi]
            if rows:
                avg = sum(r["t"] for r in rows) / len(rows) * 100
                act = sum(r["touched"] for r in rows) / len(rows) * 100
                out.append(f"{lo*100:.0f}–{min(hi,1)*100:.0f}%   {avg:4.0f}%  {act:4.0f}%  {len(rows)}")
        out.append("</pre>")
        out.append("<i>'Naik ke target' dicek dari update ⏳ berikutnya & hasil akhir, jadi angka "
                   "nyata cenderung lebih rendah dari kenyataan di Phantom (pergerakan di antara update tidak terlihat).</i>")
    with lock:
        sims = list(state["trade_sim"])
    if sims:
        out += ["<b>💰 Simulasi: masuk hanya saat ⭐ ($1 per posisi)</b>", "<pre>",
                "Jenis    n    menang  profit"]
        for kind in ("awal", "update", "murah", "SEMUA"):
            rows = [r for r in sims if kind == "SEMUA" or r["kind"] == kind]
            if rows:
                pnl = sum((1 / r["ask"] - 1) if r["win"] else -1 for r in rows)
                wr = sum(r["win"] for r in rows) / len(rows) * 100
                out.append(f"{kind:<7}{len(rows):>4}   {wr:4.0f}%  {pnl:+7.2f}$")
        out.append("</pre>")
        out.append("<i>Profit = andai Anda masuk $1 di harga Phantom saat itu, ditahan sampai akhir.</i>")
    out.append("<i>Akurasi harus lebih tinggi dari harga yang Anda bayar (mis. bayar 55% di Phantom → butuh akurasi &gt;55%).</i>")
    return "\n".join(out)


def status_text():
    with lock:
        n_hist, n_mid = len(state["history"]), len(state["mid_history"])
        subs = len(state["chat_ids"])
    if not WORLD_API_KEY:
        world = "belum aktif (isi WORLD_API_KEY di .env)"
    elif WORLD["ok"] is None:
        world = "menunggu jendela berikutnya"
    elif WORLD["ok"] and not WORLD["err"]:
        world = "✅ terhubung"
    else:
        world = f"⚠️ {WORLD['err'] or 'gagal'}"
    lines = [
        f"<b>🩺 STATUS BOT {VERSION}</b>", "",
        f"Model: {TRAINED_AT or 'rumus v1 (belum di-backtest)'}",
        f"Koin: {' · '.join(COINS)}",
        f"Pelanggan: {subs}",
        "",
        f"Data futures: {'✅' if PERP_OK['ok'] else '⚠️ tidak tersedia'}",
        f"Data 1 detik: {'✅' if SEC_OK['ok'] else ('menunggu update ⏳' if SEC_OK['ok'] is None else '⚠️ tidak tersedia')}",
        f"World/Phantom: {world}",
        "",
        f"Hasil TWAP: {TWAP_SEC} dtk · Update ⏳: {', '.join(str(x) for x in MID_UPDATES)} dtk",
        f"Filter: gejolak {'≥' + str(SHOCK_RATIO) + '×' if SHOCK_RATIO else 'mati'} · "
        f"jam funding {'aktif' if FUNDING_SKIP else 'mati'}",
        "Ambang minimum sinyal utama: " + " · ".join(
            f"{c} {fmt_pct(COIN_FLOORS.get(c, MIN_CONF_FLOOR))}" for c in COINS),
        f"Pantau mulai: {fmt_pct(PANTAU_MIN)}",
        f"Model bayangan: {(_shadow['id'] if shadow_models() else 'belum ada / sedang dilatih') if SHADOW else 'mati'}",
        f"Kalibrasi live: {'aktif' if CALIBRATE else 'mati'} ({n_hist} sinyal, {n_mid} update tercatat)",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Putaran: sinyal, update tengah jendela, penilaian
# ---------------------------------------------------------------------------

def signal_round(window_start):
    signals = compute_all(window_start)
    if MAIN_ENTRY:
        stop_at = time.time() + 8      # World lambat/membatasi? kirim sinyal tanpa menunggu harga
        for c, s in signals.items():
            if s and s["direction"] != "SKIP" and time.time() < stop_at:
                m = world_market(c, window_start)
                if m:
                    s["ask"] = world_quotes(m).get(s["direction"])
    with lock:
        state["pending"][str(window_start)] = {
            c: dict({k: s.get(k) for k in ("direction", "confidence", "p_up", "max_buy", "ask")}, v=VERSION,
                    tier="utama")
            for c, s in signals.items() if s and s["direction"] != "SKIP"
        }
        state["pending"][str(window_start)].update({
            c: {"direction": s["lean"], "confidence": s["confidence"], "p_up": s["p_up"], "v": VERSION,
                "tier": "pantau"}
            for c, s in signals.items() if is_watch(s)
        })
        save_state()
    log("Sinyal " + fmt_window(window_start) + ": " + ", ".join(
        f"{c}={s['direction']}({s['confidence']:.3f})" if s else f"{c}=ERR"
        for c, s in signals.items()))
    broadcast(format_signals(window_start, signals))
    if WORLD_API_KEY:
        later(window_start + 5, record_signals, window_start, signals)
        if SHADOW and shadow_models():
            later(window_start + 25, shadow_round, window_start, signals)


def record_signals(window_start, signals):
    """Rekam harga Phantom semua koin sesaat setelah jendela buka (sebelumnya market belum punya harga)."""
    for c, s in signals.items():
        m = world_market(c, window_start) if s else None
        if not m:
            continue
        q = world_quotes(m)
        strong = s["direction"] != "SKIP"
        record_quote(window_start, c, "awal", m, q, p_up=s["p_up"], conf=s["confidence"],
                     side=s["direction"] if strong else s.get("lean"),
                     tier="utama" if strong else ("pantau" if is_watch(s) else "lewati"),
                     lim=s.get("max_buy") if strong else None)
        if strong:
            for d in MAIN_DELAYS:
                later(time.time() + d, recheck_main, window_start, c, m, s, d)


_shadow = {"mtime": None, "models": {}, "id": "", "proc": None, "tried": 0.0}


def shadow_models():
    """Model bayangan; dimuat ulang sendiri bila berkasnya berubah."""
    try:
        mtime = os.path.getmtime(SHADOW_FILE)
        if mtime != _shadow["mtime"]:
            with open(SHADOW_FILE, encoding="utf-8") as f:
                data = json.load(f)
            ok = data.get("lead") == LEAD_SECONDS      # dilatih untuk waktu kirim yang sama
            _shadow.update(mtime=mtime, models=data["models"] if ok else {}, id=data.get("trained_at", "?"))
    except FileNotFoundError:
        _shadow.update(mtime=None, models={})
    except Exception as e:
        log(f"Model bayangan tidak terbaca: {e}")
    return _shadow["models"]


def shadow_round(window_start, signals):
    """Tebakan model bayangan, dihitung belakangan tetapi hanya dari data sampai saat sinyal dikirim."""
    models, sec = shadow_models(), {}
    for c in signals:
        try:
            sec[c] = second_stats(fetch_1s(COINS[c], (window_start - (TWAP_SEC or 60)) * 1000, TWAP_SEC or 60),
                                  window_start)
        except Exception as e:
            log(f"bayangan {c}: {e}")
    rows = []
    for c, s in signals.items():
        if not s or c not in models or not sec.get(c) or (c != "BTC" and not sec.get("BTC")):
            continue
        f = dict(s["raw"], **gap_features(s["vol"], sec[c][:2], sec["BTC"][:2] if c != "BTC" else None, s["btc_vol"]))
        rows.append((window_start, c, shadow_predict(models[c], f), int(s["risky"]), _shadow["id"]))
    if rows:
        db_run(lambda con: con.executemany("INSERT OR REPLACE INTO bayangan VALUES(?,?,?,?,?)", rows))


def shadow_train_if_due():
    """Latih model bayangan di proses terpisah berprioritas rendah: pertama kali, lalu tiap 7 hari."""
    script = os.path.join(BASE_DIR, "bayangan.py")
    proc, now = _shadow["proc"], time.time()
    if proc is not None and proc.poll() is None:
        return
    fresh = os.path.exists(SHADOW_FILE) and now - os.path.getmtime(SHADOW_FILE) < 7 * 86400
    if fresh or now - _shadow["tried"] < 3 * 3600 or not os.path.exists(script):
        return
    if subprocess.run(["pgrep", "-f", "backtest.py"], stdout=subprocess.DEVNULL).returncode == 0:
        return                          # tunggu pelatihan model utama selesai
    _shadow["tried"] = now
    with open(os.path.join(BASE_DIR, "bayangan.log"), "w") as out:
        _shadow["proc"] = subprocess.Popen(["nice", "-n", "19", sys.executable, script], cwd=BASE_DIR,
                                           stdout=out, stderr=subprocess.STDOUT)
    log("Pelatihan model bayangan dimulai (lihat bayangan.log).")


def recheck_main(window_start, coin, market, s, delay):
    """Uji jeda: harga sinyal utama `delay` detik setelah pembacaan pertama. Tidak mengirim pesan."""
    q = world_quotes(market)
    if "UP_BID" not in q or time.time() > window_start + WINDOW - 10:
        return                          # API gagal dibaca: jangan dihitung sebagai "tidak bisa dibeli"
    record_quote(window_start, coin, f"masuk{delay}", market, q, p_up=s["p_up"], conf=s["confidence"],
                 side=s["direction"], tier="utama", lim=s.get("max_buy"))


def mid_snapshot(coin, window_start, now_ms, spot, btc, perp, market=None):
    """
    Harga sekarang vs Price to Beat dan peluang Up.
    - Harga & volatilitas dari candle 1 detik bila tersedia (lebih segar).
    - Price to Beat: angka resmi World bila ada API key; selain itu perkiraan
      rata-rata 60 detik sebelum jendela (cara Chainlink TWAP).
    - Peluang memakai model gabungan bila backtest membuktikan lebih tepat.
    """
    closes, vols, tbvs = series(spot, now_ms)
    btc_closes = series(btc, now_ms)[0] if (coin != "BTC" and btc) else None
    p_series = series(perp, now_ms) if perp else None
    f, vol = compute_features(closes, vols, tbvs, window_start, btc_closes, p_series)
    price = closes[-1]
    ws_ms = window_start * 1000
    sec = None
    try:
        sec = fetch_1s(COINS[coin], ws_ms - max(TWAP_SEC, 1) * 1000)
        sec = [k for k in sec if k[0] <= now_ms]
    except Exception as e:
        if SEC_OK["ok"] is not False:
            log(f"Data 1 detik tidak tersedia ({e}); memakai candle 1 menit")
        SEC_OK["ok"] = False
    if sec:
        price = sec[-1][4]
        pts = [k[4] for k in sec if k[0] >= now_ms - 180_000][::5]
        if len(pts) > 10:
            vs = stdev_logret(pts) * math.sqrt(12)          # sampel 5 dtk -> per menit
            vol = math.sqrt(0.5 * vol * vol + 0.5 * vs * vs)
    # Price to Beat
    ptb, src = None, "perkiraan"
    if market:
        ptb = None  # pakai harga batas Binance
        if ptb:
            src = "resmi"
    if ptb is None and sec and TWAP_SEC > 0:
        pre = [k[4] for k in sec if ws_ms - TWAP_SEC * 1000 <= k[0] < ws_ms]
        if len(pre) >= TWAP_SEC * 0.5:
            ptb = sum(pre) / len(pre)
    if ptb is None:
        prev = next((x for x in spot if x[0] == ws_ms - 60_000), None)
        first = next((x for x in spot if x[0] == ws_ms), None)
        if TWAP_SEC > 0 and prev:
            ptb = (prev[1] + prev[4]) / 2
        elif first:
            ptb = first[1]
        else:
            raise RuntimeError("candle awal jendela tidak ada")
    left = window_start + WINDOW - now_ms / 1000
    known = None
    if sec and TWAP_SEC > 0 and left < TWAP_SEC:
        kp = [k[4] for k in sec if k[0] >= ws_ms + (WINDOW - TWAP_SEC) * 1000]
        known = sum(kp) / len(kp) if kp else None
    f["dist_z"] = dist_z(price, ptb, vol, left, known)
    mid = MODELS[coin].get("mid")
    if mid and mid.get("use"):
        p_up, how = predict(mid, f), "gabungan"
    else:
        p_up, how = norm_cdf(f["dist_z"]), "jarak"
    return {"price": price, "ptb": ptb, "p_up": p_up, "how": how, "vol": vol, "known": known,
            "src": src, "left": left}


def mid_update(window_start, off_plan=0):
    now_ms = int(time.time() * 1000)
    with lock:
        pend = state["pending"].get(str(window_start), {})
    data = {}
    for coin, sym in COINS.items():
        try:
            data[coin] = fetch_klines(sym, limit=HISTORY)
        except Exception as e:
            log(f"update {coin}: {e}")
    lines, record, picks = [], {}, []
    for coin, sym in COINS.items():
        if coin not in data:
            continue
        perp = None
        if PERP_OK["ok"]:
            try:
                perp = fetch_perp_klines(sym, limit=HISTORY)
            except Exception:
                perp = None
        market = world_market(coin, window_start)
        try:
            snap = mid_snapshot(coin, window_start, int(time.time() * 1000), data[coin], data.get("BTC"), perp, market)
        except Exception as e:
            log(f"update {coin}: {e}")
            continue
        price, ptb, p_up, vol = snap["price"], snap["ptb"], snap["p_up"], snap["vol"]
        quotes = world_quotes(market) if market else {}
        record[coin] = round(p_up, 4)
        side = "UP" if p_up >= 0.5 else "DOWN"
        under = "DOWN" if side == "UP" else "UP"
        p = calibrate("mid", max(p_up, 1 - p_up))
        pu = 1 - p
        left = snap["left"]
        mark = ""
        if coin in pend:
            mark = " ✅" if pend[coin]["direction"] == side else " ⚠️"
        lim = entry_limit(p)
        record_quote(window_start, coin, f"u{off_plan}", market, quotes, price=price, ptb=ptb, p_up=p_up,
                     conf=p, side=side, lim=lim)
        pick = value_pick(p_up, quotes) if off_plan == VALUE_OFF else None
        if pick:
            picks.append((coin, market, p_up, pick))
            record_quote(window_start, coin, "nilai", market, quotes, price=price, ptb=ptb, p_up=p_up,
                         conf=pick[1], side=pick[0], tier="nilai", lim=pick[3])
        # angka yang ditampilkan: gabungan bot + Phantom (lebih tepat daripada masing-masing)
        m = mix_up(p_up, quotes)
        sside, sp = (side, p) if m is None else (("UP", m) if m >= 0.5 else ("DOWN", 1 - m))
        ask = quotes.get(sside)
        block = [
            f"<b>{coin}</b> {fmt_price(price)} ({fmt_change(price / ptb - 1)}){mark}",
            f"{ICON[sside]} {SIDE[sside]} {fmt_pct(sp)}" + (f" · Phantom {fmt_pct(ask)}" if ask else "")
            + (" · 💎" if pick else ""),
        ]
        if quotes:
            record[coin + ":q"] = {"side": side, "p": round(p, 4), "lim": round(lim, 4), "ask": quotes.get(side),
                                   "under": under, "pu": round(pu, 4), "ulim": round(entry_limit(pu), 4),
                                   "uask": quotes.get(under)}
        if UNDERDOG_MIN <= pu <= UNDERDOG_MAX:
            target = min(0.95, pu + TARGET_PP)
            t = touch_prob(price, ptb, vol, left, under == "UP", target, known_avg=snap["known"])
            ulim = entry_limit(pu)
            if SHOW_UNDERDOG:
                block.append(f"🎯 {SIDE[under]} {fmt_pct(pu)} · masuk <b>≤{fmt_pct(ulim)}</b>"
                             + market_tag(quotes.get(under), ulim)
                             + f" · naik ke {fmt_pct(target)}: {fmt_pct(t)}")
            record[coin + ":t"] = [round(pu, 4), round(target, 4), round(t, 4), under]
        block.append("")
        lines += block
    if not lines:
        return
    off = int(now_ms / 1000 - window_start)
    with lock:
        state["mid_pending"].setdefault(str(window_start), []).append([off, record])
        save_state()
    left = window_start + WINDOW - now_ms / 1000
    a = datetime.fromtimestamp(window_start, WIB)
    span = f"{a:%H:%M}–{a + timedelta(seconds=WINDOW):%H:%M}"
    if picks:
        picks.sort(key=lambda x: -(x[3][1] - x[3][2]))      # selisih terbesar di atas
        msg = [f"<b>💎 SINYAL NILAI · {span}</b> <i>(uji coba)</i>", ""]
        for coin, _, _, (vs, vp, vask, vlim) in picks:
            msg += [f"{ICON[vs]} {coin_title(coin)} · <b>{SIDE[vs]}</b>",
                    f"Peluang {fmt_pct(vp)} · Phantom {fmt_pct(vask)}",
                    f"👉 Hanya jika harga masih <b>≤ {fmt_pct(vlim)}</b>", ""]
        msg.append("<i>Harga cepat berubah; lewat batas = lewati. Koin sering bergerak searah, "
                   "pilih satu (teratas). Hasil nyata: /resmi</i>")
        broadcast("\n".join(msg))
        later(time.time() + VALUE_DELAY, recheck_value, window_start, picks)
    head = [f"<b>⏳ UPDATE · sisa {int(left)//60}:{int(left)%60:02d} · {span}</b>", ""]
    foot = ["<i>(%) = perubahan dari batas · ✅/⚠️ = sinyal awal searah/berbalik"
            + (" · 💎 = sinyal nilai" if WORLD_API_KEY else "") + "</i>"]
    broadcast("\n".join(head + lines + foot))


def evaluate_round(window_start):
    key = str(window_start)
    with lock:
        pending = state["pending"].get(key, {})
        mid_pend = state["mid_pending"].get(key, [])
    coins = set(pending)
    for _, rec in mid_pend:
        coins.update(k for k in rec if ":" not in k)
    outcomes = {}
    for coin in coins:
        try:
            ws_ms = window_start * 1000
            k = fetch_klines(COINS[coin], limit=6, start_ms=ws_ms - 60_000)
            if len(k) < 6 or k[0][0] != ws_ms - 60_000 or k[5][0] != ws_ms + 240_000:
                raise RuntimeError("candle jendela belum lengkap")
            if TWAP_SEC > 0:
                # perkiraan TWAP 60 dtk: rata-rata menit sebelum jendela vs menit terakhir
                o, c = (k[0][1] + k[0][4]) / 2, (k[5][1] + k[5][4]) / 2
            else:
                o, c = k[1][1], k[5][4]
            outcomes[coin] = (o, c, "UP" if c >= o else "DOWN")
        except Exception as e:
            log(f"Evaluasi {coin} gagal: {e}")
    if WORLD_API_KEY and outcomes:
        db_run(lambda con: con.executemany("UPDATE official SET binance=? WHERE window=? AND coin=?",
                                           [(v[2], window_start, c) for c, v in outcomes.items()]))
    results, watch = [], []
    for coin, sig in pending.items():
        if coin in outcomes:
            o, c, outcome = outcomes[coin]
            row = (coin, sig, o, c, outcome, outcome == sig["direction"])
            (watch if sig.get("tier") == "pantau" else results).append(row)
    with lock:
        for coin, sig, o, c, outcome, win in watch:
            state["watch_history"].append({"window": window_start, "coin": coin,
                                           "confidence": sig["confidence"], "win": win, "v": VERSION})
        state["watch_history"] = state["watch_history"][-5000:]
        for coin, sig, o, c, outcome, win in results:
            ask = sig.get("ask")
            if ask is not None and sig.get("max_buy") is not None and ask <= sig["max_buy"]:
                state["trade_sim"].append({"window": window_start, "coin": coin, "kind": "awal",
                                           "ask": ask, "win": win})
            state["history"].append({
                "window": window_start, "coin": coin, "direction": sig["direction"],
                "confidence": sig["confidence"], "open": o, "close": c,
                "outcome": outcome, "win": win, "v": sig.get("v", "lama"),
            })
        for idx, (off, rec) in enumerate(mid_pend):
            for coin, val in rec.items():
                if ":" in coin:
                    continue
                if coin in outcomes:
                    up = outcomes[coin][2] == "UP"
                    state["mid_history"].append({
                        "window": window_start, "coin": coin, "off": off,
                        "conf": round(max(val, 1 - val), 4), "win": (val >= 0.5) == up,
                    })
                q = rec.get(coin + ":q")
                if q and coin in outcomes:
                    res = outcomes[coin][2]
                    for kind, sd, ask, lim in (("update", q["side"], q.get("ask"), q["lim"]),
                                               ("murah", q["under"], q.get("uask"), q["ulim"])):
                        if ask is not None and ask <= lim:
                            state["trade_sim"].append({"window": window_start, "coin": coin, "kind": kind,
                                                       "ask": ask, "win": res == sd})
                u = rec.get(coin + ":t")
                if u and coin in outcomes:
                    pu, target, t, side = u
                    won = outcomes[coin][2] == side
                    # tercapai = menang di akhir, atau update ⏳ berikutnya menunjukkan sisi itu ≥ target
                    later = [r2.get(coin) for _, r2 in mid_pend[idx + 1:] if r2.get(coin) is not None]
                    touched = won or any((x if side == "UP" else 1 - x) >= target for x in later)
                    state["under_history"].append({
                        "window": window_start, "coin": coin, "off": off, "p": pu, "target": target,
                        "t": t, "win": won, "touched": touched,
                    })
        state["history"] = state["history"][-5000:]
        state["mid_history"] = state["mid_history"][-20000:]
        state["under_history"] = state["under_history"][-20000:]
        state["trade_sim"] = state["trade_sim"][-20000:]
        state["pending"].pop(key, None)
        state["mid_pending"].pop(key, None)
        for store in (state["pending"], state["mid_pending"]):
            for k2 in list(store):
                if int(k2) < time.time() - 3600:
                    store.pop(k2, None)
        save_state()
        rebuild_calibration()
    if (results or watch) and SEND_RESULTS:
        wins = sum(1 for r in results if r[5])
        lines = ["<b>📋 HASIL</b>", f"🕐 {fmt_window(window_start)}", ""]
        for coin, sig, o, c, outcome, win in results:
            lines += [
                f"{'✅' if win else '❌'} {coin_title(coin)} · {'BENAR' if win else 'SALAH'}",
                f"   Sinyal {WORD[sig['direction']]} → hasil {WORD[outcome]} ({fmt_change((c - o) / o)})",
                "",
            ]
        if watch:
            lines.append("👀 Pantau: " + " · ".join(f"{c} {'✅' if w else '❌'}" for c, _, _, _, _, w in watch))
            lines.append("")
        if results:
            lines.append(f"<i>Sinyal utama: {wins} dari {len(results)} benar · /stats untuk akurasi total</i>")
        else:
            lines.append("<i>Tidak ada sinyal utama di jendela ini · /stats untuk akurasi total</i>")
        broadcast("\n".join(lines))


# ---------------------------------------------------------------------------
# Perintah Telegram
# ---------------------------------------------------------------------------

HELP = (
    "<b>🤖 Bot Sinyal 5 Menit v7</b>\n"
    + " · ".join(COINS) + "\n\n"
    "<b>⏱ Sinyal</b> — ±" + str(LEAD_SECONDS) + " detik sebelum tiap jendela\n"
    "🟢 NAIK → condong Up\n"
    "🔴 TURUN → condong Down\n"
    "👀 Pantau · ⚪ Lewati → sinyal lemah\n"
    "<i>Sinyal awal hanya info arah: di data 18–25 Des belum menguntungkan.</i>\n\n"
    "<b>⏳ Update</b> — 2× per jendela (sisa 4:00 dan 2:00)\n"
    "Peluang gabungan bot + harga Phantom.\n\n"
    "<b>💎 Sinyal nilai</b> <i>(uji coba)</i> — sisa 2:00\n"
    "Muncul hanya saat harga Phantom jelas lebih murah dari peluangnya. "
    "Masuk hanya jika harganya masih di bawah batas.\n\n"
    "<b>Perintah</b>\n"
    "/now — bacaan sekarang\n"
    "/stats — akurasi (dinilai dari Binance)\n"
    "/resmi — akurasi menurut hasil resmi Phantom\n"
    "/stop — berhenti · /start — langganan\n\n"
    "<i>Bukan saran keuangan. Gerak 5 menit sangat acak.</i>"
)


BOT_COMMANDS = [
    ("now", "🔎 Bacaan pasar sekarang"),
    ("stats", "📊 Akurasi sinyal & update"),
    ("resmi", "🏛 Akurasi menurut hasil resmi Phantom"),
    ("status", "🩺 Kondisi bot & koneksi data"),
    ("help", "❓ Arti simbol & cara pakai"),
    ("start", "✅ Mulai terima sinyal"),
    ("stop", "⏸ Berhenti terima sinyal"),
]


def register_commands():
    """Daftarkan perintah agar Telegram menampilkan saran saat mengetik '/'."""
    try:
        tg("setMyCommands", commands=json.dumps(
            [{"command": c, "description": d} for c, d in BOT_COMMANDS], ensure_ascii=False))
        log("Daftar perintah Telegram diperbarui.")
    except Exception as e:
        log(f"Gagal mendaftarkan perintah: {e}")


def handle(chat_id, text):
    cmd = text.strip().split()[0].split("@")[0].lower() if text.strip() else ""
    if ALLOWED_CHAT_IDS and chat_id not in ALLOWED_CHAT_IDS:
        send(chat_id, f"Bot ini privat. Chat ID Anda: <code>{chat_id}</code>")
        return
    if cmd == "/start":
        with lock:
            if chat_id not in state["chat_ids"]:
                state["chat_ids"].append(chat_id)
                save_state()
        send(chat_id, HELP + f"\n\n✅ Berlangganan. Chat ID Anda: <code>{chat_id}</code>")
    elif cmd == "/stop":
        with lock:
            if chat_id in state["chat_ids"]:
                state["chat_ids"].remove(chat_id)
                save_state()
        send(chat_id, "Berhenti berlangganan. Ketik /start untuk aktif lagi.")
    elif cmd == "/now":
        nb = (int(time.time()) // WINDOW + 1) * WINDOW
        send(chat_id, format_signals(nb, compute_all(nb), title="🔎 BACAAN SEKARANG"))
    elif cmd == "/stats":
        send(chat_id, stats_text())
    elif cmd == "/resmi":
        send(chat_id, official_text() if WORLD_API_KEY else "Butuh WORLD_API_KEY di .env")
    elif cmd == "/status":
        send(chat_id, status_text())
    else:
        send(chat_id, HELP)


def poll_loop():
    while True:
        try:
            res = http_json(f"https://api.telegram.org/bot{TOKEN}/getUpdates",
                            data={"offset": state["offset"], "timeout": 30,
                                  "allowed_updates": '["message"]'}, timeout=40)
        except Exception as e:
            log(f"getUpdates gagal: {e}")
            time.sleep(5)
            continue
        for upd in res.get("result", []):
            with lock:
                state["offset"] = upd["update_id"] + 1
                save_state()
            msg = upd.get("message") or {}
            if msg.get("text") and msg.get("chat", {}).get("id"):
                try:
                    handle(msg["chat"]["id"], msg["text"])
                except Exception as e:
                    log(f"Error perintah: {e}")


# ---------------------------------------------------------------------------
# Jadwal
# ---------------------------------------------------------------------------

def later(at_ts, fn, *args):
    def run():
        try:
            fn(*args)
        except Exception as e:
            log(f"{fn.__name__} gagal: {e}")
    threading.Timer(max(1, at_ts - time.time()), run).start()


def schedule_loop():
    while True:
        now = time.time()
        ws = (int(now) // WINDOW + 1) * WINDOW
        send_at = ws - LEAD_SECONDS
        if send_at < now:
            ws += WINDOW
            send_at = ws - LEAD_SECONDS
        while time.time() < send_at:
            time.sleep(min(5, max(0.05, send_at - time.time())))
        try:
            signal_round(ws)
        except Exception as e:
            log(f"Putaran sinyal gagal: {e}")
        for off in MID_UPDATES:
            if 0 < off < WINDOW:
                later(ws + off, mid_update, ws, off)
        if WORLD_API_KEY:
            for off in SILENT_OFFS:
                if 0 < off < WINDOW - 15:
                    later(ws + off, silent_record, ws, off)
        later(ws + WINDOW + 8, evaluate_round, ws)
        if WORLD_API_KEY:
            later(ws + WINDOW + 100, settle_official)
            if SHADOW:
                try:
                    shadow_train_if_due()
                except Exception as e:
                    log(f"Pelatihan bayangan gagal dimulai: {e}")


def announce_update():
    """Kabari pelanggan sekali bila kode bot berubah atau model selesai dilatih."""
    with open(os.path.abspath(__file__), "rb") as fh:
        code = hashlib.sha256(fh.read()).hexdigest()
    with lock:
        new_code = state.get("seen_code") != code
        new_model = bool(TRAINED_AT) and state.get("seen_model") != TRAINED_AT
    if not (new_code or new_model):
        return
    lines = []
    if new_code:
        lines.append(f"🔄 <b>Bot diperbarui</b> — versi {VERSION} sudah berjalan.")
    if new_model:
        lines.append(f"✅ <b>Pelatihan selesai</b> — model {TRAINED_AT} WIB sudah dipakai.")
    elif TRAINED_AT:
        lines.append(f"Model tetap: {TRAINED_AT} WIB.")
    broadcast("\n".join(lines))
    with lock:
        state["seen_code"], state["seen_model"] = code, TRAINED_AT
        save_state()


def main():
    if "--dry-run" in sys.argv:
        nb = (int(time.time()) // WINDOW + 1) * WINDOW
        sig = compute_all(nb)
        txt = format_signals(nb, sig)
        for tag in ("<pre>", "</pre>", "<b>", "</b>", "<i>", "</i>"):
            txt = txt.replace(tag, "")
        print(txt)
        print("Model:", f"weights.json ({TRAINED_AT})" if TRAINED_AT else "rumus v1 (jalankan backtest.py)")
        for c, s in sig.items():
            print(c, s)
        return
    if not TOKEN:
        sys.exit("TELEGRAM_BOT_TOKEN belum diisi di file .env")
    rebuild_calibration()
    me = tg("getMe")["result"]
    register_commands()
    log(f"Bot @{me['username']} berjalan (v7, model: {TRAINED_AT or 'rumus v1'}).")
    with lock:
        for cid in ALLOWED_CHAT_IDS:
            if cid not in state["chat_ids"]:
                state["chat_ids"].append(cid)
        save_state()
    announce_update()
    threading.Thread(target=poll_loop, daemon=True).start()
    schedule_loop()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Dihentikan.")
        os._exit(0)
