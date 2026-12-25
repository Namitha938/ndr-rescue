import asyncio, hashlib, json, os, random, time
from collections import defaultdict, deque
import httpx

BASE = os.getenv("TMS_BASE", "https://d2fx6o52qv8n2b.cloudfront.net")
CALLS, LOCKS = defaultdict(deque), defaultdict(asyncio.Lock)

class TMSError(Exception):
    def __init__(self, status): super().__init__(f"TMS error {status}"); self.status = status

async def throttle(key):
    async with LOCKS[key]:
        q = CALLS[key]
        while True:
            now = time.monotonic()
            while q and now - q[0] >= 60: q.popleft()
            if len(q) < 29: return q.append(now)
            await asyncio.sleep(60 - (now - q[0]))

class TMS:
    def __init__(self, key, transport=None, backoff=1.0):
        self.key, self.transport, self.backoff = key, transport, backoff

    async def call(self, method, path, body=None, idem=None):
        headers = {"Authorization": f"Bearer {self.key}"}
        if idem: headers["Idempotency-Key"] = idem
        status = None
        async with httpx.AsyncClient(base_url=BASE, timeout=10, transport=self.transport) as c:
            for n in range(6):
                await throttle(self.key)
                wait = min(2 ** n, 8) * self.backoff + random.random() * self.backoff
                try:
                    r = await c.request(method, path, json=body, headers=headers)
                    status = r.status_code
                    if status == 429: wait = float(r.headers.get("Retry-After", 5))
                    elif status < 400: return r.json() if r.content else {}
                    elif status < 500: raise TMSError(status)
                except httpx.TransportError:
                    status = "network"   # a write may have landed; same key makes retry safe
                await asyncio.sleep(wait)
        raise TMSError(status)

    async def write(self, ndr, action, body):
        raw = json.dumps([ndr["ndr_id"], action, body], sort_keys=True)
        return await self.call("POST", f"/v1/shipments/{ndr['awb']}/{action}", body,
                               hashlib.sha256(raw.encode()).hexdigest())

    async def ndr(self, awb):
        return next((x for x in rows(await self.call("GET", f"/v1/ndr?awb={awb}")) if x.get("awb") == awb), None)

    async def open_ndrs(self):
        page = 1
        while page:
            res = await self.call("GET", f"/v1/ndr?status=open&page={page}&per_page=50")
            for x in rows(res): yield x
            page = res.get("next_page")

def rows(res):
    """The docs do not name the list field, so accept a list, one event, or any list value."""
    if isinstance(res, list): return res
    if "awb" in res: return [res]
    return next((v for v in res.values() if isinstance(v, list)), [])
