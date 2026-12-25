"""Run: python scripts/live_test.py  (creates its own sandbox tenant)"""
import sys, time, httpx

sys.stdout.reconfigure(encoding="utf-8")
APP = "https://ndr-rescue-przj.onrender.com"
TMS = "https://d2fx6o52qv8n2b.cloudfront.net"
http = httpx.Client(timeout=120)

def call(method, url, **kw):
    for attempt in range(6):
        r = http.request(method, url, **kw)
        if r.status_code < 500 and r.status_code != 429:
            r.raise_for_status()
            return r.json()
        time.sleep(3)
    r.raise_for_status()

CASES = [
    ("English reschedule", ["today evening", "yes"]),
    ("Hindi reschedule", ["आज शाम", "हाँ"]),
    ("Tamil reschedule", ["இன்று மாலை", "ஆம்"]),
    ("New address", ["Full address: Flat 302, Shanti Apartments, near SBI ATM, pin 110016", "yes"]),
    ("Cancel", ["I never ordered this", "yes"]),
    ("STOP", ["STOP", "hello"]),
]

key = next(v for k, v in call("POST", f"{TMS}/v1/sandbox/tenants", json={"name": "live-test"}).items() if "key" in k.lower())
auth = {"Authorization": f"Bearer {key}"}
ndrs = call("GET", f"{TMS}/v1/ndr?status=open&per_page={len(CASES)}", headers=auth)["data"]

for (name, turns), ndr in zip(CASES, ndrs):
    print(f"\n=== {name} ({ndr['awb']})")
    try:
        c = call("POST", f"{APP}/api/eval/conversations", json={"awb": ndr["awb"], "tms_api_key": key})
        print("BOT:", c["messages"][0]["text"])
        for text in turns:
            print("YOU:", text)
            res = call("POST", f"{APP}/api/eval/conversations/{c['conversation_id']}/messages", json={"text": text})
            for m in res["messages"] or [{"text": "(silent)"}]:
                print("BOT:", m["text"])
        s = call("GET", f"{TMS}/v1/shipments/{ndr['awb']}", headers=auth)
        print("TMS:", {k: s.get(k) for k in ("status", "payment_mode", "next_attempt", "address", "opted_out")})
    except Exception as e:
        print("FAILED:", e)
