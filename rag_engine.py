import io
import json
import os
import re
import shutil
import time
import uuid
import chromadb
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel
from pypdf import PdfReader

load_dotenv()

API_KEY = os.getenv("GEMINI_API_KEY")
if not API_KEY:
    raise ValueError("GEMINI_API_KEY is not set in .env")

client = genai.Client(
    api_key=API_KEY,
    http_options=types.HttpOptions(api_version="v1beta")
)

chroma_client = chromadb.PersistentClient(path="./db_klien")

# Default collection (backward-compatible with Starter & Pro tiers)
_default_collection = chroma_client.get_or_create_collection(name="knowledge_base")


def get_collection(tenant_id: str = "default"):
    """Return the ChromaDB collection for the given tenant."""
    if tenant_id == "default":
        return _default_collection
    return chroma_client.get_or_create_collection(name=f"kb_{tenant_id}")


def get_storage_dir(tenant_id: str = "default") -> str:
    """Return the physical document storage directory for the given tenant."""
    if tenant_id == "default":
        return "./storage/dokumen"
    return f"./storage/dokumen/{tenant_id}"


# Ensure default storage directory exists
os.makedirs("./storage/dokumen", exist_ok=True)


# Structured output schema so Gemini always returns pure JSON without extra prose or markdown
class ReplySchema(BaseModel):
    opsi_1: str
    opsi_2: str
    catatan_admin: str


# Model priority list — Flash/Lite only (Pro has 0 quota on Free Tier)
MODEL_PRIORITAS = [
    "gemini-2.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.1-flash-lite",
    "gemini-3.1-flash-lite-preview",
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash",
    "gemini-flash-latest",
    "gemini-3-flash-preview",
    "gemini-3.5-flash",
    "gemini-3.6-flash",
    "gemini-3.7-flash",
    "gemini-3.8-flash",
]


def parse_limit_error(e: Exception) -> dict:
    """Analyze whether an error is HTTP 429 and distinguish RPM vs RPD limits."""
    msg = str(e)
    is_429 = "429" in msg or "RESOURCE_EXHAUSTED" in msg
    if not is_429:
        return {"is_limit": False, "is_daily": False, "message": msg}

    lower = msg.lower()
    limits = []

    is_rpd = "requests per day" in lower or "requests_per_day" in lower
    is_tpd = "tokens per day" in lower or ("per day" in lower and "token" in lower)
    is_rpm = "requests per minute" in lower or "requests_per_minute" in lower
    is_tpm = "tokens per minute" in lower or ("per minute" in lower and "token" in lower)

    if is_rpd:
        limits.append("RPD (Requests Per Day)")
    if is_tpd:
        limits.append("TPD (Tokens Per Day)")
    if is_rpm:
        limits.append("RPM (Requests Per Minute)")
    if is_tpm:
        limits.append("TPM (Tokens Per Minute)")

    retry_match = re.search(r"retry in\s+([0-9a-zA-Z\.]+)", msg, re.IGNORECASE)
    retry_str = f" (Please retry in {retry_match.group(1)})" if retry_match else ""

    limit_desc = ", ".join(limits) if limits else "Rate Limit (429)"
    is_daily = bool(is_rpd or is_tpd or "per day" in lower)

    if is_daily:
        user_msg = f"Daily quota exhausted: {limit_desc}{retry_str}. Your free daily quota for this model is exhausted. Wait for reset tomorrow or enable billing in Google AI Studio."
    else:
        user_msg = f"Rate limit reached: {limit_desc}{retry_str}. This model hit its per-minute limit. Please wait 30-60 seconds and try again."

    return {
        "is_limit": True,
        "is_daily": is_daily,
        "limit_desc": limit_desc,
        "user_message": user_msg,
    }


def _is_server_overload(e: Exception) -> bool:
    """Return True on HTTP 503 server overload so the caller can retry with backoff."""
    return "503" in str(e)


