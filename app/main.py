import asyncio, logging, os, re, time, uuid
from contextlib import asynccontextmanager, suppress
import threading
import hmac
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field, SecretStr
from .agent import STOP, handle, has, opening, reminder_step, say
from .database import Database, DatabaseUnavailable
from .suppression import StopSuppressionStore, SuppressionUnavailable, default_stop_path
from .tms import TMS, TMSError, VerificationStatus, WriteResult, write_idempotency_key
from .identity import canonical_awb

db = Database(os.getenv("DB", "ndr.db"))
suppression = StopSuppressionStore(default_stop_path(os.getenv("DB", "ndr.db")))
KEYS, LOCKS, INGEST_LOCKS = {}, {}, {}   # TMS keys stay in memory, never on disk
AWB_LOCKS = {}
_AWB_LOCKS_GUARD = threading.Lock()
_LOCKS_GUARD = threading.Lock()
LOCAL_STOP_BLOCKS = set()  # AWBs fail closed in-process if local STOP persistence fails.
GLOBAL_AUTOMATION_BLOCK = False
log = logging.getLogger("ndr")

class _ConversationAccessLogRedactor(logging.Filter):
    """Remove bearer conversation identifiers from Uvicorn access records."""
    _routes = re.compile(r"^(/(?:api/)?chat/|/api/eval/conversations/|/api/ops/)[^/?]+")

    def filter(self, record):
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            args = list(args)
            args[2] = self._routes.sub(r"\1[REDACTED]", args[2])
            record.args = tuple(args)
        return True

_access_log_redactor = _ConversationAccessLogRedactor()
logging.getLogger("uvicorn.access").addFilter(_access_log_redactor)

class UnavailableTMS:
    async def call(self, *args, **kwargs):
        raise TMSError("not_configured", "tms_key_missing")

    async def write(self, *args, **kwargs):
        raise TMSError("not_configured", "tms_key_missing")

    async def verify_write(self, *args, **kwargs):
        raise TMSError("not_configured", "tms_key_missing")


class DurableTMS:
    """Persist an intent before mutation and reconcile existing intents by readback."""

    def __init__(self, client, conversation):
        self.client = client
        self.conversation = conversation
        self.operation = None
        self.operation_status = None
        self.reason = None
        self.verification = VerificationStatus.UNVERIFIED

    async def call(self, *args, **kwargs):
        return await self.client.call(*args, **kwargs)

    async def write(self, ndr, action, body):
        key = write_idempotency_key(ndr, action, body)
        self.operation = db.begin_operation(self.conversation, action, key)
        status = self.operation["status"]
        if status == "verified":
            self.operation_status = "verified"
            self.reason = self.operation.get("reason") or "durable_operation_verified"
            self.verification = VerificationStatus.OPERATION_VERIFIED
            return WriteResult(VerificationStatus.OPERATION_VERIFIED, self.reason)
        if status == "failed":
            raise TMSError(503, self.operation.get("reason") or "previous_operation_failed")
        if status in ("intent", "uncertain") and not self.operation.get("created_new"):
            try:
                result = await self.client.verify_write(ndr, action, body)
            except TMSError:
                result = WriteResult(VerificationStatus.UNVERIFIED, "reconciliation_readback_unavailable")
            self.operation_status = (
                "verified" if result.verified
                else "unverified" if result.verification is VerificationStatus.STATE_MATCHED
                else "uncertain"
            )
            self.reason = result.reason
            self.verification = result.verification
            return result
        if status != "intent" or not self.operation.get("created_new"):
            self.operation_status = status if status in ("unverified", "uncertain") else "unverified"
            self.reason = self.operation.get("reason") or "previous_operation_unverified"
            self.verification = VerificationStatus.UNVERIFIED
            return WriteResult(VerificationStatus.UNVERIFIED, self.reason)

        try:
            result = await self.client.write(ndr, action, body)
        except TMSError as error:
            self.operation_status = "uncertain" if error.may_have_committed else "failed"
            self.reason = error.reason
            self.verification = VerificationStatus.UNVERIFIED
            raise
        self.operation_status = (
            "verified" if result.verified
            else "unverified" if result.verification is VerificationStatus.STATE_MATCHED
            else "uncertain"
        )
        self.reason = result.reason
        self.verification = result.verification
        return result

    def persist_result(self, conversation):
        if self.operation is None:
            db.save(conversation)
            return
        db.finish_operation(
            self.operation["operation_id"],
            self.operation_status or "uncertain",
            self.reason,
            conversation,
        )

