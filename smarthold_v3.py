"""
SmartHold v3 - Smart card-fraud protection (mini project)
Run:  python smarthold_v3.py      then open  http://localhost:5000
Needs only Flask  (pip install flask).  numpy / scikit-learn are NOT required.

NOTE FOR THE REPORT: the cardholder history is SYNTHETIC (generated sample data),
the PINs are demo PINs, and the RC522 reader only reads a card's UID - it cannot
read a bank PIN or move money.  Never type a real PIN into this project.
"""
import csv, hashlib, io, json, math, os, random, secrets, socket, threading, time
import urllib.parse, urllib.request
from datetime import datetime
from flask import Flask, Response, jsonify, request

# ----------------------------------------------------------------- settings
TELEGRAM_TOKEN = ""        # optional: paste your bot token here, or use the Settings page
HOLD_SECONDS = 300         # a held payment auto-declines after 5 minutes
TAP_LIMIT = 5000           # contactless limit (above this a PIN is expected)
DEMO_PIN = "4826"          # demo PIN for every PIN card
APPROVE_BELOW, DECLINE_ABOVE = 35, 70

app = Flask(__name__)
LOCK = threading.RLock()

CITIES = {
    "Bengaluru": (12.97, 77.59), "Mysuru": (12.30, 76.64), "Mangaluru": (12.91, 74.86),
    "Chennai": (13.08, 80.27), "Hyderabad": (17.39, 78.49), "Pune": (18.52, 73.86),
    "Mumbai": (19.08, 72.88), "Delhi": (28.61, 77.21), "Kolkata": (22.57, 88.36),
    "Dubai": (25.20, 55.27),
}


def km(a, b):
    (la1, lo1), (la2, lo2) = CITIES[a], CITIES[b]
    p = math.pi / 180
    h = (math.sin((la2 - la1) * p / 2) ** 2 +
         math.cos(la1 * p) * math.cos(la2 * p) * math.sin((lo2 - lo1) * p / 2) ** 2)
    return 12742 * math.asin(math.sqrt(h))


def nearest_city(lat, lon):
    return min(CITIES, key=lambda c: (CITIES[c][0] - lat) ** 2 + (CITIES[c][1] - lon) ** 2)


def hpin(p):
    return hashlib.sha256(("smarthold" + p).encode()).hexdigest()


# ------------------------------------------------------------ demo cardholders
SEED = [  # id, holder, type, brand, last4, home, avg spend, gradient
    ("c1", "Manasa M", "DEBIT", "VISA", "4821", "Bengaluru", 650, ("#4f46e5", "#7c3aed")),
    ("c2", "Chandana K M", "CREDIT", "MASTERCARD", "7704", "Bengaluru", 900, ("#0ea5e9", "#2563eb")),
    ("c3", "Arjun Rao", "TAP", "RUPAY", "3318", "Bengaluru", 1200, ("#059669", "#10b981")),
    ("c4", "Meera Iyer", "DEBIT", "VISA", "9052", "Chennai", 800, ("#db2777", "#f43f5e")),
    ("c5", "Rahul Shetty", "CREDIT", "MASTERCARD", "1167", "Mangaluru", 2500, ("#b45309", "#f59e0b")),
    ("c6", "Sneha Patel", "TAP", "RUPAY", "6640", "Mumbai", 1500, ("#0f766e", "#14b8a6")),
    ("c7", "Karthik N", "DEBIT", "VISA", "2275", "Hyderabad", 700, ("#334155", "#64748b")),
]


def build_profile(cid, home, base):
    """Synthetic 90-transaction history -> the owner's learned spending habits."""
    r = random.Random(cid)
    near = sorted(CITIES, key=lambda c: km(home, c))[1:3]
    n = mean = m2 = 0
    hours, cities = [0] * 24, {}
    for _ in range(90):
        a = max(30, r.lognormvariate(math.log(base), 0.55))
        h = r.choice([9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21])
        c = home if r.random() < 0.88 else r.choice(near)
        n += 1
        d = a - mean
        mean += d / n
        m2 += d * (a - mean)
        hours[h] += 1
        cities[c] = cities.get(c, 0) + 1
    daily = [round(base * r.uniform(0.4, 3.2)) for _ in range(14)]
    return {"n": n, "mean": mean, "m2": m2, "hours": hours, "cities": cities, "daily": daily}


def profile_view(p):
    sd = math.sqrt(p["m2"] / (p["n"] - 1)) if p["n"] > 1 else 0
    return {"n": p["n"], "mean": round(p["mean"]), "std": round(sd), "hours": p["hours"],
            "cities": p["cities"], "daily": p["daily"]}


def profile_std(p):
    return math.sqrt(p["m2"] / (p["n"] - 1)) if p["n"] > 1 else 0


CARDS, TXS, PASSES = {}, [], {}
STATE = {"unknown_uid": None, "tx_seq": 0}


def reset_data():
    with LOCK:
        CARDS.clear(); TXS.clear(); PASSES.clear()
        STATE["unknown_uid"] = None; STATE["tx_seq"] = 0
        for cid, holder, ctype, brand, last4, home, base, grad in SEED:
            CARDS[cid] = {
                "id": cid, "holder": holder, "type": ctype, "brand": brand, "last4": last4,
                "home": home, "phone_city": home, "phone_time": time.time(), "frozen": False,
                "wrong_pins": 0, "uid": "", "grad": grad, "pin": hpin(DEMO_PIN),
                "profile": build_profile(cid, home, base),
            }


reset_data()

# ------------------------------------------------------------------ telegram
TG = {"token": TELEGRAM_TOKEN.strip(), "chat": None, "error": "", "running": False, "offset": 0}


def tg(method, **kw):
    if not TG["token"]:
        return None
    try:
        data = urllib.parse.urlencode(
            {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in kw.items()}).encode()
        url = "https://api.telegram.org/bot%s/%s" % (TG["token"], method)
        with urllib.request.urlopen(url, data, timeout=35) as r:
            TG["error"] = ""
            return json.load(r)
    except Exception as e:
        TG["error"] = str(e)[:140]
        return None


def tg_notify(text, buttons=None):
    if TG["token"] and TG["chat"]:
        kw = {"chat_id": TG["chat"], "text": text}
        if buttons:
            kw["reply_markup"] = {"inline_keyboard": [buttons]}
        threading.Thread(target=tg, args=("sendMessage",), kwargs=kw, daemon=True).start()


def tg_loop():
    TG["running"] = True
    while True:
        if not TG["token"]:
            time.sleep(2); continue
        res = tg("getUpdates", offset=TG["offset"], timeout=20)
        if not res or not res.get("ok"):
            time.sleep(4); continue
        for u in res["result"]:
            TG["offset"] = u["update_id"] + 1
            try:
                tg_handle(u)
            except Exception as e:
                TG["error"] = "handler: " + str(e)[:100]


