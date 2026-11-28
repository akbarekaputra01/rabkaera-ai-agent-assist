# Rabkaera AI Agent Assist

RAG-powered Customer Service and Sales reply co-pilot. The system indexes internal company documents (PDF, TXT, MD, CSV) into a local ChromaDB vector store and generates draft replies in a human-in-the-loop workflow so agents always review, edit, and send responses manually.

---

## Table of Contents

- [Architecture Overview](#architecture-overview)
- [Prerequisites](#prerequisites)
- [Project Structure](#project-structure)
- [Environment Configuration](#environment-configuration)
- [Running the Application](#running-the-application)
  - [Option A: Local Python (`venv`)](#option-a-local-python-venv)
  - [Option B: Docker Compose (Recommended)](#option-b-docker-compose-recommended)
  - [Stopping and Restarting](#stopping-and-restarting)
- [Channel Setup Guides](#channel-setup-guides)
  - [1. WhatsApp Live (OpenWA / Baileys)](#1-whatsapp-live-openwa--baileys)
  - [2. Instagram DM Live (Meta Graph API)](#2-instagram-dm-live-meta-graph-api)
  - [3. Email Live (IMAP & SMTP)](#3-email-live-imap--smtp)
- [Chrome Extension Setup (WhatsApp Web)](#chrome-extension-setup-whatsapp-web)
- [Multi-Tenant Configuration](#multi-tenant-configuration)
- [API Endpoints](#api-endpoints)
- [Data Persistence & Security](#data-persistence--security)

---

## Architecture Overview

1. **Standalone Web App (`/`)**: Split-screen workspace with Server-Sent Events (SSE) streaming, session-based multi-turn memory, automatic local PII masking (Indonesian phone numbers, emails, 16-digit IDs), and a Knowledge Base tab for multi-file PDF/text indexing.
2. **Chrome Extension (`chrome-extension/`)**: Manifest V3 Side Panel for WhatsApp Web (`https://web.whatsapp.com`). Reads active chat bubbles from the DOM and appends selected drafts directly into the WhatsApp message box without clearing typed text.
3. **Omnichannel Live Inbox (`/crm-demo`)**: Unified 3-column inbox merging live incoming messages from **WhatsApp (OpenWA)**, **Instagram DM (Meta API)**, and **Email (IMAP/SMTP)** alongside a simulated demo mode (`WA`, `IG`, `Webchat`). Every incoming customer message triggers an automatic Whisper AI card with two reply options (`Option 1` friendly, `Option 2` concise), source citations, and an optional admin note when information is missing from the Knowledge Base.

---

## Prerequisites

- **Google Gemini API Key** (Google AI Studio)
- **Docker Desktop** (recommended for running the FastAPI backend + OpenWA gateway together)
- **Python 3.11+** (if running natively outside Docker)
- **Optional per channel**:
  - **WhatsApp**: A secondary or business WhatsApp number on your phone to scan the OpenWA QR code.
  - **Instagram DM**: An Instagram Professional (Business or Creator) account, a Meta for Developers app, and a public HTTPS tunnel (`ngrok` or a reverse proxy) for webhooks.
  - **Email**: A Gmail account with 2-Step Verification enabled and an App Password (or any standard IMAP/SMTP mailbox).

---

## Project Structure

```text
.
├── main.py                 # FastAPI app, REST/SSE endpoints, webhooks, IMAP background poller
├── rag_engine.py           # Document parsing, chunking, ChromaDB retrieval, PII masking, Gemini client
├── app.py                  # Standalone CLI prototype for quick RAG testing
├── index.html              # Standalone Web App & Knowledge Base UI (/)
├── crm_demo.html           # Omnichannel Live Inbox UI (/crm-demo)
├── chrome-extension/       # Manifest V3 Chrome Extension for WhatsApp Web
│   ├── manifest.json
│   ├── background.js
│   ├── content.js
│   ├── sidepanel.html
│   └── sidepanel.js
├── knowledges-rabkaera/    # Sample company PDF documents for initial testing
├── tenants.json            # API key to tenant_id mapping
├── requirements.txt        # Direct Python dependencies
├── Dockerfile
├── docker-compose.yml      # App service + optional openwa service (profile: openwa)
├── .env.example            # Environment variable template
├── .gitignore
└── .dockerignore
```

---

## Environment Configuration

Copy `.env.example` to `.env` before starting:

```bash
cp .env.example .env
```

Fill in `.env` based on the features you plan to use:

| Variable | Required | Default | Description |
|---|---|---|---|
| `GEMINI_API_KEY` | Yes | - | Google Gemini API key used for `gemini-embedding-001` and reply generation. |
| `OPENWA_BASE_URL` | No | `http://127.0.0.1:2785` | OpenWA base URL. Use `http://openwa:2785` when `app` runs in Docker Compose with `openwa`; use `http://127.0.0.1:2785` when running `uvicorn` on the host. |
| `OPENWA_API_KEY` | For WA send | - | Generated in `openwa_data/.api-key` on first OpenWA container boot. |
| `OPENWA_SESSION_ID` | For WA send | `rabkaera-demo` | OpenWA session UUID (fallback when sending replies). |
| `OPENWA_WEBHOOK_SECRET` | No | - | Optional HMAC-SHA256 secret checked against `X-OpenWA-Signature`. |
| `IG_ACCESS_TOKEN` | For IG reply | - | Meta Access Token (`EAA...` or `IGA...`) with `instagram_basic` and `instagram_manage_messages`. |
| `IG_VERIFY_TOKEN` | For IG webhook | `rabkaera-ig-verify` | Verification string matched during Meta webhook setup (`GET /api/v1/instagram/webhook`). |
| `IG_APP_SECRET` | No | - | Optional Meta App Secret used to validate `X-Hub-Signature-256`. |
| `IG_ACCOUNT_ID` | No | - | Optional fallback Instagram/Page ID for outbound replies. |
| `EMAIL_ADDRESS` | For Email | - | Mailbox address monitored via IMAP and used as the SMTP sender. |
| `EMAIL_APP_PASSWORD` | For Email | - | App Password (e.g., 16-character Gmail App Password). |
| `EMAIL_IMAP_HOST` | No | `imap.gmail.com` | IMAP server hostname. |
| `EMAIL_IMAP_PORT` | No | `993` | IMAP SSL port. |
| `EMAIL_SMTP_HOST` | No | `smtp.gmail.com` | SMTP server hostname. |
| `EMAIL_SMTP_PORT` | No | `465` | SMTP SSL port. |
| `EMAIL_POLL_INTERVAL` | No | `15` | Polling interval in seconds (minimum `5`). |

---

## Running the Application

### Option A: Local Python (`venv`)

Use this option for fast local development with auto-reload (supports Web App, Knowledge Base, Chrome Extension, Email IMAP/SMTP, and Instagram webhooks):

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --reload
```

- Web App & Knowledge Base: `http://127.0.0.1:8000`
- Omnichannel Live Inbox: `http://127.0.0.1:8000/crm-demo`

*(Note: If you run `uvicorn` on your host while OpenWA runs in Docker, set `OPENWA_BASE_URL=http://127.0.0.1:2785` in `.env` and register the OpenWA webhook URL to `http://host.docker.internal:8000/api/v1/openwa/webhook`.)*

### Option B: Docker Compose (Recommended)

1. **Backend only (without WhatsApp OpenWA)**:

   ```bash
   docker compose up --build -d
   ```

2. **Full Omnichannel Stack (Backend + OpenWA WhatsApp Gateway)**:

   ```bash
   docker compose --profile openwa up --build -d
   ```

   This starts:
   - `app` on port `8000`
   - `openwa` (`rmyndharis/openwa:latest`, Baileys engine) on port `2785`

   Check container status and logs:

   ```bash
   docker compose --profile openwa ps
   docker logs -f rabkaera-ai-agent-assist-app-1
   ```

### Stopping and Restarting

All Knowledge Base embeddings (`./db_klien`), uploaded documents and conversation histories (`./storage`), and paired WhatsApp session credentials (`./openwa_data`) are stored in mounted local folders, so restarting does not erase your data or require re-scanning the WhatsApp QR code.

**To shut down cleanly**:

```bash
docker compose --profile openwa down
```

**To start again later**:

1. Start the containers:

   ```bash
   docker compose --profile openwa up -d
   ```

2. Wait ~5 seconds for OpenWA to become healthy, then wake up your already-paired WhatsApp session (no QR scan needed):

   ```bash
   curl -X POST http://127.0.0.1:2785/api/sessions/<SESSION_ID>/start \
     -H "X-API-Key: $(cat openwa_data/.api-key)"
   ```

3. If you are testing **Instagram DM** locally, start your HTTPS tunnel (see [Section 2](#2-instagram-dm-live-meta-graph-api)).
4. Open `http://127.0.0.1:8000/crm-demo`.

---

## Channel Setup Guides

### 1. WhatsApp Live (OpenWA / Baileys)

`docker-compose.yml` configures OpenWA with `ENGINE_TYPE=baileys` and `SSRF_ALLOWED_HOSTS=app,host.docker.internal,localhost,127.0.0.1` so internal webhook delivery works out of the box.

1. **Start the OpenWA stack**:

   ```bash
   docker compose --profile openwa up --build -d
   ```

2. **Retrieve the OpenWA API key** (generated automatically on first boot):

   ```bash
   cat openwa_data/.api-key
   export OPENWA_KEY=$(cat openwa_data/.api-key)
   ```

3. **Create and start a WhatsApp session**:

   ```bash
   curl -X POST http://127.0.0.1:2785/api/sessions \
     -H "Content-Type: application/json" \
     -H "X-API-Key: $OPENWA_KEY" \
     -d '{"name": "rabkaera-demo"}'
   ```

   *(If the session already exists — HTTP `409 Conflict` — retrieve its existing `"id"` UUID with `curl -s http://127.0.0.1:2785/api/sessions -H "X-API-Key: $OPENWA_KEY"`.)*

   Copy the returned `"id"` UUID (`<SESSION_ID>`), then start the session and fetch the QR code:

   ```bash
   export SESSION_ID="<SESSION_ID>"

   curl -X POST http://127.0.0.1:2785/api/sessions/$SESSION_ID/start \
     -H "X-API-Key: $OPENWA_KEY"

   curl http://127.0.0.1:2785/api/sessions/$SESSION_ID/qr \
     -H "X-API-Key: $OPENWA_KEY"
   ```

   You can either scan the QR image via the OpenWA web dashboard (`http://127.0.0.1:2785`) or decode it into Preview on macOS:

   ```bash
   curl -s http://127.0.0.1:2785/api/sessions/$SESSION_ID/qr -H "X-API-Key: $OPENWA_KEY" \
     | python3 -c "import sys,json,base64; open('/tmp/qr.png','wb').write(base64.b64decode(json.load(sys.stdin)['qrCode'].split(',')[1]))" \
     && open /tmp/qr.png
   ```

   In WhatsApp on your phone, open **Settings > Linked Devices > Link a Device** and scan the QR code.

4. **Register the webhook on the session**:

   ```bash
   curl -X POST http://127.0.0.1:2785/api/sessions/$SESSION_ID/webhooks \
     -H "Content-Type: application/json" \
     -H "X-API-Key: $OPENWA_KEY" \
     -d '{
       "url": "http://app:8000/api/v1/openwa/webhook",
       "events": ["message.received"]
     }'
   ```

5. **Update `.env` and restart `app`**:

   ```env
   OPENWA_BASE_URL=http://openwa:2785
   OPENWA_API_KEY=<paste_openwa_api_key>
   OPENWA_SESSION_ID=<SESSION_ID>
   ```

   ```bash
   docker compose --profile openwa up -d app
   ```

Incoming WhatsApp messages (ignoring `fromMe: true`, `status@broadcast`, and empty/non-text payloads) will now appear in `/crm-demo` with Whisper AI suggestions.

---

### 2. Instagram DM Live (Meta Graph API)

1. **Prepare the Instagram account**:
   - Switch the target Instagram account to a **Professional** (Business or Creator) account.
   - On the Instagram mobile app, enable **Allow access to messages** under **Settings > Messages and story replies > Message controls > Connected tools**.

2. **Create a Meta App**:
   - Go to [Meta for Developers](https://developers.facebook.com/apps) and create a **Business** app.
   - Add the **Instagram** product and generate an Access Token with `instagram_basic` and `instagram_manage_messages`.
   - While in **Development Mode**, add any secondary personal account you plan to test DMing from under **App roles > Roles > Instagram Tester** (and accept the invite at `instagram.com/accounts/manage_access/` under **Tester Invites**).

3. **Update `.env` and restart `app`**:

   ```env
   IG_ACCESS_TOKEN=<your_meta_access_token>
   IG_VERIFY_TOKEN=rabkaera-ig-verify
   ```

   ```bash
   docker compose --profile openwa up -d app
   ```

4. **Expose port `8000` via HTTPS** (required by Meta webhooks):

   Using **ngrok** (free plan includes 1 permanent static domain so your callback URL stays fixed across restarts):

   ```bash
   brew install ngrok
   ngrok config add-authtoken <YOUR_NGROK_TOKEN>
   ngrok http --url=<your-static-domain>.ngrok-free.dev 8000
   ```

   *(Alternatively, use `cloudflared tunnel --url http://127.0.0.1:8000` for temporary random URLs.)*

5. **Configure Webhook in Meta Dashboard**:
   - **Callback URL**: `https://<your-static-domain>.ngrok-free.dev/api/v1/instagram/webhook`
   - **Verify Token**: `rabkaera-ig-verify` (must match `IG_VERIFY_TOKEN` in `.env`)
   - Click **Verify and save**, subscribe to the **`messages`** field, and ensure the webhook subscription toggle for your Instagram account is **ON**.

---

### 3. Email Live (IMAP & SMTP)

1. **Create an App Password** (example for Gmail):
   - Enable **2-Step Verification** on your Google Account.
   - Generate a 16-character App Password at `https://myaccount.google.com/apppasswords`.

2. **Add Email settings to `.env` and restart `app`**:

   ```env
   EMAIL_ADDRESS=you@gmail.com
   EMAIL_APP_PASSWORD=xxxx xxxx xxxx xxxx
   EMAIL_IMAP_HOST=imap.gmail.com
   EMAIL_IMAP_PORT=993
   EMAIL_SMTP_HOST=smtp.gmail.com
   EMAIL_SMTP_PORT=465
   EMAIL_POLL_INTERVAL=15
   ```

   ```bash
   docker compose --profile openwa up -d app
   ```

**Behavior details**:
- Every `EMAIL_POLL_INTERVAL` seconds, the background poller fetches unread (`UNSEEN`) messages dated from server startup onward (to avoid mass-processing old unread emails). You can trigger an immediate manual check via `POST /api/v1/email/poll`.
- Automated emails (`noreply`, `mailer-daemon`, `Auto-Submitted`, `List-Unsubscribe`, `Precedence: bulk/list/junk`) and self-sent messages are automatically skipped.
- Conversations are grouped per `(sender + subject/thread)` using `In-Reply-To`/`References` headers and normalized subjects (stripping `Re:`/`Fwd:`), so different topics from the same sender open separate inbox tickets and replies stay in the right email thread.

---

## Chrome Extension Setup (WhatsApp Web)

1. Make sure the backend server is running at `http://127.0.0.1:8000` (via `uvicorn` or Docker).
2. Open `chrome://extensions` in Google Chrome and enable **Developer mode** (top right).
3. Click **Load unpacked** and select the `chrome-extension/` folder.
4. Open `https://web.whatsapp.com` and select any chat.
5. Click the **Rabkaera AI** extension icon in the Chrome toolbar to open the Side Panel.
6. Click **Read WA Chat & Generate** to fetch recent chat context and generate replies, then click **Insert to WA** to append the chosen draft into the WhatsApp message input.
7. Click **Settings** in the Side Panel if your backend runs on a non-default URL.

---

## Multi-Tenant Configuration

Map API keys to tenant IDs in `tenants.json`:

```json
{
  "default": "default",
  "rabkaera-demo-key-2024": "klien_demo"
}
```

Or define additional keys in `.env` using `TENANT_KEY_<NAME>=<api_key>:<tenant_id>`.

- Passing `X-API-Key: rabkaera-demo-key-2024` (header) or `?api_key=rabkaera-demo-key-2024` (query param) isolates requests to collection `kb_klien_demo` and folder `./storage/dokumen/klien_demo`.
- Requests without an API key safely fall back to tenant `default` (collection `knowledge_base` and `./storage/dokumen`).

---

## API Endpoints

| Method & Path | Description |
|---|---|
| `GET /` | Serve Standalone Web App (`index.html`) |
| `GET /crm-demo` | Serve Omnichannel Live Inbox UI (`crm_demo.html`) |
| `POST /api/suggest` | Generate 2 reply options + admin note (`{chat, history}`) |
| `POST /api/suggest-stream` | Streaming SSE version of `/api/suggest` |
| `POST /api/upload` | Upload one or more `.pdf`, `.txt`, `.md`, `.csv` files to KB |
| `POST /api/add-text` | Add manual SOP/FAQ entry (`{title, content}`) |
| `GET /api/documents` | List indexed documents and chunk counts for active tenant |
| `DELETE /api/documents/{source_name}` | Delete document chunks and physical archive for active tenant |
| `GET /api/v1/tenant/info` | Return active `tenant_id`, collection name, storage dir, and chunk count |
| `POST /api/v1/omnichannel/webhook` | Generic omnichannel webhook (`{channel, customer_name, message, history}`) |
| `POST /api/v1/openwa/webhook` | Receive incoming `message.received` events from OpenWA |
| `GET /api/v1/openwa/conversations` | List live WhatsApp conversations for active tenant |
| `POST /api/v1/openwa/send` | Send WhatsApp reply via OpenWA (`{chat_id, text, session_id?}`) |
| `GET /api/v1/instagram/webhook` | Meta webhook verification challenge (`hub.challenge`) |
| `POST /api/v1/instagram/webhook` | Receive Instagram DM webhook events (`messaging` & `changes`) |
| `GET /api/v1/instagram/conversations` | List live Instagram conversations for active tenant |
| `POST /api/v1/instagram/send` | Send Instagram DM reply via Meta Graph API (`{chat_id, text, ig_account_id?}`) |
| `GET /api/v1/email/conversations` | List live Email threads for active tenant |
| `POST /api/v1/email/poll` | Manually trigger an immediate IMAP inbox check |
| `POST /api/v1/email/send` | Send threaded Email reply via SMTP (`{chat_id, text, subject?, in_reply_to?}`) |

---

## Data Persistence & Security

- **Local PII Masking**: Phone numbers, email addresses, and 16-digit ID numbers are masked (`[PHONE]`, `[EMAIL]`, `[NIK]`) in both the latest message and conversation history before calling Gemini.
- **Persistent Volumes**: `./db_klien` (ChromaDB), `./storage` (uploaded docs and live channel conversation stores), and `./openwa_data` (WhatsApp session state and `.api-key`) persist across container restarts.
- **Never commit secrets**: `.env`, `openwa_data/`, `db_klien/`, and `storage/` are excluded in `.gitignore` and `.dockerignore`.