def mask(t): return re.sub(r"\d{10}", "**********", t)
def save(c): db.save(c)

def is_suppressed(awb):
    if GLOBAL_AUTOMATION_BLOCK:
        raise SuppressionUnavailable("automation is globally fail-closed")
    if db.stop_recovery_required():
        raise SuppressionUnavailable("STOP cases require authorized recovery")
    canonical = canonical_awb(awb)
    return canonical in LOCAL_STOP_BLOCKS or suppression.contains(canonical)

def is_ambiguous(awb):
    canonical = canonical_awb(awb)
    return db.awb_is_ambiguous(canonical) or suppression.is_awb_ambiguous(canonical)

def load(i):
    c = db.load(i)
    if c is None: raise HTTPException(404)
    if is_ambiguous(c["ndr"]["awb"]):
        c.update(status="human", outcome=None, human_reason="awb_identity_collision")
    elif is_suppressed(c["ndr"]["awb"]) or db.is_awb_opted_out(c["ndr"]["awb"]):
        c["status"] = "opted_out"
        c["tms_opt_out_sync"] = c.get("tms_opt_out_sync") or "unverified"
        c["local_contact_suppressed"] = True
    return c
def everything(): return db.everything()
def event(c, who, text): c["timeline"].append({"at": time.time(), "who": who, "text": mask(text)})
def tms_for(c):
    key = KEYS.get(c["id"]) or os.getenv("TMS_API_KEY")
    return TMS(key) if key else UnavailableTMS()

def create(ndr, key, *, identity_collision=False):
    lang, text = opening(ndr)
    ndr["customer"] = {"preferred_language": ndr["customer"].get("preferred_language")}  # drop name and phone
    c = {"id": str(uuid.uuid4()), "ndr": ndr, "lang": lang,
         "status": "human" if identity_collision else "open", "outcome": None,
         "pending": None, "created": time.time(), "last": time.time(), "reminded": False, "timeline": []}
    if identity_collision:
        text = "We cannot safely identify this shipment record. Your case is under human review."
        c["human_reason"] = "awb_identity_collision"
        event(c, "correction", text)
    else:
        event(c, "agent", text)
    suppression.register_conversation(c["id"], ndr["awb"])
    save(c)
    KEYS[c["id"]] = key
    return c, text

async def ingest(ndr, key):
    """Create at most one conversation per AWB for all ingestion paths."""
    ndr_id = ndr["ndr_id"]
    awb = ndr["awb"]
    if is_suppressed(awb):
        return None
    canonical = canonical_awb(awb)
    # Lock order is NDR de-duplication lock, then the shared canonical AWB
    # mutation lock. Customer paths acquire conversation lock, then AWB lock;
    # neither path acquires the earlier lock after the AWB lock.
    async with keyed_lock(INGEST_LOCKS, _LOCKS_GUARD, f"ndr:{ndr_id}"):
        async with awb_mutation_lock(canonical):
            if is_suppressed(awb):
                return None
            if is_ambiguous(canonical):
                raise SuppressionUnavailable("ambiguous AWB requires human review")
            conversations = everything()
            same_ndr = any(c["ndr"]["ndr_id"] == ndr_id for c in conversations)
            if same_ndr:
                return None
            matching_awbs = [c for c in conversations if canonical_awb(c["ndr"]["awb"]) == canonical]
            if not matching_awbs:
                return create(ndr, key)
            if any(c["ndr"]["awb"] == awb for c in matching_awbs):
                return None
            # Keep the ambiguous AWB blocked even if persistence fails. The
            # transaction in Database.save records the collision and both
            # conversations; callers never receive the ordinary opening text.
            try:
                return create(ndr, key, identity_collision=True)
            except Exception:
                try:
                    suppression.mark_awb_ambiguous(
                        canonical,
                        [c["ndr"]["awb"] for c in matching_awbs] + [awb],
                        [value for c in matching_awbs for value in (c["id"], c["ndr"]["ndr_id"])]
                        + [ndr_id],
                    )
                except Exception as marker_error:
                    # With both durable stores unavailable only this process can
                    # remain fail-closed. A replacement host may lose that fact.
                    global GLOBAL_AUTOMATION_BLOCK
                    GLOBAL_AUTOMATION_BLOCK = True
                    try:
                        suppression.fail_closed_global()
                    except Exception as lockout_error:
                        log.critical(
                            "AWB global lockout persistence failed error=%s",
                            type(lockout_error).__name__,
                        )
                    log.critical(
                        "AWB collision protection unavailable error=%s",
                        type(marker_error).__name__,
                    )
                raise

