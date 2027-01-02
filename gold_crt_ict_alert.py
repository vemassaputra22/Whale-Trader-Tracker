#!/usr/bin/env python3
"""
Alert teknikal CRT + ICT untuk Gold (sesuai urutan vemas):
  1. CRT TF besar (H4, D1, W1, 1M): candle menyapu low/high candle sebelumnya
     lalu tutup kembali ke dalam range. Target = sisi seberang range
     (external high/low). Ada juga peringatan dini saat sweep sedang terjadi
     (candle belum tutup) supaya bisa siap-siap menunggu iMSS.
  2. Internal MSS (iMSS) TF kecil (M15, M30, H1): close menembus swing
     high/low internal terakhir. Ditandai searah / melawan CRT TF besar
     terakhir yang terkonfirmasi.
  3. Pullback: sesudah iMSS, harga kembali menyentuh level yang ditembus
     -> zona entry sesuai teknikal vemas.
  4. Pantau Crl/Crh 6month: CRT 6 bulan terakhir (dari candle bulanan),
     alert saat harga mendekati target sisi seberang range (<=1%) dan
     saat level itu clear/patah.

Data: Twelve Data XAU/USD spot (API key gratis, secret TWELVEDATA_API_KEY).
OANDA tidak melayani Indonesia, jadi sumber diganti Twelve Data.
Kirim: Telegram grup Gold (TELEGRAM_GOLD_CHAT_ID, cadangan TELEGRAM_CHAT_ID).
State: .gold-crt-ict-state (JSON) supaya alert yang sama tidak berulang.
Env: TEST_MODE=1 kirim pesan tes; DRY_RUN=1 hanya cetak, tidak kirim.
"""
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone, timedelta

WIB = timezone(timedelta(hours=7))
STATE_FILE = os.environ.get("STATE_FILE", ".gold-crt-ict-state")
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"
TEST_MODE = os.environ.get("TEST_MODE", "") == "1"
MIN_SWEEP_PCT = float(os.environ.get("MIN_SWEEP_PCT", "0.03"))   # sweep minimal % di luar range
PULLBACK_TOL_PCT = float(os.environ.get("PULLBACK_TOL_PCT", "0.08"))  # jarak dianggap menyentuh level
PULLBACK_AWAY_PCT = float(os.environ.get("PULLBACK_AWAY_PCT", "0.15"))  # harus menjauh dulu segini
PULLBACK_EXPIRE_H = float(os.environ.get("PULLBACK_EXPIRE_H", "48"))

# tf -> (interval Yahoo, range, detik per candle)
TF_BIG = {"H4": ("4h", 120, 4 * 3600), "D1": ("1day", 120, 86400),
          "W1": ("1week", 80, 7 * 86400), "1M": ("1month", 120, 30 * 86400)}
TF_SMALL = {"M15": ("15min", 200, 900), "M30": ("30min", 200, 1800), "H1": ("1h", 200, 3600)}


def fetch_candles(interval, count):
    """Candle Twelve Data XAU/USD. Return list {t,o,h,l,c} lama->baru (UTC)."""
    key = os.environ.get("TWELVEDATA_API_KEY", "")
    if not key:
        raise RuntimeError("TWELVEDATA_API_KEY kosong - isi di GitHub Secrets")
    url = (f"https://api.twelvedata.com/time_series?symbol=XAU/USD"
           f"&interval={interval}&outputsize={count}&timezone=UTC&apikey={key}")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.load(r)
    if data.get("status") == "error" or "values" not in data:
        raise RuntimeError(f"Twelve Data error {data.get('code')}: {data.get('message','')[:120]}")
    candles = []
    for v in reversed(data["values"]):  # API kirim terbaru dulu
        dt = v["datetime"]
        fmt_str = "%Y-%m-%d %H:%M:%S" if " " in dt else "%Y-%m-%d"
        t = int(datetime.strptime(dt, fmt_str).replace(tzinfo=timezone.utc).timestamp())
        candles.append({"t": t, "o": float(v["open"]), "h": float(v["high"]),
                        "l": float(v["low"]), "c": float(v["close"])})
    return candles


