# Rabkaera AI Agent Assist

RAG-powered Customer Service and Sales reply co-pilot. The system indexes internal company documents (PDF, TXT, MD, CSV) into a local vector database and generates response drafts in a human-in-the-loop workflow so agents always review, edit, and send replies manually.

## Key Features

- **Standalone Web App (`/`)**: Split-screen agent workspace with Server-Sent Events (SSE) streaming, multi-turn conversation memory, local PII masking (phone numbers, emails, 16-digit IDs) before sending context to the LLM, and a Knowledge Base manager (multi-file upload and manual text input).
- **Chrome Extension (`chrome-extension/`)**: Manifest V3 Side Panel for WhatsApp Web. Reads active chat context directly from the DOM and pastes selected reply drafts into the WhatsApp message composer without overwriting existing text.
- **Omnichannel Live Inbox (`/crm-demo`)**:
  - **WhatsApp (OpenWA / Baileys)**: Receives real-time messages via webhook and sends replies through the OpenWA REST API.
  - **Instagram DM (Meta Graph API)**: Receives DMs via webhook (`messaging` and `changes`) and sends replies through the Graph API.
  - **Email (IMAP & SMTP)**: Background IMAP poller for incoming emails with automatic per-sender and per-subject/thread ticket separation (`In-Reply-To` and `References`).
  - **Generic Omnichannel Webhook**: `/api/v1/omnichannel/webhook` endpoint accepting JSON payloads (`channel`, `customer_name`, `message`, `history`) for external CRM integration or demo simulation.
- **Multi-Tenant Isolation**: Isolates ChromaDB collections and document storage per tenant via the `X-API-Key` header or `?api_key=...` query parameter (mapped in `tenants.json`).

## Project Structure

```text
.
├── main.py                 # FastAPI server, omnichannel webhooks, email IMAP poller
├── rag_engine.py           # Chunking, embeddings, ChromaDB retrieval, PII masking, Gemini client
├── index.html              # Standalone Web App & Knowledge Base UI
├── crm_demo.html           # Omnichannel Live Inbox UI (WhatsApp, Instagram, Email, Demo)
├── chrome-extension/       # Manifest V3 Chrome Extension for WhatsApp Web
├── knowledges-rabkaera/    # Sample Knowledge Base PDF documents
├── tenants.json            # API key to tenant_id mapping
├── requirements.txt        # Python dependencies
├── Dockerfile
├── docker-compose.yml      # App stack + optional openwa profile
└── .env.example            # Environment variable template
```

## Setup

Copy `.env.example` to `.env` and set at least `GEMINI_API_KEY`:

```bash
cp .env.example .env
```

## Running Locally

### Option 1: Python Virtual Environment

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --reload
```

Open `http://127.0.0.1:8000` for the Web App or `http://127.0.0.1:8000/crm-demo` for the Omnichannel Inbox.

### Option 2: Docker Compose

App backend only:

```bash
docker compose up --build -d
```

With the **OpenWA** WhatsApp gateway (port `2785`):

```bash
docker compose --profile openwa up --build -d
```

## Omnichannel Setup (Optional)

### 1. WhatsApp (OpenWA)
1. Start the stack with the `openwa` profile.
2. Read the generated API key from `openwa_data/.api-key` and set `OPENWA_API_KEY` and `OPENWA_BASE_URL=http://openwa:2785` in `.env`.
3. Create a session and scan the QR code from `http://127.0.0.1:2785` or via `/api/sessions`.
4. Register the session webhook pointing to `http://app:8000/api/v1/openwa/webhook` for `message.received`.

### 2. Instagram DM (Meta Developers)
1. Create an app in Meta for Developers with `instagram_basic` and `instagram_manage_messages` permissions, then set `IG_ACCESS_TOKEN` and `IG_VERIFY_TOKEN` in `.env`.
2. Expose port `8000` over public HTTPS (for example via `ngrok` or a reverse proxy).
3. Configure `<https-url>/api/v1/instagram/webhook` with the matching verify token and subscribe to `messages`.

### 3. Email (IMAP & SMTP)
Set `EMAIL_ADDRESS`, `EMAIL_APP_PASSWORD`, and IMAP/SMTP host and port in `.env` (defaults target Gmail: `imap.gmail.com:993` and `smtp.gmail.com:465`). Once configured, the background poller automatically checks for unread incoming emails.

## Security Notes

- Never commit `.env`, `openwa_data/`, `db_klien/`, or `storage/` to a public repository.
- Sensitive runtime files and directories are excluded in `.gitignore` and `.dockerignore`.
