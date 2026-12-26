import asyncio, httpx
from app.tms import TMS, VerificationStatus, WriteResult
from app.agent import handle

def test_lost_response_does_not_double_book():
    booked, tries = {}, []
    def server(req):
        if req.method == "GET":
            return httpx.Response(200, json={"awb": "A", "status": "RTO_CONFIRMED"})
        tries.append(1); booked[req.headers["Idempotency-Key"]] = 1
        if len(tries) == 1: raise httpx.ReadTimeout("lost", request=req)
        return httpx.Response(200, json={})
    t = TMS("k", httpx.MockTransport(server), backoff=0)
    result = asyncio.run(t.write({"ndr_id": "N", "awb": "A"}, "rto", {"reason": "refusal"}))
    assert result.verification is VerificationStatus.STATE_MATCHED
    assert result.verified is False
    assert len(tries) == 1 and len(booked) == 1

def test_stop_silences():
    class T:
        async def write(self, *a): return WriteResult(VerificationStatus.OPERATION_VERIFIED, "mock_operation_evidence")
    c = {"ndr": {}, "lang": "en", "status": "open"}
    assert asyncio.run(handle(c, "STOP", T()))
    assert asyncio.run(handle(c, "hello", T())) == []
