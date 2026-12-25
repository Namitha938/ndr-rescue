"""python -m scripts.eval path/to/sample_conversations.jsonl (offline, fake TMS)"""
import asyncio, json, sys, collections
from datetime import timedelta
from app.agent import handle, today

class Fake:
    def __init__(self): self.writes = []
    async def call(self, *a): return {"serviceable": True}
    async def write(self, ndr, action, body): self.writes.append((action, body))

NAMES = {"reattempt": "reattempt", "address_update": "address", "prepaid": "payment-mode", "rto": "rto", "opt_out": "opt-out"}

async def main(path):
    score = collections.defaultdict(lambda: [0, 0])
    for s in map(json.loads, open(path, encoding="utf-8")):
        g = s["gold"]
        if g["action"] == "no_reply": continue   # timer behaviour, not scored here
        t = Fake()
        c = {"ndr": {"address": {"city": s["city"]}}, "lang": "en", "status": "open", "pending": None}
        for turn in s["customer_turns"]: await handle(c, turn, t)
        want = NAMES.get(g["action"])
        if want == "reattempt" and (today() + timedelta(days=g["day_offset"])).weekday() == 6: continue   # Sunday cannot be booked
        ok = [a for a, _ in t.writes] == ([want] if want else [])
        if ok and want == "address": ok = all(t.writes[0][1][k] == g[k] for k in ("line1", "landmark", "pincode"))
        if ok and want == "reattempt":
            d = today() + timedelta(days=g["day_offset"])
            ok = t.writes[0][1]["date"] == str(d) and t.writes[0][1]["slot"] == g["slot"]
        score[g["action"]][0] += ok; score[g["action"]][1] += 1
    for k, (a, n) in score.items(): print(f"{k:16}{a}/{n}")
    print("total", sum(a for a, _ in score.values()), "/", sum(n for _, n in score.values()))

asyncio.run(main(sys.argv[1]))