def tg_handle(u):
    m = u.get("message") or u.get("edited_message")
    if m:
        TG["chat"] = m["chat"]["id"]
        if m.get("location"):
            city = nearest_city(m["location"]["latitude"], m["location"]["longitude"])
            with LOCK:
                for c in CARDS.values():
                    c["phone_city"], c["phone_time"] = city, time.time()
        elif (m.get("text") or "").startswith("/start"):
            tg("sendMessage", chat_id=TG["chat"], text=(
                "SmartHold connected.\nI will message you when a payment is put on hold.\n"
                "Share your Live Location here so I can compare it with where your card is used."))
    q = u.get("callback_query")
    if q:
        act, txid = q["data"].split(":")
        ok = resolve(int(txid), act == "a", "owner")
        tg("answerCallbackQuery", callback_query_id=q["id"], text="Done" if ok else "Already handled")
        if ok:
            tg("editMessageText", chat_id=q["message"]["chat"]["id"], message_id=q["message"]["message_id"],
               text=q["message"]["text"] + ("\n\n APPROVED by you" if act == "a" else "\n\n DECLINED by you"))


def start_tg():
    if not TG["running"]:
        threading.Thread(target=tg_loop, daemon=True).start()


# --------------------------------------------------------------- fraud engine
def money(n):
    return "Rs {:,.0f}".format(n)


def risk_engine(card, amt, channel, city, pin, hour, code):
    reasons, risk = [], 0.0
    p = card["profile"]

    # 1. amount versus the owner's usual spending
    sd = max(profile_std(p), p["mean"] * 0.5, 100)
    z = (amt - p["mean"]) / sd
    if z > 1:
        pts = min(50, 5 + (z - 1) * 8)
        risk += pts
        reasons.append("%s is far above this owner's usual %s (+%d)" % (money(amt), money(p["mean"]), pts))

    # 2. phone location versus where the card is used
    phone = card["phone_city"]
    if not phone:
        risk += 12; reasons.append("Owner's phone location unknown (+12)")
    else:
        d = km(phone, city)
        if d > 800:
            risk += 45; reasons.append("Phone is in %s but card used in %s (%d km apart) (+45)" % (phone, city, d))
        elif d > 200:
            risk += 30; reasons.append("Phone is %d km away from %s (+30)" % (d, city))
        elif d > 50:
            risk += 10; reasons.append("Phone is %d km from the terminal (+10)" % d)

    # 3. habits: city and time of day
    if city not in p["cities"]:
        risk += 8; reasons.append("%s is not in this owner's usual cities (+8)" % city)
    if p["hours"][hour] / p["n"] < 0.01:
        risk += 8; reasons.append("Unusual time of day (%02d:00) (+8)" % hour)

    # 4. velocity
    recent = [t for t in TXS if t["card_id"] == card["id"] and time.time() - t["ts"] < 600]
    if len(recent) >= 3:
        risk += 15; reasons.append("%d payments in the last 10 minutes (+15)" % len(recent))

    # 5. channel and PIN
    if channel == "ATM":
        risk += 10; reasons.append("ATM cash withdrawal (+10)")
    if channel == "ONLINE":
        risk += 8; reasons.append("Card-not-present (online) payment (+8)")
    if channel == "TAP" and amt > TAP_LIMIT:
        risk += 25; reasons.append("Above the %s contactless limit without PIN (+25)" % money(TAP_LIMIT))
    if channel in ("PIN", "ATM") and card["type"] != "TAP":
        if pin and card["pin"] == hpin(pin):
            card["wrong_pins"] = 0
            risk -= 5; reasons.append("Correct PIN entered (-5)")
        else:
            card["wrong_pins"] += 1
            risk += 35; reasons.append("Wrong or missing PIN, attempt %d of 3 (+35)" % card["wrong_pins"])
            if card["wrong_pins"] >= 3:
                card["frozen"] = True
                return 100, reasons + ["3 wrong PINs - card frozen automatically"], "DECLINED"
    return max(0, min(100, round(risk, 1))), reasons, None


def check_pass(card, amt, city, code):
    """Card Pass = the owner lends the card with a limit, a city, a time window and a use count."""
    ps = PASSES.get(code)
    if not ps or ps["card_id"] != card["id"] or not ps["active"]:
        return None, ["Card Pass code not valid for this card"]
    bad = []
    if time.time() > ps["expires_at"]:
        bad.append("Card Pass has expired")
    if ps["uses_left"] <= 0:
        bad.append("Card Pass has no uses left")
    if city != ps["city"]:
        bad.append("Used in %s but the pass allows only %s" % (city, ps["city"]))
    if ps["spent"] + amt > ps["limit"]:
        bad.append("%s would exceed the pass limit of %s" % (money(amt), money(ps["limit"])))
    return ps, bad


def process(card_id, amount, channel, city, pin="", hour=None, code=""):
    with LOCK:
        card = CARDS[card_id]
        hour = datetime.now().hour if hour is None else hour
        STATE["tx_seq"] += 1
        tx = {"id": STATE["tx_seq"], "ts": time.time(), "time": datetime.now().strftime("%d %b, %H:%M:%S"),
              "card_id": card_id, "holder": card["holder"], "last4": card["last4"], "type": card["type"],
              "amount": amount, "channel": channel, "city": city, "hour": hour, "phone_city": card["phone_city"],
              "by": "auto", "pass_for": "", "expires_at": None}
        if card["frozen"]:
            tx.update(risk=100, status="DECLINED", reasons=["Card is frozen by the owner / security lock"])
        else:
            ps, bad = (None, [])
            if code:
                ps, bad = check_pass(card, amount, city, code)
            if code and ps and not bad:
                ps["uses_left"] -= 1; ps["spent"] += amount
                tx.update(risk=12, status="APPROVED", pass_for=ps["friend"],
                          reasons=["Authorised by Card Pass for %s (%s left of %d uses)" % (
                              ps["friend"], ps["uses_left"], ps["uses"])])
            elif code and ps and bad:
                tx.update(risk=60, status="HOLD", pass_for=ps["friend"],
                          reasons=["Card Pass rule broken: " + b for b in bad])
            else:
                risk, reasons, forced = risk_engine(card, amount, channel, city, pin, hour, "")
                if code:
                    risk = min(100, risk + 40); reasons.append("Invalid Card Pass code (+40)")
                status = forced or ("APPROVED" if risk < APPROVE_BELOW else "HOLD" if risk < DECLINE_ABOVE else "DECLINED")
                if not reasons:
                    reasons = ["Matches the owner's normal behaviour"]
                tx.update(risk=risk, status=status, reasons=reasons)
        if tx["status"] == "HOLD":
            tx["expires_at"] = time.time() + HOLD_SECONDS
        if tx["status"] == "APPROVED":
            learn(card, amount, city, hour)
        TXS.append(tx)
        if len(TXS) > 500:
            del TXS[0]
    notify_tx(tx, card)
    return tx


def learn(card, amt, city, hour):
    p = card["profile"]
    p["n"] += 1
    d = amt - p["mean"]
    p["mean"] += d / p["n"]
    p["m2"] += d * (amt - p["mean"])
    p["hours"][hour] += 1
    p["cities"][city] = p["cities"].get(city, 0) + 1


