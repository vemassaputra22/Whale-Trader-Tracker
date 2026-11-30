# whale_gold_alert.py
# Alert Telegram KHUSUS GOLD (PAXG) — posisi whale PAXG di Hyperliquid.
# Dijalankan oleh .github/workflows/whale-gold-alert.yml (GitHub Actions).
# HANYA memantau PAXG. Tidak menyentuh koin lain.
#
# Alert yang dikirim (live saja, TANPA ringkasan):
#   (1) posisi PAXG BARU >= GOLD_MIN_USD (default $25.000)
#   (2) posisi PAXG DITUTUP (termasuk yang kena TP/SL whale, bila terdeteksi)
#   (3) posisi PAXG DEKAT LIKUIDASI (jarak mark ke liq <= LIQ_DANGER_PCT)
#   (4) perubahan ukuran posisi PAXG >= 20% DAN >= $25.000 (tambah/kurangi)
#
# ATURAN POSISI BARU (sama seperti notifier futures): alert "posisi baru"
# HANYA untuk posisi yang benar-benar baru dibuka — dicek lewat fills
# Hyperliquid (userFillsByTime): harus ada fill pembuka (Open Long /
# Open Short) untuk PAXG dalam RECENT_OPEN_HOURS jam terakhir (default 24).
# Registry "seen" di state mengingat semua posisi yang pernah terlihat,
# supaya posisi lama tidak pernah di-alert sebagai baru lagi.
# JAM BUKA: notif posisi baru menampilkan jam whale membuka posisi itu
# (dari waktu fill pembuka, WIB) — "Dibuka: HH:MM WIB, tanggal".
#
# SL TIPIS (untuk user, trader SL tipis): tiap kartu menampilkan baris
# "SL tipis saran (X%)" yang DIHITUNG dari MARK saat ini (LONG: mark x
# (1 - X%); SHORT: mark x (1 + X%)), X dari Variable GitHub SL_TIPIS_PCT
# (default 1). Ini SARAN hitungan dari % pilihan user, BUKAN SL yang
# dipasang whale. SL/TP whale yang asli hanya ditampilkan bila whale
# benar-benar memasang trigger order di Hyperliquid, kalau tidak ada
# tertulis "Belum pasang TP/SL". TIDAK ADA TP/SL karangan di file ini.
#
# LIKUIDASI ABSURD: harga liq dari API kadang tidak masuk akal (misal
# $1,2 juta untuk PAXG yang harganya $3,6 rb — artefak cross margin).
# Liq seperti itu DIABAIKAN: tidak tampil di kartu, tidak memicu alert
# dekat likuidasi. Liq dianggap wajar hanya bila berada di sisi yang
# benar (LONG: di bawah mark, SHORT: di atas mark) dan jaraknya < 1000%
# dari mark.
#
# Format pesan: kartu HTML Telegram seperti notifier futures — header
# emoji, garis pemisah, bar harga Liq-SL-Entry-Mark-TP terurut naik,
# TP/SL/Liq + jarak %. Keterangan bar di bawahnya (Mark = harga kini,
# Entry = harga buka, Liq = harga likuidasi). Jarak >1000% ditulis
# "sangat jauh", bukan angka persen raksasa.
# Rahasia TIDAK ditulis di file ini. Dari GitHub Secrets:
#   TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
# State di .whale-gold-state (actions/cache). Hanya library standar Python.

import html
import http.client
import json
import os
import subprocess
import time
import urllib.request
from datetime import datetime, timedelta, timezone

WIB = timezone(timedelta(hours=7))
BULAN_SINGKAT = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]

COIN = "PAXG"

HL_INFO = "https://api.hyperliquid.xyz/info"
HL_LEADERBOARD = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
STATE_DIR = ".whale-gold-state"
STATE_FILE = os.path.join(STATE_DIR, "state.json")
NL = chr(10)
SEP = "━━━━━━━━━━━━━━"

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
GOLD_MIN_USD = float(os.environ.get("GOLD_MIN_USD", "25000") or 25000)
LIQ_DANGER_PCT = float(os.environ.get("LIQ_DANGER_PCT", "12") or 12)
RECENT_OPEN_HOURS = float(os.environ.get("RECENT_OPEN_HOURS", "24") or 24)
SL_TIPIS_PCT = float(os.environ.get("SL_TIPIS_PCT", "1") or 1)
RESIZE_MIN_PCT = float(os.environ.get("RESIZE_MIN_PCT", "20") or 20)
RESIZE_MIN_USD = float(os.environ.get("RESIZE_MIN_USD", "25000") or 25000)
MIN_TRACK_USD = 1000.0  # posisi di bawah ini tidak disimpan di state
TEST_MODE = os.environ.get("TEST_MODE", "") == "true"
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"
MAX_MESSAGES = 5