async def customer(i, text):
    try:
        return await _customer(i, text)
    except SuppressionUnavailable:
        # An already active lockout rejects traffic; those rejections are not
        # new STOP failures and must not manufacture additional recovery cases.
        try:
            if db.stop_recovery_required():
                raise
        except SuppressionUnavailable:
            raise
        except Exception:
            # If the primary state cannot be read, do not invent a case here.
            # The failed primary check already blocks this request.
            raise
        # The primary DB is the independent free lockout if both sidecar and
        # marker writes fail. If this write also fails, restart safety is impossible.
        try:
            affected = None
            try:
                affected = db.load(i)
            except Exception:
                pass
            if affected is not None:
                db.mark_stop_recovery_required(
                    conversation_id=i,
                    awb=affected.get("ndr", {}).get("awb"),
                )
            else:
                # No primary conversation can be associated with this storage
                # failure. Keep a global unidentified case rather than trusting
                # the caller-supplied identifier.
                db.mark_stop_recovery_required()
        except Exception as error:
            log.critical("STOP recovery lockout could not be persisted error=%s", type(error).__name__)
        raise


async def _customer(i, text):
    async with keyed_lock(LOCKS, _LOCKS_GUARD, i):
        is_stop = has(text, STOP)
        if not is_stop and db.stop_recovery_required():
            raise SuppressionUnavailable("STOP cases require authorized recovery")
        if not is_stop and suppression.conversation_is_suppressed(i):
            return []
        if is_stop:
            # Conversation-to-AWB mapping lives in the separate store, so a
            # primary-DB outage does not prevent recording the opt-out first.
            awb = suppression.record_conversation_stop(i)
            if awb:
                LOCAL_STOP_BLOCKS.add(canonical_awb(awb))
            c = db.load(i)
            if c is None:
                raise HTTPException(404)
            # Also persist the authoritative primary-record AWB in case a
            # legacy mapping was absent or stale in the sidecar.
            suppression.record(c["ndr"]["awb"])
        else:
            c = load(i)
        awb = c["ndr"]["awb"]
        async with awb_mutation_lock(awb):
            if db.stop_recovery_required():
                raise SuppressionUnavailable("STOP cases require authorized recovery")
            # A request may have waited behind STOP after its initial check.
            if is_stop:
                LOCAL_STOP_BLOCKS.add(canonical_awb(awb))
                if is_ambiguous(awb):
                    c.update(status="opted_out", local_contact_suppressed=True,
                             tms_opt_out_sync="unverified", human_reason="awb_identity_collision")
                    event(c, "customer", text)
                    event(c, "agent", say("stopped_local", c["lang"]))
                    save(c)
                    return [say("stopped_local", c["lang"])]
            elif is_ambiguous(awb):
                c.update(status="human", outcome=None, human_reason="awb_identity_collision")
                save(c)
                return [say("human", c["lang"])]
            elif is_suppressed(awb) or c["status"] == "opted_out" or db.is_awb_opted_out(awb):
                return []
            event(c, "customer", text); c["last"] = time.time()
            if GLOBAL_AUTOMATION_BLOCK and is_stop:
                c.update(status="opted_out", local_contact_suppressed=True)
                event(c, "agent", say("stopped_local", c["lang"]))
                save(c)
                return [say("stopped_local", c["lang"])]
            durable_tms = DurableTMS(tms_for(c), c)
            try: out = await handle(c, text, durable_tms)
            except TMSError as error:
                if c["status"] == "opted_out":
                    c["tms_opt_out_sync"] = "failed"
                    c["tms_opt_out_reason"] = error.reason
                    out = [say("stopped_local", c["lang"])]
                else:
                    c["status"] = "human"
                    c["tms_write_sync"] = "failed"
                    c["tms_write_action"] = (c.get("pending") or {}).get("action")
                    c["tms_write_reason"] = error.reason
                    c["human_reason"] = "tms_write_failed"
                    out = [say("human", c["lang"])]
                event(c, "system", "TMS operation did not complete")
            if c["status"] in ("resolved", "opted_out", "closed"): c.setdefault("ended", time.time())
            for m in out: event(c, "agent", m)
            durable_tms.persist_result(c)
            return out


