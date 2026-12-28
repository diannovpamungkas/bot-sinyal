#!/usr/bin/env python3
"""
Pelatihan model bayangan — bot sinyal 5 menit
=============================================

Model bayangan menebak hal yang sama dengan sinyal awal, tetapi dilatih dengan data yang lebih
mirip kondisi nyata daripada backtest.py:
  - harga saat sinyal dikirim & harga batas diambil dari candle 1 DETIK, bukan perkiraan acak;
  - hasil resmi World (data.db) dipakai bila ada; selain itu rata-rata 60 detik dari candle 1 detik;
  - fitur baru twap_gap: posisi harga sekarang terhadap bagian harga batas yang sudah terbentuk;
  - angka keyakinan dikoreksi dengan data validasi.

Pembagian waktu: 70% latih · 15% validasi · 15% uji. Hasil: weights_bayangan.json.
Bot memakainya diam-diam (tanpa pesan); perbandingannya ada di /resmi.

Dijalankan otomatis oleh bot.py tiap 7 hari. Manual:  nice python3 bayangan.py
Pertama kali perlu beberapa jam (mengunduh data per detik); bila terhenti, dilanjutkan dari yang sudah ada.
"""

import fcntl
import json
import math
import os
import sqlite3
import sys
import time
from datetime import datetime

import backtest as bt
import bot

DAYS = int(bot.env_float("SHADOW_DAYS", "60"))
PAUSE = bot.env_float("SHADOW_PAUSE", "0.2")            # jeda antar permintaan, supaya bot utama tidak terganggu
L2S = (0.005, 0.02, 0.1)
W = bot.WINDOW


# ---------------------------------------------------------------------------
# Data per detik (hanya ringkasan tiap jendela yang disimpan)
# ---------------------------------------------------------------------------

def seconds_db():
    con = sqlite3.connect(os.path.join(bt.DATA_DIR, "detik.db"), timeout=30)
    con.execute("CREATE TABLE IF NOT EXISTS detik(window INTEGER, coin TEXT, lead INTEGER, kirim REAL, "
                "awal REAL, batas REAL, PRIMARY KEY(window, coin, lead))")
    return con


def fetch_retry(sym, start_ms, limit):
    for attempt in range(6):
        try:
            return bot.fetch_1s(sym, start_ms, limit)
        except Exception as e:
            err = e
            time.sleep(min(60, 5 * 2 ** attempt))
    raise RuntimeError(f"data 1 detik {sym}: {err}")


def load_seconds(con, coin, sym, first, last):
    """{jendela: (harga saat kirim, rata-rata yang sudah terbentuk, harga batas)}; unduh yang belum ada."""
    lead = bot.LEAD_SECONDS
    have = {r[0] for r in con.execute("SELECT window FROM detik WHERE coin=? AND lead=?", (coin, lead))}
    group = 3 * W + bot.TWAP_SEC                         # satu permintaan memuat 4 batas jendela
    starts = [w for w in range(first, last + 1, 4 * W)
              if any(x not in have for x in range(w, min(w + 4 * W, last + 1), W))]
    for n, w in enumerate(starts):
        rows = fetch_retry(sym, (w - bot.TWAP_SEC) * 1000, group)
        out = [(b, coin, lead, *(bot.second_stats(rows, b) or (None, None, None)))
               for b in range(w, min(w + 4 * W, last + 1), W)]
        with con:
            con.executemany("INSERT OR REPLACE INTO detik VALUES(?,?,?,?,?,?)", out)
        if n % 200 == 0:
            print(f"  {coin} per detik: {n}/{len(starts)}", flush=True)
        time.sleep(PAUSE)
    return {r[0]: r[1:] for r in con.execute(
        "SELECT window, kirim, awal, batas FROM detik WHERE coin=? AND lead=? AND batas IS NOT NULL "
        "AND window BETWEEN ? AND ?", (coin, lead, first, last))}


