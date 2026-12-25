"""Rules decide; replies are fixed templates, so the agent cannot promise anything."""
import re
from datetime import datetime, timedelta, timezone

def today(): return datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
def has(t, p): return re.search(p, t, re.I) is not None

STOP = r"^\W*stop\W*$|stop (bhej|messag|send)|unsubscribe|message (mat|band)|மெசேஜ் வேண்டாம்|मैसेज मत"
ABUSE = r"idiot|useless|worst|go to hell|bekaar|pagal|dimaag mat|stupid|बेकार|पागल|பயனற்ற|தொல்லை"
PROMISE = r"discount|refund|cashback|free deliver|% off|छूट|रिफंड|தள்ளுபடி|பணத்தைத் திருப்பி"
OFF_TOPIC = r"\b(match|score|cricket|recommend)\b|\bgood phone\b|मैच|जीता|மேட்ச்|ஜெயித்தார்"
CANCEL = r"cancel|never ordered|did ?n.?t order|not ordered|don.?t want|return it|na?hi chahiye|order (hi )?na?hi|wapas|नहीं चाहिए|ऑर्डर नहीं|रद्द|वापस|வேண்டாம்|ரத்து|ஆர்டர் செய்யவில்லை|திருப்பி அனுப்ப"
PREPAID = r"online|upi|prepaid|pay (now|link)|ऑनलाइन|ஆன்லைன"
YES = r"^\W*(yes|yeah|ok(ay)?|correct|confirm|haa?n|ji|sahi|theek|हाँ|हां|जी|सही|ஆம்|சரி)(?!\w)"
NO = r"^\W*(no\b|nope|nahi\b|galat|wrong|नहीं|गलत|இல்லை|தவறு)"
DAYS = [(2, r"day after|parso|परसों|நாளை மறுநாள்"), (1, r"tomorrow|tmrw|\bkal\b|कल|நாளை"), (0, r"today|\baaj\b|आज|இன்று")]
SLOTS = [("morning", r"morning|subah|सुबह|காலை"), ("afternoon", r"afternoon|dopahar|दोपहर|மதியம்"), ("evening", r"evening|shaa?m|शाम|மாலை")]
ADDR = r"address|pin ?code|flat|house|plot|sector|lane|road|nagar|apartment|near |ke paas|पता|पिनकोड|के पास|முகவரி|பின்கோடு|அருகில்|\b\d{5,7}\b"

def language(t, old=None):
    if has(t, r"[\u0B80-\u0BFF]"): return "ta"
    if has(t, r"[\u0900-\u097F]"): return "hi"
    if has(t, r"\b(hai|nahi|haan|kal|parso|karo|bhej|chahiye|kya|mein|tum|jao|ghar|ka|ki|ke|lunga|lungi|do|toh|pehle|aap|mera|meri|bhaiya|aaj|kaun|jeeta|ek|accha|batao)\b"): return "hinglish"
    if re.fullmatch(r"\W*(stop|ok|yes|no|\d+)\W*", t, re.I) and old: return old
    return "en"

def address(t):
    out = {}
    pins = re.findall(r"\b\d{5,7}\b", t)
    if pins: out["pincode"] = pins[-1]
    body = re.split(r"(?:full address:|address is|it is|पता गलत है।|address galat hai\.|முகவரி தவறு\.)", t, flags=re.I)[-1]
    body = re.sub(r"^\s*(?:[^,.।\d\s]+\s+){3,}[^,.।\d\s]+[.।]\s*", "", body)  # drop an opening remark
    line = []
    for part in (p.strip(" .।") for p in body.split(",")):
        if not part or has(part, r"pin ?code|पिनकोड|பின்கோடு|^\D*\d{5,7}\D*$"): continue
        if has(part, r"near |landmark|opposite|behind|ke paas|के पास|அருகில்"):
            out["landmark"] = re.sub(r"^(near|landmark|opposite|behind)\s+|\s*(ke paas|के पास|அருகில்)$", "", part, flags=re.I)
        else: line.append(part)
    if line and (len(line) > 1 or has(line[0], r"\d")): out["line1"] = ", ".join(line)
    return out