@asynccontextmanager
async def awb_mutation_lock(awb):
    """Serialize an AWB's mutations in this process; multi-worker deployments need a shared lock."""
    async with keyed_lock(AWB_LOCKS, _AWB_LOCKS_GUARD, canonical_awb(awb)):
        yield


@asynccontextmanager
async def keyed_lock(registry, guard, key):
    with guard:
        entry = registry.get(key)
        if entry is None:
            entry = [asyncio.Lock(), 0]
            registry[key] = entry
        entry[1] += 1
    lock = entry[0]
    acquired = False
    try:
        await lock.acquire()
        acquired = True
        yield
    finally:
        if acquired:
            lock.release()
        with guard:
            entry[1] -= 1
            if entry[1] == 0 and registry.get(key) is entry:
                del registry[key]

async def reminders(now=None):
    wait = int(os.getenv("REMINDER_SECONDS", "3600"))
    now = time.time() if now is None else now
    for item in everything():
        awb = item["ndr"]["awb"]
        if item["status"] != "open" or is_suppressed(awb) or db.is_awb_opted_out(awb) or now - item["last"] <= wait: continue
        async with keyed_lock(LOCKS, _LOCKS_GUARD, item["id"]):
            c = load(item["id"])
            async with awb_mutation_lock(c["ndr"]["awb"]):
                if (is_ambiguous(awb) or is_suppressed(awb) or db.is_awb_opted_out(awb)
                        or c["status"] != "open" or now - c["last"] <= wait):
                    continue
                step = reminder_step(c)
                if step == "human":
                    c["human_reason"] = "no_customer_reply"
                    event(c, "system", "No reply: sent to ops")
                elif step == "reminder": event(c, "agent", say("when", c["lang"]))
                c["last"] = now; save(c)

async def reconcile_pending_operations():
    """Resolve intents left by a prior process using shipment reads only."""
    for operation in db.uncertain_operations():
        identifier = operation["conversation_id"]
        async with keyed_lock(LOCKS, _LOCKS_GUARD, identifier):
            current = db.operation_by_key(operation["idempotency_key"])
            if not current or current["status"] != "uncertain":
                continue
            c = load(identifier)
            action = operation["operation_type"]
            if action == "opt-out":
                body = {}
            else:
                pending = c.get("pending") or {}
                body = pending.get("body") if pending.get("action") == action else None

            key = KEYS.get(identifier) or os.getenv("TMS_API_KEY")
            if not key or body is None:
                result = WriteResult(VerificationStatus.UNVERIFIED, "reconciliation_inputs_unavailable")
            else:
                try:
                    result = await TMS(key).verify_write(c["ndr"], action, body)
                except TMSError:
                    result = WriteResult(VerificationStatus.UNVERIFIED, "reconciliation_readback_unavailable")

            if action == "opt-out":
                c["status"] = "opted_out"
                c["tms_opt_out_sync"] = result.verification.value
                c["tms_opt_out_reason"] = result.reason
            elif result.verified:
                c.update(
                    status="resolved", outcome=action, pending=None,
                    tms_write_sync=result.verification.value, tms_write_action=action,
                    tms_write_reason=result.reason, human_reason=None,
                )
            else:
                c.update(
                    status="human", tms_write_sync=result.verification.value,
                    tms_write_action=action, tms_write_reason=result.reason,
                    human_reason=(
                        "tms_operation_attribution_unverified"
                        if result.verification is VerificationStatus.STATE_MATCHED
                        else "tms_write_unverified"
                    ),
                )
            event(c, "system", "Pending TMS operation reconciled by shipment readback")
            db.finish_operation(
                operation["operation_id"],
                "verified" if result.verified
                else "unverified" if result.verification is VerificationStatus.STATE_MATCHED
                else "uncertain",
                result.reason,
                c,
            )

async def background():
    while True:
        try:
            await reconcile_pending_operations()
            await reminders()
            key = os.getenv("TMS_API_KEY")
            if key and os.getenv("POLL") == "1":   # webhook drops events, so poll as well
                seen = {c["ndr"]["ndr_id"] for c in everything()}
                opted = {canonical_awb(c["ndr"]["awb"]) for c in everything() if c["status"] == "opted_out"}
                new = 0
                async for n in TMS(key).open_ndrs():
                    if n["ndr_id"] not in seen and canonical_awb(n["awb"]) not in opted:
                        if await ingest(n, key):
                            seen.add(n["ndr_id"]); new += 1
                        if new >= int(os.getenv("POLL_BATCH", "20")): break
        except Exception as e: log.warning("background: %s", type(e).__name__)
        await asyncio.sleep(60)

