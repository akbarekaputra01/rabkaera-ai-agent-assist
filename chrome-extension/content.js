(() => {
  if (window.__rabkaeraAgentAssistLoaded) return;
  window.__rabkaeraAgentAssistLoaded = true;

  function getActiveContactName(mainEl) {
    const selectors = [
      '#main header span[dir="auto"][title]',
      '#main header span[title]',
      '#main header [dir="auto"]',
    ];
    for (const sel of selectors) {
      const el = mainEl.querySelector(sel);
      const text = (el?.getAttribute("title") || el?.textContent || "").trim();
      if (text) return text;
    }
    return "WhatsApp Customer";
  }

  function extractBubbleText(bubbleEl) {
    // 1. Prefer .selectable-text to avoid nested duplication and quoted snippets
    const selectableNodes = bubbleEl.querySelectorAll(".selectable-text");
    if (selectableNodes.length > 0) {
      const parts = [];
      selectableNodes.forEach((node) => {
        if (node.closest('[data-testid="quoted-message"]')) return;
        const t = (node.innerText || node.textContent || "").trim();
        if (t && !parts.includes(t)) {
          parts.push(t);
        }
      });
      if (parts.length > 0) return parts.join("\n").trim();
    }

    // 2. Fallback: .copyable-text used in newer WA Web builds
    const copyableNodes = bubbleEl.querySelectorAll(
      ".copyable-text span[dir='ltr'], .copyable-text span[dir='auto'], .copyable-text"
    );
    if (copyableNodes.length > 0) {
      const parts = [];
      copyableNodes.forEach((node) => {
        if (node.closest('[data-testid="quoted-message"]')) return;
        const t = (node.innerText || node.textContent || "").trim();
        if (t && !parts.includes(t)) {
          parts.push(t);
        }
      });
      if (parts.length > 0) return parts.join("\n").trim();
    }

    // 3. Fallback: span[dir="ltr"] / span[dir="auto"] excluding timestamps and quotes
    const dirNodes = bubbleEl.querySelectorAll('span[dir="ltr"], span[dir="auto"]');
    if (dirNodes.length > 0) {
      const parts = [];
      dirNodes.forEach((node) => {
        if (
          node.closest('[data-testid="quoted-message"]') ||
          node.closest('[data-testid="msg-meta"]')
        ) {
          return;
        }
        const t = (node.innerText || node.textContent || "").trim();
        // Skip short clock-like timestamps (e.g. "00.34" or "10:15 AM")
        if (t && !/^\d{1,2}[:.]\d{2}(\s?[AP]M)?$/i.test(t) && !parts.includes(t)) {
          parts.push(t);
        }
      });
      if (parts.length > 0) return parts.join("\n").trim();
    }

    return "";
  }

  function extractTimestamp(bubbleEl) {
    const preEl = bubbleEl.matches("[data-pre-plain-text]")
      ? bubbleEl
      : bubbleEl.querySelector("[data-pre-plain-text]");
    return preEl ? preEl.getAttribute("data-pre-plain-text") || "" : "";
  }

  function findMessageBubbles(mainEl) {
    let bubbles = Array.from(mainEl.querySelectorAll("div.message-in, div.message-out"));
    if (bubbles.length === 0) {
      bubbles = Array.from(mainEl.querySelectorAll('[class*="message-in"], [class*="message-out"]'));
    }
    if (bubbles.length === 0) {
      bubbles = Array.from(mainEl.querySelectorAll("[data-pre-plain-text]"));
    }
    return bubbles;
  }

  function detectBubbleRole(bubbleEl) {
    if (
      bubbleEl.classList.contains("message-in") ||
      bubbleEl.closest('[class*="message-in"]')
    ) {
      return "user";
    }
    if (
      bubbleEl.classList.contains("message-out") ||
      bubbleEl.closest('[class*="message-out"]')
    ) {
      return "assistant";
    }
    return "user";
  }

  function handleGetChatContext() {
    const mainEl = document.querySelector("#main");
    if (!mainEl) {
      return {
        ok: false,
        error: "No chat room is open. Select a conversation in WhatsApp Web first.",
      };
    }

    const contactName = getActiveContactName(mainEl);
    const allBubbles = findMessageBubbles(mainEl);
    const recentBubbles = allBubbles.slice(-10);

    const messages = [];
    for (const bubble of recentBubbles) {
      const role = detectBubbleRole(bubble);
      const text = extractBubbleText(bubble);
      if (!text) continue;
      messages.push({
        role,
        text,
        meta: extractTimestamp(bubble),
      });
    }

    if (messages.length === 0) {
      return {
        ok: false,
        error: `No readable text messages found in this chat (${allBubbles.length} bubble elements detected).`,
      };
    }

    let lastUserIdx = -1;
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i].role === "user") {
        lastUserIdx = i;
        break;
      }
    }

    if (lastUserIdx === -1) {
      return {
        ok: false,
        error: "No customer message found in the last 10 messages.",
      };
    }

    const chat = messages[lastUserIdx].text;
    const history = messages.slice(0, lastUserIdx).map(({ role, text }) => ({ role, text }));

    return {
      ok: true,
      contactName,
      totalMessages: messages.length,
      chat,
      history,
    };
  }

  function handleInsertReply(text, sendResponse) {
    if (!text || !text.trim()) {
      sendResponse({ ok: false, error: "Reply text is empty." });
      return;
    }

    const composer =
      document.querySelector('#main footer div[contenteditable="true"]') ||
      document.querySelector('footer div[contenteditable="true"]');

    if (!composer) {
      sendResponse({
        ok: false,
        error: "WhatsApp Web message box not found. Make sure a chat is open.",
      });
      return;
    }

    try {
      // 1. Focus composer and collapse caret to the end (append without overwriting existing text)
      composer.focus();
      const selection = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(composer);
      range.collapse(false);
      selection.removeAllRanges();
      selection.addRange(range);
      document.dispatchEvent(new Event("selectionchange"));

      // 2. Paste text directly at caret position
      setTimeout(() => {
        try {
          const dataTransfer = new DataTransfer();
          dataTransfer.setData("text/plain", text);
          const pasteEvent = new ClipboardEvent("paste", {
            bubbles: true,
            cancelable: true,
            clipboardData: dataTransfer,
          });
          composer.dispatchEvent(pasteEvent);
          sendResponse({ ok: true });
        } catch (innerErr) {
          sendResponse({
            ok: false,
            error: innerErr?.message || "Failed to insert text into WhatsApp Web.",
          });
        }
      }, 15);
    } catch (err) {
      sendResponse({ ok: false, error: err?.message || "Failed to insert text into WhatsApp Web." });
    }
  }

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (!message || !message.type) return;

    if (message.type === "GET_CHAT_CONTEXT") {
      sendResponse(handleGetChatContext());
      return true;
    }

    if (message.type === "INSERT_REPLY") {
      handleInsertReply(message.text, sendResponse);
      return true;
    }
  });
})();
