#!/usr/bin/env python3
"""
Backtest & pelatihan model — bot sinyal 5 menit v7
==================================================

Langkah:
  1. Unduh candle 1 menit spot (+ futures bila tersedia) dari Binance.
  2. Buat satu contoh per jendela 5 menit: fitur saat sinyal & hasilnya.
  3. Bagi data menurut waktu:  60% latih · 20% validasi · 20% uji.
       - latih    : model belajar bobot fitur
       - validasi : memilih ambang keyakinan & memutuskan koin aktif/nonaktif
       - uji      : penilaian akhir yang jujur (tidak dipakai untuk memilih apa pun)
  4. Latih model update tengah jendela (⏳) dan pakai hanya bila di data
     validasi lebih tepat daripada rumus jarak saja.
  5. Simpan ke weights.json -> dipakai bot.py setelah restart.

Jalankan:  python3 backtest.py              (30 hari, aman untuk server 512 MB)
           python3 backtest.py --days 90    (lebih banyak data; pasang swap dulu, lihat README)
"""

import json
import math
import os
import random
import sys
import time
from array import array
from datetime import datetime

import bot

DATA_DIR = os.path.join(bot.BASE_DIR, "data")
STEP = 60_000


def arg(name, default):
    if name in sys.argv:
        return type(default)(sys.argv[sys.argv.index(name) + 1])
    return default


DAYS = arg("--days", 30)
SPLIT = (0.6, 0.8)
THRESHOLDS = [round(0.51 + 0.01 * i, 2) for i in range(12)]   # 0.51 … 0.62


# ---------------------------------------------------------------------------
# Data (disimpan per kolom supaya hemat RAM)
# ---------------------------------------------------------------------------

COLS = ("t", "o", "c", "v", "tb")


def empty():
    return {"t": array("q"), "o": array("d"), "c": array("d"), "v": array("d"), "tb": array("d")}