@asynccontextmanager
async def life(app):
    logging.getLogger("uvicorn.access").addFilter(_access_log_redactor)
    try:
        suppression.ensure_separate(db.path)
        db.initialize()
        if db.stop_recovery_required():
            raise SuppressionUnavailable("STOP cases require authorized recovery")
        suppression.initialize()
        # Reading the durable sidecar marker set at startup makes any surviving
        # ambiguity block visible before background processing starts.
        _startup_ambiguities = suppression.ambiguous_awbs()
        if _startup_ambiguities:
            log.warning("startup unresolved_awb_ambiguities count=%d", len(_startup_ambiguities))
        # Backfill mappings for legacy conversations without retaining their
        # message bodies in the independent STOP store.
        for conversation in db.everything():
            suppression.register_conversation(
                conversation["id"], conversation["ndr"]["awb"]
            )
            if (
                conversation.get("status") == "opted_out"
                or suppression.conversation_is_suppressed(conversation["id"])
            ):
                suppression.record(conversation["ndr"]["awb"])
    except BaseException:
        try:
            suppression.close()
        except Exception as error:
            log.error("startup cleanup resource=suppression error=%s", type(error).__name__)
        try:
            db.close()
        except Exception as error:
            log.error("startup cleanup resource=database error=%s", type(error).__name__)
        log.error("application startup failed")
        raise
    task = asyncio.create_task(background())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        try:
            suppression.close()
        except Exception as error:
            log.error("shutdown cleanup resource=suppression error=%s", type(error).__name__)
        finally:
            db.close()

app = FastAPI(lifespan=life)

@app.get("/health/live")
def live(): return {"status": "ok"}

@app.get("/health/ready")
def ready():
    try:
        primary_clear = not db.stop_recovery_required()
    except Exception:
        primary_clear = False
    if GLOBAL_AUTOMATION_BLOCK or not primary_clear or not db.check() or not suppression.check():
        return JSONResponse(status_code=503, content={"status": "not_ready"})
    return {"status": "ready"}

@app.exception_handler(DatabaseUnavailable)
async def database_error(request: Request, exc: DatabaseUnavailable):
    return JSONResponse(status_code=503, content={"detail": "Service temporarily unavailable"})

@app.exception_handler(SuppressionUnavailable)
async def suppression_error(request: Request, exc: SuppressionUnavailable):
    return JSONResponse(status_code=503, content={"detail": "Service temporarily unavailable"})

class EvalConversationRequest(BaseModel):
    awb: str = Field(min_length=1)
    tms_api_key: SecretStr

class EvalMessageRequest(BaseModel):
    text: str = Field(min_length=1, max_length=500)

class CustomerMessageRequest(BaseModel):
    text: str = Field(min_length=1, max_length=500)

@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    # Pydantic errors may include submitted input. Do not echo request values,
    # which can contain a caller's TMS API key or customer text.
    return JSONResponse(status_code=422, content={"detail": "Invalid request body"})

def hooks(supplied: str | None = Header(default=None, alias="X-Eval-Hook-Secret")):
    if os.getenv("EVAL_HOOKS") != "1": raise HTTPException(404)
    expected = os.getenv("EVAL_HOOK_SECRET")
    if not expected or len(expected) < 32: raise HTTPException(404)
    if not supplied or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(401, "Unauthorized")

def upstream_http_error(error):
    if error.status in (401, 403):
        return HTTPException(502, "TMS authentication failed")
    return HTTPException(503, "TMS request failed")