def split_closed(candles, tf_seconds, now):
    """Pisah candle sudah tutup vs candle berjalan (terakhir, belum tutup).
    TF bulanan: candle bulan berjalan belum tutup."""
    if tf_seconds >= 28 * 86400:
        cur = datetime.fromtimestamp(now, timezone.utc)
        closed, forming = [], None
        for c in candles:
            d = datetime.fromtimestamp(c["t"], timezone.utc)
            if (d.year, d.month) < (cur.year, cur.month):
                closed.append(c)
            else:
                forming = c
        return closed, forming
    closed = [c for c in candles if c["t"] + tf_seconds <= now + 60]
    forming = candles[-1] if candles and candles[-1]["t"] + tf_seconds > now + 60 else None
    return closed, forming


def resample_6m(monthly, now):
    """Gabung candle bulanan jadi candle 6 bulan (Jan-Jun, Jul-Des).
    Return (closed_6m, forming_6m)."""
    cur = datetime.fromtimestamp(now, timezone.utc)
    cur_key = (cur.year, 0 if cur.month <= 6 else 1)
    blocks = {}
    for c in monthly:
        d = datetime.fromtimestamp(c["t"], timezone.utc)
        key = (d.year, 0 if d.month <= 6 else 1)
        b = blocks.get(key)
        if b is None:
            blocks[key] = {"t": c["t"], "o": c["o"], "h": c["h"], "l": c["l"],
                           "c": c["c"], "months": 1}
        else:
            b["h"] = max(b["h"], c["h"])
            b["l"] = min(b["l"], c["l"])
            b["c"] = c["c"]
            b["months"] += 1
    closed, forming = [], None
    for key in sorted(blocks):
        if key < cur_key and blocks[key]["months"] >= 6:
            closed.append(blocks[key])
        elif key == cur_key:
            forming = blocks[key]
    return closed, forming


def find_latest_6m_crt(closed_6m):
    """CRT 6 bulan paling baru dari 4 candle tutup terakhir, atau None."""
    for end in range(len(closed_6m) - 1, max(0, len(closed_6m) - 4), -1):
        crt = detect_crt(closed_6m[:end + 1])
        if crt:
            return crt
    return None


def fmt(x):
    return f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def wib(ts):
    return datetime.fromtimestamp(ts, WIB).strftime("%H:%M WIB, %d %b")


# ---------- CRT ----------
def detect_crt(closed):
    """Cek candle tutup terakhir terhadap range candle sebelumnya.
    Return dict atau None."""
    if len(closed) < 2:
        return None
    prev, cur = closed[-2], closed[-1]
    rng = prev["h"] - prev["l"]
    if rng <= 0:
        return None
    # Bullish CRT: sapu low prev, tutup kembali di atas low prev
    if cur["l"] < prev["l"] and cur["c"] > prev["l"]:
        sweep_pct = (prev["l"] - cur["l"]) / prev["l"] * 100
        if sweep_pct >= MIN_SWEEP_PCT:
            return {"dir": "BULLISH", "t": cur["t"], "range_low": prev["l"],
                    "range_high": prev["h"], "sweep_extreme": cur["l"],
                    "close": cur["c"], "target": prev["h"], "sweep_pct": sweep_pct,
                    "strong": cur["c"] > prev["l"] + rng / 2}
    # Bearish CRT: sapu high prev, tutup kembali di bawah high prev
    if cur["h"] > prev["h"] and cur["c"] < prev["h"]:
        sweep_pct = (cur["h"] - prev["h"]) / prev["h"] * 100
        if sweep_pct >= MIN_SWEEP_PCT:
            return {"dir": "BEARISH", "t": cur["t"], "range_low": prev["l"],
                    "range_high": prev["h"], "sweep_extreme": cur["h"],
                    "close": cur["c"], "target": prev["l"], "sweep_pct": sweep_pct,
                    "strong": cur["c"] < prev["h"] - rng / 2}
    return None


def detect_sweep_forming(closed, forming):
    """Peringatan dini: candle berjalan sudah menyapu keluar range candle
    tutup terakhir, tapi belum tutup. Return dict atau None."""
    if not closed or forming is None:
        return None
    prev = closed[-1]
    if forming["l"] < prev["l"] and forming["c"] > prev["l"]:
        sweep_pct = (prev["l"] - forming["l"]) / prev["l"] * 100
        if sweep_pct >= MIN_SWEEP_PCT:
            return {"dir": "BULLISH", "t": forming["t"], "range_low": prev["l"],
                    "range_high": prev["h"], "sweep_extreme": forming["l"],
                    "close": forming["c"], "target": prev["h"], "sweep_pct": sweep_pct}
    if forming["h"] > prev["h"] and forming["c"] < prev["h"]:
        sweep_pct = (forming["h"] - prev["h"]) / prev["h"] * 100
        if sweep_pct >= MIN_SWEEP_PCT:
            return {"dir": "BEARISH", "t": forming["t"], "range_low": prev["l"],
                    "range_high": prev["h"], "sweep_extreme": forming["h"],
                    "close": forming["c"], "target": prev["l"], "sweep_pct": sweep_pct}
    return None


