const DEFAULT_BACKEND_URL = "http://127.0.0.1:8000";

let backendUrl = DEFAULT_BACKEND_URL;
let lastResult = { opsi_1: "", opsi_2: "" };

const el = {
  settingsPanel: document.getElementById("settings-panel"),
  btnToggleSettings: document.getElementById("btn-toggle-settings"),
  backendUrlInput: document.getElementById("backend-url-input"),
  btnSaveUrl: document.getElementById("btn-save-url"),
  settingsStatus: document.getElementById("settings-status"),
  contactName: document.getElementById("contact-name"),
  msgCount: document.getElementById("msg-count"),
  chatPreview: document.getElementById("chat-preview"),
  btnGenerate: document.getElementById("btn-generate"),
  errorBanner: document.getElementById("error-banner"),
  piiBadge: document.getElementById("pii-badge"),
  adminNoteBox: document.getElementById("admin-note-box"),
  adminNoteText: document.getElementById("admin-note-text"),
  resultsArea: document.getElementById("results-area"),
  opsi1Text: document.getElementById("opsi-1-text"),
  opsi2Text: document.getElementById("opsi-2-text"),
  refList: document.getElementById("ref-list"),
  btnInsert1: document.getElementById("btn-insert-1"),
  btnInsert2: document.getElementById("btn-insert-2"),
  btnCopy1: document.getElementById("btn-copy-1"),
  btnCopy2: document.getElementById("btn-copy-2"),
};

// Load Backend URL from chrome.storage.local
chrome.storage.local.get(["backendUrl"], (res) => {
  if (res.backendUrl) {
    backendUrl = res.backendUrl.replace(/\/+$/, "");
  }
  el.backendUrlInput.value = backendUrl;
});

el.btnToggleSettings.addEventListener("click", () => {
  el.settingsPanel.classList.toggle("hidden");
});

el.btnSaveUrl.addEventListener("click", () => {
  const val = (el.backendUrlInput.value || "").trim().replace(/\/+$/, "") || DEFAULT_BACKEND_URL;
  backendUrl = val;
  el.backendUrlInput.value = val;
  chrome.storage.local.set({ backendUrl: val }, () => {
    el.settingsStatus.textContent = "Saved";
    el.settingsStatus.classList.remove("hidden");
    setTimeout(() => el.settingsStatus.classList.add("hidden"), 1500);
  });
});

function showError(msg) {
  el.errorBanner.textContent = msg;
  el.errorBanner.classList.remove("hidden");
}

function hideError() {
  el.errorBanner.classList.add("hidden");
  el.errorBanner.textContent = "";
}

function cleanValue(val) {
  if (!val) return "";
  return val
    .replace(/\\n/g, "\n")
    .replace(/\\"/g, '"')
    .replace(/\\\\/g, "\\")
    .replace(/^[\s{]+|[\s}]+$/g, "")
    .trim();
}

function updateLivePreview(raw) {
  const cleaned = raw.replace(/^```(?:json)?\s*/i, "").replace(/\s*```\s*$/, "");

  const m1Complete = cleaned.match(/"opsi_1"\s*:\s*"((?:[^"\\]|\\.)*)"/s);
  if (m1Complete) {
    el.opsi1Text.textContent = cleanValue(m1Complete[1]);
  } else {
    const m1Partial = cleaned.match(/"opsi_1"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)$/s);
    if (m1Partial) el.opsi1Text.textContent = cleanValue(m1Partial[1]);
  }

  const m2Complete = cleaned.match(/"opsi_2"\s*:\s*"((?:[^"\\]|\\.)*)"/s);
  if (m2Complete) {
    el.opsi2Text.textContent = cleanValue(m2Complete[1]);
  } else {
    const m2Partial = cleaned.match(/"opsi_2"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)$/s);
    if (m2Partial) el.opsi2Text.textContent = cleanValue(m2Partial[1]);
  }
}

function renderFinal(event) {
  const parsed = event.parsed || {};
  el.opsi1Text.textContent = cleanValue(parsed.opsi_1 || "");
  el.opsi2Text.textContent = cleanValue(parsed.opsi_2 || "");

  if (parsed.catatan_admin) {
    el.adminNoteText.textContent = cleanValue(parsed.catatan_admin);
    el.adminNoteBox.classList.remove("hidden");
  } else {
    el.adminNoteBox.classList.add("hidden");
  }

  el.refList.innerHTML = `<div style="color:#64748b; margin-bottom:4px;">Model: ${event.model || "-"}</div>`;
  (event.referensi || []).forEach((r) => {
    const div = document.createElement("div");
    div.className = "ref-item";
    const strong = document.createElement("strong");
    strong.textContent = r.source || "Document";
    const p = document.createElement("p");
    p.textContent = r.snippet || "";
    div.appendChild(strong);
    div.appendChild(p);
    el.refList.appendChild(div);
  });
}

