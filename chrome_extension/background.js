/**
 * Cross-Browser Background Script for zero-copy-agent Browser Bridge (Chromium MV3 + Firefox MV3)
 * Connects to ZCA WebSocket (/v1/bridge/ws), auto-opens Gemini background tab when needed,
 * and executes fetch_gemini_usage / gemini extraction tasks.
 */

const api = globalThis.browser || globalThis.chrome;

const ZCA_HTTP_BASE = "http://127.0.0.1:8000";
const ZCA_WS_URL = "ws://127.0.0.1:8000/v1/bridge/ws";

let bridgeWs = null;
let reconnectTimer = null;

function connectBridgeWs() {
  if (bridgeWs && (bridgeWs.readyState === WebSocket.OPEN || bridgeWs.readyState === WebSocket.CONNECTING)) {
    return;
  }
  try {
    bridgeWs = new WebSocket(ZCA_WS_URL);
    bridgeWs.onopen = () => {
      try {
        bridgeWs.send(JSON.stringify({ type: "hello", client: "browser_bridge", version: "1.2.0" }));
      } catch (e) {}
    };
    bridgeWs.onmessage = async (event) => {
      try {
        const msg = JSON.parse(event.data);
        if (!msg || typeof msg !== "object") return;

        if (msg.type === "fetch_gemini_usage") {
          const result = await fetchGeminiUsage();
          if (bridgeWs && bridgeWs.readyState === WebSocket.OPEN) {
            bridgeWs.send(JSON.stringify({
              type: "usage_result",
              request_id: msg.request_id || null,
              payload: result,
            }));
          }
        } else if (msg.type === "bridge_ping") {
          if (bridgeWs && bridgeWs.readyState === WebSocket.OPEN) {
            bridgeWs.send(JSON.stringify({
              type: "bridge_ping_result",
              request_id: msg.request_id || null,
              payload: { ok: true },
            }));
          }
        } else if (msg.type === "gemini_prompt") {
          const tab = await ensureGeminiTab(msg.url || "https://gemini.google.com/app");
          let payload = { ok: false, tabId: tab ? tab.id : null, error: "Вкладка Gemini не найдена" };
          if (tab && tab.id) {
            try {
              const resp = await api.tabs.sendMessage(tab.id, {
                type: "send_gemini_prompt",
                prompt: msg.prompt || "",
              });
              payload = { ok: Boolean(resp && resp.ok), tabId: tab.id, ...(resp || {}) };
            } catch (err) {
              payload = { ok: false, tabId: tab.id, error: String(err) };
            }
          }
          if (bridgeWs && bridgeWs.readyState === WebSocket.OPEN) {
            bridgeWs.send(JSON.stringify({
              type: "gemini_prompt_result",
              request_id: msg.request_id || null,
              payload,
            }));
          }
        } else if (msg.type === "ensure_gemini_tab" || msg.type === "gemini_query") {
          const tab = await ensureGeminiTab(msg.url || "https://gemini.google.com/app");
          let payload = { ok: Boolean(tab && tab.id), tabId: tab ? tab.id : null };
          if (msg.type === "gemini_query" && tab && tab.id) {
            try {
              const resp = await api.tabs.sendMessage(tab.id, { type: "extract_last_gemini_response" });
              payload = { ...payload, ...(resp || {}) };
            } catch (err) {
              payload = { ok: false, tabId: tab.id, error: String(err) };
            }
          }
          if (bridgeWs && bridgeWs.readyState === WebSocket.OPEN) {
            bridgeWs.send(JSON.stringify({
              type: "gemini_tab_result",
              request_id: msg.request_id || null,
              payload,
            }));
          }
        }
      } catch (e) {}
    };
    bridgeWs.onclose = () => {
      bridgeWs = null;
      scheduleReconnect();
    };
    bridgeWs.onerror = () => {
      try { bridgeWs.close(); } catch (e) {}
    };
  } catch (e) {
    scheduleReconnect();
  }
}

function scheduleReconnect() {
  if (reconnectTimer) clearTimeout(reconnectTimer);
  reconnectTimer = setTimeout(connectBridgeWs, 4000);
}

async function waitForTabComplete(tabId, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const tab = await api.tabs.get(tabId);
      if (tab && tab.status === "complete") {
        return tab;
      }
    } catch (e) {
      break;
    }
    await new Promise((r) => setTimeout(r, 250));
  }
  return null;
}

async function ensureGeminiTab(targetUrl = "https://gemini.google.com/app") {
  const existing = await api.tabs.query({ url: "https://gemini.google.com/*" });
  if (Array.isArray(existing) && existing.length > 0) {
    const tab = existing[0];
    if (tab.status !== "complete" && tab.id != null) {
      await waitForTabComplete(tab.id, 10000);
    }
    return tab;
  }
  const created = await api.tabs.create({ url: targetUrl, active: false });
  if (created && created.id != null) {
    await waitForTabComplete(created.id, 15000);
  }
  return created;
}