# ---------- Internal MSS ----------
def swing_points(closed, n=2):
    highs, lows = [], []
    for i in range(n, len(closed) - n):
        window = closed[i - n:i + n + 1]
        if closed[i]["h"] == max(c["h"] for c in window):
            highs.append(closed[i])
        if closed[i]["l"] == min(c["l"] for c in window):
            lows.append(closed[i])
    return highs, lows


def detect_imss(closed):
    """MSS internal: close candle tutup terakhir menembus swing high/low
    internal terakhir, dan candle sebelumnya belum menembusnya (fresh).
    Return dict atau None."""
    if len(closed) < 8:
        return None
    highs, lows = swing_points(closed[:-1])  # swing dari candle sebelum yg terakhir
    cur, before = closed[-1], closed[-2]
    if highs:
        sh = highs[-1]
        if cur["c"] > sh["h"] and before["c"] <= sh["h"]:
            return {"dir": "BULLISH", "t": cur["t"], "level": sh["h"],
                    "swing_t": sh["t"], "close": cur["c"]}
    if lows:
        sl = lows[-1]
        if cur["c"] < sl["l"] and before["c"] >= sl["l"]:
            return {"dir": "BEARISH", "t": cur["t"], "level": sl["l"],
                    "swing_t": sl["t"], "close": cur["c"]}
    return None



def detect_external_break(closed):
    """Eksternal high/low patah: close menembus swing high tertinggi /
    swing low terendah (fractal 3) dalam 40 candle terakhir.
    Patah = arah market ganti. Return dict atau None."""
    if len(closed) < 14:
        return None
    highs, lows = swing_points(closed[:-1], n=3)
    cur, before = closed[-1], closed[-2]
    window_start_t = closed[max(0, len(closed) - 41)]["t"]
    highs = [h for h in highs if h["t"] >= window_start_t]
    lows = [l for l in lows if l["t"] >= window_start_t]
    if highs:
        eh = max(highs, key=lambda c: c["h"])
        if cur["c"] > eh["h"] and before["c"] <= eh["h"]:
            return {"dir": "BULLISH", "t": cur["t"], "level": eh["h"],
                    "swing_t": eh["t"], "close": cur["c"], "kind": "Eksternal high"}
    if lows:
        el = min(lows, key=lambda c: c["l"])
        if cur["c"] < el["l"] and before["c"] >= el["l"]:
            return {"dir": "BEARISH", "t": cur["t"], "level": el["l"],
                    "swing_t": el["t"], "close": cur["c"], "kind": "Eksternal low"}
    return None