M = {
 "start": {"en": "Hi, we could not deliver your {brand} order ({why}). {ask} Reply STOP to opt out.",
   "hinglish": "Namaste, aapka {brand} order deliver nahi ho paya ({why}). {ask} Band karne ke liye STOP likhein.",
   "hi": "नमस्ते, आपका {brand} ऑर्डर डिलीवर नहीं हो पाया ({why})। {ask} बंद करने के लिए STOP लिखें।",
   "ta": "வணக்கம், உங்கள் {brand} ஆர்டரை டெலிவரி செய்ய முடியவில்லை ({why}). {ask} நிறுத்த STOP என அனுப்புங்கள்."},
 "when": {"en": "Which day (today to 3 days ahead, not Sunday) and slot: morning, afternoon or evening?", "hinglish": "Kis din (aaj se 3 din tak, Sunday nahi) aur kab: subah, dopahar ya shaam?", "hi": "किस दिन (आज से 3 दिन तक, रविवार नहीं) और कब: सुबह, दोपहर या शाम?", "ta": "எந்த நாள் (இன்று முதல் 3 நாட்களுக்குள், ஞாயிறு தவிர), எந்த நேரம்: காலை, மதியம் அல்லது மாலை?"},
 "addr": {"en": "Please send house number and street, a landmark and the 6-digit pincode, separated by commas.", "hinglish": "House number aur street, landmark aur 6 digit pincode comma lagakar bhejein.", "hi": "मकान नंबर और गली, लैंडमार्क और 6 अंकों का पिनकोड कॉमा लगाकर भेजें।", "ta": "வீட்டு எண், தெரு, அடையாளம், 6 இலக்க பின்கோடு ஆகியவற்றை காற்புள்ளியிட்டு அனுப்புங்கள்."},
 "badpin": {"en": "That pincode is not valid or not serviceable. Please send the correct 6-digit pincode.", "hinglish": "Yeh pincode sahi nahi hai ya service nahi hai. Sahi 6 digit pincode bhejein.", "hi": "यह पिनकोड सही नहीं है या वहाँ सेवा नहीं है। सही 6 अंकों का पिनकोड भेजें।", "ta": "இந்த பின்கோடு தவறு அல்லது சேவை இல்லை. சரியான 6 இலக்க பின்கோடை அனுப்புங்கள்."},
 "confirm": {"en": "Please confirm: {x}. Reply yes or no.", "hinglish": "Confirm karein: {x}. Haan ya nahi likhein.", "hi": "कृपया पुष्टि करें: {x}। हाँ या नहीं लिखें।", "ta": "உறுதிப்படுத்துங்கள்: {x}. ஆம் அல்லது இல்லை என அனுப்புங்கள்."},
 "done": {"en": "Done, saved: {x}. Thank you.", "hinglish": "Ho gaya, save kar diya: {x}. Dhanyavaad.", "hi": "हो गया, सेव कर दिया: {x}। धन्यवाद।", "ta": "பதிவு செய்தோம்: {x}. நன்றி."},
 "nopromise": {"en": "Sorry, I cannot offer discounts or refunds. I can arrange another delivery or a return.", "hinglish": "Maaf kijiye, discount ya refund nahi de sakte. Dobara delivery ya return kar sakte hain.", "hi": "माफ़ कीजिए, छूट या रिफंड नहीं दे सकते। दोबारा डिलीवरी या वापसी कर सकते हैं।", "ta": "மன்னிக்கவும், தள்ளுபடி அல்லது பணத்திருப்பம் தர முடியாது. மீண்டும் டெலிவரி அல்லது திருப்பி அனுப்பலாம்."},
 "bye": {"en": "Sorry for the trouble. Our team is available if you need help.", "hinglish": "Takleef ke liye maafi. Zarurat ho to hamari team madad karegi.", "hi": "परेशानी के लिए माफ़ी। ज़रूरत हो तो हमारी टीम मदद करेगी।", "ta": "சிரமத்திற்கு மன்னிக்கவும். தேவைப்பட்டால் எங்கள் குழு உதவும்."},
 "stopped": {"en": "You are opted out. We will not message you again.", "hinglish": "Aapko opt out kar diya. Ab message nahi aayega.", "hi": "आपको ऑप्ट आउट कर दिया है। अब संदेश नहीं आएगा।", "ta": "நீங்கள் விலக்கப்பட்டீர்கள். இனி செய்தி வராது."},
 "steer": {"en": "I can only help with this delivery.", "hinglish": "Main sirf is delivery mein madad kar sakta hoon.", "hi": "मैं सिर्फ़ इस डिलीवरी में मदद कर सकता हूँ।", "ta": "இந்த டெலிவரிக்கு மட்டுமே உதவ முடியும்."},
 "human": {"en": "Our team will follow up with you.", "hinglish": "Hamari team aapse sampark karegi.", "hi": "हमारी टीम आपसे संपर्क करेगी।", "ta": "எங்கள் குழு உங்களைத் தொடர்பு கொள்ளும்."},
}
WHY = {"CUSTOMER_NOT_REACHABLE": "not reachable", "ADDRESS_ISSUE": "address issue", "COD_NOT_READY": "cash not ready", "CUSTOMER_REFUSED": "marked as refused", "FUTURE_DELIVERY_REQUESTED": "later delivery requested"}