# SL tipis di luar 0,1%-10% hampir pasti salah ketik variable — pakai default.
if not (0.1 <= SL_TIPIS_PCT <= 10):
    print("SL_TIPIS_PCT di luar batas wajar (" + str(SL_TIPIS_PCT) + "), pakai 1%.")
    SL_TIPIS_PCT = 1.0


def fmt_wib(ms):
    """Ubah epoch ms menjadi 'HH:MM WIB, DD Mon YYYY'."""
    dt = datetime.fromtimestamp(ms / 1000, tz=WIB)
    return dt.strftime("%H:%M") + " WIB, " + str(dt.day) + " " + BULAN_SINGKAT[dt.month - 1] + " " + str(dt.year)


def esc(v):
    return html.escape(str(v), quote=False)


def num(v, fallback=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return fallback


def usd(v):
    a = abs(v)
    sign = "-" if v < 0 else ""
    if a >= 1e9:
        return sign + "$" + format(a / 1e9, ".2f") + "B"
    if a >= 1e6:
        return sign + "$" + format(a / 1e6, ".2f") + "M"
    if a >= 1e3:
        return sign + "$" + format(a / 1e3, ".1f") + "K"
    return sign + "$" + format(a, ".0f")


def usd_signed(v):
    if v > 0:
        return "+" + usd(v)
    return usd(v)


def px(v):
    if v >= 1000:
        return format(v, ",.1f")
    if v >= 100:
        return format(v, ".2f")
    if v >= 1:
        return format(v, ".3f")
    if v >= 0.01:
        return format(v, ".4f")
    return format(v, ".6f")


def pct_str(target, ref):
    if not ref:
        return ""
    d = (target - ref) / ref * 100
    if abs(d) > 1000:
        return (">1000%" if d >= 0 else "<-1000%")
    return ("+" if d >= 0 else "") + format(d, ".1f") + "%"


def dist_str(target, ref):
    if not ref:
        return ""
    d = abs(target - ref) / ref * 100
    if d > 1000:
        return "sangat jauh"
    return format(d, ".1f") + "%"


def thin_sl(mark, side, pct):
    """SL tipis saran dari MARK saat ini. LONG: mark x (1 - pct%).
    SHORT: mark x (1 + pct%). Ini hitungan, BUKAN SL whale."""
    if not mark or mark <= 0:
        return None
    if side == "LONG":
        return mark * (1 - pct / 100.0)
    return mark * (1 + pct / 100.0)


def liq_valid(liq, mark, side):
    """Liq dianggap wajar hanya bila di sisi yang benar dan jaraknya
    < 1000% dari mark. Liq absurd (misal $1,2 jt untuk PAXG $3,6 rb,
    artefak cross margin) mengembalikan False."""
    if not liq or not mark or liq <= 0 or mark <= 0:
        return False
    if side == "LONG" and liq >= mark:
        return False
    if side == "SHORT" and liq <= mark:
        return False
    return abs(liq - mark) / mark * 100 < 1000


def post_json(url, payload, timeout=25, retries=3):
    """POST JSON dengan retry: koneksi ke Hyperliquid kadang putus di tengah
    jalan (IncompleteRead / remote closed) atau kena rate limit (429).
    Bila urllib tetap gagal, coba curl (terbukti jauh lebih stabil di
    runtime ini untuk unduhan besar maupun POST kecil)."""
    last_exc = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as res:
                return json.loads(res.read().decode())
        except Exception as e:
            last_exc = e
            code = getattr(e, "code", None)
            if attempt < retries - 1:
                time.sleep(3 if code == 429 else 1)
    try:
        out = subprocess.run(
            ["curl", "-s", "-m", "30", "-X", "POST", "-H", "Content-Type: application/json",
             "-d", json.dumps(payload), url],
            capture_output=True, timeout=40)
        if out.returncode == 0 and out.stdout:
            return json.loads(out.stdout.decode())
    except Exception as e:
        last_exc = e
    raise last_exc


def get_json(url):
    # Leaderboard ~38MB dan koneksi kadang terputus di tengah jalan
    # (IncompleteRead). Lanjutkan unduhan dengan HTTP Range sampai lengkap.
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
                    # Server mengabaikan Range: unduh ulang dari awal.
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
            # Gagal di tengah jalan: coba lagi dengan Range (loop berikutnya).
            pass
        if total is not None and len(data) >= total:
            break
        if total is None and data:
            break
    if total is not None and len(data) < total:
        raise ValueError("Unduhan leaderboard tidak lengkap: %d dari %d byte" % (len(data), total))
    if not data:
        raise ValueError("Unduhan leaderboard kosong")
    return json.loads(data.decode())


def fetch_marks():
    data = post_json(HL_INFO, {"type": "metaAndAssetCtxs"})
    if not isinstance(data, list) or len(data) < 2:
        raise ValueError("metaAndAssetCtxs mengembalikan data tak terduga")
    universe = data[0]["universe"]
    ctxs = data[1]
    marks = {}
    for i, u in enumerate(universe):
        if i < len(ctxs):
            marks[u["name"]] = num(ctxs[i].get("markPx"))
    return marks


def fetch_positions():
    """Posisi PAXG whale: top-100 leaderboard by accountValue, lalu
    clearinghouseState per whale. Berhenti setelah 20 whale berposisi
    supaya run tiap 15 menit tetap ringan. Hanya posisi PAXG yang
    dikembalikan (ukuran >= MIN_TRACK_USD). Order trigger (TP/SL whale)
    hanya diambil untuk whale yang memang pegang PAXG."""
    lb = get_json(HL_LEADERBOARD)
    rows = sorted(lb.get("leaderboardRows", []), key=lambda r: num(r.get("accountValue")), reverse=True)
    addresses = [r["ethAddress"].lower() for r in rows[:100]]
    marks = fetch_marks()
    mark_paxg = marks.get(COIN, 0)
    positions = []
    whales_with_pos = 0
    failed = 0
    for addr in addresses:
        if whales_with_pos >= 20:
            break
        time.sleep(0.3)  # jeda kecil antar whale supaya tidak kena rate limit
        try:
            state = post_json(HL_INFO, {"type": "clearinghouseState", "user": addr})
        except Exception as e:
            failed += 1
            print("Gagal fetch whale", addr[:10], ":", e)
            continue
        if not isinstance(state, dict):
            continue  # API mengembalikan null/kosong: whale tanpa posisi
        aps = state.get("assetPositions", [])
        if aps:
            whales_with_pos += 1
        paxg_ap = None
        for ap in aps:
            p = ap.get("position", {})
            if p.get("coin") == COIN:
                paxg_ap = p
                break
        if paxg_ap is None:
            continue
        p = paxg_ap
        size_usd = num(p.get("positionValue"))
        szi = num(p.get("szi"))
        if size_usd < MIN_TRACK_USD or szi == 0:
            continue
        side = "SHORT" if szi < 0 else "LONG"
        entry = num(p.get("entryPx"))
        tp = None
        sl = None
        try:
            orders = post_json(HL_INFO, {"type": "frontendOpenOrders", "user": addr})
        except Exception:
            orders = []
        for o in orders or []:
            if o.get("coin") != COIN:
                continue
            if not o.get("isTrigger") and not o.get("isPositionTpsl"):
                continue
            trig = num(o.get("triggerPx"))
            if trig <= 0:
                continue
            profit_side = trig > entry if side == "LONG" else trig < entry
            if profit_side:
                if tp is None or abs(trig - entry) < abs(tp - entry):
                    tp = trig
            else:
                if sl is None or abs(trig - entry) < abs(sl - entry):
                    sl = trig
        lev = p.get("leverage") or {}
        liq_raw = p.get("liquidationPx")
        liq = num(liq_raw) if liq_raw else None
        if liq is not None and not liq_valid(liq, mark_paxg, side):
            print("Liq absurd diabaikan:", addr[:10], side, "liq", liq, "mark", mark_paxg)
            liq = None
        pnl_raw = p.get("unrealizedPnl")
        positions.append({
            "key": addr + "|" + COIN,
            "whale": addr,
            "coin": COIN,
            "side": side,
            "entry": entry,
            "size_usd": size_usd,
            "size_coin": abs(szi),
            "leverage": int(num(lev.get("value"), 1)),
            "lev_type": lev.get("type", "cross"),
            "mark": mark_paxg if mark_paxg else entry,
            "liq": liq,
            "tp": tp,
            "sl": sl,
            "pnl": num(pnl_raw) if pnl_raw is not None else None,
        })
    print("Whale berposisi:", whales_with_pos, "- gagal fetch:", failed, "- posisi PAXG:", len(positions))
    return positions, marks


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return None


def save_state(state):
    os.makedirs(STATE_DIR, exist_ok=True)
    state["saved_at"] = int(time.time() * 1000)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def crossed(prev_mark, now_mark, level):
    return (prev_mark < level <= now_mark) or (prev_mark > level >= now_mark)


def recent_open_time(addr, coin, side, hours):
    """Kembalikan waktu (epoch ms) fill pembuka TERBARU untuk `coin` dalam
    `hours` jam terakhir, atau None bila tidak ada / pengecekan gagal.
    Dipakai untuk membuktikan posisi benar-benar baru dibuka DAN untuk
    menampilkan jam bukanya di notif."""
    try:
        now_ms = int(time.time() * 1000)
        start_ms = now_ms - int(hours * 3600 * 1000)
        fills = post_json(HL_INFO, {"type": "userFillsByTime", "user": addr, "startTime": start_ms, "endTime": now_ms})
    except Exception as e:
        print("Cek fills gagal untuk", addr[:10], coin, ":", e)
        return None
    want = "Open Long" if side == "LONG" else "Open Short"
    best = None
    for f in fills or []:
        if f.get("coin") == coin and f.get("dir") == want:
            t = num(f.get("time"))
            if t and (best is None or t > best):
                best = t
    return best


def should_alert_new(p, prev, seen, hours):
    """Alert 'posisi baru' hanya bila posisi ini belum pernah terlihat di
    run sebelumnya maupun di registry seen, DAN ada fill pembuka dalam
    `hours` jam terakhir. Kembalikan (True/False, jam buka ms / None).
    Posisi lama yang baru terdeteksi -> (False, None)."""
    if p["key"] in prev or p["key"] in seen:
        return False, None
    t = recent_open_time(p["whale"], p["coin"], p["side"], hours)
    return (t is not None), t


def resize_kind(old_size, new_size, min_pct=RESIZE_MIN_PCT, min_usd=RESIZE_MIN_USD):
    """Klasifikasi perubahan ukuran: 'up' (tambah), 'down' (kurangi),
    atau None bila di bawah ambang. Ambang: >= min_pct% DAN >= min_usd $."""
    if not old_size or old_size <= 0:
        return None
    delta = new_size - old_size
    if abs(delta) < min_usd:
        return None
    if abs(delta) / old_size * 100 < min_pct:
        return None
    return "up" if delta > 0 else "down"


def classify_closed(old, mark_now):
    """Posisi yang hilang dari pantauan: 'TP' / 'SL' bila harga kini
    sudah melewati TP/SL whale, selain itu None (tutup biasa/manual)."""
    tp = old.get("tp")
    sl = old.get("sl")
    if not mark_now:
        return None
    if tp and ((old["side"] == "LONG" and mark_now >= tp) or (old["side"] == "SHORT" and mark_now <= tp)):
        return "TP"
    if sl and ((old["side"] == "LONG" and mark_now <= sl) or (old["side"] == "SHORT" and mark_now >= sl)):
        return "SL"
    return None


def price_bar(p):
    pts = []
    if p.get("liq"):
        pts.append(("Liq", p["liq"]))
    if p.get("sl"):
        pts.append(("SL", p["sl"]))
    if p.get("entry"):
        pts.append(("Entry", p["entry"]))
    if p.get("mark"):
        pts.append(("Mark", p["mark"]))
    if p.get("tp"):
        pts.append(("TP", p["tp"]))
    pts.sort(key=lambda x: x[1])
    parts = [name + " $" + px(val) for name, val in pts]
    return " — ".join(parts)


def card_text(kind, p, extra_note=""):
    # kind: new | closed | closed_tp | closed_sl | tp_hit | sl_hit |
    #       liq_danger | resize_up | resize_down | test
    headers = {
        "new": "🥇 <b>POSISI GOLD BARU — WHALE</b>",
        "closed": "👋 <b>POSISI GOLD TUTUP — WHALE</b>",
        "closed_tp": "🎯 <b>GOLD: KEMUNGKINAN TP KENA — POSISI TUTUP</b>",
        "closed_sl": "🛑 <b>GOLD: KEMUNGKINAN SL KENA — POSISI TUTUP</b>",
        "tp_hit": "🎯 <b>GOLD: TP KENA — WHALE</b>",
        "sl_hit": "🛑 <b>GOLD: SL KENA — WHALE</b>",
        "liq_danger": "⚠️ <b>GOLD DEKAT LIKUIDASI — WHALE</b>",
        "resize_up": "📈 <b>WHALE TAMBAH POSISI GOLD</b>",
        "resize_down": "📉 <b>WHALE KURANGI POSISI GOLD</b>",
        "test": "🥇 <b>Alert Gold (PAXG) — TES</b>",
    }
    header = headers.get(kind, headers["new"])
    side = p.get("side", "")
    side_emoji = "🟢" if side == "LONG" else "🔴"
    mark = num(p.get("mark"))
    entry = num(p.get("entry"))
    lines = []
    lines.append(header)
    lines.append(SEP)
    title_line = side_emoji + " <b>GOLD · PAXG " + esc(side) + " " + esc(p.get("leverage", "")) + "x</b>"
    if p.get("lev_type"):
        title_line += " (" + esc(p["lev_type"]) + ")"
    lines.append(title_line)
    lines.append(SEP)
    if kind == "new" and p.get("open_ms"):
        lines.append("🕐 Dibuka: <b>" + esc(fmt_wib(num(p["open_ms"]))) + "</b>")
    lines.append("💰 Ukuran: <b>" + esc(usd(num(p.get("size_usd")))) + "</b> — " + esc(format(num(p.get("size_coin")), ".4f")) + " PAXG")
    lines.append("📍 Entry: <b>$" + esc(px(entry)) + "</b>  •  Mark (harga kini): <b>$" + esc(px(mark)) + "</b>")
    if mark and entry:
        lines.append("📍 Mark vs entry whale: <b>" + esc(pct_str(mark, entry)) + "</b>" + (" — harga sudah jauh di atas entry whale, hati-hati kejar harga." if abs(mark - entry) / entry * 100 >= 2 else ""))
    pnl = p.get("pnl")
    if pnl is not None:
        try:
            pnl_f = float(pnl)
            roe_txt = ""
            margin = num(p.get("size_usd")) / max(int(num(p.get("leverage"), 1)), 1) if p.get("size_usd") else 0
            if margin:
                roe = pnl_f / margin * 100
                roe_txt = " (" + ("+" if roe >= 0 else "") + format(roe, ".1f") + "%)"
            pnl_emoji = "📈" if pnl_f >= 0 else "📉"
            lines.append(pnl_emoji + " PnL: <b>" + esc(usd_signed(pnl_f)) + esc(roe_txt) + "</b>")
        except (TypeError, ValueError):
            pass
    bar = price_bar(p)
    if bar:
        lines.append(SEP)
        lines.append("<code>" + esc(bar) + "</code>")
        lines.append("<i>Mark = harga kini · Entry = harga buka · Liq = harga likuidasi</i>")
    lines.append(SEP)
    # TP box — hanya dari trigger order whale yang asli
    if p.get("tp"):
        lines.append("🎯 TP: <b>$" + esc(px(num(p["tp"]))) + "</b>  •  " + esc(pct_str(num(p["tp"]), mark)) + " dari Mark  •  " + esc(pct_str(num(p["tp"]), entry)) + " dari Entry")
    else:
        lines.append("🎯 TP: <i>Belum pasang TP</i>")
    if p.get("sl"):
        lines.append("🛑 SL: <b>$" + esc(px(num(p["sl"]))) + "</b>  •  " + esc(pct_str(num(p["sl"]), mark)) + " dari Mark  •  " + esc(pct_str(num(p["sl"]), entry)) + " dari Entry")
    else:
        lines.append("🛑 SL: <i>Belum pasang SL</i>")
    if p.get("liq"):
        lines.append("💧 Liq: <b>$" + esc(px(num(p["liq"]))) + "</b>  •  jarak " + esc(dist_str(num(p["liq"]), mark)) + " dari Mark")
    else:
        lines.append("💧 Liq: <i>sangat jauh / cross</i>")
    # SL tipis saran — hitungan dari mark, BUKAN SL whale
    sl_tipis = thin_sl(mark, side, SL_TIPIS_PCT)
    if sl_tipis:
        lines.append("✂️ SL tipis saran (" + esc(format(SL_TIPIS_PCT, ".1f").rstrip("0").rstrip(".")) + "%): <b>$" + esc(px(sl_tipis)) + "</b>  •  jarak " + esc(format(SL_TIPIS_PCT, ".1f").rstrip("0").rstrip(".")) + "% dari Mark — <i>saran hitungan, BUKAN SL yang dipasang whale</i>")
    if extra_note:
        lines.append(SEP)
        lines.append(esc(extra_note))
    lines.append(SEP)
    if p.get("whale"):
        lines.append("Whale: <code>" + esc(str(p["whale"])[:10]) + "...</code>")
    lines.append("<i>Hyperliquid · Gold PAXG · Futures Perp</i>")
    text = NL.join(lines)
    return text[:4000]


def send_telegram(text):
    if not BOT_TOKEN or not CHAT_ID:
        print("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID belum di-set di GitHub Secrets.")
        return False
    url = "https://api.telegram.org/bot" + BOT_TOKEN + "/sendMessage"
    try:
        data = post_json(url, {"chat_id": CHAT_ID, "text": text[:4096], "parse_mode": "HTML", "disable_web_page_preview": True})
        return bool(data.get("ok"))
    except Exception as e:
        print("Gagal kirim Telegram:", e)
        return False


def send_all(text):
    """Kirim satu pesan (atau cetak bila DRY_RUN). Kembalikan True bila
    terkirim / tercetak."""
    if DRY_RUN:
        print("─── [DRY_RUN] pesan yang akan dikirim ───")
        print(text)
        print("─── [akhir pesan] ───")
        return True
    return send_telegram(text)


def main():
    now_ms = int(time.time() * 1000)
    try:
        positions, marks = fetch_positions()
    except Exception as e:
        # Fail-safe: API gagal = jangan kirim alert apa pun.
        print("Gagal mengambil data Hyperliquid, batal tanpa alert:", e)
        return
    mark_paxg = marks.get(COIN)

    if TEST_MODE:
        # Demo dari data live asli (posisi PAXG terbesar); tanpa ubah state.
        demo = None
        if positions:
            demo = max(positions, key=lambda p: p["size_usd"])
        if demo is None:
            demo = {
                "coin": COIN, "side": "LONG", "leverage": 5, "lev_type": "cross",
                "size_usd": 628529, "size_coin": 174.5, "entry": 3602.77,
                "mark": mark_paxg if mark_paxg else 3648.90, "liq": None,
                "tp": None, "sl": None, "pnl": 7912,
                "whale": "0x0000000000test",
                "open_ms": now_ms - 35 * 60 * 1000,
            }
            note = "Contoh format (tidak ada posisi PAXG live saat tes)."
        else:
            note = "Contoh format dari posisi PAXG live terbesar saat ini."
        test_text = NL.join([
            "🥇 <b>Alert Gold (PAXG) — TES berhasil</b>",
            SEP,
            "Workflow GitHub Actions nyambung ke Telegram.",
            "Notif gold (posisi baru, tutup, dekat likuidasi, tambah/kurangi) akan dikirim dari workflow ini.",
            SEP,
            "<i>" + note + "</i>",
            "",
            card_text("new", demo),
        ])
        ok = send_all(test_text[:4096])
        print("Pesan TES terkirim:", ok)
        return

    state = load_state()
    if state is None:
        if DRY_RUN:
            print("DRY_RUN: run pertama, state tidak disimpan. Posisi PAXG:", len(positions))
            return
        save_state({"positions": {p["key"]: p for p in positions},
                    "seen": {p["key"]: now_ms for p in positions},
                    "last_liq_alert": {}})
        print("Run pertama: state awal disimpan (" + str(len(positions)) + " posisi PAXG). Alert mulai run berikutnya.")
        return

    prev = state.get("positions", {}) or {}
    seen = state.get("seen", {}) or {}
    for k in prev:
        seen.setdefault(k, now_ms)
    last_liq_alert = state.get("last_liq_alert", {}) or {}
    messages = []  # (size_usd, text)

    for p in positions:
        old = prev.get(p["key"])
        if old is None and p["size_usd"] >= GOLD_MIN_USD:
            # (1) Posisi baru — hanya bila benar-benar baru dibuka.
            ok, open_ms = should_alert_new(p, prev, seen, RECENT_OPEN_HOURS)
            if ok:
                pp = dict(p)
                pp["open_ms"] = open_ms
                messages.append((p["size_usd"], card_text("new", pp)))
            else:
                print("Lewati alert posisi lama:", p["side"], p["whale"][:10], usd(p["size_usd"]))
            seen.setdefault(p["key"], now_ms)
        if old is not None:
            # (4) Tambah / kurangi ukuran posisi.
            rk = resize_kind(num(old.get("size_usd")), p["size_usd"])
            if rk and p["size_usd"] >= GOLD_MIN_USD and num(old.get("size_usd")) >= GOLD_MIN_USD:
                delta = p["size_usd"] - num(old.get("size_usd"))
                pct = abs(delta) / num(old.get("size_usd")) * 100
                note = ("Ukuran berubah " + usd(num(old.get("size_usd"))) + " → " + usd(p["size_usd"])
                        + " (" + ("+" if delta >= 0 else "") + format(pct, ".1f") + "%, "
                        + ("+" if delta >= 0 else "") + usd(delta) + ").")
                kind = "resize_up" if rk == "up" else "resize_down"
                messages.append((p["size_usd"], card_text(kind, p, note)))
            # (TP/SL whale kena — harga melewati trigger sejak cek sebelumnya)
            tp = p["tp"] if p["tp"] else old.get("tp")
            sl = p["sl"] if p["sl"] else old.get("sl")
            pp = dict(p)
            pp["tp"] = tp
            pp["sl"] = sl
            if tp and crossed(num(old.get("mark")), p["mark"], tp):
                messages.append((p["size_usd"], card_text("tp_hit", pp, "Harga melewati TP sejak cek sebelumnya.")))
            elif sl and crossed(num(old.get("mark")), p["mark"], sl):
                messages.append((p["size_usd"], card_text("sl_hit", pp, "Harga melewati SL sejak cek sebelumnya.")))
        # (3) Dekat likuidasi — hanya bila liq wajar (sudah disaring di fetch).
        if p["liq"] and p["mark"] > 0 and p["size_usd"] >= GOLD_MIN_USD:
            dist = abs(p["mark"] - p["liq"]) / p["mark"] * 100
            last = last_liq_alert.get(p["key"], 0)
            if dist <= LIQ_DANGER_PCT and now_ms - last > 2 * 3600 * 1000:
                last_liq_alert[p["key"]] = now_ms
                note = "Jarak ke likuidasi tinggal " + format(dist, ".1f") + "% — hati-hati."
                messages.append((p["size_usd"], card_text("liq_danger", p, note)))

    # (2) Posisi ditutup (hilang dari pantauan).
    current_keys = {p["key"] for p in positions}
    for key, old in prev.items():
        if key in current_keys:
            continue
        if num(old.get("size_usd")) < GOLD_MIN_USD:
            continue
        if mark_paxg is None:
            continue
        hit = classify_closed(old, mark_paxg)
        closed = dict(old)
        closed["mark"] = mark_paxg
        if hit:
            level = old.get("tp") if hit == "TP" else old.get("sl")
            note = "Posisi sudah tutup. Harga sekarang $" + px(mark_paxg) + " sudah melewati " + hit + " di $" + px(num(level)) + "."
            kind = "closed_tp" if hit == "TP" else "closed_sl"
        else:
            note = "Posisi sudah tutup (manual / likuidasi / ukuran mengecil di bawah pantauan)."
            kind = "closed"
        messages.append((num(old.get("size_usd")), card_text(kind, closed, note)))

    messages.sort(key=lambda t: t[0], reverse=True)
    sent = 0
    for _size, m in messages[:MAX_MESSAGES]:
        if send_all(m):
            sent += 1
    print("Posisi PAXG terpantau:", len(positions), "- notif:", sent, "dari", len(messages), "kandidat.")
    if DRY_RUN:
        print("DRY_RUN: state tidak disimpan.")
        return
    save_state({"positions": {p["key"]: p for p in positions},
                "seen": seen,
                "last_liq_alert": last_liq_alert})


if __name__ == "__main__":
    main()