def extract_json_payload(raw: str) -> dict:
    """Robustly extract JSON payload so no stray braces or intro text leak out."""
    if not raw:
        return {"opsi_1": "", "opsi_2": "", "catatan_admin": ""}
    raw = raw.strip()

    # 1. Try direct JSON parse
    try:
        return json.loads(raw)
    except Exception:
        pass

    # 2. Search for ```json { ... } ``` block
    match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1))
        except Exception:
            pass

    # 3. Extract from first '{' to last '}'
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end != -1 and end > start:
        candidate = raw[start:end + 1]
        try:
            return json.loads(candidate)
        except Exception:
            pass

    # 4. Field-by-field regex extraction fallback
    opsi_1_match = re.search(r'"opsi_1"\s*:\s*"((?:[^"\\]|\\.)*)"', raw, re.DOTALL)
    opsi_2_match = re.search(r'"opsi_2"\s*:\s*"((?:[^"\\]|\\.)*)"', raw, re.DOTALL)
    admin_match = re.search(r'"catatan_admin"\s*:\s*"((?:[^"\\]|\\.)*)"', raw, re.DOTALL)
    if opsi_1_match or opsi_2_match:
        try:
            o1 = json.loads(f'"{opsi_1_match.group(1)}"') if opsi_1_match else ""
        except Exception:
            o1 = opsi_1_match.group(1) if opsi_1_match else ""

        try:
            o2 = json.loads(f'"{opsi_2_match.group(1)}"') if opsi_2_match else ""
        except Exception:
            o2 = opsi_2_match.group(1) if opsi_2_match else ""

        try:
            ca = json.loads(f'"{admin_match.group(1)}"') if admin_match else ""
        except Exception:
            ca = admin_match.group(1) if admin_match else ""

        return {"opsi_1": o1, "opsi_2": o2, "catatan_admin": ca}

    # 5. Last resort: strip markdown fences and braces
    clean_text = re.sub(r"```.*?```", "", raw, flags=re.DOTALL)
    clean_text = clean_text.replace("{", "").replace("}", "").strip()
    return {"opsi_1": clean_text, "opsi_2": "-", "catatan_admin": ""}


def mask_pii(text: str) -> tuple[str, int]:
    """Mask email addresses, 16-digit IDs (NIK), and phone numbers before sending to the LLM."""
    count = 0

    patterns = [
        (r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "[EMAIL]"),
        (r"\b\d{16}\b", "[NIK]"),
        (r"(?<!\d)(?:\+62|62|0)8\d(?:[\-\s]?\d){6,11}(?!\d)", "[PHONE]"),
    ]

    masked = text
    for pattern, label in patterns:
        masked, n = re.subn(pattern, label, masked)
        count += n

    return masked, count


def get_embedding(text: str) -> list[float]:
    res = client.models.embed_content(
        model="gemini-embedding-001",
        contents=text
    )
    return res.embeddings[0].values


def get_embeddings_batch(texts: list[str], batch_size: int = 40) -> list[list[float]]:
    """Generate embeddings in batches for speed and API quota efficiency."""
    if not texts:
        return []
    all_embeddings = []
    for i in range(0, len(texts), batch_size):
        batch = texts[i : i + batch_size]
        res = client.models.embed_content(
            model="gemini-embedding-001",
            contents=batch
        )
        for emb in res.embeddings:
            all_embeddings.append(emb.values)
    return all_embeddings


def extract_text_from_file(filename: str, file_bytes: bytes) -> str:
    ext = os.path.splitext(filename)[1].lower()
    if ext == ".pdf":
        reader = PdfReader(io.BytesIO(file_bytes))
        pages = [page.extract_text() or "" for page in reader.pages]
        text = "\n".join(pages).strip()
        if not text:
            raise ValueError("PDF contains no extractable text (possibly scanned images).")
        return text
    elif ext in (".txt", ".md", ".csv"):
        return file_bytes.decode("utf-8", errors="ignore").strip()
    else:
        raise ValueError("Unsupported file format. Please upload PDF, TXT, MD, or CSV.")


def _split_long_block(block: str, max_len: int) -> list[str]:
    """Split blocks exceeding max_len by line, then by whitespace/character boundaries."""
    if len(block) <= max_len:
        return [block]

    units: list[str] = []
    for line in block.split("\n"):
        line = line.strip()
        if not line:
            continue
        if len(line) <= max_len:
            units.append(line)
        else:
            start = 0
            while start < len(line):
                end = start + max_len
                if end < len(line):
                    space_idx = line.rfind(" ", start, end)
                    if space_idx > start + max_len // 2:
                        end = space_idx
                part = line[start:end].strip()
                if part:
                    units.append(part)
                start = end
    return units


