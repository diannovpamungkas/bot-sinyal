#!/usr/bin/env python3
"""
Bot Sinyal Prediction Market 5 Menit — BTC, ETH, SOL, XRP, HYPE  (versi 6)
===========================================================================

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

import json
import math
import os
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
FORCE_ALL = os.environ.get("FORCE_ALL", "0") == "1"     # 1 = beri sinyal walau koin dinonaktifkan
LEAD_SECONDS = int(env_float("LEAD_SECONDS", "20"))     # kirim N detik sebelum jendela
SEND_RESULTS = os.environ.get("SEND_RESULTS", "1") == "1"
FEE_MARGIN = env_float("FEE_MARGIN", "0.03")           # cadangan biaya/spread untuk batas beli
UNDERDOG_MIN = env_float("UNDERDOG_MIN", "0.08")       # sisi murah ditampilkan bila peluang wajarnya di antara
UNDERDOG_MAX = env_float("UNDERDOG_MAX", "0.45")       #   UNDERDOG_MIN dan UNDERDOG_MAX
TARGET_PP = env_float("TARGET_PP", "0.10")             # target jual: +10 poin persen dari harga wajar
OB_WEIGHT = env_float("OB_WEIGHT", "0")                 # bobot order book (0 = mati)
SKIP_LOW_VOL = os.environ.get("SKIP_LOW_VOL", "0") == "1"
MID_UPDATES = [int(x) for x in os.environ.get("MID_UPDATES", "120,210").replace(" ", "").split(",") if x]

COINS = {c: c + "USDT" for c in
         os.environ.get("COINS", "BTC,ETH,SOL,XRP,HYPE").replace(" ", "").upper().split(",") if c}
COINS.setdefault("BTC", "BTCUSDT")   # BTC selalu dipakai sebagai penunjuk arah
WINDOW = 300
WIB = timezone(timedelta(hours=7))
STATE_FILE = os.path.join(BASE_DIR, "state.json")
WEIGHTS_FILE = os.path.join(BASE_DIR, "weights.json")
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
                         ("mid_pending", {}), ("mid_history", []), ("under_history", [])):
                s.setdefault(k, v)
            return s
        except Exception:
            pass
    return {"chat_ids": [], "pending": {}, "history": [], "offset": 0, "mid_pending": {}, "mid_history": [], "under_history": []}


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


def touch_prob(price, ptb, vol_1m, seconds_left, side_up, target, step=10, sims=1500, seed=None):
    """
    Peluang persentase sisi pilihan (Up bila side_up) MENCAPAI `target` kapan saja
    sebelum jendela selesai, termasuk bila akhirnya menang (persentase -> 100%).
    Simulasi harga acak (random walk) dengan volatilitas 1 menit saat ini.
    """
    import random
    rnd = random.Random(seed)
    n = max(1, int(seconds_left // step))
    sd = vol_1m * math.sqrt(step / 60)
    x0 = math.log(price / ptb)
    hit = 0
    for _ in range(sims):
        x = x0
        reached = False
        for k in range(1, n + 1):
            x += rnd.gauss(0, sd)
            rem = seconds_left - k * step
            if rem <= 0:
                reached = (x >= 0) == side_up
                break
            p_up = norm_cdf(x / (vol_1m * math.sqrt(rem / 60) or 1e-9))
            if (p_up if side_up else 1 - p_up) >= target:
                reached = True
                break
        hit += reached
    return hit / sims


def norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def dist_z(price, ptb, vol_1m, seconds_left):
    """Jarak harga ke Price to Beat dalam satuan 'gerak wajar' selama sisa waktu."""
    sigma = vol_1m * math.sqrt(max(seconds_left, 1) / 60)
    return clip(math.log(price / ptb) / (sigma or 1e-9), -8, 8)


MID_FEATURES = ["dist_z", "mom1", "mom3", "taker3", "perp_taker3", "perp_taker10", "perp_basis", "btc_mom2"]


def prob_up_from_distance(price, ptb, vol_1m, seconds_left):
    """Peluang harga akhir >= Price to Beat, dari jarak saat ini & sisa waktu."""
    if seconds_left <= 0:
        return 1.0 if price >= ptb else 0.0
    sigma = vol_1m * math.sqrt(seconds_left / 60)
    return norm_cdf(math.log(price / ptb) / (sigma or 1e-9))


# ---------------------------------------------------------------------------
# Sinyal
# ---------------------------------------------------------------------------

def series(candles, now_ms):
    closed = [k for k in candles if k[6] < now_ms]
    closes = [k[4] for k in closed]
    if candles and candles[-1][6] >= now_ms:
        closes.append(candles[-1][4])          # harga saat ini (candle berjalan)
    return closes, [k[5] for k in closed], [k[7] for k in closed]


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
    threshold = float(coin_env) if coin_env else (MIN_CONF_OVERRIDE or model.get("threshold", 0.55))
    reason = ""
    if not model.get("enabled", True) and not FORCE_ALL:
        direction, reason = "SKIP", "nonaktif"
    elif conf < threshold:
        direction, reason = "SKIP", "lemah"
    elif SKIP_LOW_VOL and model.get("vol_p20") and vol < model["vol_p20"]:
        direction, reason = "SKIP", "pasar sepi"
    return {
        "direction": direction, "confidence": round(conf, 4), "p_up": round(p_up, 4),
        "max_buy": round(entry_limit(conf), 2), "price": closes[-1],
        "vol": vol, "reason": reason, "ob": None if ob_imb is None else round(ob_imb, 3),
        "features": {k: round(v, 3) for k, v in f.items()},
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
                f"Keyakinan bot: {fmt_pct(s['confidence'])}",
                f"👉 Masuk <b>{SIDE[d]}</b> jika di Phantom <b>≤ {fmt_pct(s['max_buy'])}</b>",
                "",
            ]
    else:
        lines += [SEP, "😴 <b>Tidak ada sinyal</b> — lewati jendela ini.", ""]

    if skipped:
        lines += [SEP, "⚪ <b>Lewati</b>"]
        for coin, s in skipped:
            if not s:
                lines.append(f"   {coin} — data gagal")
            elif s["reason"] == "nonaktif":
                lines.append(f"   {coin} — nonaktif")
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
    out.append("<i>Akurasi harus lebih tinggi dari harga yang Anda bayar (mis. bayar 55% di Phantom → butuh akurasi &gt;55%).</i>")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Putaran: sinyal, update tengah jendela, penilaian
# ---------------------------------------------------------------------------

def signal_round(window_start):
    signals = compute_all(window_start)
    with lock:
        state["pending"][str(window_start)] = {
            c: {k: s[k] for k in ("direction", "confidence", "p_up")}
            for c, s in signals.items() if s and s["direction"] != "SKIP"
        }
        save_state()
    log("Sinyal " + fmt_window(window_start) + ": " + ", ".join(
        f"{c}={s['direction']}({s['confidence']:.3f})" if s else f"{c}=ERR"
        for c, s in signals.items()))
    broadcast(format_signals(window_start, signals))


def mid_snapshot(coin, window_start, now_ms, spot, btc, perp):
    """
    Harga sekarang vs Price to Beat dan peluang Up.
    Bila backtest membuktikan model gabungan lebih tepat, peluang memakai
    jarak ke batas + fitur pasar (tekanan beli futures, momentum, BTC);
    selain itu hanya dari jarak ke batas & sisa waktu.
    """
    first = next((x for x in spot if x[0] == window_start * 1000), None)
    if not first:
        raise RuntimeError("candle awal jendela tidak ada")
    closes, vols, tbvs = series(spot, now_ms)
    btc_closes = series(btc, now_ms)[0] if (coin != "BTC" and btc) else None
    p_series = series(perp, now_ms) if perp else None
    f, vol = compute_features(closes, vols, tbvs, window_start, btc_closes, p_series)
    price, ptb = closes[-1], first[1]
    left = window_start + WINDOW - now_ms / 1000
    f["dist_z"] = dist_z(price, ptb, vol, left)
    mid = MODELS[coin].get("mid")
    if mid and mid.get("use"):
        p_up, how = predict(mid, f), "gabungan"
    else:
        p_up, how = norm_cdf(f["dist_z"]), "jarak"
    return price, ptb, p_up, how, vol


def mid_update(window_start):
    now_ms = int(time.time() * 1000)
    with lock:
        pend = state["pending"].get(str(window_start), {})
    data = {}
    for coin, sym in COINS.items():
        try:
            data[coin] = fetch_klines(sym, limit=HISTORY)
        except Exception as e:
            log(f"update {coin}: {e}")
    lines, record = [], {}
    for coin, sym in COINS.items():
        if coin not in data:
            continue
        perp = None
        if PERP_OK["ok"]:
            try:
                perp = fetch_perp_klines(sym, limit=HISTORY)
            except Exception:
                perp = None
        try:
            price, ptb, p_up, how, vol = mid_snapshot(coin, window_start, now_ms, data[coin], data.get("BTC"), perp)
        except Exception as e:
            log(f"update {coin}: {e}")
            continue
        record[coin] = round(p_up, 4)
        side = "UP" if p_up >= 0.5 else "DOWN"
        under = "DOWN" if side == "UP" else "UP"
        p, pu = max(p_up, 1 - p_up), min(p_up, 1 - p_up)
        left = window_start + WINDOW - now_ms / 1000
        mark = ""
        if coin in pend:
            mark = " ✅" if pend[coin]["direction"] == side else " ⚠️"
        block = [
            f"<b>{coin}</b> {fmt_price(price)} ({fmt_change(price / ptb - 1)}){mark}",
            f"{ICON[side]} {SIDE[side]} {fmt_pct(p)} · masuk <b>≤{fmt_pct(entry_limit(p))}</b>",
        ]
        if UNDERDOG_MIN <= pu <= UNDERDOG_MAX:
            target = min(0.95, pu + TARGET_PP)
            t = touch_prob(price, ptb, vol, left, under == "UP", target)
            block.append(f"🎯 {SIDE[under]} {fmt_pct(pu)} · masuk <b>≤{fmt_pct(entry_limit(pu))}</b>"
                         f" · naik ke {fmt_pct(target)}: {fmt_pct(t)}")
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
    head = [f"<b>⏳ UPDATE · sisa {int(left)//60}:{int(left)%60:02d} · {span}</b>", ""]
    foot = ["<i>(%) = perubahan dari batas · 🎯 = sisi murah · ✅/⚠️ = sinyal awal searah/berbalik</i>"]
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
            k = fetch_klines(COINS[coin], limit=5, start_ms=window_start * 1000)
            if len(k) < 5 or k[0][0] != window_start * 1000:
                raise RuntimeError("candle jendela belum lengkap")
            o, c = k[0][1], k[4][4]
            outcomes[coin] = (o, c, "UP" if c >= o else "DOWN")
        except Exception as e:
            log(f"Evaluasi {coin} gagal: {e}")
    results = []
    for coin, sig in pending.items():
        if coin in outcomes:
            o, c, outcome = outcomes[coin]
            results.append((coin, sig, o, c, outcome, outcome == sig["direction"]))
    with lock:
        for coin, sig, o, c, outcome, win in results:
            state["history"].append({
                "window": window_start, "coin": coin, "direction": sig["direction"],
                "confidence": sig["confidence"], "open": o, "close": c,
                "outcome": outcome, "win": win,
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
        state["pending"].pop(key, None)
        state["mid_pending"].pop(key, None)
        for store in (state["pending"], state["mid_pending"]):
            for k2 in list(store):
                if int(k2) < time.time() - 3600:
                    store.pop(k2, None)
        save_state()
    if results and SEND_RESULTS:
        wins = sum(1 for r in results if r[5])
        lines = ["<b>📋 HASIL</b>", f"🕐 {fmt_window(window_start)}", ""]
        for coin, sig, o, c, outcome, win in results:
            lines += [
                f"{'✅' if win else '❌'} {coin_title(coin)} · {'BENAR' if win else 'SALAH'}",
                f"   Sinyal {WORD[sig['direction']]} → hasil {WORD[outcome]} ({fmt_change((c - o) / o)})",
                "",
            ]
        lines.append(f"<i>Jendela ini: {wins} dari {len(results)} benar · /stats untuk akurasi total</i>")
        broadcast("\n".join(lines))


# ---------------------------------------------------------------------------
# Perintah Telegram
# ---------------------------------------------------------------------------

HELP = (
    "<b>🤖 Bot Sinyal 5 Menit v6</b>\n"
    + " · ".join(COINS) + "\n\n"
    "<b>⏱ Sinyal</b> — ±" + str(LEAD_SECONDS) + " detik sebelum tiap jendela\n"
    "🟢 NAIK → beli Up\n"
    "🔴 TURUN → beli Down\n"
    "⚪ Lewati → jangan masuk\n\n"
    "<b>👉 Masuk jika ≤ 55%</b>\n"
    "Masuk hanya jika persentase di Phantom 55% atau lebih kecil.\n\n"
    "<b>⏳ Update</b> — 2× per jendela (sisa 3:00 dan 1:30)\n"
    "Harga sekarang vs batas, dan peluang wajar tiap sisi.\n\n"
    "<b>🎯 Sisi murah</b>\n"
    "Persentase kecil yang masih punya peluang. Tahan sampai akhir (🏁), "
    "atau jual di Phantom saat persentasenya naik ke target (📈).\n\n"
    "<b>Perintah</b>\n"
    "/now — bacaan sekarang\n"
    "/stats — akurasi\n"
    "/stop — berhenti · /start — langganan\n\n"
    "<i>Bukan saran keuangan. Gerak 5 menit sangat acak.</i>"
)


BOT_COMMANDS = [
    ("now", "🔎 Bacaan pasar sekarang"),
    ("stats", "📊 Akurasi sinyal & update"),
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
                later(ws + off, mid_update, ws)
        later(ws + WINDOW + 8, evaluate_round, ws)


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
    me = tg("getMe")["result"]
    register_commands()
    log(f"Bot @{me['username']} berjalan (v6, model: {TRAINED_AT or 'rumus v1'}).")
    with lock:
        for cid in ALLOWED_CHAT_IDS:
            if cid not in state["chat_ids"]:
                state["chat_ids"].append(cid)
        save_state()
    threading.Thread(target=poll_loop, daemon=True).start()
    schedule_loop()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Dihentikan.")
        os._exit(0)