function scrapeUsagePageInTab() {
  const url = window.location.href || "";
  if (url.includes("accounts.google.com")) {
    return { ready: true, status: "auth_required", progressbars: [], raw_text: "", windows: [] };
  }

  const bars = Array.from(document.querySelectorAll('[role="progressbar"]')).map((el) => ({
    valuenow: el.getAttribute("aria-valuenow"),
    valuemax: el.getAttribute("aria-valuemax"),
    label: el.getAttribute("aria-label") || "",
  }));

  const bodyText = (document.body && document.body.innerText) ? document.body.innerText : "";
  const hasPercent = /\b\d{1,3}\s*%/.test(bodyText);
  if (!bars.length && !hasPercent) {
    return { ready: false };
  }

  const sanitizedRaw = bodyText
    .replace(/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g, "[email]")
    .replace(/\s+\n/g, "\n")
    .trim()
    .slice(0, 600);

  const lines = bodyText.split(/\n+/).map((l) => l.trim()).filter(Boolean);
  const windows = [];

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const pctMatch = line.match(/(\d{1,3})\s*%/);
    if (!pctMatch) continue;
    const pct = Math.min(100, Math.max(0, parseInt(pctMatch[1], 10)));
    const ctx = [lines[i - 1] || "", line, lines[i + 1] || ""].join(" ").toLowerCase();

    let name = "Usage";
    if (/5\s*h|5\s*час|hourly|5-hour/.test(ctx)) name = "5h";
    else if (/week|недел|7\s*d/.test(ctx)) name = "Weekly";
    else if (/day|daily|сут|24\s*h/.test(ctx)) name = "Daily";

    const resetLine = lines[i + 1] && /(reset|сброс|обнов|until|до|in\s+\d)/i.test(lines[i + 1])
      ? lines[i + 1]
      : (line.match(/(?:resets?|сброс[^,;]*)/i)?.[0] || "");

    windows.push({ name, percent: pct, reset_text: resetLine });
  }

  if (!windows.length && bars.length) {
    bars.forEach((b, idx) => {
      const val = parseFloat(b.valuenow);
      if (!Number.isNaN(val)) {
        const lbl = (b.label || "").toLowerCase();
        const name = /5\s*h|5\s*час/.test(lbl) ? "5h" : /week|недел/.test(lbl) ? "Weekly" : `Window ${idx + 1}`;
        windows.push({ name, percent: Math.min(100, Math.max(0, Math.round(val))), reset_text: b.label || "" });
      }
    });
  }

  return {
    ready: true,
    status: windows.length ? "ok" : "parse_error",
    progressbars: bars,
    windows,
    raw_text: sanitizedRaw,
  };
}

async function fetchGeminiUsage() {
  let tabId = null;
  try {
    const tab = await api.tabs.create({ url: "https://gemini.google.com/usage", active: false });
    tabId = tab.id;

    let result = null;
    const deadline = Date.now() + 12000;
    while (Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 500));
      try {
        const execRes = await api.scripting.executeScript({
          target: { tabId },
          func: scrapeUsagePageInTab,
        });
        const payload = execRes && execRes[0] ? execRes[0].result : null;
        if (payload && payload.ready) {
          result = payload;
          break;
        }
      } catch (e) {
        // Page still navigating
      }
    }

    if (!result) {
      result = { status: "parse_error", progressbars: [], windows: [], raw_text: "Timeout waiting for /usage render" };
    }

    try {
      await fetch(`${ZCA_HTTP_BASE}/v1/bridge/usage`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(result),
      });
    } catch (e) {}

    return result;
  } catch (err) {
    const fallback = { status: "parse_error", windows: [], progressbars: [], raw_text: String(err) };
    try {
      await fetch(`${ZCA_HTTP_BASE}/v1/bridge/usage`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(fallback),
      });
    } catch (e) {}
    return fallback;
  } finally {
    if (tabId !== null) {
      try { await api.tabs.remove(tabId); } catch (e) {}
    }
  }
}

if (api && api.runtime && api.runtime.onMessage) {
  api.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg && msg.type === "fetch_gemini_usage") {
      fetchGeminiUsage().then(sendResponse);
      return true;
    }
    if (msg && msg.type === "ensure_gemini_tab") {
      ensureGeminiTab(msg.url).then((tab) => sendResponse({ ok: Boolean(tab && tab.id), tabId: tab ? tab.id : null }));
      return true;
    }
    return false;
  });
}

connectBridgeWs();
setInterval(connectBridgeWs, 15000);