def notify_tx(tx, card):
    if tx["status"] == "HOLD":
        txt = ("SmartHold alert\n%s card ....%s (%s)\n%s at %s via %s\nRisk %s/100\n- %s\n\nWas this you?" % (
            card["type"], card["last4"], card["holder"], money(tx["amount"]), tx["city"], tx["channel"],
            tx["risk"], "\n- ".join(tx["reasons"])))
        tg_notify(txt, [{"text": "Approve", "callback_data": "a:%d" % tx["id"]},
                        {"text": "Block", "callback_data": "d:%d" % tx["id"]}])
    elif tx["status"] == "DECLINED" and card["frozen"]:
        tg_notify("Card ....%s (%s) has been FROZEN after a security trigger." % (card["last4"], card["holder"]))


def resolve(txid, approve, by):
    with LOCK:
        for tx in TXS:
            if tx["id"] == txid and tx["status"] == "HOLD":
                tx["status"] = "APPROVED" if approve else "DECLINED"
                tx["by"] = by
                tx["reasons"].append("Owner approved" if approve else "Owner blocked")
                if approve:
                    c = CARDS[tx["card_id"]]
                    learn(c, tx["amount"], tx["city"], tx["hour"])
                return True
    return False


def expire_holds():
    with LOCK:
        for tx in TXS:
            if tx["status"] == "HOLD" and tx["expires_at"] and time.time() > tx["expires_at"]:
                tx["status"] = "EXPIRED"; tx["by"] = "timeout"
                tx["reasons"].append("No reply within %d s - auto-declined" % HOLD_SECONDS)


# ----------------------------------------------------------------------- API
def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]; s.close(); return ip
    except Exception:
        return "127.0.0.1"


def public_card(c):
    return {k: c[k] for k in ("id", "holder", "type", "brand", "last4", "home", "phone_city", "frozen",
                              "wrong_pins", "uid", "grad")} | {"profile": profile_view(c["profile"])}


@app.get("/api/state")
def api_state():
    with LOCK:
        expire_holds()
        txs = list(reversed(TXS[-200:]))
        cnt = {k: sum(1 for t in TXS if t["status"] == k) for k in ("APPROVED", "HOLD", "DECLINED", "EXPIRED")}
        blocked = sum(t["amount"] for t in TXS if t["status"] in ("DECLINED", "EXPIRED"))
        city_spend = {}
        for t in TXS:
            if t["status"] == "APPROVED":
                city_spend[t["city"]] = city_spend.get(t["city"], 0) + t["amount"]
        return jsonify({
            "now": time.time(), "cards": [public_card(c) for c in CARDS.values()], "txs": txs,
            "counts": cnt, "blocked": blocked, "total": len(TXS), "city_spend": city_spend,
            "last_risk": [t["risk"] for t in TXS[-12:]],
            "passes": [dict(p, code=k) for k, p in PASSES.items()],
            "cities": list(CITIES), "unknown_uid": STATE["unknown_uid"],
            "frozen": sum(1 for c in CARDS.values() if c["frozen"]),
            "telegram": {"configured": bool(TG["token"]), "linked": bool(TG["chat"]), "error": TG["error"]},
            "ip": local_ip(), "hold_seconds": HOLD_SECONDS, "tap_limit": TAP_LIMIT, "demo_pin": DEMO_PIN,
        })


@app.post("/api/tx")
def api_tx():
    d = request.get_json(force=True)
    cid = d.get("card_id")
    if cid not in CARDS:
        return jsonify(error="Unknown card"), 400
    try:
        amount = float(d.get("amount"))
    except (TypeError, ValueError):
        return jsonify(error="Enter a valid amount"), 400
    if amount <= 0:
        return jsonify(error="Amount must be above 0"), 400
    city = d.get("city")
    if city not in CITIES:
        return jsonify(error="Unknown city"), 400
    hour = d.get("hour")
    hour = None if hour in (None, "") else max(0, min(23, int(hour)))
    tx = process(cid, amount, str(d.get("channel", "TAP")).upper(), city, str(d.get("pin") or ""),
                 hour, str(d.get("code") or "").strip())
    return jsonify(tx)


@app.post("/api/esp32")
def api_esp32():
    """ESP32 + RC522 posts {"uid":"A1B2C3D4","amount":450,"city":"Bengaluru","channel":"TAP","pin":""}"""
    d = request.get_json(force=True)
    uid = str(d.get("uid", "")).upper().replace(" ", "")
    card = next((c for c in CARDS.values() if c["uid"] and c["uid"] == uid), None)
    if not card:
        STATE["unknown_uid"] = uid
        return jsonify(decision="UNKNOWN_CARD", uid=uid), 404
    city = d.get("city") if d.get("city") in CITIES else card["home"]
    tx = process(card["id"], float(d.get("amount", 0)) or 1, str(d.get("channel", "TAP")).upper(),
                 city, str(d.get("pin") or ""), None, str(d.get("code") or ""))
    return jsonify(decision=tx["status"], risk=tx["risk"], holder=tx["holder"], reasons=tx["reasons"], id=tx["id"])


@app.get("/api/esp32/status/<int:txid>")
def api_esp32_status(txid):
    expire_holds()
    t = next((t for t in TXS if t["id"] == txid), None)
    return jsonify(decision=t["status"] if t else "NONE")


@app.post("/api/hold/<int:txid>/<act>")
def api_hold(txid, act):
    ok = resolve(txid, act == "approve", "owner")
    return jsonify(ok=ok)


@app.post("/api/phone")
def api_phone():
    d = request.get_json(force=True)
    with LOCK:
        c = CARDS.get(d.get("card_id"))
        if not c:
            return jsonify(ok=False), 400
        c["phone_city"] = d.get("city") if d.get("city") in CITIES else None
        c["phone_time"] = time.time()
    return jsonify(ok=True)


@app.post("/api/phone_gps")
def api_phone_gps():
    """The SmartHold Android app sends the owner's real GPS position here:
    {"holder": "Manasa M", "lat": 12.97, "lon": 77.59}  -> updates the phone city of all that owner's cards."""
    d = request.get_json(force=True)
    try:
        lat, lon = float(d["lat"]), float(d["lon"])
    except (KeyError, TypeError, ValueError):
        return jsonify(ok=False, error="lat and lon are needed"), 400
    holder = str(d.get("holder", "")).strip().lower()
    city = nearest_city(lat, lon)
    with LOCK:
        hit = [c for c in CARDS.values() if c["holder"].lower() == holder]
        for c in hit:
            c["phone_city"], c["phone_time"] = city, time.time()
    return jsonify(ok=bool(hit), city=city, cards=len(hit))


@app.post("/api/card/<cid>/freeze")
def api_freeze(cid):
    with LOCK:
        c = CARDS[cid]
        c["frozen"] = not c["frozen"]
        c["wrong_pins"] = 0
    return jsonify(frozen=c["frozen"])


@app.post("/api/card/<cid>/uid")
def api_uid(cid):
    uid = str(request.get_json(force=True).get("uid", "")).upper().replace(" ", "")
    with LOCK:
        for c in CARDS.values():
            if c["uid"] == uid:
                c["uid"] = ""
        CARDS[cid]["uid"] = uid
        if STATE["unknown_uid"] == uid:
            STATE["unknown_uid"] = None
    return jsonify(ok=True)