def chunk_text(text: str, chunk_size: int = 800, overlap: int = 150) -> list[str]:
    """Split documents along paragraph/line boundaries so tables and sentences stay intact."""
    cleaned = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not cleaned:
        return []
    if len(cleaned) <= chunk_size:
        return [cleaned]

    units: list[str] = []
    for para in cleaned.split("\n\n"):
        para = para.strip()
        if not para:
            continue
        units.extend(_split_long_block(para, chunk_size))

    chunks: list[str] = []
    current_units: list[str] = []
    current_len = 0

    for unit in units:
        sep_len = 2 if current_units else 0
        if current_units and current_len + sep_len + len(unit) > chunk_size:
            chunks.append("\n\n".join(current_units))

            overlap_units: list[str] = []
            overlap_len = 0
            for prev in reversed(current_units):
                add_len = len(prev) + (2 if overlap_units else 0)
                if overlap_len + add_len <= overlap:
                    overlap_units.insert(0, prev)
                    overlap_len += add_len
                else:
                    break

            current_units = overlap_units
            current_len = overlap_len
            sep_len = 2 if current_units else 0

        current_units.append(unit)
        current_len += sep_len + len(unit)

    if current_units:
        chunks.append("\n\n".join(current_units))

    return chunks


def sanitize_folder_name(name: str) -> str:
    """Strip unsafe filesystem characters from folder names."""
    base = os.path.splitext(name)[0]
    return re.sub(r'[\\/*?:"<>|]', "_", base).strip()


def add_document(source_name: str, text: str, file_bytes: bytes = None, tenant_id: str = "default") -> int:
    """Store document chunks in ChromaDB and save the raw file per tenant folder."""
    col = get_collection(tenant_id)
    storage_dir = get_storage_dir(tenant_id)
    os.makedirs(storage_dir, exist_ok=True)

    chunks = chunk_text(text)
    if not chunks:
        raise ValueError("Document is empty.")

    # Remove previous version with the same title/filename to prevent duplicates
    delete_document(source_name, tenant_id=tenant_id)

    # Save physical file in storage/dokumen/[tenant_id]/
    doc_folder = os.path.join(storage_dir, sanitize_folder_name(source_name))
    os.makedirs(doc_folder, exist_ok=True)
    if file_bytes:
        file_path = os.path.join(doc_folder, source_name)
        with open(file_path, "wb") as f:
            f.write(file_bytes)
    else:
        file_path = os.path.join(doc_folder, f"{source_name}.txt")
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(text)

    embeddings = get_embeddings_batch(chunks)
    ids = [f"{uuid.uuid4().hex}_{i}" for i in range(len(chunks))]
    metadatas = [{"source": source_name, "chunk_index": i} for i in range(len(chunks))]

    col.add(
        documents=chunks,
        embeddings=embeddings,
        ids=ids,
        metadatas=metadatas
    )
    return len(chunks)


def list_documents(tenant_id: str = "default") -> list[dict]:
    col = get_collection(tenant_id)
    if col.count() == 0:
        return []
    data = col.get(include=["metadatas"])
    counts: dict[str, int] = {}
    for meta in data.get("metadatas") or []:
        src = (meta or {}).get("source", "Untitled")
        counts[src] = counts.get(src, 0) + 1
    return [{"source": k, "chunks": v} for k, v in sorted(counts.items())]


def delete_document(source_name: str, tenant_id: str = "default") -> None:
    col = get_collection(tenant_id)
    storage_dir = get_storage_dir(tenant_id)
    if col.count() > 0:
        try:
            col.delete(where={"source": source_name})
        except Exception:
            pass

    doc_folder = os.path.join(storage_dir, sanitize_folder_name(source_name))
    if os.path.exists(doc_folder):
        shutil.rmtree(doc_folder, ignore_errors=True)