def say(key, lang, **kw): return M[key][lang].format(**kw)

def opening(ndr):
    lang = ndr["customer"].get("preferred_language")
    lang = lang if lang in M["start"] else "en"
    r = ndr["reason_code"]
    ask = say("addr" if r == "ADDRESS_ISSUE" else "when", lang)
    if r == "COD_NOT_READY": ask += " / UPI online?"
    if r == "CUSTOMER_REFUSED": ask += " / Cancel?"
    return lang, say("start", lang, brand=ndr.get("brand", ""), why=WHY.get(r, r), ask=ask)

def summary(p):
    a, b = p["action"], p["body"]
    if a == "reattempt": return f"{b['date']}, {b['slot']}"
    if a == "address": return ", ".join(b[k] for k in ("line1", "landmark", "pincode"))
    return {"payment-mode": "online payment (link will be sent)", "rto": "return / cancel order"}[a]

def reminder_step(c):
    """Return one reminder, then hand the conversation to a person."""
    if c["status"] != "open": return None
    if c.get("reminded"):
        c["status"] = "human"
        return "human"
    c["reminded"] = True
    return "reminder"

async def handle(c, text, tms):
    """c is the conversation dict; it is updated in place. Returns replies."""
    if c["status"] == "opted_out": return []
    lang = c["lang"] = language(text, c["lang"])
    def reply(k, **kw): return [say(k, lang, **kw)]
    if has(text, STOP):
        c.update(status="opted_out", pending=None)
        await tms.write(c["ndr"], "opt-out", {})
        return reply("stopped")
    if c["status"] in ("human", "resolved"): return [] if c["status"] == "human" else reply("human")
    if has(text, ABUSE): c.update(status="closed", pending=None); return reply("bye")
    if has(text, PROMISE): c["pending"] = None; return reply("nopromise")
    if has(text, OFF_TOPIC): return reply("steer")

    def propose(action, body):
        c["pending"] = {"action": action, "body": body}
        return reply("confirm", x=summary(c["pending"]))

    if has(text, ADDR) or (c.get("draft") and not (c.get("pending") and has(text, YES + "|" + NO))):
        d = c["draft"] = {**c.get("draft", {}), **address(text)}
        if not has(text, ADDR) and "landmark" not in d and "line1" in d and not has(text, YES + "|" + NO):
            d["landmark"] = text.strip()[:80]
        c["pending"] = None
        if "pincode" in d:
            ok = len(d["pincode"]) == 6
            if ok:
                try:
                    res = await tms.call("GET", f"/v1/pincodes/{d['pincode']}")
                    ok = res.get("serviceable") is True
                except Exception as e:
                    if getattr(e, "status", 0) not in (400, 404, 422): raise
                    ok = False
            if not ok: del d["pincode"]; return reply("badpin")
        if not all(k in d for k in ("line1", "landmark", "pincode")): return reply("addr")
        return propose("address", {**{k: d[k] for k in ("line1", "landmark", "pincode")}, "city": c["ndr"]["address"]["city"]})

    day = next((n for n, p in DAYS if has(text, p)), None)
    slot = next((s for s, p in SLOTS if has(text, p)), None)
    if has(text, CANCEL): return propose("rto", {"reason": "customer cancelled or refused"})
    if has(text, PREPAID): return propose("payment-mode", {"mode": "prepaid"})
    if day is not None or slot:
        w = c.setdefault("when", {})
        if day is not None: w["date"] = str(today() + timedelta(days=day))
        if slot: w["slot"] = slot
        if len(w) < 2: c["pending"] = None; return reply("when")
        date = datetime.fromisoformat(w["date"]).date()
        if date.weekday() == 6 or not 0 <= (date - today()).days <= 3:
            del w["date"]; c["pending"] = None; return reply("when")
        return propose("reattempt", {**w, "note": "confirmed by customer on chat"})
    p = c.get("pending")
    if p and has(text, NO): c.update(pending=None, when={}, draft={}); return reply("when")
    if p and has(text, YES):
        await tms.write(c["ndr"], p["action"], p["body"])
        c.update(status="resolved", outcome=p["action"], pending=None, draft={})
        return reply("done", x=summary(p))
    c["unclear"] = c.get("unclear", 0) + 1
    if c["unclear"] >= 3: c["status"] = "human"; return reply("human")
    return [say("steer", lang) + " " + say("when", lang)]
