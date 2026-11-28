import os
import chromadb
from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()

# 1. Initialize Gemini Client (reads from environment / .env)
API_KEY = os.getenv("GEMINI_API_KEY")
if not API_KEY:
    raise ValueError("GEMINI_API_KEY is not set in .env")

client = genai.Client(
    api_key=API_KEY,
    http_options=types.HttpOptions(api_version="v1beta")
)

# 2. Initialize local ChromaDB vector store
chroma_client = chromadb.PersistentClient(path="./db_klien")
collection = chroma_client.get_or_create_collection(name="faq_bisnis")


def get_embedding(text):
    res = client.models.embed_content(
        model="gemini-embedding-001",
        contents=text
    )
    return res.embeddings[0].values


def get_model_list():
    fallback_manual = [
        "gemini-3.8-flash-lite",
        "gemini-2.5-flash-lite",
        "gemini-3.8-flash",
        "gemini-3.8-pro",
        "gemini-2.5-pro",
    ]
    skip_keywords = ("embed", "tts", "image", "audio", "veo", "robotics", "computer-use")

    lite_models = []
    flash_models = []
    other_models = []

    try:
        for m in client.models.list():
            name = m.name.replace("models/", "")
            actions = getattr(m, "supported_actions", None) or []
            if (
                "gemini" in name
                and not any(k in name for k in skip_keywords)
                and (not actions or "generateContent" in actions)
            ):
                if "lite" in name:
                    lite_models.append(name)
                elif "flash" in name and name != "gemini-3.8-flash":
                    flash_models.append(name)
                elif name != "gemini-3.8-flash":
                    other_models.append(name)
    except Exception as e:
        print(f"[Info] Failed to fetch model list automatically ({e}), using fallback list.")
        return fallback_manual

    result = lite_models + flash_models + other_models
    if "gemini-3.8-flash" not in result:
        result.append("gemini-3.8-flash")

    return result if result else fallback_manual


# 3. Sample knowledge data (only seeded if the collection is empty)
sample_docs = [
    "Rabkaera RAG Agent Assist Starter (Web Admin Workspace) provides an AI reply co-pilot with a web UI, ChromaDB vector search, and automatic PII masking.",
    "Rabkaera company profile website packages start at IDR 4,500,000 with responsive design, first-year .com domain, cloud hosting, and active SSL.",
    "Project payment milestones at Rabkaera follow 3 stages: 40% down payment at kick-off, 40% after UI/UX approval & system demo, and 20% upon source code handover."
]

if collection.count() == 0:
    print("Seeding sample knowledge base...")
    collection.add(
        documents=sample_docs,
        embeddings=[get_embedding(doc) for doc in sample_docs],
        ids=[f"doc_{i}" for i in range(len(sample_docs))]
    )

# 4. Simulated customer inquiry
customer_chat = "Hi Rabkaera team, how much is a company profile website package and how do the payment milestones work?"

# 5. Retrieve top relevant chunks from ChromaDB
print("Searching knowledge base...")
query_emb = get_embedding(customer_chat)
search_results = collection.query(
    query_embeddings=[query_emb],
    n_results=2
)
context = "\n".join(search_results["documents"][0])

# 6. Ask Gemini to draft reply options
prompt = f"""
You are an AI Agent Assist co-pilot for Customer Service & Sales admins at Rabkaera.
Draft 2 reply options based ONLY on the official Rabkaera REFERENCE DATA below.

REFERENCE DATA:
{context}

CUSTOMER MESSAGE:
"{customer_chat}"

Rules:
- Match the customer's language.
- Option 1: Warm, friendly, and natural tone.
- Option 2: Concise, clear, and professional tone.
- Answer strictly from REFERENCE DATA. Add an admin note if details are missing.
"""

models = get_model_list()
print("Discovered models:", models[:6], "\n")

success = False
for model_name in models:
    print(f"Trying model: {model_name}...")
    try:
        response = client.models.generate_content_stream(
            model=model_name,
            contents=prompt
        )
        print(f"\n=== SUGGESTED REPLIES FOR ADMIN (Model: {model_name}) ===")
        for chunk in response:
            if chunk.text:
                print(chunk.text, end="", flush=True)
        print("\n")
        success = True
        break
    except Exception as e:
        print(f"[Skip] {model_name} failed ({type(e).__name__}), trying next...\n")

if not success:
    print("All models failed. Please check your quota in Google AI Studio or retry later.")