async function getActiveWhatsAppTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab || !tab.id) {
    throw new Error("No active browser tab found.");
  }
  if (!tab.url || !tab.url.startsWith("https://web.whatsapp.com")) {
    throw new Error("Please open a WhatsApp Web tab (https://web.whatsapp.com) first.");
  }
  return tab;
}

async function sendToWhatsAppTab(tabId, payload) {
  try {
    return await chrome.tabs.sendMessage(tabId, payload);
  } catch (err) {
    // Auto-inject content.js if the tab was already open before loading the extension
    await chrome.scripting.executeScript({
      target: { tabId },
      files: ["content.js"],
    });
    return await chrome.tabs.sendMessage(tabId, payload);
  }
}

el.btnGenerate.addEventListener("click", async () => {
  hideError();
  el.piiBadge.classList.add("hidden");
  el.adminNoteBox.classList.add("hidden");
  el.resultsArea.classList.add("hidden");
  el.opsi1Text.textContent = "";
  el.opsi2Text.textContent = "";

  el.btnGenerate.disabled = true;
  el.btnGenerate.textContent = "Reading WA chat...";

  try {
    const tab = await getActiveWhatsAppTab();
    const ctx = await sendToWhatsAppTab(tab.id, { type: "GET_CHAT_CONTEXT" });

    if (!ctx || !ctx.ok) {
      throw new Error(ctx?.error || "Failed to read conversation from WhatsApp Web.");
    }

    el.contactName.textContent = ctx.contactName || "WhatsApp Customer";
    el.msgCount.textContent = `${ctx.totalMessages} messages read`;
    el.chatPreview.textContent = `Latest message: "${ctx.chat}"`;
    el.chatPreview.classList.remove("hidden");

    el.btnGenerate.textContent = "Contacting Rabkaera AI...";
    el.resultsArea.classList.remove("hidden");

    let res;
    try {
      res = await fetch(`${backendUrl}/api/suggest-stream`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          chat: ctx.chat,
          history: ctx.history || [],
        }),
      });
    } catch (_networkErr) {
      throw new Error(
        `Failed to connect to backend (${backendUrl}). Make sure the FastAPI server is running.`
      );
    }

    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const errJson = await res.json();
        if (errJson.detail) detail = errJson.detail;
      } catch {}
      throw new Error(detail);
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let fullText = "";

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;

      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split("\n\n");
      buffer = lines.pop();

      for (const line of lines) {
        if (!line.startsWith("data: ")) continue;
        let event;
        try {
          event = JSON.parse(line.slice(6));
        } catch {
          continue;
        }

        if (event.type === "meta") {
          if (event.pii_masked > 0) {
            el.piiBadge.textContent = `Privacy Shield: ${event.pii_masked} sensitive item(s) (Phone/Email/ID) masked before sending to AI.`;
            el.piiBadge.classList.remove("hidden");
          }
          el.btnGenerate.textContent = `Generating (${event.model})…`;
        } else if (event.type === "token") {
          fullText += event.text;
          updateLivePreview(fullText);
        } else if (event.type === "done") {
          lastResult = event.parsed || {};
          renderFinal(event);
        } else if (event.type === "error") {
          throw new Error(event.message || "Failed while generating replies.");
        }
      }
    }
  } catch (err) {
    el.resultsArea.classList.add("hidden");
    showError(err?.message || "Something went wrong.");
  } finally {
    el.btnGenerate.disabled = false;
    el.btnGenerate.textContent = "Read WA Chat & Generate";
  }
});

async function insertReplyToWA(optionKey) {
  hideError();
  const elem = optionKey === "opsi_1" ? el.opsi1Text : el.opsi2Text;
  const text = (elem.textContent || cleanValue(lastResult[optionKey]) || "").trim();
  if (!text) {
    return showError("Suggested reply is empty.");
  }

  try {
    const tab = await getActiveWhatsAppTab();
    const res = await sendToWhatsAppTab(tab.id, { type: "INSERT_REPLY", text });
    if (!res || !res.ok) {
      throw new Error(res?.error || "Failed to insert text into WhatsApp Web.");
    }
  } catch (err) {
    showError(err?.message || "Failed to insert text.");
  }
}

function copyOptionText(optionKey) {
  const elem = optionKey === "opsi_1" ? el.opsi1Text : el.opsi2Text;
  const text = (elem.textContent || cleanValue(lastResult[optionKey]) || "").trim();
  if (!text) return;
  navigator.clipboard.writeText(text);
}

el.btnInsert1.addEventListener("click", () => insertReplyToWA("opsi_1"));
el.btnInsert2.addEventListener("click", () => insertReplyToWA("opsi_2"));
el.btnCopy1.addEventListener("click", () => copyOptionText("opsi_1"));
el.btnCopy2.addEventListener("click", () => copyOptionText("opsi_2"));
