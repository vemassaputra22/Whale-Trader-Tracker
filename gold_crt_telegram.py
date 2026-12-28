# gold_crt_telegram.py — ALERT TELEGRAM GOLD nomor 1, 4, 5, 6
# Diminta user 2026-12-28: "Sekalian kirim tele yang 1,4,5,6".
#   1. CRT 1 jam + 4 jam PAXG (Hyperliquid) selesai menyapu
#   4. Retail OANDA long/short lewat 70%
#   5. Harga dekat tumpukan likuidasi whale PAXG (dalam 0,3%)
#   6. Funding ekstrem (|funding| >= 0,01%/jam)
# Nomor 2 (whale gold open) dan 3 (konsensus KUAT) TIDAK di sini —
# itu jalur workflow whale-gold-alert / sinyal yang sudah ada.
# Dijalankan .github/workflows/gold-crt-telegram.yml: ikut pemicu
# repository_dispatch "whale-check" tiap 15 menit (job cron-job.org
# yang sama) + schedule cadangan tiap jam.
# Jendela pesan 06:30-21:30 WIB: di luar itu TIDAK kirim apa pun;
# CRT 4 jam yang tutup malam dicatat sebagai pending dan dikirim
# pada run pertama pagi hari. Event lain dicek ulang pagi harinya.
# State dedupe di .gold-crt-state (actions/cache).
# TIDAK ADA ringkasan. TIDAK ADA TP/SL karangan — level likuidasi
# yang ditampilkan adalah liquidationPx asli posisi whale.
# Harga CRT/likuidasi/funding = PAXG Hyperliquid, BUKAN spot XAU.
# Sentimen OANDA = XAU/USD retail. Keduanya dibedakan di pesan.
# Secrets: TELEGRAM_BOT_TOKEN, TELEGRAM_GOLD_CHAT_ID
# (jatuh balik ke TELEGRAM_CHAT_ID bila gold kosong).
# Hanya library standar Python.

import html
import http.client
import json
import os
import re
import statistics
import subprocess
import time
import urllib.request
from datetime import datetime, timedelta, timezone

WIB = timezone(timedelta(hours=7))
BULAN_SINGKAT = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun",
                 "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]

HL_INFO = "https://api.hyperliquid.xyz/info"
HL_LEADERBOARD = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
FINTREV_URL = "https://fintrev.com/forex/rates/xauusd-sentiment"
COIN = "PAXG"
GOLD_WALLET = "0xecb63caa47c7c4e77f60f1ce858cf28dc2b82b00"
STATE_DIR = ".gold-crt-state"
STATE_FILE = os.path.join(STATE_DIR, "state.json")
NL = chr(10)
SEP = "━━━━━━━━━━━━━━"

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = (os.environ.get("TELEGRAM_GOLD_CHAT_ID", "")
           or os.environ.get("TELEGRAM_CHAT_ID", ""))
TEST_MODE = os.environ.get("TEST_MODE", "") == "true"
# DRY_RUN=1: cetak pesan ke stdout TANPA kirim Telegram dan TANPA
# simpan state — untuk verifikasi lokal.
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"

RETAIL_THRESHOLD = 70.0        # % long/short retail OANDA
LIQ_NEAR_PCT = 0.3             # % jarak harga ke tumpukan likuidasi
FUNDING_EXTREME_PCT = 0.01     # %/jam, absolut
CRT_FRESH_MIN = 35             # candle tutup lebih lama dari ini = basi
TOP_WHALES = 60                # leaderboard yang dicek posisi PAXG-nya
LIQ_DEDUPE_HOURS = 24          # klaster sama tidak di-alert ulang


# ---------- format ----------

def esc(v):
    return html.escape(str(v), quote=False)


