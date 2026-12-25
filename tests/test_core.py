import asyncio, httpx
from app.tms import TMS
from app.agent import handle

def test_lost_response_does_not_double_book():
    booked, tries = {}, []
    def server(req):
        tries.append(1); booked[req.headers["Idempotency-Key"]] = 1
        if len(tries) == 1: raise httpx.ReadTimeout("lost", request=req)
        return httpx.Response(200, json={})
    t = TMS("k", httpx.MockTransport(server), backoff=0)
    asyncio.run(t.write({"ndr_id": "N", "awb": "A"}, "reattempt", {"date": "d"}))
    assert len(tries) == 2 and len(booked) == 1

def test_stop_silences():
    class T:
        async def write(self, *a): pass
    c = {"ndr": {}, "lang": "en", "status": "open"}
    assert asyncio.run(handle(c, "STOP", T()))
    assert asyncio.run(handle(c, "hello", T())) == []
