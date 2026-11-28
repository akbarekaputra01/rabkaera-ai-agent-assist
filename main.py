import asyncio
from contextlib import asynccontextmanager
import email as email_lib
from email.header import decode_header
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime
import hashlib
import hmac
import html as html_lib
import imaplib
import json
import logging
import os
import re
import smtplib
import threading
import time
from typing import Optional

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel

import rag_engine

load_dotenv()

logger = logging.getLogger("rabkaera.omnichannel")


@asynccontextmanager
async def _lifespan(app_instance: FastAPI):
    task = None
    if os.getenv("EMAIL_ADDRESS", "").strip() and os.getenv("EMAIL_APP_PASSWORD", "").strip():
        task = asyncio.create_task(_email_poll_loop())
        logger.info("Email IMAP poller started for %s", os.getenv("EMAIL_ADDRESS"))
    try:
        yield
    finally:
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


app = FastAPI(title="Rabkaera AI - Agent Assist", lifespan=_lifespan)

# Open CORS so the Chrome Extension and local web clients can connect seamlessly
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Multi-Tenant: API Key -> tenant_id map
# ---------------------------------------------------------------------------

TENANTS_FILE = "tenants.json"
_TENANT_MAP: dict[str, str] = {}

if os.path.exists(TENANTS_FILE):
    with open(TENANTS_FILE, "r", encoding="utf-8") as _f:
        _TENANT_MAP = json.load(_f)

# Fallback: load from .env (format TENANT_KEY_<name>=<api_key>:<tenant_id>)
# Example: TENANT_KEY_DEMO=rabkaera-demo-key-2024:klien_demo
for _k, _v in os.environ.items():
    if _k.startswith("TENANT_KEY_") and ":" in _v:
        _api_key, _tid = _v.split(":", 1)
        _TENANT_MAP.setdefault(_api_key.strip(), _tid.strip())


def get_tenant_id(request: Request) -> str:
    """Resolve tenant from X-API-Key header or api_key query param. Defaults to 'default'."""
    api_key = request.headers.get("X-API-Key", "").strip()
    if not api_key:
        api_key = request.query_params.get("api_key", "").strip()
    if not api_key:
        return "default"
    return _TENANT_MAP.get(api_key, "default")


# ---------------------------------------------------------------------------
# Pydantic Models
# ---------------------------------------------------------------------------

class HistoryMessage(BaseModel):
    role: str  # "user" (customer) or "assistant" (admin)
    text: str


class ChatRequest(BaseModel):
    chat: str
    history: list[HistoryMessage] = []


class ManualTextRequest(BaseModel):
    title: str
    content: str


class OmnichannelWebhookRequest(BaseModel):
    channel: Optional[str] = None
    customer_name: Optional[str] = None
    message: Optional[str] = None
    content: Optional[str] = None
    history: Optional[list[HistoryMessage]] = []


# ---------------------------------------------------------------------------
# Routes — Starter / Pro Core API
# ---------------------------------------------------------------------------

@app.get("/")
def serve_ui():
    return FileResponse("index.html")