PROMPT_TEMPLATE = """
You are an AI Agent Assist co-pilot for Customer Service & Sales admins at Rabkaera (software house & AI/Web/Mobile solutions provider).
Your job is to draft 2 reply options based ONLY on the official Rabkaera REFERENCE DATA below.

REFERENCE DATA:
{konteks}

CONVERSATION HISTORY:
{history_block}

LATEST CUSTOMER MESSAGE:
"{chat}"

LANGUAGE, TONE & SAFETY RULES (STRICT):
1. LANGUAGE MATCHING: Automatically match the language of the LATEST CUSTOMER MESSAGE. If the customer writes in English, write opsi_1, opsi_2, and catatan_admin in English (accurately translating facts from the REFERENCE DATA even if the reference documents are in Indonesian). If the customer writes in Indonesian, reply in natural Indonesian.
2. opsi_1: Warm, polite, friendly, and natural like a human CS/Sales agent (avoid robotic templates).
3. opsi_2: Concise, clear, direct, and professional.
4. NATURAL GREETING FLOW:
   - If the customer message is purely a greeting (e.g. "hello", "hi", "halo", "pagi kak"), reply warmly and offer help with Rabkaera's AI, Website, or Mobile App services.
   - Check CONVERSATION HISTORY: if the Admin already greeted the customer earlier and the customer now asks a direct question without greeting again, DO NOT repeat "Hello"/"Halo" — jump straight into the answer. Only greet again if the customer greets first after a pause.
   - Avoid stiff call-center clichés.
5. NEVER assume prior conversation history that is not present in CONVERSATION HISTORY.
6. Use line breaks (\\n) for bullet lists or numbered steps so the reply reads cleanly on chat apps and email.
7. NEVER leak redaction tags such as [PHONE], [EMAIL], or [NIK] inside opsi_1 or opsi_2. Refer to redacted details generically if needed (e.g., "the contact number you provided").
8. Answer strictly from REFERENCE DATA. Never invent package prices, scope items, payment terms, or SLAs.
9. Format pricing tiers, payment milestones, or delivery timelines cleanly with line breaks (\\n).
10. RULES FOR "catatan_admin":
    - Leave empty ("") if the customer message is just a greeting or small talk.
    - Fill "catatan_admin" ONLY when the customer asks for specific product/pricing/policy details missing from REFERENCE DATA. If everything is covered, leave "".
11. Keep context continuity with CONVERSATION HISTORY.

Respond ONLY in valid JSON using this exact schema:
{{
  "opsi_1": "...",
  "opsi_2": "...",
  "catatan_admin": "..."
}}
"""


def _prepare_rag_context(
    chat_pelanggan: str,
    history: list[dict] | None = None,
    tenant_id: str = "default",
) -> dict:
    """Run PII masking, contextual retrieval query construction, and prompt formatting."""
    col = get_collection(tenant_id)

    total_pii = 0
    masked_chat, pii_chat = mask_pii(chat_pelanggan)
    total_pii += pii_chat

    masked_history: list[dict] = []
    for item in (history or [])[-10:]:
        role = item.get("role", "user")
        raw_text = (item.get("text") or "").strip()
        if not raw_text:
            continue
        m_text, p_count = mask_pii(raw_text)
        total_pii += p_count
        masked_history.append({"role": role, "text": m_text})

    # Contextual Retrieval: include up to 2 recent customer turns so vector search keeps topic focus
    recent_user_msgs = [m["text"] for m in masked_history if m["role"] == "user"][-2:]
    retrieval_query = "\n".join(recent_user_msgs + [masked_chat]) if recent_user_msgs else masked_chat

    query_emb = get_embedding(retrieval_query)
    n_results = min(5, col.count())

    hasil = col.query(
        query_embeddings=[query_emb],
        n_results=n_results
    )
    docs = hasil["documents"][0] if hasil["documents"] else []
    metas = hasil["metadatas"][0] if hasil["metadatas"] else []

    konteks = "\n---\n".join(docs)
    referensi = [
        {"source": (m or {}).get("source", "Document"), "snippet": d[:180] + ("..." if len(d) > 180 else "")}
        for d, m in zip(docs, metas)
    ]

    if masked_history:
        history_lines = [
            f"{'Customer' if m['role'] == 'user' else 'Admin'}: {m['text']}"
            for m in masked_history[-8:]
        ]
        history_block = "\n".join(history_lines)
    else:
        history_block = "(No prior conversation history.)"

    prompt = PROMPT_TEMPLATE.format(
        konteks=konteks,
        history_block=history_block,
        chat=masked_chat,
    )

    return {
        "prompt": prompt,
        "referensi": referensi,
        "pii_masked": total_pii,
    }


