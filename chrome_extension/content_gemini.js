/**
 * Content script for gemini.google.com
 * Extracts model responses cleanly with preserved paragraph breaks and without UI buttons/chips.
 */

function extractBlockTextWithBreaks(node) {
  if (!node) return "";
  if (node.nodeType === Node.TEXT_NODE) {
    return node.nodeValue || "";
  }
  if (node.nodeType !== Node.ELEMENT_NODE) {
    return "";
  }
  const tag = (node.tagName || "").toLowerCase();
  if (tag === "br") return "\n";
  if (tag === "pre") {
    return "\n\n" + (node.textContent || "").trimEnd() + "\n\n";
  }

  let out = "";
  for (const child of node.childNodes) {
    out += extractBlockTextWithBreaks(child);
  }

  const blockTags = new Set(["p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "section", "article"]);
  if (blockTags.has(tag)) {
    const trimmed = out.trim();
    if (!trimmed) return "";
    if (tag === "li") return "\n- " + trimmed;
    return "\n\n" + trimmed + "\n\n";
  }
  return out;
}

function extractCleanGeminiResponse(rootEl) {
  if (!rootEl) return "";
  const target = rootEl.querySelector(".markdown, message-content") || rootEl;
  const clone = target.cloneNode(true);

  const noiseSelectors = [
    "model-thoughts",
    ".model-thoughts",
    "[data-test-id*='thoughts']",
    ".thoughts-container",
    "button",
    "[role='button']",
    ".suggestion-chip",
    ".quick-reply-chip",
    ".response-footer",
    ".message-actions",
    "[data-testid*='action']",
    "[data-testid*='feedback']"
  ].join(", ");

  clone.querySelectorAll(noiseSelectors).forEach((el) => el.remove());

  const structured = extractBlockTextWithBreaks(clone)
    .replace(/[ \t]+\n/g, "\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();

  if (structured) return structured;
  return (clone.innerText || "").replace(/\n{3,}/g, "\n\n").trim();
}

const api = globalThis.browser || globalThis.chrome;

async function sendPromptToGeminiPage(promptText, timeoutMs = 90000) {
  if ((window.location.href || "").includes("accounts.google.com")) {
    return { ok: false, auth_required: true, error: "Требуется вход в Google аккаунт" };
  }

  const inputSelectors = [
    ".ql-editor[contenteditable='true']",
    "rich-textarea [contenteditable='true']",
    "div[contenteditable='true'][role='textbox']",
    "textarea"
  ];
  let inputEl = null;
  for (const sel of inputSelectors) {
    inputEl = document.querySelector(sel);
    if (inputEl) break;
  }
  if (!inputEl) {
    return { ok: false, error: "Поле ввода Gemini не найдено на странице" };
  }

  const beforeNodes = document.querySelectorAll(".model-response-text, message-content, .markdown");
  const beforeCount = beforeNodes.length;
  const beforeLastText = beforeCount > 0 ? extractCleanGeminiResponse(beforeNodes[beforeCount - 1]) : "";

  inputEl.focus();
  if (inputEl.tagName.toLowerCase() === "textarea") {
    inputEl.value = promptText;
    inputEl.dispatchEvent(new Event("input", { bubbles: true }));
  } else {
    inputEl.textContent = promptText;
    inputEl.dispatchEvent(new InputEvent("input", { bubbles: true, data: promptText, inputType: "insertText" }));
  }

  await new Promise((r) => setTimeout(r, 200));

  const sendBtn = document.querySelector(
    "button[aria-label*='Send'], button[aria-label*='Отправить'], button.send-button, button[mattooltip*='Send']"
  );
  if (sendBtn && !sendBtn.disabled) {
    sendBtn.click();
  } else {
    inputEl.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true }));
  }

  const deadline = Date.now() + timeoutMs;
  let lastText = "";
  let stableTicks = 0;

  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 400));
    const nodes = document.querySelectorAll(".model-response-text, message-content, .markdown");
    if (!nodes.length) continue;
    const latest = extractCleanGeminiResponse(nodes[nodes.length - 1]);
    if (!latest || (nodes.length === beforeCount && latest === beforeLastText)) {
      continue;
    }
    const isGenerating = Boolean(document.querySelector("button[aria-label*='Stop'], button[aria-label*='Остановить'], .stop-icon"));
    if (latest === lastText && !isGenerating) {
      stableTicks += 1;
      if (stableTicks >= 2) {
        return { ok: true, text: latest };
      }
    } else {
      lastText = latest;
      stableTicks = 0;
    }
  }

  if (lastText) {
    return { ok: true, text: lastText };
  }
  return { ok: false, error: "Превышено время ожидания ответа от Gemini" };
}

if (typeof api !== "undefined" && api.runtime && api.runtime.onMessage) {
  api.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg && msg.type === "extract_last_gemini_response") {
      const nodes = document.querySelectorAll(".model-response-text, message-content, .markdown");
      const last = nodes.length ? nodes[nodes.length - 1] : null;
      sendResponse({ ok: Boolean(last), text: extractCleanGeminiResponse(last) });
      return true;
    }
    if (msg && msg.type === "send_gemini_prompt") {
      sendPromptToGeminiPage(String(msg.prompt || ""))
        .then((res) => sendResponse(res))
        .catch((err) => sendResponse({ ok: false, error: String(err) }));
      return true;
    }
    return false;
  });
}