@app.post("/api/suggest")
def suggest_reply(req: ChatRequest, request: Request):
    if not req.chat.strip():
        raise HTTPException(status_code=400, detail="Customer chat message cannot be empty.")
    tenant_id = get_tenant_id(request)
    try:
        history_dicts = [m.model_dump() for m in req.history]
        return rag_engine.generate_suggestion(
            req.chat.strip(),
            history=history_dicts,
            tenant_id=tenant_id,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/suggest-stream")
def suggest_reply_stream(req: ChatRequest, request: Request):
    if not req.chat.strip():
        raise HTTPException(status_code=400, detail="Customer chat message cannot be empty.")
    tenant_id = get_tenant_id(request)
    history_dicts = [m.model_dump() for m in req.history]
    return StreamingResponse(
        rag_engine.generate_suggestion_stream(
            req.chat.strip(),
            history=history_dicts,
            tenant_id=tenant_id,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/upload")
async def upload_files(request: Request, files: list[UploadFile] = File(...)):
    if not files:
        raise HTTPException(status_code=400, detail="No files uploaded.")
    tenant_id = get_tenant_id(request)
    succeeded = []
    failed = []

    for file in files:
        try:
            file_bytes = await file.read()
            text = rag_engine.extract_text_from_file(file.filename, file_bytes)
            chunks_count = rag_engine.add_document(file.filename, text, file_bytes=file_bytes, tenant_id=tenant_id)
            succeeded.append(f"'{file.filename}' ({chunks_count} chunks)")
        except Exception as e:
            failed.append(f"'{file.filename}': {str(e)}")

    if not succeeded and failed:
        raise HTTPException(status_code=400, detail="All files failed to process: " + "; ".join(failed))

    msg = f"Successfully processed {len(succeeded)} file(s): {', '.join(succeeded)}."
    if failed:
        msg += f" {len(failed)} file(s) failed: {', '.join(failed)}."

    return {"message": msg}


@app.post("/api/add-text")
def add_manual_text(req: ManualTextRequest, request: Request):
    if not req.title.strip() or not req.content.strip():
        raise HTTPException(status_code=400, detail="Title and document content are required.")
    tenant_id = get_tenant_id(request)
    try:
        chunks_count = rag_engine.add_document(req.title.strip(), req.content.strip(), tenant_id=tenant_id)
        return {"message": f"Successfully saved '{req.title.strip()}' ({chunks_count} chunks)."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/documents")
def get_documents(request: Request):
    tenant_id = get_tenant_id(request)
    return {"documents": rag_engine.list_documents(tenant_id=tenant_id)}


@app.delete("/api/documents/{source_name:path}")
def remove_document(source_name: str, request: Request):
    tenant_id = get_tenant_id(request)
    rag_engine.delete_document(source_name, tenant_id=tenant_id)
    return {"message": f"Document '{source_name}' deleted."}


# ---------------------------------------------------------------------------
# Routes — Enterprise: Tenant Info
# ---------------------------------------------------------------------------

@app.get("/api/v1/tenant/info")
def tenant_info(request: Request):
    tenant_id = get_tenant_id(request)
    col = rag_engine.get_collection(tenant_id)
    if tenant_id == "default":
        collection_name = "knowledge_base"
    else:
        collection_name = f"kb_{tenant_id}"
    return {
        "tenant_id": tenant_id,
        "collection_name": collection_name,
        "storage_dir": rag_engine.get_storage_dir(tenant_id),
        "document_count": col.count(),
    }


# ---------------------------------------------------------------------------
# Routes — Enterprise: Generic Omnichannel Webhook
# ---------------------------------------------------------------------------

@app.post("/api/v1/omnichannel/webhook")
async def omnichannel_webhook(request: Request):
    tenant_id = get_tenant_id(request)

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Request body must be valid JSON.")

    content = (body.get("message") or body.get("content") or "").strip()
    customer_name = body.get("customer_name", "Customer")
    channel = body.get("channel", "generic")
    history_raw = body.get("history", [])

    if not content:
        raise HTTPException(status_code=400, detail="Field 'message' or 'content' cannot be empty.")

    history_dicts = []
    for h in (history_raw or []):
        if isinstance(h, dict) and h.get("text"):
            history_dicts.append({"role": h.get("role", "user"), "text": h["text"]})

    try:
        result = rag_engine.generate_suggestion(
            content,
            history=history_dicts,
            tenant_id=tenant_id,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    return {
        "whisper_note": {
            "opsi_1": result.get("opsi_1", ""),
            "opsi_2": result.get("opsi_2", ""),
        },
        "catatan_admin": result.get("catatan_admin", ""),
        "pii_masked": result.get("pii_masked", 0),
        "tenant_id": tenant_id,
        "referensi": result.get("referensi", []),
        "model": result.get("model", "-"),
        "channel": channel,
        "customer_name": customer_name,
    }


# ---------------------------------------------------------------------------
# OpenWA Config & Live Conversation Store
# ---------------------------------------------------------------------------

OPENWA_BASE_URL = os.getenv("OPENWA_BASE_URL", "http://127.0.0.1:2785").rstrip("/")
OPENWA_API_KEY = os.getenv("OPENWA_API_KEY", "").strip()
OPENWA_SESSION_ID = os.getenv("OPENWA_SESSION_ID", "rabkaera-demo").strip()
OPENWA_WEBHOOK_SECRET = os.getenv("OPENWA_WEBHOOK_SECRET", "").strip()

OPENWA_STORE_PATH = "./storage/openwa_conversations.json"
_openwa_lock = threading.Lock()


def _load_openwa_store() -> dict[str, dict]:
    if not os.path.exists(OPENWA_STORE_PATH):
        return {}
    try:
        with open(OPENWA_STORE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_openwa_store(store: dict[str, dict]) -> None:
    os.makedirs(os.path.dirname(OPENWA_STORE_PATH), exist_ok=True)
    tmp_path = f"{OPENWA_STORE_PATH}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, OPENWA_STORE_PATH)


_openwa_conversations: dict[str, dict] = _load_openwa_store()
_openwa_contact_cache: dict[str, tuple[str, str, float]] = {}


def _clean_display_name(raw: str) -> str:
    return " ".join((raw or "").split()).strip()


def _extract_jid_digits(jid: str) -> str:
    return (jid or "").split("@")[0].split(":")[0].strip()


async def _resolve_openwa_contact(chat_id: str, session_id: str) -> tuple[str, str]:
    """Resolve WhatsApp contact name and real phone number (especially for @lid JIDs) via OpenWA /chats."""
    lid_or_digits = _extract_jid_digits(chat_id)
    cache_key = f"{session_id}::{chat_id}"
    now = time.time()
    cached = _openwa_contact_cache.get(cache_key)
    if cached and (now - cached[2]) < 300:
        return cached[0], cached[1]

    base_url = os.getenv("OPENWA_BASE_URL", OPENWA_BASE_URL).rstrip("/")
    api_key = os.getenv("OPENWA_API_KEY", OPENWA_API_KEY).strip()
    sid = (session_id or os.getenv("OPENWA_SESSION_ID", OPENWA_SESSION_ID)).strip()
    if not api_key or not sid:
        return "", ""

    try:
        async with httpx.AsyncClient(timeout=4) as hc:
            resp = await hc.get(
                f"{base_url}/api/sessions/{sid}/chats",
                headers={"X-API-Key": api_key},
            )
        if resp.status_code != 200:
            return "", ""
        chats = resp.json()
        if not isinstance(chats, list):
            return "", ""

        matched_name, matched_phone = "", ""
        for ch in chats:
            if not isinstance(ch, dict):
                continue
            cid = (ch.get("id") or "").strip()
            if not cid:
                continue
            cname = _clean_display_name(ch.get("name") or ch.get("pushName") or "")
            cphone = _extract_jid_digits(ch.get("phone") or "")
            if not cphone and not cid.endswith("@lid"):
                cphone = _extract_jid_digits(cid)
            if cname == _extract_jid_digits(cid):
                cname = ""
            _openwa_contact_cache[f"{sid}::{cid}"] = (cname, cphone, now)
            if cid == chat_id or _extract_jid_digits(cid) == lid_or_digits:
                matched_name, matched_phone = cname, cphone

        if not matched_name and not matched_phone:
            _openwa_contact_cache[cache_key] = ("", "", now)
        return matched_name, matched_phone
    except Exception:
        return "", ""


def _verify_openwa_signature(raw_body: bytes, signature_header: str, secret: str) -> bool:
    """Verify HMAC-SHA256 signature from OpenWA X-OpenWA-Signature header."""
    if not secret:
        return True
    if not signature_header:
        return False
    received = signature_header.strip()
    if received.lower().startswith("sha256="):
        received = received[7:].strip()
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, received.lower())


def _extract_openwa_text(payload: dict) -> str:
    """Defensively extract message text across OpenWA / Baileys payload variants."""
    for key in ("body", "text", "content", "caption"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    msg_obj = payload.get("message")
    if isinstance(msg_obj, dict):
        if isinstance(msg_obj.get("conversation"), str) and msg_obj["conversation"].strip():
            return msg_obj["conversation"].strip()
        ext = msg_obj.get("extendedTextMessage")
        if isinstance(ext, dict) and isinstance(ext.get("text"), str) and ext["text"].strip():
            return ext["text"].strip()
        for media_key in ("imageMessage", "videoMessage", "documentMessage"):
            media = msg_obj.get(media_key)
            if isinstance(media, dict) and isinstance(media.get("caption"), str) and media["caption"].strip():
                return media["caption"].strip()
    return ""


# ---------------------------------------------------------------------------
# Routes — Enterprise: Omnichannel Live UI
# ---------------------------------------------------------------------------

@app.get("/crm-demo")
def serve_crm_demo():
    return FileResponse("crm_demo.html")


# ---------------------------------------------------------------------------
# Routes — Enterprise: OpenWA Real-Time WhatsApp Gateway
# ---------------------------------------------------------------------------

class OpenWASendRequest(BaseModel):
    chat_id: str
    text: str
    session_id: Optional[str] = None


@app.post("/api/v1/openwa/webhook")
async def openwa_webhook(request: Request):
    raw_body = await request.body()

    secret = os.getenv("OPENWA_WEBHOOK_SECRET", OPENWA_WEBHOOK_SECRET).strip()
    sig_header = request.headers.get("X-OpenWA-Signature", "")
    if not _verify_openwa_signature(raw_body, sig_header, secret):
        logger.warning("Invalid OpenWA webhook signature.")
        raise HTTPException(status_code=401, detail="Invalid OpenWA webhook signature.")

    try:
        body = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Webhook payload must be valid JSON.")

    if not isinstance(body, dict):
        logger.warning("OpenWA webhook payload is not a JSON object: %s", type(body).__name__)
        return {"status": "ignored", "reason": "Payload is not a JSON object."}

    event = (body.get("event") or request.headers.get("X-OpenWA-Event") or "").strip()
    if event and event != "message.received":
        return {"status": "ignored", "event": event, "reason": "Event is not message.received."}

    payload = body.get("payload")
    if not isinstance(payload, dict):
        payload = body.get("data") if isinstance(body.get("data"), dict) else body

    if not isinstance(payload, dict):
        logger.warning("Unexpected OpenWA webhook payload. Top-level keys: %s", list(body.keys())[:10])
        return {"status": "ignored", "reason": "Unrecognized payload structure."}

    if payload.get("fromMe") is True:
        return {"status": "ignored", "reason": "Outgoing message (fromMe) ignored."}

    chat_id = (payload.get("chatId") or payload.get("from") or payload.get("remoteJid") or "").strip()
    from_jid = (payload.get("from") or "").strip()
    if not chat_id:
        logger.warning(
            "OpenWA webhook missing chatId/from. event=%s, payload_keys=%s",
            event or "-",
            list(payload.keys())[:12],
        )
        return {"status": "ignored", "reason": "chatId not found."}

    if "status@broadcast" in chat_id or "status@broadcast" in from_jid:
        return {"status": "ignored", "reason": "Status broadcast ignored."}

    text = _extract_openwa_text(payload)
    if not text:
        logger.info(
            "OpenWA message without text ignored. chat_id=%s, type=%s, keys=%s",
            chat_id,
            payload.get("type", "-"),
            list(payload.keys())[:12],
        )
        return {"status": "ignored", "reason": "Message without text ignored."}

    tenant_id = get_tenant_id(request)
    session_id = (
        body.get("sessionId")
        or body.get("session_id")
        or payload.get("sessionId")
        or os.getenv("OPENWA_SESSION_ID", OPENWA_SESSION_ID)
    ).strip()

    msg_id = str(payload.get("id") or f"ow_{int(time.time() * 1000)}")
    raw_digits = _extract_jid_digits(chat_id)
    pn_candidate = _extract_jid_digits(
        str(payload.get("senderPn") or payload.get("phone") or "")
    )
    phone = pn_candidate or ("" if chat_id.endswith("@lid") else raw_digits)
    sender_obj = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
    contact_obj = payload.get("contact") if isinstance(payload.get("contact"), dict) else {}
    customer_name = _clean_display_name(
        payload.get("pushName")
        or payload.get("notifyName")
        or payload.get("senderName")
        or payload.get("chatName")
        or sender_obj.get("name")
        or sender_obj.get("pushname")
        or contact_obj.get("name")
        or ""
    )
    if customer_name == raw_digits:
        customer_name = ""

    if chat_id.endswith("@lid") or not phone or not customer_name:
        resolved_name, resolved_phone = await _resolve_openwa_contact(chat_id, session_id)
        if not phone and resolved_phone:
            phone = resolved_phone
        if not customer_name and resolved_name:
            customer_name = resolved_name

    if not phone:
        phone = raw_digits
    if not customer_name:
        customer_name = phone

    ts_raw = payload.get("timestamp") or body.get("timestamp") or time.time()
    try:
        ts_num = float(ts_raw)
        ts_ms = int(ts_num * 1000) if ts_num < 1e12 else int(ts_num)
    except Exception:
        ts_ms = int(time.time() * 1000)

    conv_key = f"{tenant_id}::{chat_id}"

    # Check duplicate deliveries & load prior multi-turn history
    with _openwa_lock:
        conv = _openwa_conversations.get(conv_key)
        if conv:
            existing_msg = next((m for m in conv.get("messages", []) if m.get("id") == msg_id), None)
            if existing_msg:
                return {
                    "status": "duplicate",
                    "tenant_id": tenant_id,
                    "chat_id": chat_id,
                    "message_id": msg_id,
                }
            history_dicts = [
                {"role": "assistant" if m.get("role") == "admin" else "user", "text": m["text"]}
                for m in conv.get("messages", [])
                if m.get("role") in ("customer", "admin") and m.get("text")
            ]
        else:
            history_dicts = []

    try:
        result = rag_engine.generate_suggestion(
            text,
            history=history_dicts,
            tenant_id=tenant_id,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    whisper_item = {
        "id": f"{msg_id}_w",
        "type": "whisper",
        "opsi_1": result.get("opsi_1", ""),
        "opsi_2": result.get("opsi_2", ""),
        "catatan_admin": result.get("catatan_admin", ""),
        "referensi": result.get("referensi", []),
        "pii_masked": result.get("pii_masked", 0),
        "model": result.get("model", "-"),
        "timestamp": int(time.time() * 1000),
    }
    customer_item = {
        "id": msg_id,
        "role": "customer",
        "text": text,
        "timestamp": ts_ms,
    }

    with _openwa_lock:
        conv = _openwa_conversations.get(conv_key)
        if not conv:
            conv = {
                "chat_id": chat_id,
                "tenant_id": tenant_id,
                "session_id": session_id,
                "channel": "wa",
                "customer_name": customer_name,
                "phone": phone,
                "updated_at": ts_ms,
                "last_message": text,
                "messages": [],
            }
            _openwa_conversations[conv_key] = conv
        else:
            conv["session_id"] = session_id or conv.get("session_id") or OPENWA_SESSION_ID
            raw_digits = _extract_jid_digits(chat_id)
            if phone and phone != raw_digits:
                conv["phone"] = phone
            if customer_name and customer_name not in (phone, raw_digits):
                conv["customer_name"] = customer_name
            conv["updated_at"] = max(conv.get("updated_at", 0), ts_ms)
            conv["last_message"] = text

        conv["messages"].append(customer_item)
        conv["messages"].append(whisper_item)
        _save_openwa_store(_openwa_conversations)

    return {
        "status": "processed",
        "tenant_id": tenant_id,
        "chat_id": chat_id,
        "session_id": session_id,
        "customer_name": customer_name,
        "whisper_note": {
            "opsi_1": whisper_item["opsi_1"],
            "opsi_2": whisper_item["opsi_2"],
        },
        "catatan_admin": whisper_item["catatan_admin"],
        "pii_masked": whisper_item["pii_masked"],
        "referensi": whisper_item["referensi"],
        "model": whisper_item["model"],
    }


@app.get("/api/v1/openwa/conversations")
async def list_openwa_conversations(request: Request):
    tenant_id = get_tenant_id(request)
    with _openwa_lock:
        targets = [
            (k, c.get("chat_id", ""), c.get("session_id") or OPENWA_SESSION_ID)
            for k, c in _openwa_conversations.items()
            if c.get("tenant_id") == tenant_id
            and (
                (c.get("chat_id", "").endswith("@lid") and c.get("phone") == _extract_jid_digits(c.get("chat_id", "")))
                or not c.get("customer_name")
                or c.get("customer_name") == c.get("phone")
            )
        ]

    if targets:
        updates: dict[str, tuple[str, str]] = {}
        for conv_key, cid, sid in targets:
            r_name, r_phone = await _resolve_openwa_contact(cid, sid)
            if r_name or r_phone:
                updates[conv_key] = (r_name, r_phone)
        if updates:
            with _openwa_lock:
                changed = False
                for conv_key, (r_name, r_phone) in updates.items():
                    conv = _openwa_conversations.get(conv_key)
                    if not conv:
                        continue
                    raw_digits = _extract_jid_digits(conv.get("chat_id", ""))
                    if r_phone and (not conv.get("phone") or conv.get("phone") == raw_digits):
                        conv["phone"] = r_phone
                        changed = True
                    if r_name and (not conv.get("customer_name") or conv.get("customer_name") in (raw_digits, conv.get("phone"))):
                        conv["customer_name"] = r_name
                        changed = True
                    elif r_phone and conv.get("customer_name") == raw_digits:
                        conv["customer_name"] = r_phone
                        changed = True
                if changed:
                    _save_openwa_store(_openwa_conversations)

    with _openwa_lock:
        convs = [
            c for c in _openwa_conversations.values()
            if c.get("tenant_id") == tenant_id
        ]
    convs.sort(key=lambda x: x.get("updated_at", 0), reverse=True)
    return {
        "tenant_id": tenant_id,
        "conversations": convs,
    }


@app.post("/api/v1/openwa/send")
async def send_openwa_reply(req: OpenWASendRequest, request: Request):
    chat_id = req.chat_id.strip()
    text = req.text.strip()
    if not chat_id or not text:
        raise HTTPException(status_code=400, detail="chat_id and text are required.")

    tenant_id = get_tenant_id(request)
    base_url = os.getenv("OPENWA_BASE_URL", OPENWA_BASE_URL).rstrip("/")
    api_key = os.getenv("OPENWA_API_KEY", OPENWA_API_KEY).strip()
    default_session = os.getenv("OPENWA_SESSION_ID", OPENWA_SESSION_ID).strip()

    if not api_key:
        raise HTTPException(status_code=400, detail="OPENWA_API_KEY is not set in .env.")

    conv_key = f"{tenant_id}::{chat_id}"
    with _openwa_lock:
        conv = _openwa_conversations.get(conv_key)
        conv_session = conv.get("session_id") if conv else None

    session_id = (req.session_id or conv_session or default_session).strip()
    if not session_id:
        raise HTTPException(status_code=400, detail="OPENWA_SESSION_ID is not set.")

    url = f"{base_url}/api/sessions/{session_id}/messages/send-text"
    headers = {"X-API-Key": api_key, "Content-Type": "application/json"}
    payload = {"chatId": chat_id, "text": text}

    try:
        async with httpx.AsyncClient(timeout=15) as hc:
            resp = await hc.post(url, json=payload, headers=headers)
        if resp.status_code not in (200, 201):
            raise HTTPException(
                status_code=502,
                detail=f"OpenWA failed to send message ({resp.status_code}): {resp.text[:300]}",
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to connect to OpenWA at {base_url}: {e}")

    ts_ms = int(time.time() * 1000)
    admin_item = {
        "id": f"adm_{ts_ms}",
        "role": "admin",
        "text": text,
        "timestamp": ts_ms,
    }

    with _openwa_lock:
        conv = _openwa_conversations.get(conv_key)
        if not conv:
            phone = chat_id.split("@")[0]
            conv = {
                "chat_id": chat_id,
                "tenant_id": tenant_id,
                "session_id": session_id,
                "channel": "wa",
                "customer_name": phone,
                "phone": phone,
                "updated_at": ts_ms,
                "last_message": text,
                "messages": [],
            }
            _openwa_conversations[conv_key] = conv
        else:
            conv["updated_at"] = ts_ms
            conv["last_message"] = text
        conv["messages"].append(admin_item)
        _save_openwa_store(_openwa_conversations)

    return {
        "status": "sent",
        "tenant_id": tenant_id,
        "chat_id": chat_id,
        "session_id": session_id,
        "message": admin_item,
    }


# ---------------------------------------------------------------------------
# Instagram Messaging API Config & Live Conversation Store
# ---------------------------------------------------------------------------

IG_ACCESS_TOKEN = os.getenv("IG_ACCESS_TOKEN", "").strip()
IG_VERIFY_TOKEN = os.getenv("IG_VERIFY_TOKEN", "rabkaera-ig-verify").strip()
IG_APP_SECRET = os.getenv("IG_APP_SECRET", "").strip()
IG_ACCOUNT_ID = os.getenv("IG_ACCOUNT_ID", "").strip()

IG_STORE_PATH = "./storage/instagram_conversations.json"
_ig_lock = threading.Lock()


def _load_ig_store() -> dict[str, dict]:
    if not os.path.exists(IG_STORE_PATH):
        return {}
    try:
        with open(IG_STORE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_ig_store(store: dict[str, dict]) -> None:
    os.makedirs(os.path.dirname(IG_STORE_PATH), exist_ok=True)
    tmp_path = f"{IG_STORE_PATH}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, IG_STORE_PATH)


_ig_conversations: dict[str, dict] = _load_ig_store()


def _verify_meta_signature(raw_body: bytes, signature_header: str, app_secret: str) -> bool:
    """Verify HMAC-SHA256 signature from Meta X-Hub-Signature-256 header."""
    if not app_secret:
        return True
    if not signature_header:
        return False
    received = signature_header.strip()
    if received.lower().startswith("sha256="):
        received = received[7:].strip()
    expected = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, received.lower())


async def _fetch_ig_sender_name(sender_id: str, token: str) -> str:
    """Best-effort lookup for Instagram sender name/username (falls back to short IGSID)."""
    fallback = f"IG-{sender_id[-6:]}" if len(sender_id) > 6 else f"IG-{sender_id}"
    if not token:
        return fallback
    host = "graph.instagram.com" if token.startswith("IGA") else "graph.facebook.com"
    url = f"https://{host}/v21.0/{sender_id}"
    try:
        async with httpx.AsyncClient(timeout=5) as hc:
            resp = await hc.get(url, params={"fields": "name,username", "access_token": token})
            if resp.status_code == 200:
                info = resp.json()
                username = info.get("username")
                name = info.get("name")
                if username and name:
                    return f"{name} (@{username})"
                return name or (f"@{username}" if username else fallback)
    except Exception:
        pass
    return fallback


class InstagramSendRequest(BaseModel):
    chat_id: str
    text: str
    ig_account_id: Optional[str] = None


@app.get("/api/v1/instagram/webhook")
def instagram_webhook_verify(request: Request):
    mode = request.query_params.get("hub.mode", "")
    token = request.query_params.get("hub.verify_token", "")
    challenge = request.query_params.get("hub.challenge", "")
    expected_token = os.getenv("IG_VERIFY_TOKEN", IG_VERIFY_TOKEN).strip()

    if mode == "subscribe" and token == expected_token:
        return PlainTextResponse(content=challenge, status_code=200)
    raise HTTPException(status_code=403, detail="Instagram verify token mismatch.")


@app.post("/api/v1/instagram/webhook")
async def instagram_webhook_receive(request: Request):
    raw_body = await request.body()

    app_secret = os.getenv("IG_APP_SECRET", IG_APP_SECRET).strip()
    sig_header = request.headers.get("X-Hub-Signature-256", "")
    if not _verify_meta_signature(raw_body, sig_header, app_secret):
        logger.warning("Invalid Instagram webhook signature.")
        raise HTTPException(status_code=401, detail="Invalid Instagram webhook signature.")

    try:
        body = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Webhook payload must be valid JSON.")

    if not isinstance(body, dict):
        return {"status": "ignored", "reason": "Payload is not a JSON object."}

    if body.get("object") != "instagram" and body.get("field") != "messages":
        logger.warning("Unrecognized Instagram webhook object: keys=%s", list(body.keys())[:10])
        return {"status": "ignored", "reason": f"Object is not instagram ({body.get('object')})."}

    tenant_id = get_tenant_id(request)
    ig_token = os.getenv("IG_ACCESS_TOKEN", IG_ACCESS_TOKEN).strip()
    processed = 0

    # Collect messaging events from entry[].messaging[], entry[].changes[], or top-level value
    events_to_process: list[tuple[str, dict]] = []

    if body.get("field") == "messages" and isinstance(body.get("value"), dict):
        events_to_process.append(("", body["value"]))

    for entry in body.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        entry_id = str(entry.get("id") or "").strip()
        for ev in entry.get("messaging") or []:
            if isinstance(ev, dict):
                events_to_process.append((entry_id, ev))
        for ch in entry.get("changes") or []:
            if isinstance(ch, dict) and ch.get("field") == "messages" and isinstance(ch.get("value"), dict):
                events_to_process.append((entry_id, ch["value"]))

    if not events_to_process:
        logger.warning("Instagram webhook had no message events: %s", json.dumps(body)[:400])

    for entry_id, event in events_to_process:
        msg_obj = event.get("message")
        if not isinstance(msg_obj, dict):
            continue
        if msg_obj.get("is_echo") is True:
            continue

        text = (msg_obj.get("text") or "").strip()
        if not text:
            logger.info("IG DM without text ignored. mid=%s", msg_obj.get("mid", "-"))
            continue

        sender_id = str((event.get("sender") or {}).get("id") or "").strip()
        recipient_id = str((event.get("recipient") or {}).get("id") or entry_id).strip()
        if not sender_id:
            continue

        msg_id = str(msg_obj.get("mid") or f"ig_{int(time.time() * 1000)}")
        ts_raw = event.get("timestamp") or time.time()
        try:
            ts_num = float(ts_raw)
            ts_ms = int(ts_num * 1000) if ts_num < 1e12 else int(ts_num)
        except Exception:
            ts_ms = int(time.time() * 1000)

        # Meta Dashboard "Test" button reuses static mid "random_mid" and a 2018 timestamp;
        # assign a unique ID and current timestamp so repeated Test clicks appear as new messages.
        if msg_id == "random_mid" or sender_id == "12334":
            now_ms = int(time.time() * 1000)
            msg_id = f"ig_test_{now_ms}"
            ts_ms = now_ms

        conv_key = f"{tenant_id}::{sender_id}"
        with _ig_lock:
            conv = _ig_conversations.get(conv_key)
            if conv:
                if any(m.get("id") == msg_id for m in conv.get("messages", [])):
                    continue
                existing_name = conv.get("customer_name")
                history_dicts = [
                    {"role": "assistant" if m.get("role") == "admin" else "user", "text": m["text"]}
                    for m in conv.get("messages", [])
                    if m.get("role") in ("customer", "admin") and m.get("text")
                ]
            else:
                existing_name = None
                history_dicts = []

        customer_name = existing_name or await _fetch_ig_sender_name(sender_id, ig_token)

        try:
            result = rag_engine.generate_suggestion(
                text,
                history=history_dicts,
                tenant_id=tenant_id,
            )
        except Exception as e:
            logger.error("RAG error for IG DM %s: %s", sender_id, e)
            raise HTTPException(status_code=500, detail=str(e))

        customer_item = {
            "id": msg_id,
            "role": "customer",
            "text": text,
            "timestamp": ts_ms,
        }
        whisper_item = {
            "id": f"{msg_id}_w",
            "type": "whisper",
            "opsi_1": result.get("opsi_1", ""),
            "opsi_2": result.get("opsi_2", ""),
            "catatan_admin": result.get("catatan_admin", ""),
            "referensi": result.get("referensi", []),
            "pii_masked": result.get("pii_masked", 0),
            "model": result.get("model", "-"),
            "timestamp": int(time.time() * 1000),
        }

        with _ig_lock:
            conv = _ig_conversations.get(conv_key)
            if not conv:
                conv = {
                    "chat_id": sender_id,
                    "tenant_id": tenant_id,
                    "ig_account_id": recipient_id,
                    "channel": "ig",
                    "customer_name": customer_name,
                    "updated_at": ts_ms,
                    "last_message": text,
                    "messages": [],
                }
                _ig_conversations[conv_key] = conv
            else:
                if recipient_id:
                    conv["ig_account_id"] = recipient_id
                if customer_name and not customer_name.startswith("IG-"):
                    conv["customer_name"] = customer_name
                conv["updated_at"] = max(conv.get("updated_at", 0), ts_ms)
                conv["last_message"] = text

            conv["messages"].append(customer_item)
            conv["messages"].append(whisper_item)
            _save_ig_store(_ig_conversations)
        processed += 1

    return {"status": "ok", "processed": processed}


@app.get("/api/v1/instagram/conversations")
def list_instagram_conversations(request: Request):
    tenant_id = get_tenant_id(request)
    with _ig_lock:
        convs = [
            c for c in _ig_conversations.values()
            if c.get("tenant_id") == tenant_id
        ]
    convs.sort(key=lambda x: x.get("updated_at", 0), reverse=True)
    return {
        "tenant_id": tenant_id,
        "conversations": convs,
    }


@app.post("/api/v1/instagram/send")
async def send_instagram_reply(req: InstagramSendRequest, request: Request):
    chat_id = req.chat_id.strip()
    text = req.text.strip()
    if not chat_id or not text:
        raise HTTPException(status_code=400, detail="chat_id and text are required.")

    tenant_id = get_tenant_id(request)
    ig_token = os.getenv("IG_ACCESS_TOKEN", IG_ACCESS_TOKEN).strip()
    if not ig_token:
        raise HTTPException(status_code=400, detail="IG_ACCESS_TOKEN is not set in .env.")

    conv_key = f"{tenant_id}::{chat_id}"
    with _ig_lock:
        conv = _ig_conversations.get(conv_key)
        conv_ig_id = conv.get("ig_account_id") if conv else None

    target_id = (
        req.ig_account_id
        or conv_ig_id
        or os.getenv("IG_ACCOUNT_ID", IG_ACCOUNT_ID).strip()
        or "me"
    )
    host = "graph.instagram.com" if ig_token.startswith("IGA") else "graph.facebook.com"
    url = f"https://{host}/v21.0/{target_id}/messages"
    headers = {
        "Authorization": f"Bearer {ig_token}",
        "Content-Type": "application/json",
    }
    payload = {
        "recipient": {"id": chat_id},
        "message": {"text": text},
    }

    try:
        async with httpx.AsyncClient(timeout=15) as hc:
            resp = await hc.post(url, json=payload, headers=headers)
        if resp.status_code not in (200, 201):
            raise HTTPException(
                status_code=502,
                detail=f"Instagram API failed to send message ({resp.status_code}): {resp.text[:300]}",
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to contact Instagram Graph API: {e}")

    ts_ms = int(time.time() * 1000)
    admin_item = {
        "id": f"ig_adm_{ts_ms}",
        "role": "admin",
        "text": text,
        "timestamp": ts_ms,
    }

    with _ig_lock:
        conv = _ig_conversations.get(conv_key)
        if not conv:
            conv = {
                "chat_id": chat_id,
                "tenant_id": tenant_id,
                "ig_account_id": target_id,
                "channel": "ig",
                "customer_name": f"IG-{chat_id[-6:]}",
                "updated_at": ts_ms,
                "last_message": text,
                "messages": [],
            }
            _ig_conversations[conv_key] = conv
        else:
            conv["updated_at"] = ts_ms
            conv["last_message"] = text
        conv["messages"].append(admin_item)
        _save_ig_store(_ig_conversations)

    return {
        "status": "sent",
        "tenant_id": tenant_id,
        "chat_id": chat_id,
        "message": admin_item,
    }


# ---------------------------------------------------------------------------
# Email Integration (IMAP Inbound + SMTP Reply) & Live Conversation Store
# ---------------------------------------------------------------------------

EMAIL_ADDRESS = os.getenv("EMAIL_ADDRESS", "").strip()
EMAIL_APP_PASSWORD = os.getenv("EMAIL_APP_PASSWORD", "").strip()
EMAIL_IMAP_HOST = os.getenv("EMAIL_IMAP_HOST", "imap.gmail.com").strip()
EMAIL_IMAP_PORT = int(os.getenv("EMAIL_IMAP_PORT", "993"))
EMAIL_SMTP_HOST = os.getenv("EMAIL_SMTP_HOST", "smtp.gmail.com").strip()
EMAIL_SMTP_PORT = int(os.getenv("EMAIL_SMTP_PORT", "465"))
EMAIL_POLL_INTERVAL = int(os.getenv("EMAIL_POLL_INTERVAL", "15"))

EMAIL_STORE_PATH = "./storage/email_conversations.json"
_email_lock = threading.Lock()
_EMAIL_BOOT_TS = time.time()


def _load_email_store() -> dict[str, dict]:
    if not os.path.exists(EMAIL_STORE_PATH):
        return {}
    try:
        with open(EMAIL_STORE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_email_store(store: dict[str, dict]) -> None:
    os.makedirs(os.path.dirname(EMAIL_STORE_PATH), exist_ok=True)
    tmp_path = f"{EMAIL_STORE_PATH}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, EMAIL_STORE_PATH)


_email_conversations: dict[str, dict] = _load_email_store()


def _decode_mime_str(value: str | None) -> str:
    if not value:
        return ""
    parts = []
    for chunk, charset in decode_header(value):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return "".join(parts).strip()


def _extract_email_body(msg: EmailMessage | email_lib.message.Message) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            cdisp = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in cdisp:
                continue
            ctype = (part.get_content_type() or "").lower()
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if ctype == "text/plain":
                plain_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if (msg.get_content_type() or "").lower() == "text/html":
                html_parts.append(decoded)
            else:
                plain_parts.append(decoded)

    raw_text = "\n".join(plain_parts).strip()
    if not raw_text and html_parts:
        stripped = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", "\n".join(html_parts), flags=re.S | re.I)
        stripped = re.sub(r"<br\s*/?>", "\n", stripped, flags=re.I)
        stripped = re.sub(r"</p>|</div>|</li>", "\n", stripped, flags=re.I)
        stripped = re.sub(r"<[^>]+>", " ", stripped)
        raw_text = html_lib.unescape(stripped)

    # Strip quoted reply chains (> ... or "On ... wrote:")
    clean_lines: list[str] = []
    for line in raw_text.splitlines():
        s = line.strip()
        if re.match(r"^(On .+ wrote:|Pada .+ menulis:|-----Original Message-----)$", s, re.I):
            break
        if s.startswith(">"):
            continue
        clean_lines.append(line.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(clean_lines)).strip()


def _is_automated_sender(sender_email: str, headers_msg) -> bool:
    low = sender_email.lower()
    if any(tok in low for tok in ("noreply", "no-reply", "mailer-daemon", "postmaster", "bounce")):
        return True
    if headers_msg.get("Auto-Submitted", "").lower() not in ("", "no"):
        return True
    if headers_msg.get("List-Unsubscribe"):
        return True
    if headers_msg.get("Precedence", "").lower() in ("bulk", "list", "junk"):
        return True
    return False


_SUBJ_PREFIX_RE = re.compile(r"^(?:\s*(?:re|fwd|fw|bls|aw|sv)\s*:\s*)+", re.I)


def _display_email_subject(subject: str) -> str:
    cleaned = _SUBJ_PREFIX_RE.sub("", (subject or "").strip()).strip()
    return cleaned or "(No Subject)"


def _normalize_email_subject(subject: str) -> str:
    base = _display_email_subject(subject).lower()
    return re.sub(r"\s+", " ", base).strip()


def _find_or_build_email_thread(
    tenant_id: str,
    sender_email: str,
    subject: str,
    in_reply_to: str = "",
    references: str = "",
) -> tuple[str, str]:
    """Match an existing thread via In-Reply-To/References or build a key per (sender + subject)."""
    ref_ids = set(re.findall(r"<[^>]+>", f"{in_reply_to} {references}"))
    if ref_ids:
        with _email_lock:
            for k, conv in _email_conversations.items():
                if conv.get("tenant_id") != tenant_id:
                    continue
                conv_sender = (conv.get("reply_to") or conv.get("chat_id", "").split("::")[0]).lower()
                if conv_sender != sender_email:
                    continue
                msg_ids = {m.get("id") for m in conv.get("messages", []) if m.get("id")}
                if ref_ids & msg_ids:
                    return k, conv["chat_id"]

    norm_subj = _normalize_email_subject(subject)
    subj_hash = hashlib.sha1(norm_subj.encode("utf-8")).hexdigest()[:8]
    chat_id = f"{sender_email}::{subj_hash}"
    return f"{tenant_id}::{chat_id}", chat_id


def _poll_email_inbox_sync(tenant_id: str = "default", ignore_boot_cutoff: bool = False) -> int:
    """Fetch recent UNSEEN emails via IMAP, generate Whisper AI drafts, and store per thread/subject."""
    addr = os.getenv("EMAIL_ADDRESS", EMAIL_ADDRESS).strip()
    pw = os.getenv("EMAIL_APP_PASSWORD", EMAIL_APP_PASSWORD).replace(" ", "").strip()
    imap_host = os.getenv("EMAIL_IMAP_HOST", EMAIL_IMAP_HOST).strip()
    imap_port = int(os.getenv("EMAIL_IMAP_PORT", str(EMAIL_IMAP_PORT)))

    if not addr or not pw:
        return 0

    processed = 0
    since_str = time.strftime("%d-%b-%Y", time.gmtime(time.time() - 86400))

    with imaplib.IMAP4_SSL(imap_host, imap_port, timeout=15) as imap:
        imap.login(addr, pw)
        imap.select("INBOX")
        status, data = imap.search(None, f"(UNSEEN SINCE {since_str})")
        if status != "OK" or not data or not data[0]:
            return 0

        msg_nums = data[0].split()[-5:]  # process at most 5 newest unread messages per cycle
        for num in msg_nums:
            # Fetch with BODY.PEEK[] first so skipped messages stay unread, then mark \Seen once processed
            res, msg_data = imap.fetch(num, "(BODY.PEEK[])")
            if res != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                continue

            raw_bytes = msg_data[0][1]
            parsed = email_lib.message_from_bytes(raw_bytes)

            from_raw = _decode_mime_str(parsed.get("From"))
            sender_name_part, sender_email = parseaddr(from_raw)
            sender_email = sender_email.strip().lower()
            if not sender_email or sender_email == addr.lower():
                continue
            if _is_automated_sender(sender_email, parsed):
                continue

            # Ignore older unread emails dated before server startup
            ts_ms = int(time.time() * 1000)
            date_hdr = parsed.get("Date")
            if date_hdr:
                try:
                    dt = parsedate_to_datetime(date_hdr)
                    msg_ts = dt.timestamp()
                    ts_ms = int(msg_ts * 1000)
                    if not ignore_boot_cutoff and msg_ts < (_EMAIL_BOOT_TS - 180):
                        continue
                except Exception:
                    pass

            msg_id = (_decode_mime_str(parsed.get("Message-ID")) or f"em_{num.decode()}_{ts_ms}").strip()
            subject = _decode_mime_str(parsed.get("Subject")) or "(No Subject)"
            in_reply_to = _decode_mime_str(parsed.get("In-Reply-To"))
            references = _decode_mime_str(parsed.get("References"))
            body_text = _extract_email_body(parsed)
            if not body_text:
                continue

            conv_key, chat_id = _find_or_build_email_thread(
                tenant_id, sender_email, subject, in_reply_to, references
            )
            with _email_lock:
                conv = _email_conversations.get(conv_key)
                if conv:
                    if any(m.get("id") == msg_id for m in conv.get("messages", [])):
                        imap.store(num, "+FLAGS", "\\Seen")
                        continue
                    history_dicts = [
                        {"role": "assistant" if m.get("role") == "admin" else "user", "text": m["text"]}
                        for m in conv.get("messages", [])
                        if m.get("role") in ("customer", "admin") and m.get("text")
                    ]
                else:
                    history_dicts = []

            clean_subj = _display_email_subject(subject)
            rag_input = f"Subject: {clean_subj}\n\n{body_text}"
            try:
                result = rag_engine.generate_suggestion(
                    rag_input,
                    history=history_dicts,
                    tenant_id=tenant_id,
                )
            except Exception as e:
                logger.error("RAG error for Email from %s: %s", sender_email, e)
                continue

            customer_display = (
                f"{sender_name_part} ({sender_email})" if sender_name_part and sender_name_part.lower() != sender_email else sender_email
            )
            customer_item = {
                "id": msg_id,
                "role": "customer",
                "text": f"[{subject}]\n{body_text}",
                "timestamp": ts_ms,
            }
            whisper_item = {
                "id": f"{msg_id}_w",
                "type": "whisper",
                "opsi_1": result.get("opsi_1", ""),
                "opsi_2": result.get("opsi_2", ""),
                "catatan_admin": result.get("catatan_admin", ""),
                "referensi": result.get("referensi", []),
                "pii_masked": result.get("pii_masked", 0),
                "model": result.get("model", "-"),
                "timestamp": int(time.time() * 1000),
            }

            with _email_lock:
                conv = _email_conversations.get(conv_key)
                if not conv:
                    conv = {
                        "chat_id": chat_id,
                        "reply_to": sender_email,
                        "tenant_id": tenant_id,
                        "channel": "email",
                        "customer_name": customer_display,
                        "subject": clean_subj,
                        "last_message_id": msg_id,
                        "updated_at": ts_ms,
                        "last_message": body_text,
                        "messages": [],
                    }
                    _email_conversations[conv_key] = conv
                else:
                    conv["reply_to"] = sender_email
                    conv["last_message_id"] = msg_id
                    if sender_name_part:
                        conv["customer_name"] = customer_display
                    conv["updated_at"] = max(conv.get("updated_at", 0), ts_ms)
                    conv["last_message"] = body_text

                conv["messages"].append(customer_item)
                conv["messages"].append(whisper_item)
                _save_email_store(_email_conversations)

            imap.store(num, "+FLAGS", "\\Seen")
            processed += 1

    return processed


async def _email_poll_loop():
    while True:
        try:
            await asyncio.to_thread(_poll_email_inbox_sync, "default", False)
        except Exception as e:
            logger.warning("Email IMAP poll error: %s", e)
        interval = max(5, int(os.getenv("EMAIL_POLL_INTERVAL", str(EMAIL_POLL_INTERVAL))))
        await asyncio.sleep(interval)


def _send_smtp_sync(to_email: str, subject: str, body: str, in_reply_to: str | None = None) -> None:
    addr = os.getenv("EMAIL_ADDRESS", EMAIL_ADDRESS).strip()
    pw = os.getenv("EMAIL_APP_PASSWORD", EMAIL_APP_PASSWORD).replace(" ", "").strip()
    smtp_host = os.getenv("EMAIL_SMTP_HOST", EMAIL_SMTP_HOST).strip()
    smtp_port = int(os.getenv("EMAIL_SMTP_PORT", str(EMAIL_SMTP_PORT)))

    if not addr or not pw:
        raise ValueError("EMAIL_ADDRESS or EMAIL_APP_PASSWORD is not set in .env.")

    reply_subject = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    msg = EmailMessage()
    msg["From"] = addr
    msg["To"] = to_email
    msg["Subject"] = reply_subject
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)

    with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=15) as smtp:
        smtp.login(addr, pw)
        smtp.send_message(msg)


class EmailSendRequest(BaseModel):
    chat_id: str
    text: str
    subject: Optional[str] = None
    in_reply_to: Optional[str] = None


@app.get("/api/v1/email/conversations")
def list_email_conversations(request: Request):
    tenant_id = get_tenant_id(request)
    with _email_lock:
        convs = [
            c for c in _email_conversations.values()
            if c.get("tenant_id") == tenant_id
        ]
    convs.sort(key=lambda x: x.get("updated_at", 0), reverse=True)
    return {
        "tenant_id": tenant_id,
        "conversations": convs,
    }


@app.post("/api/v1/email/poll")
async def trigger_email_poll(request: Request):
    tenant_id = get_tenant_id(request)
    try:
        count = await asyncio.to_thread(_poll_email_inbox_sync, tenant_id, True)
        return {"status": "ok", "processed": count, "tenant_id": tenant_id}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"IMAP check failed: {e}")


@app.post("/api/v1/email/send")
async def send_email_reply(req: EmailSendRequest, request: Request):
    chat_id = req.chat_id.strip().lower()
    text = req.text.strip()
    if not chat_id or not text:
        raise HTTPException(status_code=400, detail="chat_id and text are required.")

    tenant_id = get_tenant_id(request)
    conv_key = f"{tenant_id}::{chat_id}"
    with _email_lock:
        conv = _email_conversations.get(conv_key)
        conv_subject = conv.get("subject") if conv else None
        conv_reply_id = conv.get("last_message_id") if conv else None
        conv_to = conv.get("reply_to") if conv else None

    to_email = (conv_to or (chat_id.split("::")[0] if "::" in chat_id else chat_id)).strip().lower()
    subject = (req.subject or conv_subject or "Reply from Rabkaera").strip()
    in_reply_to = req.in_reply_to or conv_reply_id

    try:
        await asyncio.to_thread(_send_smtp_sync, to_email, subject, text, in_reply_to)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to send email via SMTP: {e}")

    ts_ms = int(time.time() * 1000)
    admin_item = {
        "id": f"em_adm_{ts_ms}",
        "role": "admin",
        "text": text,
        "timestamp": ts_ms,
    }

    with _email_lock:
        conv = _email_conversations.get(conv_key)
        if not conv:
            conv = {
                "chat_id": chat_id,
                "reply_to": to_email,
                "tenant_id": tenant_id,
                "channel": "email",
                "customer_name": to_email,
                "subject": subject,
                "last_message_id": in_reply_to or "",
                "updated_at": ts_ms,
                "last_message": text,
                "messages": [],
            }
            _email_conversations[conv_key] = conv
        else:
            conv["updated_at"] = ts_ms
            conv["last_message"] = text
        conv["messages"].append(admin_item)
        _save_email_store(_email_conversations)

    return {
        "status": "sent",
        "tenant_id": tenant_id,
        "chat_id": chat_id,
        "to_email": to_email,
        "subject": subject,
        "message": admin_item,
    }
