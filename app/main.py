import asyncio, json, logging, os, re, sqlite3, time, uuid
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from .agent import handle, opening, reminder_step, say
from .tms import TMS, TMSError

db = sqlite3.connect(os.getenv("DB", "ndr.db"), check_same_thread=False, timeout=30)
db.execute("pragma busy_timeout=30000")
db.execute("create table if not exists conv(id text primary key, awb text, data text)")
KEYS, LOCKS, INGEST_LOCKS = {}, {}, {}   # TMS keys stay in memory, never on disk
log = logging.getLogger("ndr")

def mask(t): return re.sub(r"\d{10}", "**********", t)
def save(c):
    db.execute("replace into conv values(?,?,?)", (c["id"], c["ndr"]["awb"], json.dumps(c))); db.commit()
def load(i):
    r = db.execute("select data from conv where id=?", (i,)).fetchone()
    if not r: raise HTTPException(404)
    return json.loads(r[0])
def everything(): return [json.loads(r[0]) for r in db.execute("select data from conv")]
def event(c, who, text): c["timeline"].append({"at": time.time(), "who": who, "text": mask(text)})
def tms_for(c):
    key = KEYS.get(c["id"]) or os.getenv("TMS_API_KEY")
    if not key: raise HTTPException(409, "No TMS key for this conversation")
    return TMS(key)

def create(ndr, key):
    lang, text = opening(ndr)
    ndr["customer"] = {"preferred_language": ndr["customer"].get("preferred_language")}  # drop name and phone
    c = {"id": str(uuid.uuid4()), "ndr": ndr, "lang": lang, "status": "open", "outcome": None,
         "pending": None, "created": time.time(), "last": time.time(), "reminded": False, "timeline": []}
    KEYS[c["id"]] = key
    event(c, "agent", text); save(c)
    return c, text

async def ingest(ndr, key):
    """Create at most one conversation per NDR for webhook and polling delivery."""
    ndr_id = ndr["ndr_id"]
    async with INGEST_LOCKS.setdefault(ndr_id, asyncio.Lock()):
        conversations = everything()
        if any(c["ndr"]["ndr_id"] == ndr_id for c in conversations): return None
        if any(c["ndr"]["awb"] == ndr["awb"] and c["status"] == "opted_out" for c in conversations):
            return None
        return create(ndr, key)

async def customer(i, text):
    async with LOCKS.setdefault(i, asyncio.Lock()):
        c = load(i); event(c, "customer", text); c["last"] = time.time()
        try: out = await handle(c, text, tms_for(c))
        except TMSError as e:
            if c["status"] == "opted_out": out = [say("stopped", c["lang"])]
            else:
                c["status"] = "human"; out = [say("human", c["lang"])]
            event(c, "system", str(e))
        if c["status"] in ("resolved", "opted_out", "closed"): c.setdefault("ended", time.time())
        for m in out: event(c, "agent", m)
        save(c); return out

async def reminders(now=None):
    wait = int(os.getenv("REMINDER_SECONDS", "3600"))
    now = time.time() if now is None else now
    for item in everything():
        if item["status"] != "open" or now - item["last"] <= wait: continue
        async with LOCKS.setdefault(item["id"], asyncio.Lock()):
            c = load(item["id"])
            if c["status"] != "open" or now - c["last"] <= wait: continue
            step = reminder_step(c)
            if step == "human": event(c, "system", "No reply: sent to ops")
            elif step == "reminder": event(c, "agent", say("when", c["lang"]))
            c["last"] = now; save(c)

async def background():
    while True:
        try:
            await reminders()
            key = os.getenv("TMS_API_KEY")
            if key and os.getenv("POLL") == "1":   # webhook drops events, so poll as well
                seen = {c["ndr"]["ndr_id"] for c in everything()}
                opted = {c["ndr"]["awb"] for c in everything() if c["status"] == "opted_out"}
                new = 0
                async for n in TMS(key).open_ndrs():
                    if n["ndr_id"] not in seen and n["awb"] not in opted:
                        if await ingest(n, key):
                            seen.add(n["ndr_id"]); new += 1
                        if new >= int(os.getenv("POLL_BATCH", "20")): break
        except Exception as e: log.warning("background: %s", type(e).__name__)
        await asyncio.sleep(60)

@asynccontextmanager
async def life(app):
    t = asyncio.create_task(background()); yield; t.cancel()

app = FastAPI(lifespan=life)

def hooks():
    if os.getenv("EVAL_HOOKS") != "1": raise HTTPException(404)

@app.post("/api/eval/conversations")
async def start(body: dict):
    hooks()
    ndr = await TMS(body["tms_api_key"]).ndr(body["awb"])
    if not ndr: raise HTTPException(404, "NDR not found")
    c, text = create(ndr, body["tms_api_key"])
    return {"conversation_id": c["id"], "messages": [{"text": text}]}

@app.post("/api/eval/conversations/{i}/messages")
async def message(i: str, body: dict):
    hooks()
    return {"messages": [{"text": t} for t in await customer(i, body["text"])]}

@app.post("/webhook")
async def webhook(body: dict):
    key = os.getenv("TMS_API_KEY"); awb = (body.get("data") or body).get("awb")
    if key and awb:
        ndr = await TMS(key).ndr(awb)   # never trust the webhook body itself
        if ndr: await ingest(ndr, key)
    return {"ok": True}

@app.get("/api/chat/{i}")
def view(i: str): return {"timeline": [e for e in load(i)["timeline"] if e["who"] != "system"]}
@app.post("/api/chat/{i}")
async def send(i: str, body: dict):
    await customer(i, body["text"][:500]); return view(i)

def ops(r: Request):
    token = os.getenv("OPS_TOKEN")
    if not token or r.headers.get("x-ops-token") != token: raise HTTPException(401)

@app.get("/api/ops")
def listing(r: Request):
    ops(r); cs = everything()
    done = [c for c in cs if c["outcome"]]
    contacted = len(cs); rescued = [c for c in done if c["outcome"] != "rto"]
    return {"metrics": {"contacted": contacted, "resolved": len(done),
              "rescued_pct": round(100 * len(rescued) / contacted, 1) if cs else 0,
              "avg_minutes": round(sum(c["ended"] - c["created"] for c in done) / len(done) / 60, 1) if done else 0},
            "items": [{"id": c["id"], "awb": c["ndr"]["awb"], "brand": c["ndr"].get("brand"), "reason": c["ndr"]["reason_code"],
                       "status": c["status"], "outcome": c["outcome"]} for c in cs]}
@app.get("/api/ops/{i}")
def detail(i: str, r: Request): ops(r); return load(i)
@app.post("/api/ops/{i}")
async def takeover(i: str, body: dict, r: Request):
    ops(r)
    async with LOCKS.setdefault(i, asyncio.Lock()):
        c = load(i)
        if c["status"] == "opted_out": raise HTTPException(409, "Customer opted out")
        c["status"] = "human"
        if body.get("text"): event(c, "agent", body["text"])
        save(c); return c

PAGES = os.path.dirname(__file__)
@app.get("/", response_class=HTMLResponse)
def console(): return open(f"{PAGES}/console.html", encoding="utf-8").read()
@app.get("/chat/{i}", response_class=HTMLResponse)
def chat(i: str): return open(f"{PAGES}/chat.html", encoding="utf-8").read()