@app.post("/api/pass")
def api_pass_new():
    d = request.get_json(force=True)
    if d.get("card_id") not in CARDS or d.get("city") not in CITIES:
        return jsonify(error="Pick a card and a city"), 400
    try:
        limit, hours, uses = float(d["limit"]), float(d["hours"]), int(d["uses"])
    except (KeyError, ValueError):
        return jsonify(error="Limit, hours and uses must be numbers"), 400
    if limit <= 0 or hours <= 0 or uses <= 0:
        return jsonify(error="Values must be above 0"), 400
    code = "%06d" % secrets.randbelow(1000000)
    with LOCK:
        PASSES[code] = {"card_id": d["card_id"], "friend": (d.get("friend") or "Friend").strip()[:30],
                        "limit": limit, "spent": 0, "uses": uses, "uses_left": uses, "city": d["city"],
                        "expires_at": time.time() + hours * 3600, "active": True}
    return jsonify(code=code)


@app.post("/api/pass/<code>/revoke")
def api_pass_revoke(code):
    with LOCK:
        if code in PASSES:
            PASSES[code]["active"] = False
    return jsonify(ok=True)


@app.post("/api/telegram")
def api_tg():
    TG["token"] = str(request.get_json(force=True).get("token", "")).strip()
    TG["chat"], TG["offset"], TG["error"] = None, 0, ""
    if TG["token"]:
        start_tg()
        r = tg("getMe")
        if not r or not r.get("ok"):
            return jsonify(ok=False, error=TG["error"] or "Token rejected by Telegram"), 400
        return jsonify(ok=True, bot=r["result"]["username"])
    return jsonify(ok=True)


@app.post("/api/reset")
def api_reset():
    reset_data()
    return jsonify(ok=True)


@app.get("/api/export.csv")
def api_export():
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["id", "time", "cardholder", "card", "type", "amount_inr", "channel", "city", "phone_city",
                "risk", "status", "decided_by", "reasons"])
    for t in TXS:
        w.writerow([t["id"], t["time"], t["holder"], "xxxx" + t["last4"], t["type"], t["amount"], t["channel"],
                    t["city"], t["phone_city"] or "", t["risk"], t["status"], t["by"], " | ".join(t["reasons"])])
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=smarthold_transactions.csv"})


@app.get("/")
def index():
    return Response(PAGE, mimetype="text/html")