def official_outcomes(coin):
    rows = bot.db_run(lambda con: con.execute(
        "SELECT window, outcome FROM official WHERE coin=? AND outcome IS NOT NULL", (coin,)).fetchall()) or []
    return dict(rows)


# ---------------------------------------------------------------------------
# Contoh latihan
# ---------------------------------------------------------------------------

def samples(coin, d, btc, perp, sec, sec_btc, official):
    """[(jendela, fitur, vol, naik?)] dengan hanya data yang sudah ada saat sinyal dikirim."""
    bidx = bt.index_of(btc) if coin != "BTC" else None
    pidx = bt.index_of(perp) if perp else None
    rows, n_off, n_same = [], 0, 0
    for i, t in enumerate(d["t"]):
        ws = t // 1000
        if ws % W or not bt.contiguous(d, i, bt.BACK, 0) or ws not in sec or ws + W not in sec:
            continue
        send, part, ptb = sec[ws]
        final = sec[ws + W][2]
        closes = list(d["c"][i - bt.BACK:i])
        closes[-1] = send
        btc_closes = btc_sec = None
        if bidx is not None:
            j = bidx.get(t)
            if j is None or not bt.contiguous(btc, j, bt.BACK, 0) or ws not in sec_btc:
                continue
            btc_sec = sec_btc[ws]
            btc_closes = list(btc["c"][j - bt.BACK:j])
            btc_closes[-1] = btc_sec[0]
        p = None
        k = pidx.get(t) if pidx is not None else None
        if k is not None and bt.contiguous(perp, k, bt.BACK, 0):
            p = (list(perp["c"][k - bt.BACK:k]), list(perp["v"][k - bt.BACK:k - 1]),
                 list(perp["tb"][k - bt.BACK:k - 1]))
            p[0][-1] *= send / d["c"][i - 1]             # futures bergerak hampir sama dengan spot
        f, vol = bot.compute_features(closes, list(d["v"][i - bt.BACK:i - 1]), list(d["tb"][i - bt.BACK:i - 1]),
                                      ws, btc_closes, p)
        f.update(bot.gap_features(vol, (send, part), btc_sec[:2] if btc_sec else None,
                                  bot.stdev_logret(btc_closes[-31:]) if btc_closes else None))
        up = 1 if final >= ptb else 0
        if ws in official:
            n_off += 1
            n_same += (official[ws] == "UP") == bool(up)
            up = 1 if official[ws] == "UP" else 0
        rows.append((ws, f, vol, up))
    return rows, n_off, n_same


def fit_scale(ps, ys):
    """Koreksi keyakinan (Platt): peluang = sigmoid(a·logit + b)."""
    xs = [math.log(p / (1 - p)) for p in (min(max(p, 1e-6), 1 - 1e-6) for p in ps)]
    a, b = 1.0, 0.0
    for _ in range(50):                                  # Newton dengan sedikit penahan ke a=1, b=0
        ga, gb, haa, hab, hbb = 5 * (a - 1), 5 * b, 5.0, 0.0, 5.0
        for x, y in zip(xs, ys):
            q = 1 / (1 + math.exp(-max(-30, min(30, a * x + b))))
            e, h = q - y, q * (1 - q)
            ga += e * x; gb += e; haa += h * x * x; hab += h * x; hbb += h
        det = haa * hbb - hab * hab
        da, db_ = (hbb * ga - hab * gb) / det, (haa * gb - hab * ga) / det
        a, b = a - da, b - db_
        if abs(da) + abs(db_) < 1e-9:
            break
    return a, b


def report(name, ps, ys):
    brier = sum((p - y) ** 2 for p, y in zip(ps, ys)) / len(ys)
    line = f"  {name:<9} galat {brier:.4f}"
    for th in (0.60, 0.62, 0.65):
        n, w = bt.score(ps, ys, th)
        line += f" · ≥{th * 100:.0f}%: {bt.pct(w, n).strip()} (n={n})"
    print(line)
    return brier