# ---------- Telegram ----------
def send_telegram(text):
    if DRY_RUN:
        print("[DRY_RUN] " + text.replace("\n", " | "))
        return True
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_GOLD_CHAT_ID") or os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        print("Secret Telegram kosong (TELEGRAM_BOT_TOKEN / TELEGRAM_GOLD_CHAT_ID), pesan tidak dikirim.")
        return False
    payload = json.dumps({"chat_id": chat_id, "text": text, "parse_mode": "HTML"}).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            ok = json.load(r).get("ok", False)
            print("Telegram:", "terkirim" if ok else "ditolak")
            return ok
    except Exception as e:
        print("Telegram error:", e)
        return False


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return None


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def main():
    now = int(time.time())
    state = load_state()
    first_run = state is None
    if first_run:
        state = {"seen": [], "crt_bias": None, "pullbacks": []}
    seen = set(state.get("seen", []))
    messages = []

    if TEST_MODE:
        send_telegram("🧪 <b>TES Alert CRT + ICT Gold</b>\n"
                      "Kalau pesan ini masuk grup Gold, jalur alert teknikalmu beres.\n"
                      "Urutan: CRT H4/D1/W1/1M → iMSS M15/M30/H1 → pullback, plus pantau Crl/Crh 6month.")
        return

    # --- 1. CRT TF besar ---
    monthly_candles = []
    for tf, (gran, count, secs) in TF_BIG.items():
        try:
            candles = fetch_candles(gran, count)
        except Exception as e:
            print(f"{tf} gagal ambil data:", e)
            continue
        if tf == "1M":
            monthly_candles = candles
        closed, forming = split_closed(candles, secs, now)
        crt = detect_crt(closed)
        if crt:
            key = f"crt-{tf}-{crt['t']}-{crt['dir']}"
            if key not in seen:
                seen.add(key)
                state["crt_bias"] = {"dir": crt["dir"], "tf": tf, "t": crt["t"]}
                if not first_run:
                    arrow = "🟢" if crt["dir"] == "BULLISH" else "🔴"
                    ext = "Eksternal high" if crt["dir"] == "BULLISH" else "Eksternal low"
                    messages.append(
                        f"{arrow} <b>CRT {crt['dir']} {tf} terkonfirmasi</b> · GOLD\n"
                        f"Range candle sebelumnya: {fmt(crt['range_low'])} – {fmt(crt['range_high'])}\n"
                        f"Sweep ke {fmt(crt['sweep_extreme'])} ({crt['sweep_pct']:.2f}% keluar range), "
                        f"tutup kembali di {fmt(crt['close'])}{' (kuat, lewat tengah range)' if crt['strong'] else ''}\n"
                        f"Target CRT ({ext}): <b>{fmt(crt['target'])}</b>\n"
                        f"Invalid kalau tutup {tf} menembus {fmt(crt['sweep_extreme'])}\n"
                        f"🕐 Candle tutup {wib(crt['t'] + secs)}\n"
                        f"Lanjut teknikalmu: tunggu iMSS M15/M30/H1 searah, lalu pullback.")
        sw = detect_sweep_forming(closed, forming)
        if sw:
            key = f"sweep-{tf}-{sw['t']}-{sw['dir']}"
            if key not in seen:
                seen.add(key)
                if not first_run:
                    messages.append(
                        f"👀 <b>Sweep {sw['dir']} {tf} sedang terjadi</b> · GOLD\n"
                        f"Harga menyapu keluar range {fmt(sw['range_low'])} – {fmt(sw['range_high'])} "
                        f"ke {fmt(sw['sweep_extreme'])}, sekarang {fmt(sw['close'])}.\n"
                        f"Belum konfirmasi CRT — tunggu candle {tf} tutup kembali ke dalam range. "
                        f"Jangan entry di tengah sweep.")

        ext = detect_external_break(closed)
        if ext:
            key = f"ext-{tf}-{ext['swing_t']}-{ext['dir']}"
            if key not in seen:
                seen.add(key)
                state["crt_bias"] = {"dir": ext["dir"], "tf": tf, "t": ext["t"]}
                if not first_run:
                    arrow = "🟢" if ext["dir"] == "BULLISH" else "🔴"
                    messages.append(
                        f"{arrow} <b>{ext['kind']} {tf} PATAH — arah market ganti {ext['dir']}</b> · GOLD\n"
                        f"Close {fmt(ext['close'])} menembus {ext['kind'].lower()} {fmt(ext['level'])}.\n"
                        f"CRT berlawanan arah sebelumnya dianggap batal.\n"
                        f"🕐 {wib(ext['t'] + secs)}\n"
                        f"Lanjut teknikalmu: tunggu iMSS {ext['dir']} M15/M30/H1, lalu pullback.")

    # --- 2. Internal MSS TF kecil ---
    last_price = None
    for tf, (gran, count, secs) in TF_SMALL.items():
        try:
            candles = fetch_candles(gran, count)
        except Exception as e:
            print(f"{tf} gagal ambil data:", e)
            continue
        closed, forming = split_closed(candles, secs, now)
        if closed:
            last_price = closed[-1]["c"]
        mss = detect_imss(closed)
        if mss:
            key = f"imss-{tf}-{mss['swing_t']}-{mss['dir']}"
            if key not in seen:
                seen.add(key)
                if not first_run:
                    bias = state.get("crt_bias")
                    if bias:
                        rel = ("searah CRT " + bias["tf"] if bias["dir"] == mss["dir"]
                               else "melawan CRT " + bias["tf"] + " — hati-hati")
                    else:
                        rel = "belum ada CRT TF besar terkonfirmasi"
                    arrow = "🟢" if mss["dir"] == "BULLISH" else "🔴"
                    messages.append(
                        f"{arrow} <b>iMSS {mss['dir']} {tf}</b> · GOLD\n"
                        f"Close {fmt(mss['close'])} menembus swing "
                        f"{'high' if mss['dir'] == 'BULLISH' else 'low'} internal {fmt(mss['level'])}.\n"
                        f"Posisi terhadap CRT besar: {rel}.\n"
                        f"🕐 {wib(mss['t'] + secs)}\n"
                        f"Lanjut teknikalmu: tunggu pullback ke {fmt(mss['level'])} untuk entry.")
                    state.setdefault("pullbacks", []).append(
                        {"tf": tf, "dir": mss["dir"], "level": mss["level"],
                         "t": mss["t"], "away": False, "done": False})

    # --- 3. Pullback ke level iMSS ---
    if last_price:
        for pb in state.get("pullbacks", []):
            if pb.get("done"):
                continue
            if now - pb["t"] > PULLBACK_EXPIRE_H * 3600:
                pb["done"] = True
                continue
            dist_pct = abs(last_price - pb["level"]) / pb["level"] * 100
            if dist_pct >= PULLBACK_AWAY_PCT:
                pb["away"] = True
            elif pb.get("away") and dist_pct <= PULLBACK_TOL_PCT:
                pb["done"] = True
                if not first_run:
                    arrow = "🟢" if pb["dir"] == "BULLISH" else "🔴"
                    messages.append(
                        f"{arrow} <b>Pullback ke level iMSS {pb['tf']}</b> · GOLD\n"
                        f"Harga {fmt(last_price)} kembali ke level {fmt(pb['level'])} "
                        f"sesudah iMSS {pb['dir']}.\n"
                        f"Ini zona entry sesuai teknikalmu — cek candle penolakan dulu, "
                        f"SL jangan nempel di level.")


    # --- 4. Pantau Crl/Crh 6month ---
    if monthly_candles and last_price:
        closed_6m, _forming_6m = resample_6m(monthly_candles, now)
        crt6 = find_latest_6m_crt(closed_6m)
        if crt6:
            watch = state.get("watch_6m")
            if not watch or watch.get("t") != crt6["t"] or watch.get("dir") != crt6["dir"]:
                watch = {"dir": crt6["dir"], "target": crt6["target"],
                         "range_low": crt6["range_low"], "range_high": crt6["range_high"],
                         "t": crt6["t"], "near_alerted": False, "clear_alerted": False}
                state["watch_6m"] = watch
                print(f"Pantau 6month: CRT {watch['dir']} target {watch['target']:.2f}")
            level_name = "Crl 6month" if watch["dir"] == "BEARISH" else "Crh 6month"
            dist_pct = abs(last_price - watch["target"]) / watch["target"] * 100
            cleared = (last_price < watch["target"] if watch["dir"] == "BEARISH"
                       else last_price > watch["target"])
            if cleared and not watch.get("clear_alerted"):
                watch["clear_alerted"] = True
                watch["near_alerted"] = True
                if not first_run:
                    arrow = "🔴" if watch["dir"] == "BEARISH" else "🟢"
                    messages.append(
                        f"{arrow} <b>{level_name} CLEAR/patah</b> · GOLD\n"
                        f"Harga {fmt(last_price)} menembus {level_name} {fmt(watch['target'])} "
                        f"(target CRT 6 bulan {watch['dir']}).\n"
                        f"Likuiditas sisi itu sudah diambil. Baca ulang arah dari TF besar: "
                        f"eksternal high/low berikutnya yang menentukan ganti arah atau lanjut.")
            elif not cleared and dist_pct <= 1.0 and not watch.get("near_alerted"):
                watch["near_alerted"] = True
                if not first_run:
                    messages.append(
                        f"👀 <b>Harga mendekati {level_name}</b> · GOLD\n"
                        f"Harga {fmt(last_price)}, {level_name} di {fmt(watch['target'])} "
                        f"(jarak {dist_pct:.2f}%).\n"
                        f"Itu target CRT 6 bulan {watch['dir']} dan area likuiditas. "
                        f"Siap-siap baca reaksi harga di sana pakai urutan CRT+ICT-mu, "
                        f"jangan entry membabi buta ke level.")

    # bersihkan pullback lama
    state["pullbacks"] = [p for p in state.get("pullbacks", []) if not p.get("done")]
    state["seen"] = sorted(seen)[-500:]
    save_state(state)

    if first_run:
        print("Run pertama: state awal disimpan, alert lama tidak dikirim.")
    for m in messages[:6]:
        send_telegram(m)
    print(f"Selesai. {len(messages)} alert baru.")


if __name__ == "__main__":
    main()