# ------------------------------------------------------------------------ UI
PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SmartHold - Smart Card Protection</title>
<style>
:root{--bg:#f3f5fb;--card:#fff;--ink:#0f172a;--mut:#64748b;--line:#e5e9f2;--acc:#4f46e5;--ok:#059669;--warn:#d97706;--bad:#dc2626}
*{box-sizing:border-box}body{margin:0;font-family:Inter,Segoe UI,system-ui,sans-serif;background:var(--bg);color:var(--ink);font-size:14px}
.app{display:flex;min-height:100vh}
aside{width:232px;background:#0f172a;color:#cbd5e1;padding:20px 14px;position:sticky;top:0;height:100vh;display:flex;flex-direction:column;flex-shrink:0}
.logo{display:flex;align-items:center;gap:10px;color:#fff;font-weight:700;font-size:18px;padding:4px 8px 22px}
.logo i{width:34px;height:34px;border-radius:10px;background:linear-gradient(135deg,#6366f1,#a855f7);display:grid;place-items:center;font-style:normal}
nav a{display:flex;align-items:center;gap:11px;padding:10px 12px;border-radius:10px;color:#cbd5e1;text-decoration:none;cursor:pointer;margin-bottom:3px;font-weight:500}
nav a:hover{background:#1e293b}nav a.on{background:#4f46e5;color:#fff}
nav a b{margin-left:auto;background:#ef4444;color:#fff;border-radius:99px;font-size:11px;padding:1px 7px;display:none}
.side-foot{margin-top:auto;font-size:12px;line-height:1.9;padding:10px 8px;border-top:1px solid #1e293b}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:#64748b;margin-right:7px}.dot.on{background:#22c55e}
main{flex:1;padding:22px 28px;min-width:0}
.top{display:flex;align-items:center;justify-content:space-between;margin-bottom:20px;gap:12px;flex-wrap:wrap}
h1{margin:0;font-size:22px}.sub{color:var(--mut);font-size:13px;margin-top:2px}
.live{display:flex;align-items:center;gap:8px;background:var(--card);border:1px solid var(--line);padding:7px 14px;border-radius:99px;font-size:12px;color:var(--mut)}
.live:before{content:"";width:8px;height:8px;border-radius:50%;background:#22c55e;animation:p 1.6s infinite}
@keyframes p{50%{opacity:.25}}
.page{display:none}.page.on{display:block}
.grid{display:grid;gap:16px}.g4{grid-template-columns:repeat(4,1fr)}.g2{grid-template-columns:1.4fr 1fr}.g3{grid-template-columns:repeat(3,1fr)}
.box{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:18px;box-shadow:0 1px 2px rgba(15,23,42,.04)}
.box h3{margin:0 0 14px;font-size:14px}
.stat{display:flex;gap:14px;align-items:center}.stat .ic{width:44px;height:44px;border-radius:12px;display:grid;place-items:center;font-size:20px}
.stat small{color:var(--mut);display:block;font-size:12px}.stat strong{font-size:23px}
table{width:100%;border-collapse:collapse}th{text-align:left;color:var(--mut);font-weight:600;font-size:12px;padding:8px 10px;border-bottom:1px solid var(--line)}
td{padding:11px 10px;border-bottom:1px solid #f0f2f8;vertical-align:middle}tr.row{cursor:pointer}tr.row:hover td{background:#f8f9fd}
.pill{padding:3px 10px;border-radius:99px;font-size:11px;font-weight:700;display:inline-block}
.APPROVED{background:#d1fae5;color:#047857}.HOLD{background:#fef3c7;color:#b45309}.DECLINED,.EXPIRED{background:#fee2e2;color:#b91c1c}
.rbar{height:7px;background:#eef0f6;border-radius:9px;width:84px;display:inline-block;vertical-align:middle;margin-right:7px;overflow:hidden}.rbar i{display:block;height:100%}
.detail td{background:#fafbff;color:var(--mut);font-size:13px}
.btn{border:0;border-radius:10px;padding:9px 16px;font-weight:600;cursor:pointer;font-size:13px;background:var(--acc);color:#fff}
.btn:hover{filter:brightness(1.08)}.btn.ok{background:var(--ok)}.btn.bad{background:var(--bad)}.btn.ghost{background:#eef0f8;color:var(--ink)}
input,select{width:100%;padding:9px 11px;border:1px solid var(--line);border-radius:10px;font:inherit;background:#fff;color:var(--ink)}
label{font-size:12px;color:var(--mut);font-weight:600;display:block;margin-bottom:5px}
.form{display:grid;grid-template-columns:repeat(2,1fr);gap:13px}.form .full{grid-column:1/-1}
.tool{display:flex;gap:10px;margin-bottom:14px;flex-wrap:wrap;align-items:center}.tool input,.tool select{width:auto;min-width:180px}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:18px}
.ccard{height:178px;border-radius:18px;padding:18px 20px;color:#fff;position:relative;overflow:hidden;box-shadow:0 10px 24px rgba(15,23,42,.18)}
.ccard:after{content:"";position:absolute;right:-40px;top:-60px;width:190px;height:190px;border-radius:50%;background:rgba(255,255,255,.12)}
.chip{width:38px;height:28px;border-radius:6px;background:linear-gradient(135deg,#fde68a,#d4a017);margin-top:6px}
.ccard .num{font-size:19px;letter-spacing:2.5px;margin-top:16px;font-family:Consolas,monospace}
.ccard .nm{position:absolute;left:20px;bottom:16px;font-weight:600;letter-spacing:1px;text-transform:uppercase;font-size:13px}
.ccard .br{position:absolute;right:20px;top:16px;font-weight:800;font-style:italic;font-size:15px;z-index:1}
.ccard .ty{position:absolute;right:20px;bottom:16px;font-size:11px;font-weight:700;background:rgba(255,255,255,.22);padding:3px 9px;border-radius:99px}
.frozen{position:absolute;inset:0;background:rgba(15,23,42,.72);display:grid;place-items:center;font-weight:800;letter-spacing:3px;z-index:2}
.meta{margin-top:12px;display:grid;gap:10px}.meta .r{display:flex;justify-content:space-between;align-items:center;gap:10px;font-size:13px}
.meta select{width:150px;padding:6px 8px}.mut{color:var(--mut)}
.hold{border:1px solid #fde68a;background:#fffbeb;border-radius:14px;padding:16px;margin-bottom:12px;display:flex;gap:16px;align-items:center;flex-wrap:wrap}
.hold .amt{font-size:22px;font-weight:700}.hold ul{margin:6px 0 0;padding-left:18px;color:#92400e;font-size:12.5px}
.cd{font-family:Consolas,monospace;font-weight:700;color:#b45309}
.result{border-radius:14px;padding:18px;text-align:center}.result .big{font-size:46px;font-weight:800}
.empty{color:var(--mut);text-align:center;padding:28px}
.pass{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:13px 0;border-bottom:1px solid var(--line)}
.code{font-family:Consolas,monospace;font-size:20px;font-weight:700;letter-spacing:3px;color:var(--acc)}
.banner{background:#eef2ff;border:1px dashed #818cf8;border-radius:12px;padding:13px;margin-bottom:16px;display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.banner select{width:200px}
#toast{position:fixed;right:22px;bottom:22px;background:#0f172a;color:#fff;padding:12px 18px;border-radius:12px;display:none;z-index:9;max-width:340px}
.steps{line-height:1.9;color:#334155}.steps code{background:#eef0f8;padding:2px 7px;border-radius:6px}
@media(max-width:1000px){.g4{grid-template-columns:repeat(2,1fr)}.g2,.g3{grid-template-columns:1fr}aside{width:68px}.logo span,nav a span,.side-foot{display:none}}
@media(max-width:560px){.g4,.form{grid-template-columns:1fr}main{padding:14px 14px 90px}
.app{display:block}aside{position:fixed;top:auto;bottom:0;left:0;right:0;width:100%;height:auto;padding:6px 4px;z-index:8;flex-direction:row;box-shadow:0 -4px 16px rgba(0,0,0,.2)}
.logo{display:none}nav{display:flex;width:100%;justify-content:space-around}nav a{flex-direction:column;gap:0;padding:8px 6px;margin:0;font-size:19px;position:relative}
nav a b{position:absolute;top:0;right:-2px;margin:0}#toast{bottom:84px;left:14px;right:14px}.cards{grid-template-columns:1fr}
.tool input,.tool select{min-width:0;flex:1}.top h1{font-size:19px}.hold{padding:12px}
.g4{grid-template-columns:1fr 1fr;gap:10px}.stat{flex-direction:column;align-items:flex-start;gap:8px}.stat strong{font-size:19px}
.box{padding:14px}.grid.g2{grid-template-columns:1fr!important}#recent,#holdHist{overflow-x:auto}#recent td,#holdHist td{padding:9px 6px}}
</style></head><body>
<div class="app">
<aside>
  <div class="logo"><i>&#128737;</i><span>SmartHold</span></div>
  <nav>
    <a data-p="dashboard" class="on">&#9638; <span>Dashboard</span></a>
    <a data-p="transactions">&#8644; <span>Transactions</span></a>
    <a data-p="holds">&#9203; <span>Smart Holds</span><b id="holdBadge">0</b></a>
    <a data-p="cards">&#128179; <span>My Cards</span></a>
    <a data-p="pass">&#128273; <span>Card Pass</span></a>
    <a data-p="sim">&#129514; <span>Test Console</span></a>
    <a data-p="settings">&#9881; <span>Settings</span></a>
  </nav>
  <div class="side-foot"><div><span class="dot on"></span>Server online</div>
  <div><span class="dot" id="tgDot"></span><span id="tgTxt">Telegram off</span></div>
  <div><span class="dot on"></span>Risk engine active</div></div>
</aside>
<main>
<div class="top"><div><h1 id="title">Dashboard</h1><div class="sub" id="subtitle"></div></div><div class="live" id="clock">Live</div></div>

<section class="page on" id="p-dashboard">
  <div class="grid g4" id="stats"></div>
  <div class="grid g2" style="margin-top:16px">
    <div class="box"><h3>Recent activity</h3><div id="recent"></div></div>
    <div class="box"><h3>Outcome split</h3><div id="donut" style="text-align:center"></div></div>
  </div>
  <div class="grid g2" style="margin-top:16px;grid-template-columns:1fr 1fr">
    <div class="box"><h3>Risk score of the last 12 payments</h3><div id="bars"></div></div>
    <div class="box"><h3>Approved spending by city</h3><div id="cityBars"></div></div>
  </div>
</section>

<section class="page" id="p-transactions"><div class="box">
  <div class="tool"><input id="q" placeholder="Search name, city, amount..."><select id="fs">
    <option value="ALL">All statuses</option><option>APPROVED</option><option>HOLD</option><option>DECLINED</option><option>EXPIRED</option></select>
    <a class="btn ghost" href="/api/export.csv" style="text-decoration:none">&#8681; Export CSV</a></div>
  <div style="overflow:auto"><table><thead><tr><th>Time</th><th>Cardholder</th><th>Amount</th><th>Channel</th><th>City</th><th>Risk</th><th>Status</th></tr></thead><tbody id="txBody"></tbody></table></div>
</div></section>

<section class="page" id="p-holds"><div id="holdList"></div><div class="box"><h3>Resolved holds</h3><div id="holdHist"></div></div></section>

<section class="page" id="p-cards"><div id="uidBanner"></div><div class="cards" id="cardGrid"></div></section>

<section class="page" id="p-pass">
  <div class="grid g2" style="grid-template-columns:1fr 1.1fr">
  <div class="box"><h3>Lend your card safely</h3>
    <p class="mut" style="margin-top:-6px">Instead of sharing your PIN, create a one-time Card Pass. The person gets a code with a limit, a city, a time window and a number of uses.</p>
    <div class="form">
      <div><label>Card</label><select id="pcard"></select></div><div><label>Lending to</label><input id="pfriend" placeholder="e.g. Chandana"></div>
      <div><label>Limit (Rs)</label><input id="plimit" type="number" value="2000"></div><div><label>Valid for (hours)</label><input id="phours" type="number" value="4"></div>
      <div><label>Allowed city</label><select id="pcity"></select></div><div><label>Max uses</label><input id="puses" type="number" value="2"></div>
      <div class="full"><button class="btn" id="pgo">Create Card Pass</button></div></div></div>
  <div class="box"><h3>Passes</h3><div id="passList"></div></div></div>
</section>

<section class="page" id="p-sim">
  <div class="grid g2" style="grid-template-columns:1.2fr 1fr">
  <div class="box"><h3>Simulate a card transaction</h3>
    <div class="tool"><span class="mut">Quick scenarios:</span>
      <button class="btn ghost" data-pre="normal">Normal</button><button class="btn ghost" data-pre="far">Thief far away</button>
      <button class="btn ghost" data-pre="big">Big tap</button><button class="btn ghost" data-pre="pin">Wrong PIN</button><button class="btn ghost" data-pre="pass">Pass use</button></div>
    <div class="form">
      <div><label>Card</label><select id="scard"></select></div><div><label>Amount (Rs)</label><input id="samt" type="number" value="450"></div>
      <div><label>Channel</label><select id="sch"><option>TAP</option><option>PIN</option><option>ATM</option><option>ONLINE</option></select></div>
      <div><label>Terminal city</label><select id="scity"></select></div>
      <div><label>PIN (demo PIN is <span id="dpin"></span>)</label><input id="spin" type="password" placeholder="only for PIN / ATM"></div>
      <div><label>Hour of day (0-23, blank = now)</label><input id="shour" type="number" min="0" max="23" placeholder="now"></div>
      <div class="full"><label>Card Pass code (optional)</label><input id="scode" placeholder="6-digit code"></div>
      <div class="full"><button class="btn" id="sgo">Run transaction</button></div></div></div>
  <div class="box"><h3>Result</h3><div id="simRes" class="empty">Run a transaction to see the decision.</div></div></div>
  <div class="box" style="margin-top:16px"><h3>Phone location of the selected card's owner</h3>
    <div class="tool" style="margin:0"><select id="sphone"></select><button class="btn ghost" id="sphoneGo">Update phone location</button>
    <span class="mut">Real phone location comes through the Telegram bot (see Settings).</span></div></div>
</section>

<section class="page" id="p-settings">
  <div class="grid g2" style="grid-template-columns:1fr 1fr">
  <div class="box"><h3>Telegram alerts</h3>
    <div class="steps">1. Telegram &rarr; <b>@BotFather</b> &rarr; <code>/newbot</code> &rarr; copy the token.<br>2. Paste it below and Save.<br>3. Open your bot, send <code>/start</code>.<br>4. Share your <b>Live Location</b> with the bot.</div>
    <div style="margin-top:12px"><label>Bot token</label><input id="tgtok" placeholder="123456:ABC..."></div>
    <p><button class="btn" id="tgsave">Save token</button> <span id="tgmsg" class="mut"></span></p></div>
  <div class="box"><h3>ESP32 connection</h3>
    <div class="steps">Point the ESP32 sketch to:<br><code id="espurl"></code><br>Laptop and ESP32 must be on the same Wi-Fi. Scan an unknown card once, then assign its UID on the <b>My Cards</b> page.</div>
    <h3 style="margin-top:20px">Project data</h3><button class="btn bad" id="reset">Reset demo data</button></div></div>
  <div class="box" style="margin-top:16px"><h3>How the risk score works</h3><div class="steps">
    Score 0-100 from: amount vs the owner's usual spending, <b>phone location vs terminal location</b>, usual cities and hours, payment speed, ATM/online/over-limit taps and PIN attempts.<br>
    Below <b>35</b> approve &middot; <b>35-70</b> Smart Hold (owner confirms on phone) &middot; above <b>70</b> decline. Three wrong PINs freezes the card.<br>
    <span class="mut">Cardholder history is synthetic sample data; PINs are demo PINs only.</span></div></div>
</section>
</main></div><div id="toast"></div>

<script>
const $=s=>document.querySelector(s),$$=s=>[...document.querySelectorAll(s)];
let S=null,page='dashboard',off=0,sig='',expanded=new Set();
const inr=n=>'\u20B9'+Number(n).toLocaleString('en-IN');
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const api=(p,o)=>fetch(p,o).then(r=>r.json());
const post=(p,b)=>api(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b||{})});
const titles={dashboard:['Dashboard','Live overview of card protection'],transactions:['Transactions','Every payment with its risk decision'],holds:['Smart Holds','Payments waiting for the owner to confirm'],cards:['My Cards','Cards, owner phone location and learned habits'],pass:['Card Pass','Lend a card without sharing the PIN'],sim:['Test Console','Simulate taps, PIN and ATM payments'],settings:['Settings','Telegram, ESP32 and project data']};
function toast(m){const t=$('#toast');t.textContent=m;t.style.display='block';clearTimeout(t._h);t._h=setTimeout(()=>t.style.display='none',3200)}
function go(p){page=p;$$('.page').forEach(e=>e.classList.toggle('on',e.id==='p-'+p));$$('nav a').forEach(a=>a.classList.toggle('on',a.dataset.p===p));$('#title').textContent=titles[p][0];$('#subtitle').textContent=titles[p][1]}
$$('nav a').forEach(a=>a.onclick=()=>go(a.dataset.p));
const col=r=>r<35?'#10b981':r<70?'#f59e0b':'#ef4444';
const pill=s=>`<span class="pill ${s}">${s}</span>`;
const riskCell=r=>`<span class="rbar"><i style="width:${r}%;background:${col(r)}"></i></span>${r}`;

function renderStats(){const c=S.counts;const items=[['\u2714','Approved',c.APPROVED,'#d1fae5'],['\u23F3','On hold now',c.HOLD,'#fef3c7'],['\u26D4','Declined / expired',c.DECLINED+c.EXPIRED,'#fee2e2'],['\uD83D\uDEE1','Fraud amount blocked',inr(S.blocked),'#e0e7ff']];
$('#stats').innerHTML=items.map(i=>`<div class="box stat"><div class="ic" style="background:${i[3]}">${i[0]}</div><div><small>${i[1]}</small><strong>${i[2]}</strong></div></div>`).join('')}
function recentRows(list){return list.length?`<table><tbody>${list.map(t=>`<tr><td><b>${esc(t.holder)}</b><div class="mut" style="font-size:12px">${t.time}</div></td><td>${inr(t.amount)}<div class="mut" style="font-size:12px">${t.channel} &middot; ${esc(t.city)}</div></td><td>${riskCell(t.risk)}</td><td>${pill(t.status)}</td></tr>`).join('')}</tbody></table>`:'<div class="empty">No transactions yet. Use the Test Console.</div>'}
function renderDonut(){const c=S.counts,tot=c.APPROVED+c.HOLD+c.DECLINED+c.EXPIRED;if(!tot){$('#donut').innerHTML='<div class="empty">No data yet</div>';return}
const seg=[[c.APPROVED,'#10b981','Approved'],[c.HOLD,'#f59e0b','Hold'],[c.DECLINED+c.EXPIRED,'#ef4444','Declined']];let off2=0,R=54,C=2*Math.PI*R;
const arcs=seg.map(s=>{const l=s[0]/tot*C;const e=`<circle r="${R}" cx="80" cy="80" fill="none" stroke="${s[1]}" stroke-width="22" stroke-dasharray="${l} ${C-l}" stroke-dashoffset="${-off2}" transform="rotate(-90 80 80)"/>`;off2+=l;return e}).join('');
$('#donut').innerHTML=`<svg width="160" height="160" viewBox="0 0 160 160">${arcs}<text x="80" y="78" text-anchor="middle" font-size="26" font-weight="700" fill="#0f172a">${tot}</text><text x="80" y="96" text-anchor="middle" font-size="11" fill="#64748b">payments</text></svg><div style="margin-top:8px">${seg.map(s=>`<div style="font-size:12.5px;margin:3px 0"><span class="dot" style="background:${s[1]}"></span>${s[2]}: <b>${s[0]}</b></div>`).join('')}</div>`}
function renderBars(){const d=S.last_risk;if(!d.length){$('#bars').innerHTML='<div class="empty">No data yet</div>';return}
const w=38,H=130;$('#bars').innerHTML=`<svg width="100%" viewBox="0 0 ${d.length*w+10} ${H+22}">${d.map((r,i)=>`<rect x="${i*w+8}" y="${H-r*H/100}" width="26" height="${Math.max(2,r*H/100)}" rx="5" fill="${col(r)}"/><text x="${i*w+21}" y="${H+14}" text-anchor="middle" font-size="10" fill="#64748b">${Math.round(r)}</text>`).join('')}</svg>`}
function renderCity(){const e=Object.entries(S.city_spend).sort((a,b)=>b[1]-a[1]).slice(0,6);if(!e.length){$('#cityBars').innerHTML='<div class="empty">No approved spending yet</div>';return}const m=e[0][1];
$('#cityBars').innerHTML=e.map(x=>`<div style="margin:9px 0"><div style="display:flex;justify-content:space-between;font-size:13px"><span>${esc(x[0])}</span><b>${inr(x[1])}</b></div><div class="rbar" style="width:100%;margin:4px 0 0"><i style="width:${x[1]/m*100}%;background:#6366f1"></i></div></div>`).join('')}
function renderTx(){const q=$('#q').value.toLowerCase(),f=$('#fs').value;
const rows=S.txs.filter(t=>(f==='ALL'||t.status===f)&&(!q||(t.holder+t.city+t.amount+t.channel+t.status).toLowerCase().includes(q)));
$('#txBody').innerHTML=rows.length?rows.map(t=>`<tr class="row" data-id="${t.id}"><td>${t.time}</td><td><b>${esc(t.holder)}</b> <span class="mut">&bull;&bull;${t.last4}</span>${t.pass_for?` <span class="pill HOLD" style="background:#e0e7ff;color:#4338ca">pass: ${esc(t.pass_for)}</span>`:''}</td><td>${inr(t.amount)}</td><td>${t.channel}</td><td>${esc(t.city)}</td><td>${riskCell(t.risk)}</td><td>${pill(t.status)}</td></tr>${expanded.has(t.id)?`<tr class="detail"><td colspan="7"><b>Why:</b> ${t.reasons.map(esc).join(' &middot; ')}<br>Phone was in <b>${esc(t.phone_city||'unknown')}</b> &middot; decided by ${t.by}</td></tr>`:''}`).join(''):'<tr><td colspan="7" class="empty">No matching transactions</td></tr>';
$$('#txBody tr.row').forEach(r=>r.onclick=()=>{const id=+r.dataset.id;expanded.has(id)?expanded.delete(id):expanded.add(id);renderTx()})}
function renderHolds(){const h=S.txs.filter(t=>t.status==='HOLD'),done=S.txs.filter(t=>t.by==='owner'||t.status==='EXPIRED').slice(0,15);
const b=$('#holdBadge');b.style.display=h.length?'inline':'none';b.textContent=h.length;
$('#holdList').innerHTML=h.length?h.map(t=>`<div class="hold"><div style="flex:1;min-width:230px"><div class="amt">${inr(t.amount)} <span class="mut" style="font-size:13px;font-weight:500">${t.channel} &middot; ${esc(t.city)}</span></div><div><b>${esc(t.holder)}</b> &bull;&bull;${t.last4} &middot; risk <b>${t.risk}</b></div><ul>${t.reasons.map(r=>`<li>${esc(r)}</li>`).join('')}</ul></div><div style="text-align:center"><div class="mut" style="font-size:12px">Auto-decline in</div><div class="cd" data-exp="${t.expires_at}">--:--</div></div><div><button class="btn ok" onclick="resolveHold(${t.id},'approve')">It was me</button> <button class="btn bad" onclick="resolveHold(${t.id},'decline')">Block</button></div></div>`).join(''):'<div class="box empty">No payments waiting. Medium-risk payments appear here.</div>';
$('#holdHist').innerHTML=done.length?recentRows(done):'<div class="empty">Nothing resolved yet</div>'}
function resolveHold(id,a){post('/api/hold/'+id+'/'+a).then(()=>{toast(a==='approve'?'Payment approved':'Payment blocked');refresh()})}
function histBars(h){const m=Math.max(...h,1);return `<svg width="100%" viewBox="0 0 120 34">${h.map((v,i)=>`<rect x="${i*5}" y="${32-v/m*30}" width="3.6" height="${Math.max(1,v/m*30)}" rx="1" fill="#818cf8"/>`).join('')}</svg>`}
function renderCards(){
$('#uidBanner').innerHTML=S.unknown_uid?`<div class="banner">An unknown card <b>${esc(S.unknown_uid)}</b> was scanned. Assign it to:<select id="uidSel">${S.cards.map(c=>`<option value="${c.id}">${esc(c.holder)} ••${c.last4}</option>`).join('')}</select><button class="btn" onclick="assignUid()">Assign UID</button></div>`:'';
const keep=$$('#cardGrid select').map(s=>s.value);
$('#cardGrid').innerHTML=S.cards.map(c=>`<div><div class="ccard" style="background:linear-gradient(135deg,${c.grad[0]},${c.grad[1]})">${c.frozen?'<div class="frozen">FROZEN</div>':''}<div class="chip"></div><div class="br">${c.brand}</div><div class="num">&bull;&bull;&bull;&bull; &bull;&bull;&bull;&bull; &bull;&bull;&bull;&bull; ${c.last4}</div><div class="nm">${esc(c.holder)}</div><div class="ty">${c.type}${c.type==='TAP'?' ))))':''}</div></div>
<div class="box meta" style="margin-top:10px">
<div class="r"><span class="mut">Owner's phone is in</span><select data-phone="${c.id}"><option value="">Unknown</option>${S.cities.map(x=>`<option ${x===c.phone_city?'selected':''}>${x}</option>`).join('')}</select></div>
<div class="r"><span class="mut">Usual spend / usual city</span><span><b>${inr(c.profile.mean)}</b> &middot; ${esc(c.home)}</span></div>
<div><div class="mut" style="font-size:12px">Learned time-of-day habit (0-23h)</div>${histBars(c.profile.hours)}</div>
<div class="r"><span class="mut">Reader UID</span><b>${c.uid||'not linked'}</b></div>
<div class="r"><span class="mut">Wrong PINs: ${c.wrong_pins}/3</span><button class="btn ${c.frozen?'ok':'bad'}" onclick="freeze('${c.id}')">${c.frozen?'Unfreeze card':'Freeze card'}</button></div></div></div>`).join('');
$$('[data-phone]').forEach(s=>s.onchange=()=>post('/api/phone',{card_id:s.dataset.phone,city:s.value}).then(()=>{toast('Phone location updated');refresh()}))}
function freeze(id){post('/api/card/'+id+'/freeze').then(r=>{toast(r.frozen?'Card frozen':'Card unfrozen');refresh()})}
function assignUid(){post('/api/card/'+$('#uidSel').value+'/uid',{uid:S.unknown_uid}).then(()=>{toast('UID linked');refresh()})}
function renderPasses(){const l=S.passes.slice().reverse();$('#passList').innerHTML=l.length?l.map(p=>{const c=S.cards.find(x=>x.id===p.card_id);const live=p.active&&p.expires_at>S.now&&p.uses_left>0;
return `<div class="pass"><div><div class="code">${p.code}</div><div class="mut" style="font-size:12.5px">${esc(c?c.holder:'')} &rarr; <b>${esc(p.friend)}</b> &middot; ${esc(p.city)} &middot; ${inr(p.spent)} / ${inr(p.limit)} &middot; ${p.uses_left}/${p.uses} uses</div></div><div>${live?`<button class="btn bad" onclick="revoke('${p.code}')">Revoke</button>`:'<span class="pill DECLINED">inactive</span>'}</div></div>`}).join(''):'<div class="empty">No passes yet</div>'}
function revoke(c){post('/api/pass/'+c+'/revoke').then(()=>{toast('Pass revoked');refresh()})}
function renderSettings(){$('#espurl').textContent='http://'+S.ip+':5000/api/esp32';$('#dpin').textContent=S.demo_pin;
const t=S.telegram;$('#tgDot').className='dot'+(t.linked?' on':'');$('#tgTxt').textContent=t.linked?'Telegram linked':t.configured?'Telegram: send /start':'Telegram off';
if(t.error)$('#tgmsg').textContent='Telegram error: '+t.error}
function fillSelects(){const s=S.cards.map(c=>c.id).join(',');if(s===sig)return;sig=s;
const cardOpts=S.cards.map(c=>`<option value="${c.id}">${esc(c.holder)} (${c.type} ••${c.last4})</option>`).join(''),cityOpts=S.cities.map(c=>`<option>${c}</option>`).join('');
['#scard','#pcard'].forEach(i=>$(i).innerHTML=cardOpts);['#scity','#pcity'].forEach(i=>$(i).innerHTML=cityOpts);$('#sphone').innerHTML=`<option value="">Unknown</option>`+cityOpts;syncPhoneSel()}
function syncPhoneSel(){const c=S.cards.find(x=>x.id===$('#scard').value);if(c)$('#sphone').value=c.phone_city||''}
$('#scard').onchange=syncPhoneSel;
$('#sphoneGo').onclick=()=>post('/api/phone',{card_id:$('#scard').value,city:$('#sphone').value}).then(()=>{toast('Phone location set');refresh()});
const PRE={normal:{a:450,ch:'TAP',city:'home'},far:{a:2500,ch:'TAP',city:'Mumbai'},big:{a:20000,ch:'TAP',city:'home'},pin:{a:1000,ch:'ATM',city:'home',pin:'1111'},pass:{a:1500,ch:'ATM',city:'Mysuru',pin:''}};
$$('[data-pre]').forEach(b=>b.onclick=()=>{const p=PRE[b.dataset.pre],c=S.cards.find(x=>x.id===$('#scard').value);$('#samt').value=p.a;$('#sch').value=p.ch;$('#scity').value=p.city==='home'?c.home:p.city;$('#spin').value=p.pin||'';if(b.dataset.pre!=='pass')$('#scode').value=''});
$('#sgo').onclick=()=>post('/api/tx',{card_id:$('#scard').value,amount:$('#samt').value,channel:$('#sch').value,city:$('#scity').value,pin:$('#spin').value,hour:$('#shour').value,code:$('#scode').value}).then(t=>{
if(t.error){toast(t.error);return}const bg={APPROVED:'#ecfdf5',HOLD:'#fffbeb',DECLINED:'#fef2f2',EXPIRED:'#fef2f2'}[t.status];
$('#simRes').className='';$('#simRes').innerHTML=`<div class="result" style="background:${bg}"><div class="big" style="color:${col(t.risk)}">${t.risk}</div><div class="mut">risk score / 100</div><div style="margin:10px 0">${pill(t.status)}</div></div><ul style="line-height:1.7;padding-left:18px">${t.reasons.map(r=>`<li>${esc(r)}</li>`).join('')}</ul>${t.status==='HOLD'?'<p><b>Waiting for owner</b> &mdash; see the Smart Holds page (and Telegram if linked).</p>':''}`;refresh()});
$('#pgo').onclick=()=>post('/api/pass',{card_id:$('#pcard').value,friend:$('#pfriend').value,limit:$('#plimit').value,hours:$('#phours').value,city:$('#pcity').value,uses:$('#puses').value}).then(r=>{if(r.error){toast(r.error);return}toast('Card Pass code: '+r.code);$('#scode').value=r.code;refresh()});
$('#tgsave').onclick=()=>post('/api/telegram',{token:$('#tgtok').value}).then(r=>{$('#tgmsg').textContent=r.ok?(r.bot?'Connected to @'+r.bot+' - now send /start to it':'Cleared'):('Failed: '+(r.error||''))});
$('#reset').onclick=()=>{if(confirm('Delete all transactions and passes and restore demo data?'))post('/api/reset').then(()=>{expanded.clear();sig='';toast('Demo data restored');refresh()})};
$('#q').oninput=renderTx;$('#fs').onchange=renderTx;
function tick(){$$('.cd').forEach(e=>{const s=Math.max(0,Math.round(+e.dataset.exp-(Date.now()/1000+off)));e.textContent=String(Math.floor(s/60)).padStart(2,'0')+':'+String(s%60).padStart(2,'0')});$('#clock').textContent='Live \u00B7 '+new Date().toLocaleTimeString()}
async function refresh(){try{S=await api('/api/state')}catch(e){return}off=S.now-Date.now()/1000;fillSelects();renderStats();$('#recent').innerHTML=recentRows(S.txs.slice(0,6));renderDonut();renderBars();renderCity();renderTx();renderHolds();
if(!document.activeElement||document.activeElement.tagName!=='SELECT')renderCards();renderPasses();renderSettings();tick()}
setInterval(refresh,3000);setInterval(tick,1000);go('dashboard');refresh();
</script></body></html>"""

if __name__ == "__main__":
    if TG["token"]:
        start_tg()
    print("\n  SmartHold v3 running ->  http://localhost:5000")
    print("  ESP32 endpoint       ->  http://%s:5000/api/esp32" % local_ip())
    print("  Phone app: type this ->  %s\n" % local_ip())
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