def num(v, fallback=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return fallback


def px(v):
    """Harga gaya Indonesia: 3.617,3"""
    s = format(v, ",.1f")          # 3,617.3
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def pct_id(v, digits=1):
    return format(v, "." + str(digits) + "f").replace(".", ",") + "%"


def usd(v):
    a = abs(v)
    if a >= 1e6:
        return "$" + format(a / 1e6, ".2f") + "M"
    if a >= 1e3:
        return "$" + format(a / 1e3, ".0f") + "K"
    return "$" + format(a, ".0f")


def fmt_wib(ms):
    dt = datetime.fromtimestamp(ms / 1000, tz=WIB)
    return (dt.strftime("%H:%M") + " WIB, " + str(dt.day) + " "
            + BULAN_SINGKAT[dt.month - 1])


def in_window(dt_wib):
    """Jendela pesan user 06:30-21:30 WIB."""
    menit = dt_wib.hour * 60 + dt_wib.minute
    return 6 * 60 + 30 <= menit <= 21 * 60 + 30


# ---------- HTTP ----------

def post_json(url, payload, timeout=25, retries=3):
    last_exc = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as res:
                return json.loads(res.read().decode())
        except Exception as e:
            last_exc = e
            if attempt < retries - 1:
                time.sleep(3 if getattr(e, "code", None) == 429 else 1)
    try:
        out = subprocess.run(
            ["curl", "-s", "-m", "30", "-X", "POST",
             "-H", "Content-Type: application/json",
             "-d", json.dumps(payload), url],
            capture_output=True, timeout=40)
        if out.returncode == 0 and out.stdout:
            return json.loads(out.stdout.decode())
    except Exception as e:
        last_exc = e
    raise last_exc


def get_text(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return res.read().decode("utf-8", "ignore")
    except Exception:
        out = subprocess.run(
            ["curl", "-s", "-m", "30", "-A", "Mozilla/5.0", url],
            capture_output=True, timeout=40)
        if out.returncode == 0 and out.stdout:
            return out.stdout.decode("utf-8", "ignore")
        raise


def get_json(url):
    # Leaderboard ~38MB, koneksi kadang putus di tengah (IncompleteRead).
    # Lanjutkan unduhan dengan HTTP Range sampai lengkap.
    data = b""
    total = None
    for _ in range(20):
        headers = {}
        if data:
            headers["Range"] = "bytes=%d-" % len(data)
            time.sleep(1)
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as res:
                if res.status == 200 and data:
                    data = b""
                    total = None
                if total is None:
                    cr = res.headers.get("Content-Range")
                    if cr and "/" in cr:
                        total = int(cr.rsplit("/", 1)[1])
                    elif res.headers.get("Content-Length"):
                        total = int(res.headers["Content-Length"])
                while True:
                    try:
                        chunk = res.read(1024 * 1024)
                    except http.client.IncompleteRead as e:
                        data += e.partial
                        break
                    if not chunk:
                        break
                    data += chunk
        except Exception:
            pass
        if total is not None and len(data) >= total:
            break
        if total is None and data:
            break
    if total is not None and len(data) < total:
        raise ValueError("Unduhan leaderboard tidak lengkap: %d dari %d byte"
                         % (len(data), total))
    if not data:
        raise ValueError("Unduhan leaderboard kosong")
    return json.loads(data.decode())


# ---------- logika murni (diuji unit test) ----------

def detect_crt(candles):
    """CRT dari dua candle TERTUTUP terakhir.
    candles: list dict {t,T,o,c,h,l,v} urut lama->baru, candle berjalan
    TIDAK termasuk. Valid bila candle 2 menembus high dan/atau low
    candle 1 lalu tutup kembali di dalam range candle 1.
    Kembalikan dict event atau None."""
    if not candles or len(candles) < 2:
        return None
    c1, c2 = candles[-2], candles[-1]
    hi1, lo1 = num(c1["h"]), num(c1["l"])
    hi2, lo2, close2 = num(c2["h"]), num(c2["l"]), num(c2["c"])
    if hi1 <= lo1 or close2 <= 0:
        return None
    if not (lo1 <= close2 <= hi1):
        return None                     # tutup di luar range: bukan CRT
    sweep_high = hi2 > hi1
    sweep_low = lo2 < lo1
    if not sweep_high and not sweep_low:
        return None
    if sweep_high and sweep_low:
        side = "DUA_SISI"
        sweep_px = max(hi2 - hi1, lo1 - lo2)
        target = None
    elif sweep_high:
        side = "HIGH"
        sweep_px = hi2 - hi1
        target = lo1
    else:
        side = "LOW"
        sweep_px = lo1 - lo2
        target = hi1
    vols = [num(c["v"]) for c in candles[:-1][-20:] if num(c["v"]) > 0]
    med_vol = statistics.median(vols) if vols else 0
    vol2 = num(c2["v"])
    weak = (sweep_px / close2 * 100 < 0.02
            or (med_vol > 0 and vol2 < 0.3 * med_vol))
    return {
        "side": side, "range_lo": lo1, "range_hi": hi1,
        "sweep_hi": hi2, "sweep_lo": lo2, "close": close2,
        "target": target, "close_ms": int(c2["T"]) + 1,
        "volume": vol2, "weak": weak,
    }


def retail_should_alert(prev, long_pct, short_pct):
    """Alert hanya saat BARU melewati ambang 70% di satu sisi.
    prev: state lama {side, long, short} atau None."""
    if long_pct >= RETAIL_THRESHOLD:
        side = "LONG"
    elif short_pct >= RETAIL_THRESHOLD:
        side = "SHORT"
    else:
        return None
    if prev and prev.get("side") == side:
        return None                     # masih sisi sama di atas ambang
    return side


def funding_should_alert(prev_side, funding_pct):
    """funding_pct dalam %/jam. Alert saat baru ekstrem / ganti sisi."""
    if abs(funding_pct) < FUNDING_EXTREME_PCT:
        return None
    side = "LONG_RAMAI" if funding_pct > 0 else "SHORT_RAMAI"
    if prev_side == side:
        return None
    return side


def liq_clusters(positions, mark):
    """Klaster level likuidasi whale dalam LIQ_NEAR_PCT dari mark.
    positions: [{side, liq, size_usd}]. Kembalikan list klaster
    {arah: ATAS/BAWAH, nearest, total_usd, count, key}."""
    if not mark or mark <= 0:
        return []
    near = []
    for p in positions:
        liq = num(p.get("liq"))
        if liq <= 0:
            continue
        dist_pct = abs(liq - mark) / mark * 100
        if dist_pct > LIQ_NEAR_PCT:
            continue
        # Liq harus di sisi yang masuk akal: LONG di bawah, SHORT di atas.
        if p.get("side") == "LONG" and liq >= mark:
            continue
        if p.get("side") == "SHORT" and liq <= mark:
            continue
        near.append((liq, num(p.get("size_usd"))))
    clusters = []
    for arah, items in (("ATAS", [x for x in near if x[0] > mark]),
                        ("BAWAH", [x for x in near if x[0] < mark])):
        if not items:
            continue
        nearest = min(items, key=lambda x: abs(x[0] - mark))[0]
        bucket = round(nearest / 5) * 5     # kunci dedupe per $5
        clusters.append({
            "arah": arah, "nearest": nearest,
            "total_usd": sum(x[1] for x in items),
            "count": len(items),
            "key": arah + ":" + str(bucket),
        })
    return clusters


# ---------- ambil data ----------

def fetch_candles(interval, hours_back):
    now_ms = int(time.time() * 1000)
    data = post_json(HL_INFO, {"type": "candleSnapshot", "req": {
        "coin": COIN, "interval": interval,
        "startTime": now_ms - hours_back * 3600 * 1000,
        "endTime": now_ms}})
    if not isinstance(data, list):
        raise ValueError("candleSnapshot tak terduga")
    # Buang candle yang masih berjalan (T di masa depan).
    return [c for c in data if int(c["T"]) < now_ms]


def fetch_ctx():
    """Mark + funding PAXG dari metaAndAssetCtxs.
    funding HL = rate per jam (desimal)."""
    data = post_json(HL_INFO, {"type": "metaAndAssetCtxs"})
    universe, ctxs = data[0]["universe"], data[1]
    for i, u in enumerate(universe):
        if u["name"] == COIN:
            return num(ctxs[i].get("markPx")), num(ctxs[i].get("funding")) * 100
    raise ValueError("PAXG tidak ada di universe")


def fetch_oanda():
    """Sentimen retail OANDA XAU/USD dari halaman publik Fintrev
    (mengutip FXSSI/OANDA client book). Kembalikan (long, short)
    atau None bila gagal parse / tidak masuk akal — tanpa alert palsu."""
    try:
        page = get_text(FINTREV_URL)
    except Exception as e:
        print("Gagal ambil halaman sentimen:", e)
        return None
    m = re.search(r"<b>OANDA</b>.*?<td class=\"c-num\">([\d.]+)%</td>"
                  r"\s*<td class=\"c-num\">([\d.]+)%</td>", page, re.S)
    if not m:
        print("Baris OANDA tidak ditemukan di halaman sentimen.")
        return None
    long_pct, short_pct = float(m.group(1)), float(m.group(2))
    if not (0 <= long_pct <= 100 and 0 <= short_pct <= 100):
        return None
    if abs(long_pct + short_pct - 100) > 2:
        print("Sentimen tidak masuk akal:", long_pct, short_pct)
        return None
    return long_pct, short_pct


def fetch_paxg_positions():
    """Posisi PAXG whale: top leaderboard + wallet gold langganan."""
    lb = get_json(HL_LEADERBOARD)
    rows = sorted(lb.get("leaderboardRows", []),
                  key=lambda r: num(r.get("accountValue")), reverse=True)
    addresses = [r["ethAddress"].lower() for r in rows[:TOP_WHALES]]
    if GOLD_WALLET not in addresses:
        addresses.append(GOLD_WALLET)
    positions = []
    for addr in addresses:
        time.sleep(0.2)
        try:
            state = post_json(HL_INFO,
                              {"type": "clearinghouseState", "user": addr})
        except Exception as e:
            print("Gagal fetch whale", addr[:10], ":", e)
            continue
        if not isinstance(state, dict):
            continue
        for ap in state.get("assetPositions", []):
            p = ap.get("position", {})
            if p.get("coin") != COIN:
                continue
            szi = num(p.get("szi"))
            if szi == 0:
                continue
            positions.append({
                "side": "SHORT" if szi < 0 else "LONG",
                "liq": num(p.get("liquidationPx")),
                "size_usd": num(p.get("positionValue")),
            })
    return positions


# ---------- pesan ----------

def msg_crt(tf_label, ev):
    if ev["side"] == "HIGH":
        judul = "sapuan HIGH"
        detail = ("Menembus high " + px(ev["range_hi"]) + " ke "
                  + px(ev["sweep_hi"]) + ", tutup " + px(ev["close"])
                  + " kembali di dalam range.")
        target = "Target batas seberang: <b>" + px(ev["target"]) + "</b>"
    elif ev["side"] == "LOW":
        judul = "sapuan LOW"
        detail = ("Menembus low " + px(ev["range_lo"]) + " ke "
                  + px(ev["sweep_lo"]) + ", tutup " + px(ev["close"])
                  + " kembali di dalam range.")
        target = "Target batas seberang: <b>" + px(ev["target"]) + "</b>"
    else:
        judul = "sapuan DUA SISI"
        detail = ("Menembus high ke " + px(ev["sweep_hi"]) + " dan low ke "
                  + px(ev["sweep_lo"]) + ", tutup " + px(ev["close"])
                  + " di dalam range. Arah ambigu.")
        target = "Tidak ada target tunggal — dua sisi tersapu."
    lines = [
        "🟡 <b>CRT GOLD " + tf_label + " — " + judul + "</b>",
        SEP,
        "Range: " + px(ev["range_lo"]) + "–" + px(ev["range_hi"]),
        detail,
        target,
        "Tutup candle: " + fmt_wib(ev["close_ms"]),
    ]
    if ev["weak"]:
        lines.append("⚠️ Sapuan kecil / volume tipis — sinyal lemah, "
                     "jangan dibaca kuat.")
    lines.append(SEP)
    lines.append("<i>Hyperliquid · PAXG (bukan spot XAU) · data untuk "
                 "disimpulkan, bukan perintah entry</i>")
    return NL.join(lines)


def msg_retail(side, long_pct, short_pct):
    ramai = "LONG" if side == "LONG" else "SHORT"
    return NL.join([
        "👥 <b>RETAIL OANDA KEPENUHAN — " + ramai + "</b>",
        SEP,
        "Long " + pct_id(long_pct) + " · Short " + pct_id(short_pct),
        "Retail sudah penuh di sisi " + ramai + " (lewat 70%). "
        "Hati-hati ikut arah yang sama di ujung — SL tipis gampang "
        "kesapu koreksi.",
        SEP,
        "<i>OANDA client book XAU/USD via Fintrev/FXSSI</i>",
    ])


def msg_liq(cluster, mark):
    arah = "di ATAS" if cluster["arah"] == "ATAS" else "di BAWAH"
    dist = abs(cluster["nearest"] - mark) / mark * 100
    return NL.join([
        "🧲 <b>HARGA DEKAT TUMPUKAN LIKUIDASI " + cluster["arah"] + "</b>",
        SEP,
        "Mark PAXG: " + px(mark),
        "Level likuidasi whale terdekat " + arah + ": <b>"
        + px(cluster["nearest"]) + "</b> (jarak " + pct_id(dist, 2) + ")",
        "Isi tumpukan: " + str(cluster["count"]) + " posisi whale, total "
        + usd(cluster["total_usd"]),
        "Harga sering tertarik menyapu level seperti ini. Jangan taruh "
        "SL persis di level itu.",
        SEP,
        "<i>Hyperliquid · likuidasi asli posisi whale PAXG · bukan spot XAU</i>",
    ])


def msg_funding(side, funding_pct, mark):
    ramai = "LONG" if side == "LONG_RAMAI" else "SHORT"
    return NL.join([
        "🔥 <b>FUNDING GOLD EKSTREM — " + ramai + " RAMAI</b>",
        SEP,
        "Funding PAXG: " + pct_id(funding_pct, 4) + "/jam",
        "Mark PAXG: " + px(mark),
        "Sisi " + ramai + " membayar mahal untuk bertahan — posisi "
        "searah rawan kesapu.",
        SEP,
        "<i>Hyperliquid · PAXG (bukan spot XAU)</i>",
    ])


def send_telegram(text):
    if not BOT_TOKEN or not CHAT_ID:
        print("TELEGRAM_BOT_TOKEN / TELEGRAM_GOLD_CHAT_ID belum di-set.")
        return False
    url = "https://api.telegram.org/bot" + BOT_TOKEN + "/sendMessage"
    try:
        data = post_json(url, {"chat_id": CHAT_ID, "text": text[:4096],
                               "parse_mode": "HTML",
                               "disable_web_page_preview": True})
        return bool(data.get("ok"))
    except Exception as e:
        print("Gagal kirim Telegram:", e)
        return False


def send_all(text):
    if DRY_RUN:
        print("─── [DRY_RUN] pesan yang akan dikirim ───")
        print(text)
        print("─── [akhir pesan] ───")
        return True
    return send_telegram(text)


# ---------- state ----------

def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    if DRY_RUN:
        print("[DRY_RUN] state tidak disimpan:", json.dumps(state)[:300])
        return
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


# ---------- main ----------

def main():
    now = datetime.now(WIB)
    now_ms = int(time.time() * 1000)
    state = load_state()
    window = in_window(now)
    print("Run", now.strftime("%Y-%m-%d %H:%M WIB"),
          "| jendela pesan:", window, "| dry_run:", DRY_RUN)

    if TEST_MODE:
        send_all("✅ <b>Tes Gold CRT Telegram</b>" + NL + SEP + NL
                 + "Workflow alert gold 1,4,5,6 terhubung ke grup ini.")
        return

    # Pending CRT 4 jam dari malam: kirim pada run pertama pagi hari.
    if window and state.get("pending"):
        for item in state["pending"]:
            send_all(item["text"])
        state["pending"] = []

    # --- 1. CRT 1h + 4h (dicek juga malam hari untuk pending 4h) ---
    crt_seen = state.setdefault("crt_seen", {})
    for tf, label, hours in (("1h", "1 JAM", 48), ("4h", "4 JAM", 120)):
        try:
            candles = fetch_candles(tf, hours)
        except Exception as e:
            print("Gagal ambil candle", tf, ":", e)
            continue
        ev = detect_crt(candles)
        if not ev:
            print("CRT", tf, ": tidak ada sapuan valid.")
            continue
        key = tf + ":" + str(ev["close_ms"]) + ":" + ev["side"]
        if crt_seen.get(tf) == key:
            print("CRT", tf, ": event sama, sudah pernah dilaporkan.")
            continue
        crt_seen[tf] = key
        fresh = now_ms - ev["close_ms"] <= CRT_FRESH_MIN * 60 * 1000
        print("CRT", tf, ev["side"], "tutup", fmt_wib(ev["close_ms"]),
              "fresh:", fresh, "weak:", ev["weak"])
        if window and fresh:
            send_all(msg_crt(label, ev))
        elif not window and tf == "4h":
            pending = state.setdefault("pending", [])
            if all(p["key"] != key for p in pending):
                pending.append({"key": key, "text": msg_crt(label, ev)})
            print("CRT 4h malam: dicatat pending untuk pagi.")
        # CRT basi / 1h malam: cukup ditandai seen, tanpa pesan.

    if not window:
        save_state(state)
        print("Di luar jendela pesan — selesai tanpa kirim.")
        return

    # --- 4. Retail OANDA > 70% ---
    oanda = fetch_oanda()
    if oanda:
        long_pct, short_pct = oanda
        print("OANDA long", long_pct, "short", short_pct)
        side = retail_should_alert(state.get("oanda"), long_pct, short_pct)
        state["oanda"] = {
            "side": ("LONG" if long_pct >= RETAIL_THRESHOLD else
                     "SHORT" if short_pct >= RETAIL_THRESHOLD else None),
            "long": long_pct, "short": short_pct}
        if side:
            send_all(msg_retail(side, long_pct, short_pct))
    else:
        print("Sentimen OANDA dilewati (gagal parse).")

    # --- 6. Funding ekstrem + mark untuk likuidasi ---
    mark = 0
    try:
        mark, funding_pct = fetch_ctx()
        print("PAXG mark", mark, "funding %/jam", funding_pct)
        fside = funding_should_alert(state.get("funding_side"), funding_pct)
        state["funding_side"] = (
            "LONG_RAMAI" if funding_pct >= FUNDING_EXTREME_PCT else
            "SHORT_RAMAI" if funding_pct <= -FUNDING_EXTREME_PCT else None)
        if fside:
            send_all(msg_funding(fside, funding_pct, mark))
    except Exception as e:
        print("Gagal ambil mark/funding:", e)

    # --- 5. Dekat tumpukan likuidasi whale ---
    if mark > 0:
        try:
            positions = fetch_paxg_positions()
            print("Posisi PAXG whale ditemukan:", len(positions))
            clusters = liq_clusters(positions, mark)
            liq_seen = state.setdefault("liq_seen", {})
            # Buang dedupe lama.
            cutoff = now_ms - LIQ_DEDUPE_HOURS * 3600 * 1000
            state["liq_seen"] = {k: v for k, v in liq_seen.items()
                                 if v > cutoff}
            for cl in clusters:
                print("Klaster likuidasi", cl["key"], cl["nearest"],
                      cl["count"], "posisi")
                if cl["key"] in state["liq_seen"]:
                    continue
                state["liq_seen"][cl["key"]] = now_ms
                send_all(msg_liq(cl, mark))
            if not clusters:
                print("Tidak ada tumpukan likuidasi dalam 0,3% harga.")
        except Exception as e:
            print("Gagal cek likuidasi:", e)

    save_state(state)
    print("Selesai.")


if __name__ == "__main__":
    main()