def main():
    try:                                                 # bila RAM habis, proses ini yang dihentikan, bukan bot
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("1000")
    except OSError:
        pass
    os.makedirs(bt.DATA_DIR, exist_ok=True)
    guard = open(os.path.join(bt.DATA_DIR, "bayangan.lock"), "w")
    try:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("Pelatihan bayangan lain sedang berjalan.")

    print(f"{datetime.now(bot.WIB):%Y-%m-%d %H:%M} · mengunduh {DAYS} hari data…", flush=True)
    spot = {c: bt.download(s, DAYS) for c, s in bot.COINS.items()}
    last = (int(spot["BTC"]["t"][-1]) // 1000 // W) * W
    first = last - (DAYS * 86400 // W) * W + bt.BACK * 60 // W * W + W
    con = seconds_db()
    sec_btc = load_seconds(con, "BTC", bot.COINS["BTC"], first, last)
    models, test = {}, {}
    for coin, sym in bot.COINS.items():
        try:
            perp = bt.download(sym, DAYS, perp=True)
        except Exception as e:
            print(f"  Futures {sym} tidak tersedia ({str(e)[:60]})")
            perp = None
        sec = sec_btc if coin == "BTC" else load_seconds(con, coin, sym, first, last)
        rows, n_off, n_same = samples(coin, spot[coin], spot["BTC"], perp, sec, sec_btc, official_outcomes(coin))
        if len(rows) < 1500:
            print(f"{coin}: data kurang ({len(rows)} jendela), dilewati")
            continue
        a, b = int(len(rows) * 0.70), int(len(rows) * 0.85)
        tr, va, te = rows[:a], rows[a:b], rows[b:]
        feats = [k for k in bot.FEATURES + bot.GAP_FEATURES if any(k in r[1] for r in tr)]
        print(f"\n=== {coin} · {len(rows):,} jendela · hasil resmi {n_off}"
              + (f" (Binance per detik cocok {100 * n_same / n_off:.1f}%)" if n_off else "") + " ===", flush=True)
        ys = lambda rs: [r[3] for r in rs]
        X, mean, std = bt.to_matrix(tr, feats)
        Xv = bt.to_matrix(va, feats, mean, std)[0]
        best = None
        for l2 in L2S:
            w, bias = bt.train(X, ys(tr), l2=l2)
            pv = bt.probs(Xv, w, bias)
            ll = bt.logloss(pv, ys(va))
            if best is None or ll < best[0]:
                best = (ll, l2, pv)
        scale = fit_scale(best[2], ys(va))
        # latih lagi memakai latih+validasi; data uji tetap tidak disentuh
        X, mean, std = bt.to_matrix(tr + va, feats)
        w, bias = bt.train(X, ys(tr + va), l2=best[1])
        model = {"bias": bias, "mean": mean, "std": std, "w": dict(zip(feats, w)), "scale": scale}
        models[coin] = model
        print(f"  l2 {best[1]} · koreksi keyakinan ×{scale[0]:.2f}")
        old = [bot.predict(bot.MODELS[coin], r[1]) for r in te]
        new = [bot.shadow_predict(model, r[1]) for r in te]
        test[coin] = {"n": len(te), "lama": report("lama", old, ys(te)), "bayangan": report("bayangan", new, ys(te))}
        top = sorted(zip(feats, w), key=lambda kv: -abs(kv[1]))[:5]
        print("  fitur terkuat: " + ", ".join(f"{k} {x:+.2f}" for k, x in top), flush=True)
    if not models:
        sys.exit("Tidak ada model yang bisa dilatih.")
    out = {"trained_at": datetime.now(bot.WIB).strftime("%d %b %Y %H:%M"), "days": DAYS, "lead": bot.LEAD_SECONDS,
           "models": models, "test": test}
    tmp = bot.SHADOW_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(out, f, indent=1)
    os.replace(tmp, bot.SHADOW_FILE)
    print(f"\nModel bayangan disimpan. Bot memuatnya sendiri tanpa restart.")


if __name__ == "__main__":
    main()