@app.post("/api/eval/conversations")
async def start(body: EvalConversationRequest, _: None = Depends(hooks)):
    key = body.tms_api_key.get_secret_value()
    if not key.strip() or not body.awb.strip(): raise HTTPException(422, "Invalid request body")
    if is_suppressed(body.awb.strip()): raise HTTPException(409, "Shipment is opted out")
    try:
        ndr = await TMS(key).ndr(body.awb)
    except TMSError as error:
        raise upstream_http_error(error) from None
    if not ndr: raise HTTPException(404, "NDR not found")
    created = await ingest(ndr, key)
    if created:
        c, text = created
        return {"conversation_id": c["id"], "messages": [{"text": text}]}

    # Match webhook/poll ingestion protections. Returning the existing ID makes
    # authorized retries idempotent without starting a second customer thread.
    existing = next(
        (c for c in everything() if canonical_awb(c["ndr"]["awb"]) == canonical_awb(ndr["awb"]) or c["ndr"]["ndr_id"] == ndr["ndr_id"]),
        None,
    )
    if existing and existing["status"] == "opted_out":
        raise HTTPException(409, "Shipment is opted out")
    if existing:
        return {"conversation_id": existing["id"], "messages": []}
    raise HTTPException(409, "Conversation already exists")

@app.post("/api/eval/conversations/{i}/messages")
async def message(i: str, body: EvalMessageRequest, _: None = Depends(hooks)):
    if not body.text.strip(): raise HTTPException(422, "Invalid request body")
    return {"messages": [{"text": t} for t in await customer(i, body.text)]}

def webhook_enabled():
    # Verified provider material does not define webhook authentication.
    # Keep ingestion disabled unless an operator has secured it upstream.
    if os.getenv("WEBHOOK_ENABLED") != "1": raise HTTPException(404)

@app.post("/webhook")
async def webhook(body: dict):
    webhook_enabled()
    key = os.getenv("TMS_API_KEY"); awb = (body.get("data") or body).get("awb")
    if key and awb:
        if is_suppressed(awb):
            return {"ok": True}
        try:
            ndr = await TMS(key).ndr(awb)   # never trust the webhook body itself
        except TMSError as error:
            raise upstream_http_error(error) from None
        if ndr: await ingest(ndr, key)
    return {"ok": True}

@app.get("/api/chat/{i}")
def view(i: str):
    # Migration corrections are projected into the chat without being sent as
    # outbound messages. The customer sees the pending-review status on opening chat.
    return {"timeline": [e for e in load(i)["timeline"] if e["who"] != "system"]}
@app.post("/api/chat/{i}")
async def send(i: str, body: CustomerMessageRequest):
    await customer(i, body.text)
    return view(i)

def ops(r: Request):
    token = os.getenv("OPS_TOKEN")
    if not token or len(token) < 32:
        raise HTTPException(503, "Operations access is disabled until OPS_TOKEN is configured with at least 32 characters")
    supplied = r.headers.get("x-ops-token", "")
    if not hmac.compare_digest(supplied, token):
        raise HTTPException(401)

@app.get("/api/ops")
def listing(r: Request):
    ops(r); cs = everything()
    done = [c for c in cs if c["outcome"]]
    contacted = len(cs); rescued = [c for c in done if c["outcome"] != "rto"]
    return {"metrics": {"contacted": contacted, "resolved": len(done),
              "rescued_pct": round(100 * len(rescued) / contacted, 1) if cs else 0,
              "avg_minutes": round(sum(c["ended"] - c["created"] for c in done) / len(done) / 60, 1) if done else 0},
            "items": [{"id": c["id"], "awb": c["ndr"]["awb"], "brand": c["ndr"].get("brand"), "reason": c["ndr"]["reason_code"],
                       "status": "opted_out" if is_suppressed(c["ndr"]["awb"]) or db.is_awb_opted_out(c["ndr"]["awb"]) else c["status"],
                       "outcome": c["outcome"]} for c in cs]}
@app.get("/api/ops/{i}")
def detail(i: str, r: Request): ops(r); return load(i)
@app.post("/api/ops/{i}")
async def takeover(i: str, body: dict, r: Request):
    ops(r)
    async with keyed_lock(LOCKS, _LOCKS_GUARD, i):
        c = load(i)
        awb = c["ndr"]["awb"]
        if c["status"] == "opted_out" or canonical_awb(awb) in LOCAL_STOP_BLOCKS or db.is_awb_opted_out(awb):
            raise HTTPException(409, "Customer opted out")
        c.update(status="human", human_reason="operator_takeover")
        if body.get("text"): event(c, "agent", body["text"])
        save(c); return c

PAGES = os.path.dirname(__file__)
@app.get("/", response_class=HTMLResponse)
def console(): return open(f"{PAGES}/console.html", encoding="utf-8").read()
@app.get("/chat/{i}", response_class=HTMLResponse)
def chat(i: str): return open(f"{PAGES}/chat.html", encoding="utf-8").read()