def download(symbol, days, perp=False):
    os.makedirs(DATA_DIR, exist_ok=True)
    tag = "perp" if perp else "spot"
    path = os.path.join(DATA_DIR, f"{symbol}_{tag}_{days}d.json")
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < 6 * 3600:
        with open(path) as f:
            raw = json.load(f)
        d = empty()
        d["t"] = array("q", raw["t"])
        for k in COLS[1:]:
            d[k] = array("d", raw[k])
        return d
    fetch = bot.fetch_perp_klines if perp else bot.fetch_klines
    end = (int(time.time() * 1000) // STEP) * STEP - STEP
    cur = end - days * 1440 * STEP
    d = empty()
    while cur < end:
        batch = fetch(symbol, limit=1000, start_ms=cur, end_ms=end)
        if not batch:
            break
        for k in batch:
            d["t"].append(k[0]); d["o"].append(k[1]); d["c"].append(k[4])
            d["v"].append(k[5]); d["tb"].append(k[7])
        cur = batch[-1][0] + STEP
        print(f"\r  {symbol} {tag}: {len(d['t']):,} candle   ", end="", flush=True)
        time.sleep(0.12)
    print()
    with open(path, "w") as f:
        json.dump({k: list(v) for k, v in d.items()}, f)
    return d


def index_of(d):
    return {t: i for i, t in enumerate(d["t"])}


def contiguous(d, i, back, fwd):
    t = d["t"]
    return i - back >= 0 and i + fwd < len(t) and \
        t[i - back] == t[i] - back * STEP and t[i + fwd] == t[i] + fwd * STEP


# ---------------------------------------------------------------------------
# Contoh per jendela
# ---------------------------------------------------------------------------

BACK = 63


def price_at_send(d, i, ws, coin):
    """
    Perkiraan harga saat sinyal dikirim (LEAD_SECONDS sebelum jendela). Candle 1 menit hanya punya
    harga awal & akhir menit, jadi titik di antaranya diambil acak secara wajar (jembatan Brown).
    Tanpa ini model "melihat" harga saat jendela buka, yang belum ada ketika sinyal dikirim.
    Mengembalikan (harga saat kirim, rata-rata menit itu = perkiraan Price to Beat).
    """
    o, c = d["o"][i - 1], d["c"][i - 1]
    x = min(1.0, max(0.0, 1 - bot.LEAD_SECONDS / 60))
    vol = bot.stdev_logret(list(d["c"][i - 31:i]))
    # koin cenderung bergerak bersama: sebagian gerak acaknya sama untuk semua koin
    z = math.sqrt(0.6) * random.Random(ws).gauss(0, 1) + math.sqrt(0.4) * random.Random(f"{ws}{coin}").gauss(0, 1)
    now = (o + (c - o) * x) * math.exp(vol * math.sqrt(x * (1 - x)) * z)
    return now, x * (o + now) / 2 + (1 - x) * (now + c) / 2


def build_samples(coin, d, btc, perp):
    """Contoh sinyal awal (satu per jendela) + contoh update tengah jendela (menit 1–4)."""
    feats_seen = set()
    rows, mids, unders = [], [], []
    bidx = index_of(btc) if coin != "BTC" else None
    pidx = index_of(perp) if perp else None
    c, v, tb, o = d["c"], d["v"], d["tb"], d["o"]
    for i, t in enumerate(d["t"]):
        if (t // 1000) % 300 or not contiguous(d, i, BACK, 4):
            continue
        ws = t // 1000
        j = k = None
        if bidx is not None:
            j = bidx.get(t)
            if j is None or not contiguous(btc, j, BACK, 4):
                continue
        if pidx is not None:
            k = pidx.get(t)
            if k is not None and not contiguous(perp, k, BACK, 4):
                k = None

        send_price, send_ptb = price_at_send(d, i, ws, coin)

        def feats_at(m):
            # m = menit sejak awal jendela (0 = saat sinyal awal)
            e = i + m
            closes = list(c[e - BACK:e])
            btc_closes = list(btc["c"][j + m - BACK:j + m]) if j is not None else None
            if m == 0:
                closes[-1] = send_price
                if btc_closes:
                    btc_closes[-1] = price_at_send(btc, j, ws, "BTC")[0]
            p = None
            if k is not None:
                q = k + m
                p = (list(perp["c"][q - BACK:q]), list(perp["v"][q - BACK:q - 1]),
                     list(perp["tb"][q - BACK:q - 1]))
                if m == 0:              # futures bergerak hampir sama dengan spot
                    p[0][-1] *= send_price / c[i - 1]
            return bot.compute_features(closes, list(v[e - BACK:e - 1]), list(tb[e - BACK:e - 1]),
                                        ws, btc_closes, p)

        # Saat sinyal: candle selesai s/d (ws-60 dtk) + harga LEAD_SECONDS sebelum jendela
        f, vol = feats_at(0)
        feats_seen.update(f)
        if bot.TWAP_SEC > 0:
            # Hasil market = rata-rata harga Chainlink 60 dtk: perkirakan dengan
            # rata-rata menit sebelum jendela (batas) dan menit terakhir (akhir).
            ptb = (o[i - 1] + c[i - 1]) / 2
            final = (o[i + 4] + c[i + 4]) / 2
        else:
            ptb, final = o[i], c[i + 4]
        up = 1 if final >= ptb else 0
        up_sig = (1 if final >= send_ptb else 0) if bot.TWAP_SEC > 0 else up
        f["_shock"] = bot.shock_ratio(list(c[i - BACK:i - 1]) + [send_price])
        rows.append((ws, f, vol, up_sig))
        for m in (1, 2, 3, 4):
            fm, vm = feats_at(m)
            fm["dist_z"] = bot.dist_z(c[i + m - 1], ptb, vm, 300 - 60 * m)
            mids.append((ws, {x: fm[x] for x in bot.MID_FEATURES if x in fm}, up, m))
            # sisi murah (underdog) di menit 1–3
            if m <= 3:
                p_up = bot.norm_cdf(fm["dist_z"])
                pu = min(p_up, 1 - p_up)
                if bot.UNDERDOG_MIN <= pu <= bot.UNDERDOG_MAX:
                    side_up = p_up < 0.5
                    later = []
                    for m2 in range(m + 1, 5):
                        x = bot.prob_up_from_distance(c[i + m2 - 1], ptb, vm, 300 - 60 * m2)
                        later.append(x if side_up else 1 - x)
                    won = bool(up) == side_up
                    unders.append((ws, pu, side_up, c[i + m - 1], ptb, vm, 300 - 60 * m, later, won))
    return rows, feats_seen, mids, unders


# ---------------------------------------------------------------------------
# Regresi logistik
# ---------------------------------------------------------------------------

def to_matrix(rows, feats, mean=None, std=None):
    raw = [[r[1].get(k) for k in feats] for r in rows]
    if mean is None:
        mean, std = {}, {}
        for j, k in enumerate(feats):
            vals = [x[j] for x in raw if x[j] is not None]
            m = sum(vals) / len(vals) if vals else 0.0
            sd = math.sqrt(sum((a - m) ** 2 for a in vals) / len(vals)) if vals else 1.0
            mean[k], std[k] = m, (sd or 1.0)
    X = [[0.0 if x[j] is None else (x[j] - mean[k]) / std[k] for j, k in enumerate(feats)] for x in raw]
    return X, mean, std


def train(X, y, l2=0.02, lr=0.4, iters=300):
    n, m = len(X), len(X[0])
    w, b = [0.0] * m, 0.0
    for _ in range(iters):
        gw, gb = [0.0] * m, 0.0
        for x, t in zip(X, y):
            z = b
            for wi, xi in zip(w, x):
                z += wi * xi
            e = 1 / (1 + math.exp(-max(-30, min(30, z)))) - t
            gb += e
            for j in range(m):
                gw[j] += e * x[j]
        b -= lr * gb / n
        w = [wi - lr * (g / n + l2 * wi) for wi, g in zip(w, gw)]
    return w, b


def probs(X, w, b):
    out = []
    for x in X:
        z = b + sum(wi * xi for wi, xi in zip(w, x))
        out.append(1 / (1 + math.exp(-max(-30, min(30, z)))))
    return out


def score(ps, ys, th):
    n = w = 0
    for p, y in zip(ps, ys):
        if max(p, 1 - p) >= th:
            n += 1
            w += int((p >= 0.5) == bool(y))
    return n, w


def logloss(ps, ys):
    eps = 1e-6
    return -sum(math.log(max(eps, p if y else 1 - p)) for p, y in zip(ps, ys)) / max(1, len(ys))


def calib(ps, ys):
    out = []
    for lo, hi in ((0.5, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 1.01)):
        sub = [(max(p, 1 - p), int((p >= 0.5) == bool(y))) for p, y in zip(ps, ys) if lo <= max(p, 1 - p) < hi]
        if sub:
            out.append((lo, sum(a for a, _ in sub) / len(sub), sum(b for _, b in sub) / len(sub), len(sub)))
    return out


def wilson_low(w, n, z=1.64):
    if not n:
        return 0.0
    p = w / n
    den = 1 + z * z / n
    return (p + z * z / (2 * n) - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / den


def pct(a, b):
    return f"{a / b * 100:5.1f}%" if b else "    - "


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    print(f"Mengunduh {DAYS} hari data 1 menit dari Binance…")
    spot = {c: download(s, DAYS) for c, s in bot.COINS.items()}
    perp = {}
    for c, s in bot.COINS.items():
        try:
            perp[c] = download(s, DAYS, perp=True)
        except Exception as e:
            print(f"  Futures {s} tidak tersedia ({str(e)[:60]}) — fitur futures dilewati")
            perp[c] = None

    models, summary, mid_summary, under_summary = {}, [], [], []
    for coin in bot.COINS:
        rows, seen, mids, unders = build_samples(coin, spot[coin], spot["BTC"], perp[coin])
        feats = [k for k in bot.FEATURES if k in seen]
        a, b = int(len(rows) * SPLIT[0]), int(len(rows) * SPLIT[1])
        tr, va, te = rows[:a], rows[a:b], rows[b:]
        Xtr, mean, std = to_matrix(tr, feats)
        ytr = [r[3] for r in tr]
        print(f"\n=== {coin} · {len(rows):,} jendela (latih {len(tr):,} / validasi {len(va):,} / uji {len(te):,}) ===")
        print("  melatih…", end="", flush=True)
        w, bias = train(Xtr, ytr)
        print(" selesai")
        Xva, _, _ = to_matrix(va, feats, mean, std)
        Xte, _, _ = to_matrix(te, feats, mean, std)
        pva, pte = probs(Xva, w, bias), probs(Xte, w, bias)
        yva, yte = [r[3] for r in va], [r[3] for r in te]

        # pilih ambang di data VALIDASI (bukan data uji)
        best = (0.0, None)
        print("  ambang | validasi: sinyal  akurasi | uji: sinyal  akurasi")
        min_n = max(60, int(0.03 * len(va)))
        for th in THRESHOLDS:
            nv, wv = score(pva, yva, th)
            nt, wt = score(pte, yte, th)
            print(f"   {th*100:3.0f}%  |       {pct(nv, len(va))}  {pct(wv, nv)} |    {pct(nt, len(te))}  {pct(wt, nt)}")
            if nv >= min_n:
                lb = wilson_low(wv, nv)
                if lb > best[0]:
                    best = (lb, th)
        th = best[1] or 0.56
        enabled = best[1] is not None and best[0] > 0.50
        nt, wt = score(pte, yte, th)
        nv, wv = score(pva, yva, th)
        # v1 sebagai pembanding di data uji
        v1p = [bot.predict(bot.V1_MODEL, r[1]) for r in te]
        n1, w1 = score(v1p, yte, 0.56)
        status = "AKTIF" if enabled else "NONAKTIF (tidak terbukti unggul)"
        print(f"  → ambang dipilih {th*100:.0f}% · {status}")
        # filter lonjakan & jam funding (data uji, ambang terpilih)
        def acc_where(cond):
            ps = [(p_, y_) for p_, y_, r in zip(pte, yte, te) if cond(r)]
            return score([a for a, _ in ps], [b for _, b in ps], th)
        ns, ws_ = acc_where(lambda r: r[1].get("_shock", 0) > (bot.SHOCK_RATIO or 99))
        nn, wn = acc_where(lambda r: r[1].get("_shock", 0) <= (bot.SHOCK_RATIO or 99) and not bot.near_funding(r[0]))
        nf, wf = acc_where(lambda r: bot.near_funding(r[0]))
        print(f"  → filter (uji): normal {pct(wn, nn)} (n={nn}) · bergejolak {pct(ws_, ns)} (n={ns})"
              f" · jam funding {pct(wf, nf)} (n={nf})")
        print(f"  → data uji: akurasi {pct(wt, nt)} dari {nt} sinyal ({pct(nt, len(te)).strip()} jendela)"
              f" · pembanding rumus v1: {pct(w1, n1)} ({n1} sinyal)")
        top = sorted(zip(feats, w), key=lambda kv: -abs(kv[1]))[:6]
        print("  fitur terkuat: " + ", ".join(f"{k} {x:+.2f}" for k, x in top))
        vols = sorted(r[2] for r in tr)
        models[coin] = {"bias": bias, "mean": mean, "std": std, "w": dict(zip(feats, w)),
                        "vol_p20": vols[int(len(vols) * 0.2)], "threshold": th, "enabled": enabled}
        # ---- model update tengah jendela ----
        cut_a = rows[a][0] if a < len(rows) else float("inf")
        cut_b = rows[b][0] if b < len(rows) else float("inf")
        mtr = [r for r in mids if r[0] < cut_a]
        mva = [r for r in mids if cut_a <= r[0] < cut_b]
        mte = [r for r in mids if r[0] >= cut_b]
        mfeats = [x for x in bot.MID_FEATURES if any(x in r[1] for r in mtr[:500])]
        mrows = lambda rs: [(r[0], r[1], 0, r[2]) for r in rs]
        MX, mmean, mstd = to_matrix(mrows(mtr), mfeats)
        print("  melatih model ⏳…", end="", flush=True)
        mw, mb = train(MX, [r[2] for r in mtr], iters=200)
        print(" selesai")
        MV, _, _ = to_matrix(mrows(mva), mfeats, mmean, mstd)
        MT, _, _ = to_matrix(mrows(mte), mfeats, mmean, mstd)
        yv, yt = [r[2] for r in mva], [r[2] for r in mte]
        dist_v = [bot.norm_cdf(r[1]["dist_z"]) for r in mva]
        dist_t = [bot.norm_cdf(r[1]["dist_z"]) for r in mte]
        comb_v, comb_t = probs(MV, mw, mb), probs(MT, mw, mb)
        use = logloss(comb_v, yv) < logloss(dist_v, yv) - 0.001
        models[coin]["mid"] = {"bias": mb, "mean": mmean, "std": mstd, "w": dict(zip(mfeats, mw)), "use": use}
        mid_summary.append((coin, use, logloss(dist_t, yt), logloss(comb_t, yt),
                            calib(comb_t if use else dist_t, yt)))
        del mids, mtr, mva, mte, MX, MV, MT
        # ---- sisi murah: menang di akhir & peluang naik ke target ----
        import random as _r
        rng = _r.Random(42)
        sample = unders if len(unders) <= 700 else rng.sample(unders, 700)
        tch = []
        for ws_, pu, side_up, price, ptb, vm, left, later, won in sample:
            target = min(0.95, pu + bot.TARGET_PP)
            t = bot.touch_prob(price, ptb, vm, left, side_up, target, step=60, sims=600, seed=ws_)
            touched = won or any(x >= target for x in later)
            tch.append((t, touched))
        under_summary.append((coin, [(u[1], u[8]) for u in unders], tch))
        del unders
        summary.append((coin, enabled, th, nv, wv, nt, wt, len(te)))

    print("\n=== Update tengah jendela (⏳): rumus jarak vs model gabungan (data uji) ===")
    for coin, use, ll_d, ll_c, cal in mid_summary:
        print(f"  {coin}: log-loss jarak {ll_d:.4f} · gabungan {ll_c:.4f} (lebih kecil = lebih tepat)"
              f" → pakai {'GABUNGAN' if use else 'jarak saja'}")
        print("     keyakinan  janji  nyata    n")
        for lo, avg, act, n in cal:
            print(f"     {lo*100:.0f}–{min(lo+0.1,1)*100:.0f}%     {avg*100:5.1f}% {act*100:5.1f}%  {n}")
    print("  ('janji' ≈ 'nyata' berarti angka di pesan ⏳ bisa dipercaya)")

    print("\n=== 🎯 Sisi murah (underdog) ===")
    for coin, wins, tch in under_summary:
        print(f"  {coin}: menang di akhir (wajar → kenyataan)")
        for lo, hi in ((0.05, 0.15), (0.15, 0.25), (0.25, 0.35), (0.35, 0.46)):
            sub = [(p, w) for p, w in wins if lo <= p < hi]
            if sub:
                print(f"     wajar {lo*100:2.0f}–{min(hi,0.45)*100:2.0f}%: janji {sum(p for p,_ in sub)/len(sub)*100:5.1f}%"
                      f" · nyata {sum(w for _,w in sub)/len(sub)*100:5.1f}%  (n={len(sub)})")
        print(f"     naik ke target (+{bot.TARGET_PP*100:.0f} poin) sebelum selesai:")
        for lo, hi in ((0, 0.2), (0.2, 0.4), (0.4, 0.6), (0.6, 0.8), (0.8, 1.01)):
            sub = [(t, h) for t, h in tch if lo <= t < hi]
            if sub:
                print(f"       peluang {lo*100:3.0f}–{min(hi,1)*100:3.0f}%: janji {sum(t for t,_ in sub)/len(sub)*100:5.1f}%"
                      f" · nyata {sum(h for _,h in sub)/len(sub)*100:5.1f}%  (n={len(sub)})")
    print("  (diuji per menit; di Phantom harga bergerak terus, jadi peluang nyata menyentuh target\n"
          "   biasanya sedikit lebih tinggi daripada angka di sini)")

    print("\n================ RINGKASAN ================")
    print(" Koin  Status    Ambang  Validasi        Uji (penilaian akhir)")
    for coin, en, th, nv, wv, nt, wt, nte in summary:
        print(f" {coin:<5} {'AKTIF   ' if en else 'nonaktif'}  {th*100:4.0f}%   {pct(wv, nv)} (n={nv:<4})  "
              f"{pct(wt, nt)} (n={nt}, {pct(nt, nte).strip()} jendela)")
    print("===========================================")
    print("Akurasi uji adalah perkiraan paling jujur. Agar untung, akurasi harus di atas\n"
          "persentase yang Anda bayar di Phantom + biaya (lihat 'masuk jika ≤ …%' di sinyal).")

    out = {"trained_at": datetime.now(bot.WIB).strftime("%d %b %Y %H:%M"), "days": DAYS,
           "models": models,
           "summary": [dict(zip(("coin", "enabled", "threshold", "val_n", "val_w", "test_n", "test_w", "test_windows"), s))
                       for s in summary]}
    with open(bot.WEIGHTS_FILE, "w") as f:
        json.dump(out, f, indent=1)
    print(f"\nModel disimpan ke {bot.WEIGHTS_FILE}. Aktifkan:  systemctl restart sinyalbot")


if __name__ == "__main__":
    main()