def generate_suggestion(
    chat_pelanggan: str,
    history: list[dict] | None = None,
    tenant_id: str = "default",
) -> dict:
    col = get_collection(tenant_id)
    if col.count() == 0:
        return {
            "opsi_1": "",
            "opsi_2": "",
            "catatan_admin": "Knowledge Base is empty. Please upload PDF/TXT files or add SOP text in the Knowledge Base tab first.",
            "referensi": [],
            "model": "-",
            "pii_masked": 0,
        }

    ctx = _prepare_rag_context(chat_pelanggan, history, tenant_id=tenant_id)
    prompt = ctx["prompt"]
    referensi = ctx["referensi"]
    pii_count = ctx["pii_masked"]

    last_error = None
    last_limit_info = None

    for nama_model in MODEL_PRIORITAS:
        for attempt in range(3):  # up to 3 retries per model on HTTP 503
            try:
                res = client.models.generate_content(
                    model=nama_model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        temperature=0.4,
                        response_mime_type="application/json",
                        response_schema=ReplySchema,
                        http_options=types.HttpOptions(timeout=15000),
                    )
                )
                raw = (res.text or "").strip()
                parsed = extract_json_payload(raw)

                return {
                    "opsi_1": parsed.get("opsi_1", ""),
                    "opsi_2": parsed.get("opsi_2", ""),
                    "catatan_admin": parsed.get("catatan_admin", ""),
                    "referensi": referensi,
                    "model": nama_model,
                    "pii_masked": pii_count,
                }
            except Exception as e:
                last_error = e
                limit_info = parse_limit_error(e)
                if limit_info["is_limit"]:
                    last_limit_info = limit_info
                    if limit_info["is_daily"]:
                        raise RuntimeError(limit_info["user_message"])
                    break  # RPM hit: try next fallback model

                if _is_server_overload(e) and attempt < 2:
                    time.sleep(2)
                    continue
                break

    if last_limit_info and last_limit_info["is_limit"]:
        raise RuntimeError(last_limit_info["user_message"])
    raise RuntimeError(f"All models failed to respond: {last_error}")


# ---------------------------------------------------------------------------
# STREAMING version — send tokens over Server-Sent Events
# ---------------------------------------------------------------------------


def generate_suggestion_stream(
    chat_pelanggan: str,
    history: list[dict] | None = None,
    tenant_id: str = "default",
):
    """
    Generator yielding SSE event strings.
    Event formats:
      data: {"type": "meta",  ...}        — initial metadata (model, references, pii)
      data: {"type": "token", "text": "…"} — streaming token
      data: {"type": "done",  "parsed": {…}} — final parsed payload
      data: {"type": "error", "message": "…"}
    """
    col = get_collection(tenant_id)
    if col.count() == 0:
        yield _sse({"type": "done", "parsed": {
            "opsi_1": "",
            "opsi_2": "",
            "catatan_admin": "Knowledge Base is empty. Please upload PDF/TXT files first.",
        }, "model": "-", "pii_masked": 0, "referensi": []})
        return

    try:
        ctx = _prepare_rag_context(chat_pelanggan, history, tenant_id=tenant_id)
    except Exception as e:
        yield _sse({"type": "error", "message": f"Embedding failed: {e}"})
        return

    prompt = ctx["prompt"]
    referensi = ctx["referensi"]
    pii_count = ctx["pii_masked"]

    last_error = None
    last_limit_info = None

    for nama_model in MODEL_PRIORITAS:
        for attempt in range(3):
            try:
                yield _sse({"type": "meta", "model": f"{nama_model} (try {attempt+1})" if attempt else nama_model,
                            "referensi": referensi, "pii_masked": pii_count})

                full_text = ""
                for chunk in client.models.generate_content_stream(
                    model=nama_model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        temperature=0.4,
                        response_mime_type="application/json",
                        response_schema=ReplySchema,
                        http_options=types.HttpOptions(timeout=15000),
                    )
                ):
                    token = chunk.text or ""
                    if token:
                        full_text += token
                        yield _sse({"type": "token", "text": token})

                parsed = extract_json_payload(full_text)

                yield _sse({"type": "done", "parsed": parsed,
                            "model": nama_model, "pii_masked": pii_count,
                            "referensi": referensi})
                return

            except Exception as e:
                last_error = e
                limit_info = parse_limit_error(e)
                if limit_info["is_limit"]:
                    last_limit_info = limit_info
                    if limit_info["is_daily"]:
                        yield _sse({"type": "error", "message": limit_info["user_message"]})
                        return
                    break

                if _is_server_overload(e) and attempt < 2:
                    yield _sse({"type": "meta", "model": nama_model,
                                "referensi": referensi, "pii_masked": pii_count,
                                "_info": f"503 overload, retrying {attempt+2}/3 in 2s..."})
                    time.sleep(2)
                    continue
                break

    if last_limit_info and last_limit_info["is_limit"]:
        yield _sse({"type": "error", "message": last_limit_info["user_message"]})
    else:
        yield _sse({"type": "error", "message": f"All models are currently overloaded or unreachable. Please try again in 1-2 minutes. ({last_error})"})


def _sse(data: dict) -> str:
    """Format a single SSE event frame."""
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
