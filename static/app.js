/**
 * zero-copy-agent · Classic Light UI Controller
 * Connected directly to FastAPI Gateway, ActivityTracker SSE & QuotaMesh
 */

// ------------------------------------------------------------------------
// 1. Central Application State (No hardcoded mock lists)
// ------------------------------------------------------------------------
const state = {
  activeView: 'orchestrator',
  mode: 'auto', // 'auto' | 'cascade' | 'manual'
  globalModel: '',
  dlpEnabled: true,
  irEnabled: true,
  airGap: false,
  maxRework: 2,
  breakpointEnabled: false,
  offloadingEnabled: false,
  autoLaunchBrowser: true,
  autoLaunchOllama: true,
  gatewayPort: 8000,
  detectedBrowser: null,
  pausedResumeCallback: null,
  isRunning: false,
  abortController: null,
  particleAnimId: null,
  activeFlowPaths: [],

  dagStages: [
    { id: 'architect', label: '1. Архитектор', model: '', status: 'idle', fixed: false },
    { id: 'executor', label: '2. Исполнитель', model: '', status: 'idle', fixed: false },
    { id: 'gate', label: '3. Local Hard Gate', model: 'python -m py_compile', status: 'idle', fixed: true },
    { id: 'audit', label: '4. Аудит', model: '', status: 'idle', fixed: false },
  ],

  metrics: {
    promptTokens: 0,
    completionTokens: 0,
    tokensSaved: 0,
    actualProcessed: 0,
    costSaved: 0.0,
    dlpMasked: 0,
    reworkLoops: 0,
    totalRequests: 0,
  },
  canvasFlow: {
    stage: 'idle',
    state: 'idle',
    channel: null,
    clearTimer: null,
  },

  connectedModels: [],
  accounts: [],
  ides: [],
  backups: [],
  ideTab: 'ui',
  traces: [],
  historyItems: [],
  liveActivity: { status: 'IDLE' },
  activityEvents: [],
  hardware: null,
  ollamaOnline: false,
  ollamaModels: [],
  traceDrawerOpen: false,
  quotas: { by_account: {}, hidden_zero_quota_models: [] },
  bridgeUsage: { status: 'unknown', windows: [], updated_at: null, rate_limited: false },
};

let _orchestrationRoleFallbacks = { planner: [], coder: [], reviewer: [] };
let _orchestrationFullConfig = {};
let _activityEventSource = null;
let _webAuthPollTimer = null;
let latestUpdateData = null;
let updatePollTimer = null;

const defaultCliCommands = [
  { cmd: 'zca integrate list', desc: 'Список обнаруженных сред разработки и их статусов' },
  { cmd: 'zca integrate apply antigravity', desc: 'Подключить Google Antigravity (MCP Streamable HTTP + бэкап)' },
  { cmd: 'zca integrate apply vscode', desc: 'Подключить VS Code + Continue с автобэкапом config.yaml' },
  { cmd: 'zca integrate revert cursor', desc: 'Откатить конфиг Cursor IDE из последнего снимка' },
  { cmd: 'zca integrate print-config windsurf', desc: 'Вывести готовый JSON-сниппет MCP в stdout' },
];

const JUNK_MODEL_RE = /(?:^|\/|:|-)(?:nomic-embed|text-embedding|embedding|tts|audio|imagen|lyria|robotics|veo|whisper|dall-e|moderation)(?:$|\/|:|-)/i;

function isChatOrCodeModel(id) {
  if (!id || typeof id !== 'string') return false;
  const low = id.trim().toLowerCase();
  if (!low || low === 'mock-test') return false;
  return !JUNK_MODEL_RE.test(low);
}

// ------------------------------------------------------------------------
// 2. Security & Formatting Helpers
// ------------------------------------------------------------------------
function escapeHtml(str) {
  if (str === null || str === undefined) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function showToast(message, type = 'info') {
  updateBottomActivityBar(message, type === 'err' ? 'error' : (type === 'success' ? 'ok' : 'info'));
  if (document.body && document.body.dataset.uiMode === 'simple') return;
  const container = document.getElementById('toast-container');
  if (!container) return;
  const toast = document.createElement('div');
  toast.className = `toast ${type}`;
  toast.innerHTML = `<span>${escapeHtml(message)}</span>`;
  container.appendChild(toast);
  setTimeout(() => {
    toast.style.opacity = '0';
    toast.style.transform = 'translateX(12px)';
    toast.style.transition = 'all 0.2s ease';
    setTimeout(() => toast.remove(), 220);
  }, 2800);
}

function showBanner(text, _iconName, colorClass) {
  const banner = document.getElementById('status-banner');
  const txt = document.getElementById('status-banner-text');
  if (!banner || !txt) return;
  txt.textContent = text;
  txt.style.color = colorClass === 'text-crimson'
    ? 'var(--accent-rose)'
    : colorClass === 'text-emerald'
      ? 'var(--accent-emerald-dark)'
      : colorClass === 'text-amber'
        ? 'var(--accent-amber)'
        : 'var(--text-primary)';
  banner.classList.remove('hidden');
}

function hideBanner() {
  const banner = document.getElementById('status-banner');
  if (banner) banner.classList.add('hidden');
}

async function copyPlainText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      document.body.removeChild(ta);
    }
    showToast('Скопировано в буфер обмена', 'success');
  } catch (e) {
    showToast('Не удалось скопировать текст', 'warn');
  }
}

function copyTextById(elId) {
  const el = document.getElementById(elId);
  if (!el) return;
  const text = el.value !== undefined && el.tagName === 'TEXTAREA' ? el.value : el.textContent;
  copyPlainText(text || '');
}

// ------------------------------------------------------------------------
// 3. Navigation & Window Controls
// ------------------------------------------------------------------------
function switchView(viewId) {
  state.activeView = viewId;
  document.querySelectorAll('.tab-view').forEach(el => {
    el.classList.toggle('active', el.id === `view-${viewId}`);
  });
  document.querySelectorAll('.nav-item').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.view === viewId);
  });

  const rightPanel = document.getElementById('right-panel');
  if (rightPanel) {
    rightPanel.classList.toggle('hidden', viewId !== 'orchestrator');
  }

  if (viewId === 'orchestrator') requestAnimationFrame(drawConnections);
  if (viewId === 'models') {
    fetchAccountsAndModels();
    fetchHardwareAdvisor();
  }
  if (viewId === 'solutions') { fetchRealHistory(); renderSolutionsTab(); }
  if (viewId === 'dlp') { fetchDlpLogs(); runDlpBench(); }
  if (viewId === 'ide') fetchIdeIntegrations();
  if (viewId === 'logs') {
    renderFullLogsTable();
    startLogsPolling();
  } else {
    stopLogsPolling();
  }
  if (viewId === 'web-sessions') {
    fetchWebSessions();
    startWebSessionsPolling();
  } else {
    stopWebSessionsPolling();
  }
}

// ------------------------------------------------------------------------
// Chrome Bridge Web Sessions Inspector
// ------------------------------------------------------------------------
let _wsPollTimer = null;
const _wsExpanded = new Set();
const _wsDetailCache = new Map();

function startWebSessionsPolling() {
  stopWebSessionsPolling();
  _wsPollTimer = setInterval(fetchWebSessions, 4000);
}

function stopWebSessionsPolling() {
  if (_wsPollTimer) {
    clearInterval(_wsPollTimer);
    _wsPollTimer = null;
  }
}

async function toggleWebSessionsJsonl(enabled) {
  try {
    const res = await fetch('/api/web-sessions/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ jsonl_enabled: Boolean(enabled) }),
    });
    if (res.ok) {
      showToast(enabled ? 'Запись JSONL для Web Sessions включена' : 'Запись JSONL отключена', 'info');
    }
  } catch (e) {}
}

async function toggleWebSessionsFullLog(enabled) {
  try {
    const res = await fetch('/api/web-sessions/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ log_full_sessions: Boolean(enabled) }),
    });
    if (res.ok) {
      showToast(
        enabled ? 'Запись полных промптов и ответов включена' : 'Запись полных промптов и ответов отключена (только метаданные)',
        enabled ? 'info' : 'warn'
      );
      fetchWebSessions();
    }
  } catch (e) {}
}

async function copyTextBlock(btn, encodedText) {
  try {
    await navigator.clipboard.writeText(decodeURIComponent(encodedText));
    const prev = btn.textContent;
    btn.textContent = 'Скопировано';
    setTimeout(() => { btn.textContent = prev; }, 1200);
  } catch (e) {}
}

function _buildWebSessionDetailHtml(s) {
  const errHtml = s.error
    ? `<div style="color:#b91c1c;background:#fee2e2;border:1px solid #fecaca;padding:6px 10px;border-radius:6px;font-size:12px;margin-bottom:8px;">Ошибка: ${escapeHtml(s.error)}</div>`
    : '';
  const chLabel = escapeHtml(s.channel || s.account || 'Chrome Bridge');
  const fullCaptured = s.payload_captured !== false;
  const promptBody = fullCaptured
    ? (s.prompt_text || '')
    : (s.prompt_text || '[Полный текст промпта не сохранён: тумблер «Записывать полные промпты и ответы сессий» был выключен на момент вызова]');
  const respBody = fullCaptured
    ? (s.response_text || '')
    : (s.response_text || '[Полный текст ответа не сохранён: включите тумблер полного логирования выше для захвата тела следующих вызовов]');
  return `<td colspan="7" style="background:#f1f5f9;border-top:1px solid #cbd5e1;padding:12px;color:#0f172a;">
      ${errHtml}
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;">
        <div>
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
            <strong style="font-size:12px;color:#0f172a;">Отправлено в ${chLabel} (${escapeHtml(s.prompt_chars)} симв.)</strong>
            <button type="button" class="btn btn-ghost btn-sm" onclick="copyTextBlock(this,'${encodeURIComponent(promptBody)}')">Копировать</button>
          </div>
          <pre data-ws-pane="prompt" style="max-height:260px;overflow:auto;margin:0;padding:10px;background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;font-family:var(--font-mono);font-size:11.5px;line-height:1.45;white-space:pre-wrap;word-break:break-word;">${escapeHtml(promptBody)}</pre>
        </div>
        <div>
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
            <strong style="font-size:12px;color:#0f172a;">Получено от ${chLabel} (${escapeHtml(s.response_chars)} симв.${(s.tokens !== null && s.tokens !== undefined) ? ` · ${escapeHtml(s.tokens)} tok` : ''})</strong>
            <button type="button" class="btn btn-ghost btn-sm" onclick="copyTextBlock(this,'${encodeURIComponent(respBody)}')">Копировать</button>
          </div>
          <pre data-ws-pane="response" style="max-height:260px;overflow:auto;margin:0;padding:10px;background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;font-family:var(--font-mono);font-size:11.5px;line-height:1.45;white-space:pre-wrap;word-break:break-word;">${escapeHtml(respBody)}</pre>
        </div>
      </div>
    </td>`;
}

async function renderWebSessionDetail(requestId, { forceFetch = false, savedScroll = null } = {}) {
  const anchor = document.getElementById(`ws-row-${requestId}`);
  if (!anchor) return;
  let s = _wsDetailCache.get(requestId);
  if (!s || forceFetch) {
    try {
      const res = await fetch(`/api/web-sessions/${encodeURIComponent(requestId)}`);
      if (!res.ok) return;
      const data = await res.json();
      if (!data.session) return;
      s = data.session;
      _wsDetailCache.set(requestId, s);
    } catch (e) {
      if (!s) return;
    }
  }
  if (!_wsExpanded.has(requestId)) return;
  const currentAnchor = document.getElementById(`ws-row-${requestId}`);
  if (!currentAnchor) return;
  let tr = document.getElementById(`ws-detail-${requestId}`);
  if (!tr) {
    tr = document.createElement('tr');
    tr.id = `ws-detail-${requestId}`;
    currentAnchor.insertAdjacentElement('afterend', tr);
  }
  const prevP = tr.querySelector('pre[data-ws-pane="prompt"]');
  const prevR = tr.querySelector('pre[data-ws-pane="response"]');
  const scrollP = savedScroll ? savedScroll.p : (prevP ? prevP.scrollTop : 0);
  const scrollR = savedScroll ? savedScroll.r : (prevR ? prevR.scrollTop : 0);

  tr.innerHTML = _buildWebSessionDetailHtml(s);

  const nextP = tr.querySelector('pre[data-ws-pane="prompt"]');
  const nextR = tr.querySelector('pre[data-ws-pane="response"]');
  if (nextP && scrollP) nextP.scrollTop = scrollP;
  if (nextR && scrollR) nextR.scrollTop = scrollR;
}

async function toggleWebSessionDetail(requestId) {
  const btn = document.querySelector(`#ws-row-${requestId} .ws-toggle-btn`);
  if (_wsExpanded.has(requestId)) {
    _wsExpanded.delete(requestId);
    const row = document.getElementById(`ws-detail-${requestId}`);
    if (row) row.remove();
    if (btn) btn.textContent = 'Открыть';
    return;
  }
  _wsExpanded.add(requestId);
  if (btn) btn.textContent = 'Свернуть';
  await renderWebSessionDetail(requestId, { forceFetch: true });
}

async function resetChannelCooldown(channel) {
  try {
    const res = await fetch('/api/web-sessions/cooldowns/reset', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(channel ? { channel } : {}),
    });
    if (res.ok) {
      showToast(channel ? `Кулдаун канала ${channel} сброшен` : 'Все кулдауны каналов сброшены', 'success');
      fetchWebSessions();
    }
  } catch (e) {}
}

async function resetCircuitBreaker(channelKey) {
  try {
    const res = await fetch('/api/web-sessions/circuit-breaker/reset', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(channelKey ? { channel: channelKey } : {}),
    });
    if (res.ok) {
      showToast(channelKey ? `Circuit Breaker для ${channelKey} сброшен` : 'Все Circuit Breaker сброшены', 'success');
      fetchWebSessions();
      if (typeof fetchAccounts === 'function') fetchAccounts();
    }
  } catch (e) {}
}

function renderWebChannelHealthBar(channelHealth) {
  const bar = document.getElementById('ws-health-bar');
  if (!bar) return;
  const entries = Object.values(channelHealth || {});
  if (!entries.length) {
    bar.innerHTML = `<span style="font-size:12px;color:var(--text-muted);">Здоровье каналов и Circuit Breaker: пока нет телеметрии вызовов</span>
      <button type="button" class="btn btn-ghost btn-sm" onclick="resetCircuitBreaker('')">Сбросить все CB</button>`;
    return;
  }
  const chips = entries.map(h => {
    const key = escapeHtml(h.key || h.channel || '');
    const score = h.health_score != null ? `${Math.round(Number(h.health_score))}%` : '—';
    const cb = String(h.cb_state || 'CLOSED').toUpperCase();
    const cbCls = cb === 'OPEN' ? 'rose' : (cb === 'HALF_OPEN' ? 'amber' : 'emerald');
    const p50 = h.p50_ms != null ? ` · p50 ${Math.round(Number(h.p50_ms))}ms` : '';
    const parse = h.parse_rate != null ? ` · парсинг ${Math.round(Number(h.parse_rate))}%` : '';
    const resetBtn = cb !== 'CLOSED'
      ? ` <button type="button" class="btn btn-ghost btn-sm" onclick="resetCircuitBreaker('${key}')">Сбросить CB</button>`
      : '';
    return `<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;padding:3px 8px;border:1px solid var(--border-subtle);border-radius:8px;">
      <span style="font-family:var(--font-mono);font-size:11.5px;font-weight:600;">${key}</span>
      <span class="mini-badge ${Number(h.health_score) >= 70 ? 'emerald' : (Number(h.health_score) >= 40 ? 'amber' : 'rose')}">Health ${escapeHtml(score)}</span>
      <span class="mini-badge ${cbCls}">CB: ${escapeHtml(cb)}</span>
      <span style="font-size:11px;color:var(--text-muted);">${escapeHtml(p50 + parse)}</span>${resetBtn}
    </div>`;
  }).join('');
  bar.innerHTML = `<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;flex:1;">${chips}</div>
    <button type="button" class="btn btn-ghost btn-sm" onclick="resetCircuitBreaker('')">Сбросить все CB</button>`;
}

function renderRoutingDecisionsBar(decisions) {
  const bar = document.getElementById('ws-routing-bar');
  if (!bar) return;
  const list = decisions || [];
  if (!list.length) {
    bar.innerHTML = '<span style="font-size:12px;color:var(--text-muted);">Pre-Tier 0 маршрутизация: ожидание первого запроса...</span>';
    return;
  }
  bar.innerHTML = '<span style="font-size:11.5px;font-weight:600;color:var(--text-secondary);">Pre-Tier 0:</span>' + list.slice(0, 4).map(d => {
    const stage = escapeHtml(d.decided_by || 'heuristic');
    const tier = escapeHtml(d.target_tier ?? '—');
    const reason = escapeHtml(d.reason || '');
    return `<span class="mini-badge indigo" title="${reason}">${stage} → Tier ${tier}</span>`;
  }).join('');
}

function renderWebCooldownsBar(cooldowns) {
  const bar = document.getElementById('ws-cooldowns-bar');
  if (!bar) return;
  const entries = Object.values(cooldowns || {});
  if (!entries.length) {
    bar.innerHTML = `<span style="font-size:12px;color:var(--accent-emerald-dark);">Активных кулдаунов в quota_state.json нет</span>
      <button type="button" class="btn btn-ghost btn-sm" onclick="resetChannelCooldown('')">Сбросить все</button>`;
    return;
  }
  bar.innerHTML = entries.map(c => {
    const ch = escapeHtml(c.channel || '');
    const mins = Math.max(1, Math.ceil((Number(c.remaining_sec) || 0) / 60));
    const reason = escapeHtml(c.reason || 'rate_limit');
    return `<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
      <span class="mini-badge amber">${ch}: кулдаун ~${mins} мин</span>
      <span style="font-size:11.5px;color:var(--text-muted);">${reason}</span>
      <button type="button" class="btn btn-ghost btn-sm" onclick="resetChannelCooldown('${ch}')">Сбросить кулдаун</button>
    </div>`;
  }).join('');
}

async function fetchWebSessions() {
  const tbody = document.getElementById('web-sessions-tbody');
  if (!tbody) return;
  try {
    const accFilter = (document.getElementById('ws-filter-account')?.value || '').trim();
    const contourFilter = (document.getElementById('ws-filter-contour')?.value || '').trim();
    const roleFilter = (document.getElementById('ws-filter-role')?.value || '').trim();
    const qs = new URLSearchParams({ limit: '50' });
    if (accFilter) qs.set('account', accFilter);
    if (contourFilter) qs.set('contour', contourFilter);
    if (roleFilter) qs.set('role_tag', roleFilter);
    const res = await fetch(`/api/web-sessions?${qs.toString()}`);
    if (!res.ok) return;
    const data = await res.json();
    renderWebCooldownsBar(data.channel_cooldowns);
    renderWebChannelHealthBar(data.channel_health);
    renderRoutingDecisionsBar(data.routing_decisions);
    const chk = document.getElementById('ws-jsonl-toggle');
    if (chk) chk.checked = Boolean(data.jsonl_enabled);
    const fullChk = document.getElementById('ws-full-log-toggle');
    if (fullChk) fullChk.checked = Boolean(data.log_full_sessions);
    const rows = data.sessions || [];
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:20px;">Пока нет вызовов моделей (Google / Local Contours).</td></tr>';
      return;
    }
    const savedScrolls = new Map();
    for (const reqId of _wsExpanded) {
      const det = document.getElementById(`ws-detail-${reqId}`);
      if (det) {
        const p = det.querySelector('pre[data-ws-pane="prompt"]');
        const r = det.querySelector('pre[data-ws-pane="response"]');
        savedScrolls.set(reqId, { p: p ? p.scrollTop : 0, r: r ? r.scrollTop : 0 });
      }
    }
    const statusById = new Map(rows.map(s => [s.request_id, s]));
    tbody.innerHTML = rows.map(s => {
      const ts = s.timestamp ? new Date(Number(s.timestamp) * 1000).toLocaleTimeString() : '—';
      const stLow = String(s.status || '').toLowerCase();
      const badgeCls = stLow === 'done' ? 'emerald' : (stLow === 'error' ? 'rose' : 'amber');
      const contourLabel = escapeHtml(s.contour || s.channel || s.account || 'google:gemini-web');
      const roleBadge = s.role_tag ? `<span class="mini-badge indigo">[${escapeHtml(s.role_tag)}]</span> ` : '';
      const depBadge = s.deprecated ? ' <span class="mini-badge amber">deprecated</span>' : '';
      let placementBadge = '';
      if (s.vram_placement_label) {
        const plCls = s.vram_placement === 'gpu' || s.vram_placement === 'unified_memory'
          ? 'emerald'
          : (s.vram_placement === 'hybrid' || s.vram_placement === 'cpu_igpu' ? 'amber' : 'slate');
        const spdTxt = (s.tok_per_sec !== null && s.tok_per_sec !== undefined) ? ` · ${escapeHtml(s.tok_per_sec)} tok/s` : '';
        placementBadge = ` <span class="mini-badge ${plCls}" title="${escapeHtml(s.placement_hint || '')}">${escapeHtml(s.vram_placement_label)}${spdTxt}</span>`;
      }
      const tierBadge = (s.tier !== null && s.tier !== undefined) ? `<span class="mini-badge">Tier ${escapeHtml(s.tier)}</span> ` : '';
      const routeStageBadge = s.route_stage ? `<span class="mini-badge indigo" title="${escapeHtml(s.route_reason || '')}">${escapeHtml(s.route_stage)}</span> ` : '';
      const tokPart = (s.tokens !== null && s.tokens !== undefined) ? ` · ${escapeHtml(s.tokens)}t` : '';
      const modelClean = escapeHtml(s.model || '');
      return `<tr id="ws-row-${escapeHtml(s.request_id)}" style="cursor:pointer;" onclick="toggleWebSessionDetail('${escapeHtml(s.request_id)}')">
        <td style="font-family:var(--font-mono);font-size:11.5px;">${escapeHtml(ts)}</td>
        <td><div style="display:flex;align-items:center;gap:4px;flex-wrap:wrap;">${roleBadge}<span style="font-size:11.5px;font-family:var(--font-mono);color:var(--text-primary);">${modelClean}</span><span style="color:var(--text-muted);">·</span><span class="mini-badge">${contourLabel}</span>${depBadge}${placementBadge}</div></td>
        <td>${routeStageBadge}${tierBadge}<span class="model-chip">${escapeHtml(s.stage || 'bridge')}</span>${(s.extracted_files && s.extracted_files.length) ? `<div style="font-size:10.5px;color:var(--text-muted);margin-top:2px;">${escapeHtml(s.extracted_files.join(', '))}</div>` : ''}</td>
        <td style="font-family:var(--font-mono);font-size:11.5px;">${escapeHtml(s.prompt_chars)} → ${escapeHtml(s.response_chars)}${tokPart}</td>
        <td style="font-family:var(--font-mono);">${escapeHtml(s.duration_ms)} ms</td>
        <td><span class="mini-badge ${badgeCls}">${escapeHtml(s.status)}</span></td>
        <td style="text-align:right;"><button type="button" class="btn btn-ghost btn-sm ws-toggle-btn">${_wsExpanded.has(s.request_id) ? 'Свернуть' : 'Открыть'}</button></td>
      </tr>`;
    }).join('');
    for (const reqId of Array.from(_wsExpanded)) {
      if (document.getElementById(`ws-row-${reqId}`)) {
        const meta = statusById.get(reqId);
        const cached = _wsDetailCache.get(reqId);
        const needFetch = !cached || (meta && (meta.status === 'started' || cached.status === 'started' || cached.response_chars !== meta.response_chars));
        await renderWebSessionDetail(reqId, { forceFetch: needFetch, savedScroll: savedScrolls.get(reqId) || null });
      }
    }
  } catch (e) {}
}

async function minimizeAppWindow() {
  try {
    await fetch('/v1/app/minimize', { method: 'POST' });
    showToast('Свёрнуто в трей', 'info');
  } catch (e) {}
}

async function quitAppWindow() {
  try {
    await fetch('/v1/app/quit', { method: 'POST' });
    window.close();
  } catch (e) {}
}

// ------------------------------------------------------------------------
// 4. Header & Policy Controls
// ------------------------------------------------------------------------
async function updateBackendPolicy(patch) {
  try {
    await fetch('/v1/ui/policies', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    });
  } catch (e) {}
}

function applyModeButtonsUI(mode) {
  const norm = (mode === 'cascade') ? 'full_zca' : (mode || 'auto');
  document.querySelectorAll('.mode-btn').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.mode === norm);
  });
  const label = norm === 'auto' ? 'AUTO' : (norm === 'full_zca' ? 'FULL ZCA' : 'MANUAL');
  const badge = document.getElementById('inspector-mode-badge');
  if (badge) badge.textContent = label;
  const rBadge = document.getElementById('router-mode-badge');
  if (rBadge) rBadge.textContent = label;
  const sel = document.getElementById('setting-orch-mode');
  if (sel) sel.value = norm;
  const desc = document.getElementById('orch-mode-desc');
  if (desc) {
    if (norm === 'auto') {
      desc.textContent = 'Авто (Гибрид): ZCA собирает основу, модули и проверки; тонкую полировку передаёт в IDE через polish_hints.';
    } else if (norm === 'full_zca') {
      desc.textContent = 'Только ZCA: весь цикл от декомпозиции и генерации до ревью и исправлений выполняется внутри каскада ZCA.';
    } else {
      desc.textContent = 'Ручной режим: используется собственный порядок моделей из конструктора цепочек и переопределения ролей.';
    }
  }
}

async function setMode(mode) {
  const norm = (mode === 'cascade') ? 'full_zca' : (mode || 'auto');
  state.mode = norm;
  applyModeButtonsUI(norm);
  syncWorkflowCanvas();
  await updateBackendPolicy({ mode: norm });
  try {
    await fetch('/v1/ui/orchestration-mode', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode: norm }),
    });
  } catch (e) {}
}

async function onGlobalModelChange() {
  const sel = document.getElementById('global-model-select');
  const nextVal = sel ? sel.value : '';
  if (!nextVal) return;
  const meta = state.connectedModels.find(m => m.id === nextVal);
  if (state.airGap && meta && !meta.local) {
    showToast('Air-Gap включён: разрешены только локальные модели Ollama', 'warn');
    const localModel = state.connectedModels.find(m => m.local);
    if (localModel && sel) sel.value = localModel.id;
    return;
  }
  state.globalModel = nextVal;
  syncWorkflowCanvas();
  await updateBackendPolicy({ active_model: state.globalModel });
}

async function syncGlobalFlags(source) {
  const dlpEl = document.getElementById('toggle-dlp');
  const irEl = document.getElementById('toggle-ir');
  const tbAir = document.getElementById('toggle-airgap');
  const dlpAir = document.getElementById('dlp-pol-airgap');

  state.dlpEnabled = dlpEl ? dlpEl.checked : state.dlpEnabled;
  state.irEnabled = irEl ? irEl.checked : state.irEnabled;

  if (source === 'dlp' && dlpAir) {
    state.airGap = dlpAir.checked;
    if (tbAir) tbAir.checked = state.airGap;
  } else if (tbAir) {
    state.airGap = tbAir.checked;
    if (dlpAir) dlpAir.checked = state.airGap;
  }

  const irLabel = document.getElementById('inspector-ir-level');
  if (irLabel) irLabel.textContent = state.irEnabled ? 'L2 Symbolic DSL' : 'Выкл.';

  const zoneEl = document.getElementById('inspector-routing-zone');
  if (zoneEl) {
    zoneEl.textContent = state.airGap ? 'Strict Local' : 'Hybrid';
  }

  if (state.airGap) {
    const localM = state.connectedModels.find(m => m.local);
    if (localM) {
      state.globalModel = localM.id;
      const gSel = document.getElementById('global-model-select');
      if (gSel) gSel.value = localM.id;
    }
    showBanner('Air-Gap активен: облачные API и Browser Bridge заблокированы, разрешена только локальная Ollama.', 'shield', 'text-crimson');
  } else {
    hideBanner();
  }

  syncWorkflowCanvas();
  runDlpBench();

  await updateBackendPolicy({
    dlp_enabled: state.dlpEnabled,
    compression_enabled: state.irEnabled,
    air_gapped: state.airGap,
  });
}

async function stepRework(delta) {
  state.maxRework = Math.max(0, Math.min(5, state.maxRework + delta));
  const el = document.getElementById('rework-val');
  if (el) el.textContent = state.maxRework;
  await updateBackendPolicy({ max_rework_iterations: state.maxRework });
}

async function toggleBreakpoint() {
  const chk = document.getElementById('btn-breakpoint');
  state.breakpointEnabled = chk ? chk.checked : !state.breakpointEnabled;
  showBanner(
    state.breakpointEnabled
      ? 'Точка останова включена: конвейер встанет на паузу перед этапом «Исполнитель».'
      : 'Точка останова отключена.',
    'pause',
    state.breakpointEnabled ? 'text-amber' : 'text-muted'
  );
  await updateBackendPolicy({ breakpoint_enabled: state.breakpointEnabled });
}

function resumeBreakpoint() {
  const bar = document.getElementById('breakpoint-bar');
  if (bar) bar.classList.add('hidden');
  if (typeof state.pausedResumeCallback === 'function') {
    const cb = state.pausedResumeCallback;
    state.pausedResumeCallback = null;
    cb();
  }
}

function clearSession() {
  if (state.isRunning) return;
  state.traces = [];
  renderTraces();
  showToast('История ответов очищена', 'info');
}

function toggleTraceDrawer(forceOpen) {
  const drawer = document.getElementById('trace-drawer');
  const resizer = document.getElementById('trace-resizer');
  if (!drawer) return;
  state.traceDrawerOpen = typeof forceOpen === 'boolean' ? forceOpen : !state.traceDrawerOpen;
  drawer.classList.toggle('hidden', !state.traceDrawerOpen);
  if (resizer) resizer.classList.toggle('hidden', !state.traceDrawerOpen);
  if (!state.traceDrawerOpen) {
    toggleTraceExpand(false);
  }
  setTimeout(drawConnections, 30);
}

function toggleTraceExpand(forceExpand) {
  const drawer = document.getElementById('trace-drawer');
  const backdrop = document.getElementById('trace-backdrop');
  const btn = document.getElementById('btn-expand-traces');
  if (!drawer) return;
  const shouldExpand = typeof forceExpand === 'boolean' ? forceExpand : !drawer.classList.contains('expanded');
  drawer.classList.toggle('expanded', shouldExpand);
  if (backdrop) backdrop.classList.toggle('hidden', !shouldExpand);
  if (btn) btn.textContent = shouldExpand ? 'Сжать' : 'Развернуть';
}

function copyLatestTrace() {
  const latest = (state.traces || [])[0];
  if (!latest) {
    showToast('Нет ответа для копирования', 'info');
    return;
  }
  const text = (latest.stages && latest.stages[0] && latest.stages[0].content) || latest.prompt || '';
  copyPlainText(text);
}

function initTraceResizer() {
  const resizer = document.getElementById('trace-resizer');
  const drawer = document.getElementById('trace-drawer');
  const bottomPane = document.getElementById('orch-bottom-pane');
  if (!resizer || !drawer) return;

  try {
    const savedH = Number(localStorage.getItem('zca_trace_drawer_h'));
    const maxH = Math.max(180, Math.round(window.innerHeight * 0.65));
    if (savedH >= 110 && savedH <= maxH) {
      drawer.style.height = `${savedH}px`;
    }
  } catch (e) {}

  let startY = 0;
  let startH = 0;
  let startPaneH = 0;
  let dragging = false;

  const onMove = (ev) => {
    if (!dragging) return;
    const dy = ev.clientY - startY;
    const maxH = Math.max(180, Math.round(window.innerHeight * 0.65));
    const nextH = Math.min(maxH, Math.max(110, startH + dy));
    drawer.style.height = `${Math.round(nextH)}px`;
    if (bottomPane && bottomPane.style.height) {
      const delta = nextH - startH;
      bottomPane.style.height = `${Math.max(210, Math.round(startPaneH + delta))}px`;
    }
    drawConnections();
  };

  const onUp = () => {
    if (!dragging) return;
    dragging = false;
    resizer.classList.remove('dragging');
    document.body.style.userSelect = '';
    try { localStorage.setItem('zca_trace_drawer_h', String(parseInt(drawer.style.height || '0', 10) || 180)); } catch (e) {}
    window.removeEventListener('mousemove', onMove);
    window.removeEventListener('mouseup', onUp);
  };

  resizer.addEventListener('mousedown', (ev) => {
    ev.preventDefault();
    dragging = true;
    startY = ev.clientY;
    startH = drawer.getBoundingClientRect().height;
    startPaneH = bottomPane ? bottomPane.getBoundingClientRect().height : 0;
    resizer.classList.add('dragging');
    document.body.style.userSelect = 'none';
    window.addEventListener('mousemove', onMove);
    window.addEventListener('mouseup', onUp);
  });

  window.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape' && drawer.classList.contains('expanded')) {
      toggleTraceExpand(false);
    }
  });
}

// ------------------------------------------------------------------------
// 5. Connected Models & Channel Detection
// ------------------------------------------------------------------------
function getModelDisplayName(id) {
  const found = state.connectedModels.find(m => m.id === id);
  return (found && found.name) ? found.name : id;
}

function classifyModelChannel(modelId) {
  if (!modelId) return 'cloud';
  const low = modelId.toLowerCase();
  const found = state.connectedModels.find(m => m.id === modelId);
  if ((found && found.local) || low.startsWith('ollama/') || state.ollamaModels.includes(modelId)) {
    return 'local';
  }
  if (
    low.endsWith('-web') ||
    ['gemini-advanced', 'chatgpt-plus', 'claude-pro', 'deepseek-web', 'qwen-web', 'grok-web'].includes(low)
  ) {
    return 'web';
  }
  return 'cloud';
}

function countModelSources(modelId) {
  const low = String(modelId || '').toLowerCase();
  let apiCount = 0;
  let webCount = 0;
  for (const acc of (state.accounts || [])) {
    if (!acc || acc.status === 'disabled' || acc.status === 'inactive') continue;
    const qInfo = state.quotas?.by_account?.[acc.id];
    const zqSet = new Set((qInfo?.zero_quota_models || []).map(x => String(x).toLowerCase()));
    if (zqSet.has(low)) continue;
    const accModels = (acc.models || []).map(m => String(m).toLowerCase());
    if (!accModels.includes(low)) continue;
    const isWeb = acc.kind === 'web_session' || acc.auth_type === 'browser_session' || acc.protocol === 'gemini-web-cookies';
    if (isWeb) webCount += 1;
    else apiCount += 1;
  }
  return { apiCount, webCount };
}

function classifyModelOptgroup(m) {
  const id = String(m.id || '').toLowerCase();
  if (m.local || id.startsWith('ollama/') || state.ollamaModels.includes(m.id)) {
    return 'Local (Ollama)';
  }
  if (id.includes('gemini')) return 'Google Gemini';
  if (id.includes('claude')) return 'Anthropic Claude';
  return 'Прочие';
}

function renderGlobalModelSelect() {
  const sel = document.getElementById('global-model-select');
  if (!sel) return;
  const visibleModels = (state.connectedModels || []).filter(m => String(m.id || '').toLowerCase() !== 'gemini-2.5-pro');
  if (!visibleModels.length) {
    sel.innerHTML = '<option value="" disabled selected>— Нет подключённых моделей —</option>';
    state.globalModel = '';
    return;
  }
  if (!visibleModels.some(m => m.id === state.globalModel)) {
    state.globalModel = visibleModels[0].id;
  }
  const groupOrder = ['Google Gemini', 'Anthropic Claude', 'Local (Ollama)', 'Прочие'];
  const groups = {
    'Google Gemini': [],
    'Anthropic Claude': [],
    'Local (Ollama)': [],
    'Прочие': [],
  };
  for (const m of visibleModels) {
    const grp = classifyModelOptgroup(m);
    groups[grp].push(m);
  }
  sel.innerHTML = groupOrder
    .filter(grp => groups[grp].length > 0)
    .map(grp => {
      const opts = groups[grp].map(m => {
        const { apiCount, webCount } = countModelSources(m.id);
        let srcTag = '';
        if (grp === 'Local (Ollama)') {
          srcTag = ' · [Local]';
        } else if (apiCount > 0 || webCount > 0) {
          srcTag = ` · [${apiCount} API · ${webCount} Web]`;
        }
        return `<option value="${escapeHtml(m.id)}" ${m.id === state.globalModel ? 'selected' : ''}>${escapeHtml(m.name + srcTag)}</option>`;
      }).join('');
      return `<optgroup label="${escapeHtml(grp)}">${opts}</optgroup>`;
    })
    .join('');
}

function syncOrchestrationModelSelects() {
  const selectIds = [
    'orch-architect-model',
    'orch-coder-model',
    'orch-reviewer-model',
    'right-role-architect',
    'right-role-executor',
    'right-role-reviewer',
  ];
  const validModels = state.connectedModels.filter(m => m && m.id && !m.id.startsWith('tier:') && m.id !== 'cascade:architect');
  selectIds.forEach(elId => {
    const sel = document.getElementById(elId);
    if (!sel) return;
    const prevVal = sel.value;
    if (!validModels.length) {
      sel.innerHTML = '<option value="">— Нет моделей —</option>';
      return;
    }
    sel.innerHTML = validModels
      .map(m => `<option value="${escapeHtml(m.id)}">${escapeHtml(m.name)}</option>`)
      .join('');
    if (prevVal && validModels.some(m => m.id === prevVal)) {
      sel.value = prevVal;
    }
  });
}

async function syncConnectedModels(forceRefresh = false) {
  try {
    const url = forceRefresh ? '/v1/models?refresh=true' : '/v1/models';
    const res = await fetch(url);
    if (!res.ok) return;
    const data = await res.json();
    const rawList = data.data || [];
    const hiddenSet = new Set((state.quotas?.hidden_zero_quota_models || []).map(x => String(x).toLowerCase()));
    const realModels = rawList.filter(m => {
      const mid = m.id || m;
      return isChatOrCodeModel(mid) && !hiddenSet.has(String(mid).toLowerCase());
    });
    state.connectedModels = realModels.map(m => {
      const id = m.id || m;
      const owner = (m.owned_by || '').toLowerCase();
      const isLocal = id.startsWith('ollama/') || owner.includes('ollama') || state.ollamaModels.includes(id);
      return {
        id,
        name: id,
        owner: m.owned_by || '',
        local: isLocal,
      };
    });

    renderGlobalModelSelect();
    syncOrchestrationModelSelects();
    syncWorkflowCanvas();
  } catch (err) {
    console.debug('Failed to sync connected models:', err);
  }
}

// ------------------------------------------------------------------------
// 6. Workflow Canvas & SVG Bezier Graph Engine
// ------------------------------------------------------------------------
function getPortCenter(portId) {
  const portEl = document.getElementById(portId);
  const stage = document.getElementById('canvas-stage');
  if (!portEl || !stage) return null;
  const stageRect = stage.getBoundingClientRect();
  const rect = portEl.getBoundingClientRect();
  return {
    x: rect.left - stageRect.left + rect.width / 2 + stage.scrollLeft,
    y: rect.top - stageRect.top + rect.height / 2 + stage.scrollTop,
  };
}

function makeBezierD(p1, p2) {
  const dx = Math.max(Math.abs(p2.x - p1.x) * 0.52, 24);
  return `M ${p1.x.toFixed(1)} ${p1.y.toFixed(1)} C ${(p1.x + dx).toFixed(1)} ${p1.y.toFixed(1)}, ${(p2.x - dx).toFixed(1)} ${p2.y.toFixed(1)}, ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`;
}

function getEffectiveCanvasTarget() {
  const live = state.liveActivity || {};
  const isLiveActive = live.status && live.status !== 'IDLE' && live.active_count > 0;
  const activeModel = isLiveActive
    ? (live.actual_model || live.requested_model || state.globalModel)
    : (state.mode === 'cascade' ? 'cascade:architect' : (state.globalModel || '—'));

  let channel = 'cloud';
  if (state.airGap) {
    channel = 'local';
  } else if (isLiveActive && live.channel) {
    const ch = String(live.channel).toLowerCase();
    channel = ch.includes('gpu') || ch.includes('ollama') ? 'local' : ch.includes('bridge') || ch.includes('web') ? 'web' : 'cloud';
  } else {
    channel = classifyModelChannel(activeModel);
  }
  return { channel, activeModel, isFlowing: state.isRunning || isLiveActive };
}

function _mapChannelNameToKey(ch) {
  const s = String(ch || '').toLowerCase();
  if (s.includes('gpu') || s.includes('ollama') || s === 'local') return 'local';
  if (s.includes('bridge') || s.includes('web')) return 'web';
  if (s.includes('api') || s === 'cloud') return 'cloud';
  return null;
}

function updateCanvasFlowFromActivity(live, ev) {
  const cf = state.canvasFlow;
  if (cf.clearTimer) {
    clearTimeout(cf.clearTimer);
    cf.clearTimer = null;
  }
  const isLive = live && live.status && live.status !== 'IDLE' && live.active_count > 0;
  if (isLive) {
    cf.stage = live.stage || (live.channel ? 'target' : 'router');
    cf.state = live.state || 'active';
    cf.channel = _mapChannelNameToKey(live.channel) || getEffectiveCanvasTarget().channel;
    drawConnections();
    return;
  }
  if (ev && (ev.status === 'done' || ev.status === 'error')) {
    cf.stage = ev.stage || (ev.channel ? 'target' : 'router');
    cf.state = ev.state || (ev.status === 'done' ? 'ok' : 'error');
    cf.channel = _mapChannelNameToKey(ev.channel) || getEffectiveCanvasTarget().channel;
    const holdMs = cf.state === 'ok' ? 6000 : 8000;
    cf.clearTimer = setTimeout(() => {
      cf.stage = 'idle';
      cf.state = 'idle';
      cf.channel = null;
      cf.clearTimer = null;
      drawConnections();
    }, holdMs);
    drawConnections();
  }
}

function _applyNodeStageClasses(targetChannel, stage, flowState) {
  const nodeIds = ['node-input', 'node-dlp', 'node-router', 'node-local', 'node-cloud', 'node-web'];
  nodeIds.forEach(id => {
    const el = document.getElementById(id);
    if (el) el.classList.remove('stage-active', 'stage-ok', 'stage-error', 'stage-timeout');
  });
  if (!flowState || flowState === 'idle') return;

  const targetNodeId = targetChannel === 'local' ? 'node-local' : targetChannel === 'web' ? 'node-web' : 'node-cloud';
  const order = [
    { key: 'ingress', id: 'node-input' },
    { key: 'privacy', id: 'node-dlp' },
    { key: 'router', id: 'node-router' },
    { key: 'target', id: targetNodeId },
  ];
  const stageIdx = Math.max(0, order.findIndex(o => o.key === stage));

  order.forEach((item, idx) => {
    const el = document.getElementById(item.id);
    if (!el) return;
    if (flowState === 'ok') {
      el.classList.add('stage-ok');
    } else if (flowState === 'error' || flowState === 'timeout') {
      if (idx < stageIdx) el.classList.add('stage-ok');
      else if (idx === stageIdx) el.classList.add(flowState === 'timeout' ? 'stage-timeout' : 'stage-error');
    } else if (flowState === 'active') {
      if (idx < stageIdx) el.classList.add('stage-ok');
      else if (idx === stageIdx) el.classList.add('stage-active');
    }
  });
}

function drawConnections() {
  const svg = document.getElementById('graph-svg');
  const stage = document.getElementById('canvas-stage');
  if (!svg || !stage) return;
  const stageRect = stage.getBoundingClientRect();
  if (stageRect.width === 0 || stageRect.height === 0) return;

  const { channel } = getEffectiveCanvasTarget();
  const cf = state.canvasFlow || { stage: 'idle', state: 'idle', channel: null };
  const effChan = (cf.state !== 'idle' && cf.channel) ? cf.channel : channel;
  const flowState = cf.state || 'idle';
  const flowStage = cf.stage || 'idle';

  _applyNodeStageClasses(effChan, flowStage, flowState);

  const stageRank = { ingress: 0, privacy: 1, router: 2, target: 3 }[flowStage] ?? -1;

  const edges = [
    { id: 'e-in-dlp', from: 'port-input-out', to: 'port-dlp-in', segIdx: 0 },
    { id: 'e-dlp-router', from: 'port-dlp-out', to: 'port-router-in', segIdx: 1 },
    { id: 'e-router-local', from: 'port-router-out', to: 'port-local-in', target: 'local', segIdx: 2 },
    { id: 'e-router-cloud', from: 'port-router-out', to: 'port-cloud-in', target: 'cloud', segIdx: 2 },
    { id: 'e-router-web', from: 'port-router-out', to: 'port-web-in', target: 'web', segIdx: 2 },
  ];

  let svgContent = '';
  state.activeFlowPaths = [];

  edges.forEach(edge => {
    const p1 = getPortCenter(edge.from);
    const p2 = getPortCenter(edge.to);
    if (!p1 || !p2) return;
    const d = makeBezierD(p1, p2);

    const isSelectedTarget = !edge.target || edge.target === effChan;
    let baseClass = 'graph-edge-base';
    let flowClass = 'graph-edge-flow';
    let animateSeg = false;

    if (edge.target && state.airGap && edge.target !== 'local') {
      baseClass += ' dimmed';
    } else if (isSelectedTarget && flowState !== 'idle') {
      if (flowState === 'ok') {
        baseClass += ' stage-ok';
      } else if (flowState === 'error' || flowState === 'timeout') {
        const failCls = flowState === 'timeout' ? ' stage-timeout' : ' stage-error';
        if (edge.segIdx < stageRank - 1) baseClass += ' stage-ok';
        else if (edge.segIdx === Math.max(0, stageRank - 1) || (stageRank === 0 && edge.segIdx === 0)) baseClass += failCls;
      } else if (flowState === 'active') {
        if (edge.segIdx < stageRank) baseClass += ' stage-ok';
        else if (edge.segIdx === stageRank || (stageRank === 3 && edge.segIdx === 2)) {
          baseClass += ' stage-active';
          flowClass += ' stage-active';
          animateSeg = true;
        }
      }
    }

    svgContent += `<path id="${edge.id}-base" class="${baseClass}" d="${d}" />`;
    if (animateSeg) {
      svgContent += `<path id="${edge.id}-flow" class="${flowClass}" d="${d}" />`;
      state.activeFlowPaths.push(`${edge.id}-base`);
    }
  });

  svg.innerHTML = svgContent;
  cancelAnimationFrame(state.particleAnimId);
}

function startParticleLoop() {
  cancelAnimationFrame(state.particleAnimId);
  const startTime = performance.now();
  function tick(now) {
    const { isFlowing } = getEffectiveCanvasTarget();
    if (!isFlowing) return;
    const particle = document.getElementById('flow-particle');
    if (particle && state.activeFlowPaths.length === 3) {
      const cycleMs = 1400;
      const progress = ((now - startTime) % cycleMs) / cycleMs;
      const segIndex = Math.min(2, Math.floor(progress * 3));
      const segT = (progress * 3) - segIndex;
      const pathEl = document.getElementById(state.activeFlowPaths[segIndex]);
      if (pathEl && typeof pathEl.getTotalLength === 'function') {
        const len = pathEl.getTotalLength();
        const pt = pathEl.getPointAtLength(len * segT);
        particle.setAttribute('cx', pt.x.toFixed(1));
        particle.setAttribute('cy', pt.y.toFixed(1));
        particle.setAttribute('fill', segIndex === 1 && state.dlpEnabled ? '#6366F1' : '#10B981');
      }
    }
    state.particleAnimId = requestAnimationFrame(tick);
  }
  state.particleAnimId = requestAnimationFrame(tick);
}

function syncWorkflowCanvas() {
  const { channel, activeModel } = getEffectiveCanvasTarget();
  const chanLabel = channel === 'local' ? 'Local GPU' : channel === 'web' ? 'Browser Bridge' : 'Cloud API';

  const chEl = document.getElementById('canvas-channel-label');
  if (chEl) chEl.textContent = chanLabel;

  const rModel = document.getElementById('router-model-label');
  if (rModel) rModel.textContent = activeModel || '—';

  const hintEl = document.getElementById('composer-target-hint');
  if (hintEl) hintEl.textContent = `Цель: ${activeModel || '—'}`;

  const dlpNode = document.getElementById('node-dlp');
  const dlpBadges = document.getElementById('dlp-node-badges');
  if (dlpNode) dlpNode.classList.toggle('indigo-active', state.dlpEnabled || state.irEnabled);
  if (dlpBadges) {
    dlpBadges.innerHTML = `
      <span class="mini-badge ${state.dlpEnabled ? 'indigo' : ''}">DLP: ${state.dlpEnabled ? 'ON' : 'OFF'}</span>
      <span class="mini-badge ${state.irEnabled ? 'indigo' : ''}">BPE-IR: ${state.irEnabled ? 'ON' : 'OFF'}</span>
    `;
  }

  // Subtitles for target nodes from real state
  const localModel = state.ollamaModels[0] || (state.connectedModels.find(m => m.local)?.id) || 'Офлайн';
  const cloudModel = (state.connectedModels.find(m => classifyModelChannel(m.id) === 'cloud')?.id) || 'Нет API-ключей';
  const webModel = (state.connectedModels.find(m => classifyModelChannel(m.id) === 'web')?.id) || 'Не авторизован';

  const lSub = document.getElementById('local-target-model');
  if (lSub) lSub.textContent = channel === 'local' && activeModel ? activeModel : localModel;
  const cSub = document.getElementById('cloud-target-model');
  if (cSub) cSub.textContent = channel === 'cloud' && activeModel !== 'cascade:architect' ? activeModel : cloudModel;
  const wSub = document.getElementById('web-target-model');
  if (wSub) wSub.textContent = channel === 'web' && activeModel ? activeModel : webModel;

  const targets = [
    { key: 'local', node: 'node-local', badge: 'badge-local-active' },
    { key: 'cloud', node: 'node-cloud', badge: 'badge-cloud-active' },
    { key: 'web', node: 'node-web', badge: 'badge-web-active' },
  ];
  targets.forEach(t => {
    const nEl = document.getElementById(t.node);
    const bEl = document.getElementById(t.badge);
    const isActive = channel === t.key;
    const isBlocked = state.airGap && t.key !== 'local';
    if (nEl) {
      nEl.classList.toggle('active-target', isActive);
      nEl.classList.toggle('blocked', isBlocked);
    }
    if (bEl) bEl.classList.toggle('hidden', !isActive);
  });

  const cAir = document.getElementById('cloud-airgap-badge');
  const wAir = document.getElementById('web-airgap-badge');
  if (cAir) cAir.classList.toggle('hidden', !state.airGap);
  if (wAir) wAir.classList.toggle('hidden', !state.airGap);

  requestAnimationFrame(drawConnections);
}

async function selectCanvasChannel(target) {
  if (state.airGap && target !== 'local') {
    showToast('Заблокировано политикой Air-Gap (только Local GPU)', 'warn');
    return;
  }
  const match = state.connectedModels.find(m => classifyModelChannel(m.id) === target);
  if (!match) {
    showToast(`Нет активной модели для канала «${target}». Подключите её в разделе «Модели и пул».`, 'warn');
    return;
  }
  state.globalModel = match.id;
  const gSel = document.getElementById('global-model-select');
  if (gSel) gSel.value = match.id;
  if (state.mode === 'cascade') {
    await setMode('manual');
  }
  syncWorkflowCanvas();
  await updateBackendPolicy({ active_model: match.id });
  showToast(`Выбрана модель: ${match.id}`, 'success');
}

// ------------------------------------------------------------------------
// 7. Cascade Task Execution & Stop (Real SSE /v1/chat/completions)
// ------------------------------------------------------------------------
function runQuickPrompt(type) {
  const input = document.getElementById('prompt-input');
  if (!input) return;
  input.value = type === 'refactor'
    ? 'Проведи аудит и рефакторинг core/auth.py с проверкой токенов'
    : 'Сгенерируй Python-скрипт, проверь через Local Hard Gate и исправь при ошибке';
  input.focus();
}

function handlePromptSubmit(e) {
  e.preventDefault();
  const input = document.getElementById('prompt-input');
  if (!input) return;
  const text = input.value.trim();
  if (!text) return;
  input.value = '';
  startRealExecution(text);
}

function syncStopButtonState(backendBusy = null) {
  const stopBtn = document.getElementById('btn-stop-req');
  if (!stopBtn) return;
  const live = state.liveActivity || {};
  const liveActive = Boolean(
    (live.active_count && Number(live.active_count) > 0) ||
    (live.status && live.status !== 'IDLE')
  );
  const jobsActive = Boolean(state.activeJobs && Number(state.activeJobs) > 0);
  const busy = Boolean(state.isRunning || liveActive || jobsActive || backendBusy === true);
  stopBtn.disabled = !busy;
  stopBtn.classList.toggle('active', busy);
}

async function clearIdeFallbackNotice() {
  const banner = document.getElementById('ide-fallback-banner');
  if (banner) banner.classList.add('hidden');
  try {
    await fetch('/v1/ui/fallback-notice/clear', { method: 'POST' });
  } catch (e) {}
}

function renderIdeFallbackNotice(notice) {
  const banner = document.getElementById('ide-fallback-banner');
  const txt = document.getElementById('ide-fallback-banner-text');
  if (!banner || !txt) return;
  if (notice && notice.active) {
    txt.textContent = `Конвейер ZCA исчерпал доступные каналы (${notice.reason || 'сбой/кулдаун'}) — дальнейшая генерация передана агенту IDE.`;
    banner.classList.remove('hidden');
  } else {
    banner.classList.add('hidden');
  }
}

async function stopExecution() {
  if (state.abortController) {
    try { state.abortController.abort(); } catch (e) {}
  }
  try {
    const res = await fetch('/v1/ui/stop', { method: 'POST' });
    if (res.ok) {
      const data = await res.json();
      const total = Number(data.cancelled_pipelines || 0) + Number(data.cancelled_cascades || 0) + Number(data.stopped_requests || 0);
      showToast(total > 0 ? `Выполнение остановлено (задач/запросов: ${total})` : 'Команда остановки отправлена', 'warn');
    }
  } catch (e) {}
  state.activeJobs = 0;
  if (state.liveActivity) {
    state.liveActivity.active_count = 0;
    state.liveActivity.status = 'IDLE';
  }
  syncStopButtonState(false);
  fetchSystemStatus();
}

function renderTraces() {
  const badge = document.getElementById('trace-count-badge');
  if (badge) badge.textContent = String(state.traces.length);
  const list = document.getElementById('trace-stream');
  if (!list) return;
  if (!state.traces.length) {
    list.innerHTML = '<div style="font-size:11.5px;color:var(--text-muted);text-align:center;padding:12px;">Нет запусков в текущей сессии</div>';
    return;
  }
  list.innerHTML = state.traces.map(run => {
    const stCls = run.finalStatus === 'PASS' ? 'emerald' : run.finalStatus === 'ERROR' ? 'rose' : 'blue';
    const stage = run.stages[0] || {};
    return `
      <div class="trace-card">
        <div class="trace-card-head">
          <strong style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(run.prompt)}</strong>
          <div style="display:flex;align-items:center;gap:6px;flex-shrink:0;">
            <span class="field-hint">${escapeHtml(stage.model || '—')} · ${escapeHtml(stage.ttft || '')}</span>
            <span class="mini-badge ${stCls}">${escapeHtml(run.finalStatus)}</span>
          </div>
        </div>
        <div class="trace-payload">${escapeHtml(stage.payload || 'Ожидание ответа...')}</div>
      </div>
    `;
  }).join('');
}

async function startRealExecution(promptText) {
  if (state.isRunning) return;
  const sendBtn = document.getElementById('btn-send');
  const stopBtn = document.getElementById('btn-stop-req');

  if (!state.connectedModels.length) {
    showToast('Нет подключённых моделей. Перейдите в «Модели и пул».', 'warn');
    return;
  }

  state.isRunning = true;
  state.abortController = new AbortController();
  if (sendBtn) sendBtn.disabled = true;
  if (stopBtn) {
    stopBtn.disabled = false;
    stopBtn.classList.add('active');
  }

  const activeTarget = state.airGap
    ? (state.connectedModels.find(m => m.local)?.id || 'tier:local-fast')
    : (state.mode === 'cascade' ? 'cascade:architect' : (state.globalModel || state.connectedModels[0].id));

  const run = {
    id: 'run-' + Date.now(),
    prompt: promptText,
    finalStatus: 'RUNNING',
    stages: [{
      model: activeTarget,
      ttft: '...',
      payload: '',
    }],
  };
  state.traces.unshift(run);
  toggleTraceDrawer(true);
  renderTraces();
  syncWorkflowCanvas();

  const startTime = Date.now();
  try {
    const response = await fetch('/v1/chat/completions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-ZCA-Source': 'Web UI' },
      signal: state.abortController.signal,
      body: JSON.stringify({
        model: activeTarget,
        messages: [{ role: 'user', content: promptText }],
        stream: true,
      }),
    });

    if (!response.ok) {
      const errText = await response.text();
      run.finalStatus = 'ERROR';
      run.stages[0].payload = `Ошибка сервера (${response.status}): ${errText}`;
      return;
    }

    const zcaModel = response.headers.get('x-zca-model');
    if (zcaModel) run.stages[0].model = zcaModel;

    const reader = response.body.getReader();
    const decoder = new TextDecoder('utf-8');
    let buffer = '';
    let fullContent = '';
    let firstChunkTime = null;
    let streamError = null;

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (!firstChunkTime) {
        firstChunkTime = Date.now();
        run.stages[0].ttft = `${firstChunkTime - startTime}ms`;
      }
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop();
      for (const line of lines) {
        const trimmed = line.trim();
        if (!trimmed.startsWith('data: ')) continue;
        const jsonStr = trimmed.slice(6).trim();
        if (jsonStr === '[DONE]') continue;
        try {
          const parsed = JSON.parse(jsonStr);
          if (parsed.error) {
            streamError = typeof parsed.error === 'string' ? parsed.error : (parsed.error.message || JSON.stringify(parsed.error));
            break;
          }
          const chunk = parsed.choices?.[0]?.delta?.content || '';
          fullContent += chunk;
          run.stages[0].payload = fullContent;
        } catch (e) {}
      }
      if (streamError) break;
      renderTraces();
    }

    if (streamError) {
      run.finalStatus = 'ERROR';
      run.stages[0].payload = (fullContent ? fullContent + '\n\n' : '') + `[Ошибка]: ${streamError}`;
    } else {
      run.finalStatus = 'PASS';
    }
  } catch (err) {
    if (err.name === 'AbortError') {
      run.finalStatus = 'STOPPED';
      run.stages[0].payload += '\n[Остановлено пользователем]';
      showToast('Генерация остановлена', 'warn');
    } else {
      run.finalStatus = 'ERROR';
      run.stages[0].payload = `Сбой сети или шлюза: ${err.message}`;
    }
  } finally {
    state.isRunning = false;
    state.abortController = null;
    if (sendBtn) sendBtn.disabled = false;
    if (stopBtn) {
      stopBtn.disabled = true;
      stopBtn.classList.remove('active');
    }
    renderTraces();
    syncWorkflowCanvas();
    fetchSystemStatus();
  }
}

// ------------------------------------------------------------------------
// 8. Live Console, Mini SVG Charts & ActivityTracker SSE
// ------------------------------------------------------------------------
function renderLiveConsole() {
  const box = document.getElementById('activity-feed-list') || document.getElementById('live-console');
  if (!box) return;
  const events = state.activityEvents || [];
  if (!events.length) {
    box.innerHTML = '<div class="log-line"><span class="log-msg" style="color:var(--text-muted);">Ожидание событий шлюза...</span></div>';
    return;
  }
  box.innerHTML = events.slice(0, 30).reverse().map(ev => {
    const st = String(ev.status || 'info').toUpperCase();
    const cls = st === 'ERROR' ? 'err' : st === 'DONE' ? 'ok' : st === 'STREAMING' ? 'stream' : st === 'STARTED' ? 'ide' : 'warn';
    const tag = st === 'DONE' ? 'OK' : st === 'ERROR' ? 'ERR' : (ev.source || st);
    const target = ev.actual_target || ev.actual_model || ev.requested_model || ev.action || '—';
    const ttftPart = ev.ttft_ms != null ? ` · TTFT ${ev.ttft_ms}ms` : '';
    const durPart = ev.duration_ms != null ? ` · ${ev.duration_ms}ms` : '';
    const errPart = ev.error ? ` · ${ev.error}` : '';
    const msg = `${ev.source || 'API'} → ${target}${ttftPart}${durPart}${errPart}`;
    return `
      <div class="log-line">
        <span class="log-time">${escapeHtml(ev.time || '')}</span>
        <span class="log-tag ${cls}">[${escapeHtml(tag)}]</span>
        <span class="log-msg">${escapeHtml(msg)}</span>
      </div>
    `;
  }).join('');
  box.scrollTop = box.scrollHeight;
}

function renderMiniCharts() {
  const events = (state.activityEvents || []).filter(e => e.ttft_ms != null || e.duration_ms != null).slice(0, 12).reverse();
  const latArr = events.length ? events.map(e => Math.max(1, Number(e.ttft_ms ?? e.duration_ms ?? 0))) : [0, 0];
  const latSvg = document.getElementById('latency-svg');
  const latValEl = document.getElementById('metric-latency-val');
  const latAvgEl = document.getElementById('metric-latency-avg');

  if (latSvg) {
    const w = 220, h = 90, padY = 10;
    const maxLat = Math.max(...latArr, 100);
    const minLat = Math.min(...latArr, 0);
    const span = Math.max(maxLat - minLat, 20);
    const pts = latArr.map((v, i) => {
      const x = latArr.length === 1 ? w / 2 : (i / (latArr.length - 1)) * (w - 12) + 6;
      const y = h - padY - ((v - minLat) / span) * (h - padY * 2);
      return { x, y };
    });
    const poly = pts.map(p => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' ');
    const area = `${pts[0].x.toFixed(1)},${h} ${poly} ${pts[pts.length - 1].x.toFixed(1)},${h}`;
    latSvg.innerHTML = `
      <defs>
        <linearGradient id="latGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#2563EB" stop-opacity="0.16" />
          <stop offset="100%" stop-color="#2563EB" stop-opacity="0.0" />
        </linearGradient>
      </defs>
      <line x1="0" y1="24" x2="${w}" y2="24" stroke="#F1F5F9" stroke-width="1" />
      <line x1="0" y1="54" x2="${w}" y2="54" stroke="#F1F5F9" stroke-width="1" />
      <polygon points="${area}" fill="url(#latGrad)" />
      <polyline points="${poly}" fill="none" stroke="#2563EB" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" />
      ${pts.map((p, idx) => `<circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="${idx === pts.length - 1 ? 3.5 : 2}" fill="#FFFFFF" stroke="#2563EB" stroke-width="1.8" />`).join('')}
    `;
  }
  if (events.length) {
    const last = latArr[latArr.length - 1];
    const avg = Math.round(latArr.reduce((a, b) => a + b, 0) / latArr.length);
    if (latValEl) latValEl.textContent = `${last} ms`;
    if (latAvgEl) latAvgEl.textContent = String(avg);
  } else {
    if (latValEl) latValEl.textContent = '— ms';
    if (latAvgEl) latAvgEl.textContent = '—';
  }

  // Token throughput/history area chart from real historyItems
  const hist = (state.historyItems || []).slice(0, 12).reverse();
  const tokArr = hist.length ? hist.map(h => Math.max(0, Number(h.tokens_saved || h.prompt_tokens || h.total_tokens || 0))) : [0, state.metrics.tokensSaved || 0];
  const spdSvg = document.getElementById('speed-svg');
  if (spdSvg) {
    const w = 220, h = 90, padY = 10;
    const maxT = Math.max(...tokArr, 50);
    const spanT = Math.max(maxT, 10);
    const pts = tokArr.map((v, i) => {
      const x = tokArr.length === 1 ? w / 2 : (i / (tokArr.length - 1)) * (w - 12) + 6;
      const y = h - padY - (v / spanT) * (h - padY * 2);
      return { x, y };
    });
    const poly = pts.map(p => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' ');
    const area = `${pts[0].x.toFixed(1)},${h} ${poly} ${pts[pts.length - 1].x.toFixed(1)},${h}`;
    spdSvg.innerHTML = `
      <defs>
        <linearGradient id="spdGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#10B981" stop-opacity="0.28" />
          <stop offset="100%" stop-color="#10B981" stop-opacity="0.02" />
        </linearGradient>
      </defs>
      <line x1="0" y1="24" x2="${w}" y2="24" stroke="#F1F5F9" stroke-width="1" />
      <line x1="0" y1="54" x2="${w}" y2="54" stroke="#F1F5F9" stroke-width="1" />
      <polygon points="${area}" fill="url(#spdGrad)" />
      <polyline points="${poly}" fill="none" stroke="#10B981" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" />
      <circle cx="${pts[pts.length - 1].x.toFixed(1)}" cy="${pts[pts.length - 1].y.toFixed(1)}" r="3.5" fill="#10B981" stroke="#FFFFFF" stroke-width="1.5" />
    `;
  }
}

function renderMetrics() {
  const tEl = document.getElementById('metric-tokens');
  const ptEl = document.getElementById('metric-prompt-tokens');
  const ctEl = document.getElementById('metric-completion-tokens');
  const cEl = document.getElementById('metric-cost');
  const dEl = document.getElementById('metric-dlp');
  const pEl = document.getElementById('metric-actual-processed');
  const rEl = document.getElementById('session-req-count');
  if (tEl) tEl.textContent = (state.metrics.tokensSaved || 0).toLocaleString('ru-RU');
  if (ptEl) ptEl.textContent = (state.metrics.promptTokens || 0).toLocaleString('ru-RU');
  if (ctEl) ctEl.textContent = (state.metrics.completionTokens || 0).toLocaleString('ru-RU');
  if (cEl) cEl.textContent = '$' + (state.metrics.costSaved || 0).toFixed(2);
  if (dEl) dEl.textContent = String(state.metrics.dlpMasked || 0);
  if (pEl) pEl.textContent = (state.metrics.actualProcessed || 0).toLocaleString('ru-RU');
  if (rEl) rEl.textContent = String(state.metrics.totalRequests || state.activityEvents.length || 0);
}

function renderLiveActivityIndicator(live) {
  const pill = document.getElementById('live-activity-pill');
  const dot = document.getElementById('live-activity-dot');
  const txt = document.getElementById('live-activity-text');
  if (!pill || !dot || !txt) return;

  const isIdle = !live || !live.status || live.status === 'IDLE' || live.active_count === 0;
  if (isIdle) {
    pill.className = 'status-pill model-pill';
    dot.className = 'dot idle';
    txt.textContent = 'IDLE';
    const last = live?.last_completed;
    pill.title = last
      ? `IDLE · Последний: ${last.actual_target || last.requested_model || '—'} [${last.channel || '—'}]`
      : 'Шлюз свободен (IDLE)';
  } else {
    const target = live.actual_target || live.actual_model || live.requested_model || '...';
    const chan = live.channel || 'API';
    pill.className = 'status-pill model-pill streaming';
    dot.className = 'dot pulse';
    txt.textContent = `[${chan}] ${target}`;
    pill.title = `${live.status} · Источник: ${live.source || 'API'} → ${target}`;
  }
  syncWorkflowCanvas();
  syncStopButtonState();
}

let _expandedActivityErrors = new Set();

function toggleActivityErrorDetail(rowKey) {
  if (_expandedActivityErrors.has(rowKey)) {
    _expandedActivityErrors.delete(rowKey);
  } else {
    _expandedActivityErrors.add(rowKey);
  }
  renderFullLogsTable();
}

function openErrorInTerminal() {
  switchLogsMode('terminal');
  setLogsFilter('error');
}

function renderFullLogsTable() {
  const countBadge = document.getElementById('nav-logs-count');
  if (countBadge) countBadge.textContent = String((state.activityEvents || []).length);
  const tbody = document.getElementById('full-logs-tbody');
  if (!tbody) return;
  const events = state.activityEvents || [];
  if (!events.length) {
    tbody.innerHTML = '<tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:20px;">События ещё не зафиксированы</td></tr>';
    return;
  }
  tbody.innerHTML = events.slice(0, 80).map((ev, idx) => {
    const st = String(ev.status || 'info').toUpperCase();
    const isErr = st === 'ERROR';
    const stCls = st === 'DONE' ? 'emerald' : isErr ? 'rose' : st === 'STREAMING' ? 'blue' : 'amber';
    const reqM = ev.requested_model || '—';
    const actM = ev.actual_target || ev.actual_model || ev.action || '—';
    const timing = [ev.ttft_ms != null ? `TTFT ${ev.ttft_ms}ms` : null, ev.duration_ms != null ? `${ev.duration_ms}ms` : null].filter(Boolean).join(' · ') || '—';
    const rowKey = String(ev.req_id || ev.time || idx);
    const errText = ev.error || ev.detail || '';
    const isExpanded = isErr && _expandedActivityErrors.has(rowKey);
    const rowHtml = `
      <tr class="${isErr ? 'logs-error-row' : ''}" ${isErr ? `onclick="toggleActivityErrorDetail('${escapeHtml(rowKey)}')" title="Нажмите, чтобы раскрыть ошибку"` : ''}>
        <td style="font-family:var(--font-mono);color:var(--text-secondary);">${escapeHtml(ev.time || '')}</td>
        <td><span class="mini-badge blue">${escapeHtml(ev.source || 'API')}</span></td>
        <td style="font-family:var(--font-mono);">${escapeHtml(reqM)} → <strong>${escapeHtml(actM)}</strong></td>
        <td style="color:var(--text-secondary);">${escapeHtml(ev.channel || '—')}</td>
        <td style="font-family:var(--font-mono);">${escapeHtml(timing)}</td>
        <td><span class="mini-badge ${stCls}">${escapeHtml(st)}</span></td>
      </tr>
    `;
    if (!isExpanded) return rowHtml;
    return rowHtml + `
      <tr>
        <td colspan="6" style="padding:6px 12px 12px;">
          <div class="logs-error-detail-box">
            <span>${escapeHtml(errText || 'Подробности ошибки в терминале логов')}</span>
            <button type="button" class="btn btn-sm btn-primary" onclick="event.stopPropagation(); openErrorInTerminal()">Открыть в терминале</button>
          </div>
        </td>
      </tr>
    `;
  }).join('');
}

async function clearActivityFeed() {
  const btn = document.getElementById('btn-clear-activity-feed');
  if (btn) btn.disabled = true;
  try {
    const res = await fetch('/v1/ui/activity/clear', { method: 'POST' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    state.activityEvents = [];
    state.liveActivity = { status: 'IDLE' };
    renderLiveActivityIndicator(state.liveActivity);
    renderLiveConsole();
    renderFullLogsTable();
    renderMiniCharts();
    const countBadge = document.getElementById('nav-logs-count');
    if (countBadge) countBadge.textContent = '0';
    showToast('Журнал активности очищен', 'info');
  } catch (e) {
    showToast('Ошибка очистки журнала активности', 'err');
  } finally {
    if (btn) btn.disabled = false;
  }
}

let _logsPollTimer = null;
let _logsFilter = 'all'; // 'all' | 'zca_server' | 'local_llm' | 'error'
let _logsMode = 'terminal'; // 'terminal' | 'table'
let _realtimeLogsCache = [];
let _logsRequestGen = 0;

function switchLogsMode(mode) {
  _logsMode = mode === 'table' ? 'table' : 'terminal';
  const termPanel = document.getElementById('logs-panel-terminal');
  const tablePanel = document.getElementById('logs-panel-table');
  if (termPanel) termPanel.classList.toggle('hidden', _logsMode !== 'terminal');
  if (tablePanel) tablePanel.classList.toggle('hidden', _logsMode !== 'table');
  document.querySelectorAll('#logs-mode-switch [data-logs-mode]').forEach(btn => {
    const active = btn.dataset.logsMode === _logsMode;
    btn.classList.toggle('btn-primary', active);
    btn.classList.toggle('btn-ghost', !active);
  });
  if (_logsMode === 'terminal') {
    fetchRealtimeLogs();
  } else {
    renderFullLogsTable();
  }
}

function setLogsFilter(mode) {
  _logsFilter = mode || 'all';
  document.querySelectorAll('#logs-filter-bar [data-log-filter]').forEach(btn => {
    const active = btn.dataset.logFilter === _logsFilter;
    btn.classList.toggle('btn-primary', active);
    btn.classList.toggle('btn-ghost', !active);
  });
  fetchRealtimeLogs();
}

function startLogsPolling() {
  fetchRealtimeLogs();
  if (_logsPollTimer) clearInterval(_logsPollTimer);
  _logsPollTimer = setInterval(() => {
    if (state.activeView === 'logs') {
      fetchRealtimeLogs();
    } else {
      stopLogsPolling();
    }
  }, 1500);
}

function stopLogsPolling() {
  if (_logsPollTimer) {
    clearInterval(_logsPollTimer);
    _logsPollTimer = null;
  }
}

async function fetchRealtimeLogs() {
  const source = (_logsFilter === 'zca_server' || _logsFilter === 'local_llm') ? _logsFilter : 'all';
  const level = _logsFilter === 'error' ? 'error' : 'all';
  const reqGen = ++_logsRequestGen;
  try {
    const res = await fetch(`/api/logs?source=${encodeURIComponent(source)}&level=${encodeURIComponent(level)}&limit=300`);
    if (!res.ok) return;
    const data = await res.json();
    if (reqGen !== _logsRequestGen) return;
    _realtimeLogsCache = Array.isArray(data.logs) ? data.logs : [];
    renderLogsStatusBar(data);
    renderRealtimeLogsConsole(_realtimeLogsCache);
  } catch (e) {}
}

function renderLogsStatusBar(data) {
  const zcaEl = document.getElementById('logs-zca-status');
  const olEl = document.getElementById('logs-ollama-status');
  const vramEl = document.getElementById('logs-ollama-vram');
  const hintEl = document.getElementById('logs-storage-hint');
  if (zcaEl) {
    const ok = data?.zca_server_status === 'online';
    zcaEl.textContent = ok ? `ZCA: Online${data.version ? ' v' + data.version : ''}` : 'ZCA: Offline';
    zcaEl.className = `mini-badge ${ok ? 'emerald' : 'rose'}`;
  }
  const ol = data?.ollama || {};
  if (olEl) {
    olEl.textContent = ol.online ? 'Ollama: Online' : 'Ollama: Offline';
    olEl.className = `mini-badge ${ol.online ? 'emerald' : 'rose'}`;
  }
  if (vramEl) {
    const loaded = Array.isArray(ol.loaded_models) ? ol.loaded_models : [];
    if (!ol.online) {
      vramEl.textContent = 'Локальный сервер не запущен';
    } else if (loaded.length) {
      vramEl.textContent = `В памяти: ${loaded.map(m => m.status_label ? `${m.name} [${m.status_label}]` : m.name).join(', ')}`;
    } else {
      const inst = Array.isArray(ol.installed_models) ? ol.installed_models.length : 0;
      vramEl.textContent = inst ? `Готов (моделей: ${inst}, VRAM свободна)` : 'Онлайн (нет моделей в VRAM)';
    }
  }
  if (hintEl && data) {
    const total = data.total_stored ?? _realtimeLogsCache.length;
    hintEl.textContent = data.persisted
      ? `Сохранено на диске · записей: ${total}`
      : `В памяти · записей: ${total}`;
  }
}

function renderRealtimeLogsConsole(rows) {
  const box = document.getElementById('realtime-logs-console');
  if (!box) return;
  if (!rows || !rows.length) {
    box.innerHTML = '<div class="log-empty-state">Записи по выбранному фильтру отсутствуют</div>';
    return;
  }
  const prevAtBottom = (box.scrollHeight - box.scrollTop - box.clientHeight) < 36;
  box.innerHTML = rows.map(r => {
    const lvl = String(r.level || 'INFO').toUpperCase();
    const lvlCls = lvl === 'ERROR' ? 'log-lvl-error' : (lvl === 'WARN' ? 'log-lvl-warn' : 'log-lvl-info');
    const srcLabel = r.source === 'local_llm' ? 'local_llm' : 'zca_server';
    const srcCls = r.source === 'local_llm' ? 'log-src-llm' : 'log-src-zca';
    return `<div class="log-line ${lvlCls}"><span class="log-time">${escapeHtml(r.time || '')}</span><span class="log-src ${srcCls}">${escapeHtml(srcLabel)}</span><span class="log-lvl">${escapeHtml(lvl)}</span><span class="log-msg">${escapeHtml(r.message || '')}</span></div>`;
  }).join('');

  const autoScroll = document.getElementById('logs-autoscroll-toggle')?.checked ?? true;
  if (autoScroll && (prevAtBottom || box.scrollTop === 0)) {
    box.scrollTop = box.scrollHeight;
  }
}

async function copyRealtimeLogs() {
  const text = (_realtimeLogsCache || [])
    .map(r => `[${r.timestamp || r.time || ''}] [${r.source}] [${r.level}] ${r.message || ''}`)
    .join('\n');
  if (!text) {
    showToast('Нет записей для копирования', 'warn');
    return;
  }
  try {
    await navigator.clipboard.writeText(text);
    showToast(`Скопировано строк: ${_realtimeLogsCache.length}`, 'success');
  } catch (e) {
    showToast('Не удалось скопировать в буфер', 'err');
  }
}

function exportRealtimeLogs() {
  const source = (_logsFilter === 'zca_server' || _logsFilter === 'local_llm') ? _logsFilter : 'all';
  const level = _logsFilter === 'error' ? 'error' : 'all';
  window.open(`/api/logs/export?source=${encodeURIComponent(source)}&level=${encodeURIComponent(level)}`, '_blank');
}

async function clearRealtimeLogs() {
  const source = (_logsFilter === 'zca_server' || _logsFilter === 'local_llm') ? _logsFilter : 'all';
  const btn = document.getElementById('btn-clear-realtime-logs');
  const origLabel = btn ? btn.textContent : 'Очистить';
  if (btn) {
    btn.disabled = true;
    btn.textContent = 'Очистка...';
  }
  _logsRequestGen += 1;
  try {
    const res = await fetch(`/api/logs/clear?source=${encodeURIComponent(source)}`, { method: 'POST' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const removed = Number(data?.removed ?? 0);
    const remaining = Number(data?.remaining ?? 0);
    _realtimeLogsCache = [];
    renderRealtimeLogsConsole([]);
    const hintEl = document.getElementById('logs-storage-hint');
    if (hintEl) {
      hintEl.textContent = data?.cleared_disk
        ? `Сохранено на диске · записей: ${remaining}`
        : `В памяти · записей: ${remaining}`;
    }
    showToast(removed > 0 ? `Логи очищены (удалено ${removed})` : 'Логи уже пусты', 'info');
  } catch (e) {
    showToast('Ошибка очистки логов', 'err');
  } finally {
    if (btn) {
      btn.textContent = origLabel || 'Очистить';
      btn.disabled = false;
    }
  }
}

function connectActivityStream() {
  if (typeof EventSource === 'undefined') return;
  if (_activityEventSource) {
    try { _activityEventSource.close(); } catch (e) {}
  }
  try {
    const es = new EventSource('/v1/ui/activity/stream');
    _activityEventSource = es;
    es.addEventListener('snapshot', e => {
      try {
        const data = JSON.parse(e.data);
        if (data.live) {
          state.liveActivity = data.live;
          renderLiveActivityIndicator(data.live);
        }
        if (Array.isArray(data.events)) {
          state.activityEvents = data.events;
          renderLiveConsole();
          renderFullLogsTable();
          renderMiniCharts();
        }
      } catch (err) {}
    });
    es.addEventListener('activity', e => {
      try {
        const data = JSON.parse(e.data);
        if (data.live) {
          state.liveActivity = data.live;
          renderLiveActivityIndicator(data.live);
        }
        if (data.event) {
          state.activityEvents = [data.event, ...(state.activityEvents || [])].slice(0, 80);
          if (data.event.status === 'done') {
            const pt = Number(data.event.prompt_tokens || 0);
            const ct = Number(data.event.completion_tokens || 0);
            const sv = Number(data.event.tokens_saved || 0);
            state.metrics.promptTokens = (state.metrics.promptTokens || 0) + pt;
            state.metrics.completionTokens = (state.metrics.completionTokens || 0) + ct;
            state.metrics.actualProcessed = (state.metrics.actualProcessed || 0) + pt + ct;
            state.metrics.tokensSaved = (state.metrics.tokensSaved || 0) + sv;
            state.metrics.totalRequests = (state.metrics.totalRequests || 0) + 1;
            renderMetrics();
          }
          renderLiveConsole();
          renderFullLogsTable();
          renderMiniCharts();
        }
        updateCanvasFlowFromActivity(data.live, data.event);
        if (data.event && (data.event.status === 'done' || data.event.status === 'error')) {
          setTimeout(fetchSystemStatus, 300);
          setTimeout(fetchRealHistory, 350);
        }
      } catch (err) {}
    });
    es.onerror = () => {
      try { es.close(); } catch (e) {}
      _activityEventSource = null;
      setTimeout(connectActivityStream, 3000);
    };
  } catch (e) {}
}

// ------------------------------------------------------------------------
// 9. System Status Poller (/v1/ui/status)
// ------------------------------------------------------------------------
async function fetchSystemStatus() {
  try {
    const res = await fetch('/v1/ui/status');
    if (!res.ok) return;
    const data = await res.json();

    const connPill = document.getElementById('header-conn-pill');
    const connText = document.getElementById('header-conn-text');
    if (connPill && connText) {
      connPill.className = 'status-pill connected';
      connText.textContent = 'Connected';
    }
    const listenBadge = document.getElementById('server-listen-badge');
    if (listenBadge) {
      listenBadge.textContent = 'Online';
      listenBadge.className = 'mini-badge emerald';
    }

    if (data.version) {
      const vEl = document.getElementById('app-version-badge');
      if (vEl) vEl.textContent = `v${data.version}`;
    }

    if (data.savings) {
      state.metrics.promptTokens = Number(data.savings.prompt_tokens || state.metrics.promptTokens || 0);
      state.metrics.completionTokens = Number(data.savings.completion_tokens || state.metrics.completionTokens || 0);
      state.metrics.tokensSaved = data.savings.tokens_saved !== undefined ? data.savings.tokens_saved : (data.savings.total_tokens || 0);
      state.metrics.actualProcessed = data.savings.total_tokens || 0;
      state.metrics.costSaved = data.savings.total_saved_usd || 0.0;
      state.metrics.dlpMasked = data.savings.dlp_masked || 0;
      state.metrics.reworkLoops = data.savings.rework_loops || 0;
      state.metrics.totalRequests = data.savings.total_requests || 0;
      renderMetrics();
    }

    updateAdminSection(data);

    if (data.ollama) {
      state.ollamaOnline = Boolean(data.ollama.online);
      state.ollamaModels = Array.isArray(data.ollama.models) ? data.ollama.models.filter(isChatOrCodeModel) : [];
    }

    if (data.hardware) {
      state.hardware = data.hardware;
      renderHardwareManual(data.hardware);
    }

    const footerOllama = document.getElementById('footer-ollama-status');
    const footerTag = document.getElementById('footer-ollama-tag');
    if (footerOllama) {
      footerOllama.textContent = data.hardware?.display_footer || (state.ollamaOnline ? `Ollama (${state.ollamaModels[0] || 'online'})` : 'Ollama (офлайн)');
    }
    if (footerTag) {
      footerTag.textContent = state.ollamaOnline ? 'Online' : 'Offline';
      footerTag.style.color = state.ollamaOnline ? 'var(--accent-emerald-dark)' : 'var(--text-muted)';
    }

    const vramText = document.getElementById('vram-text');
    const vramFill = document.getElementById('vram-fill');
    const gpuLabel = document.getElementById('gpu-name-label');
    if (gpuLabel && data.hardware?.gpu_name) {
      gpuLabel.textContent = data.hardware.gpu_name;
    }
    if (vramText && vramFill) {
      const totalGb = Number(data.hardware?.vram_gb || data.hardware?.ram_gb || 0);
      if (totalGb > 0) {
        vramText.textContent = `${totalGb} GB`;
        vramFill.style.width = state.ollamaOnline ? '65%' : '15%';
      } else {
        vramText.textContent = state.ollamaOnline ? 'Active' : 'Idle';
        vramFill.style.width = state.ollamaOnline ? '50%' : '5%';
      }
    }

    if (data.policies) {
      const p = data.policies;
      if (typeof p.dlp_enabled === 'boolean') {
        state.dlpEnabled = p.dlp_enabled;
        const el = document.getElementById('toggle-dlp');
        if (el) el.checked = p.dlp_enabled;
      }
      if (typeof p.compression_enabled === 'boolean') {
        state.irEnabled = p.compression_enabled;
        const el = document.getElementById('toggle-ir');
        if (el) el.checked = p.compression_enabled;
        const irLbl = document.getElementById('inspector-ir-level');
        if (irLbl) irLbl.textContent = p.compression_enabled ? 'L2 Symbolic DSL' : 'Выкл.';
      }
      if (typeof p.air_gapped === 'boolean') {
        state.airGap = p.air_gapped;
        const tb = document.getElementById('toggle-airgap');
        const dlp = document.getElementById('dlp-pol-airgap');
        if (tb) tb.checked = p.air_gapped;
        if (dlp) dlp.checked = p.air_gapped;
        const zone = document.getElementById('inspector-routing-zone');
        if (zone) zone.textContent = p.air_gapped ? 'Strict Local' : 'Hybrid';
      }
      if (typeof p.breakpoint_enabled === 'boolean') {
        state.breakpointEnabled = p.breakpoint_enabled;
        const bp = document.getElementById('btn-breakpoint');
        if (bp) bp.checked = p.breakpoint_enabled;
      }
      const offloadVal = typeof data.offloading_enabled === 'boolean'
        ? data.offloading_enabled
        : (typeof p.offloading_enabled === 'boolean' ? p.offloading_enabled : null);
      if (offloadVal !== null) {
        applyOffloadingUI(offloadVal);
      }
      if (typeof data.auto_launch_browser === 'boolean' || data.detected_browser) {
        applyBrowserAutolaunchUI(data.auto_launch_browser, data.detected_browser);
      }
      state.bridgeConnected = Boolean(data.bridge_connected);
      state.cdpReady = Boolean(data.cdp_ready);
      updateChannelsSummary();
      if (typeof data.auto_launch_ollama === 'boolean') {
        applyOllamaAutolaunchUI(data.auto_launch_ollama);
      }
      if (typeof data.local_llm_enabled === 'boolean') {
        applyLocalLlmUI(data.local_llm_enabled, data.local_llm_status);
      }
      if (data.local_llm_profile) {
        applyLocalLlmProfileUI(data.local_llm_profile, data.local_llm_eco_num_ctx);
      }
      if (data.ollama) {
        applyLocalLlmPlacementUI(data.ollama);
      }
      if (typeof data.antigravity_enabled === 'boolean') {
        applyAntigravityUI(data.antigravity_enabled, data.antigravity_status, data.ide_auto_connect_policy);
      }
      if (data.logging && typeof data.logging.enabled === 'boolean') {
        applyLoggingSettingsUI(data.logging.enabled, data.logging.level);
      }
      if (data.port) {
        applyGatewayPortUI(Number(data.port));
      }
      if (p.mode && p.mode !== state.mode) {
        state.mode = p.mode;
        applyModeButtonsUI(p.mode);
      }
      if (p.max_rework_iterations != null) {
        state.maxRework = p.max_rework_iterations;
        const rw = document.getElementById('rework-val');
        if (rw) rw.textContent = String(p.max_rework_iterations);
      }
      if (p.active_model && p.active_model !== state.globalModel && state.connectedModels.some(m => m.id === p.active_model)) {
        state.globalModel = p.active_model;
        const gSel = document.getElementById('global-model-select');
        if (gSel) gSel.value = p.active_model;
      }
      syncWorkflowCanvas();
    }

    state.activeJobs = Number(data.active_jobs || 0);
    renderIdeFallbackNotice(data.ide_fallback_notice || null);
    if (data.activity) {
      state.liveActivity = data.activity;
      renderLiveActivityIndicator(data.activity);
    } else {
      syncStopButtonState();
    }
    if (data.quotas) {
      const prevHidden = JSON.stringify(state.quotas?.hidden_zero_quota_models || []);
      state.quotas = data.quotas;
      const nextHidden = JSON.stringify(state.quotas?.hidden_zero_quota_models || []);
      if (prevHidden !== nextHidden) {
        syncConnectedModels();
      }
      if (state.activeView === 'models') {
        renderAccountsTable();
      }
      renderZeroQuotaFooter();
    }
    if (data.bridge_usage) {
      state.bridgeUsage = data.bridge_usage;
      renderBridgeUsage();
    }
    if (Array.isArray(data.recent_activity) && (!state.activityEvents || !state.activityEvents.length)) {
      state.activityEvents = data.recent_activity;
      renderLiveConsole();
      renderFullLogsTable();
      renderMiniCharts();
    }
  } catch (err) {
    const connPill = document.getElementById('header-conn-pill');
    const connText = document.getElementById('header-conn-text');
    if (connPill && connText) {
      connPill.className = 'status-pill offline';
      connText.textContent = 'Offline';
    }
    const listenBadge = document.getElementById('server-listen-badge');
    if (listenBadge) {
      listenBadge.textContent = 'Offline';
      listenBadge.className = 'mini-badge rose';
    }
  }
}

// ------------------------------------------------------------------------
// 10. Models & QuotaMesh Pool + Universal API Modal
// ------------------------------------------------------------------------
function updateChannelsSummary() {
  const apiCount = state.accounts.filter(
    a => (a.channel === 'API' || a.kind === 'api_key' || a.auth_type === 'api_key') && a.status === 'active'
  ).length;
  const activeWebAccounts = state.accounts.filter(
    a => (a.kind === 'web_session' || a.auth_type === 'browser_session' || a.auth_type === 'gemini_web_cookies') && a.status === 'active'
  ).length;
  const webCount = Math.max(activeWebAccounts, (state.bridgeConnected || state.cdpReady) ? 1 : 0);
  const gpuCount = state.ollamaOnline ? Math.max(1, state.ollamaModels.length ? 1 : 0) : 0;
  const el = document.getElementById('channels-summary');
  if (el) el.textContent = `API: ${apiCount} · GPU: ${gpuCount} · Web: ${webCount}`;
  const navBadge = document.getElementById('nav-models-count');
  if (navBadge) navBadge.textContent = String(state.accounts.length);
}

function applyOffloadingUI(enabled) {
  const isOn = Boolean(enabled);
  state.offloadingEnabled = isOn;
  const cb = document.getElementById('toggle-offloading');
  if (cb) cb.checked = isOn;
  const badge = document.getElementById('offloading-status-badge');
  if (badge) {
    badge.textContent = isOn ? 'ВКЛ' : 'ВЫКЛ';
    badge.className = `mini-badge ${isOn ? 'emerald' : 'slate'}`;
  }
}

async function toggleOffloading(enabled) {
  const targetState = Boolean(enabled);
  try {
    const res = await fetch('/v1/ui/offloading', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: targetState }),
    });
    const d = await res.json();
    if (!res.ok) throw new Error(d.detail || `HTTP ${res.status}`);
    applyOffloadingUI(Boolean(d.offloading_enabled));
    showToast(`MCP Offload: ${d.offloading_enabled ? 'включён' : 'выключен'}`, 'success');
  } catch (err) {
    applyOffloadingUI(!targetState);
    showToast('Ошибка переключения MCP Offload: ' + err.message, 'err');
  }
}

function applyBrowserAutolaunchUI(enabled, detected) {
  if (typeof enabled === 'boolean') {
    state.autoLaunchBrowser = enabled;
    const cb = document.getElementById('toggle-browser-autolaunch');
    if (cb) cb.checked = enabled;
  }
  if (detected !== undefined && detected !== null) {
    state.detectedBrowser = detected;
  }
  const badge = document.getElementById('detected-browser-badge');
  if (badge) {
    const db = state.detectedBrowser;
    if (db && db.detected && db.name) {
      const stateSuffix = db.running ? ' · активен' : '';
      badge.innerHTML = `Браузер: ${escapeHtml(db.name)}${escapeHtml(stateSuffix)}`;
      badge.className = `mini-badge ${db.running ? 'emerald' : 'blue'}`;
      if (db.executable) badge.title = String(db.executable);
    } else {
      badge.textContent = 'Браузер: не найден';
      badge.className = 'mini-badge amber';
    }
  }
}

async function toggleBrowserAutolaunch(enabled) {
  const targetState = Boolean(enabled);
  try {
    const res = await fetch('/v1/ui/browser-autolaunch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: targetState }),
    });
    const d = await res.json();
    if (!res.ok) throw new Error(d.detail || `HTTP ${res.status}`);
    applyBrowserAutolaunchUI(Boolean(d.auto_launch_browser));
    showToast(`Автоподъём браузера: ${d.auto_launch_browser ? 'включён' : 'выключен'}`, 'success');
  } catch (err) {
    applyBrowserAutolaunchUI(!targetState);
    showToast('Ошибка переключения автоподъёма: ' + err.message, 'err');
  }
}

function applyGatewayPortUI(port) {
  const p = Number(port) || 8000;
  state.gatewayPort = p;
  const hostPort = `127.0.0.1:${p}`;
  const adminEp = document.getElementById('admin-server-endpoint');
  if (adminEp) adminEp.textContent = hostPort;
  const footerEp = document.getElementById('footer-endpoint-text');
  if (footerEp) footerEp.textContent = hostPort;
  const nodeSub = document.getElementById('node-input-sub');
  if (nodeSub) nodeSub.textContent = `${hostPort}/v1 & /mcp`;
  const teleEp = document.getElementById('tele-endpoint');
  if (teleEp) teleEp.textContent = hostPort;
  const ideBadge = document.getElementById('ide-gateway-port-badge');
  if (ideBadge) ideBadge.textContent = hostPort;
  const baseText = document.getElementById('ide-base-url-text');
  if (baseText) baseText.textContent = `http://${hostPort}/v1`;
  const mcpText = document.getElementById('ide-mcp-url-text');
  if (mcpText) mcpText.textContent = `http://${hostPort}/mcp`;
  const mcpBlock = document.getElementById('mcp-json-block');
  if (mcpBlock) {
    mcpBlock.textContent = JSON.stringify({
      mcpServers: {
        'zero-copy-agent': {
          url: `http://${hostPort}/mcp`,
          transport: 'http',
          headers: { Authorization: 'Bearer sk-zero-copy' },
        },
      },
    }, null, 2);
  }
  const epSummary = document.getElementById('setting-endpoints-summary');
  if (epSummary) {
    epSummary.textContent = `API: http://${hostPort}/v1 · MCP: http://${hostPort}/mcp · SSE: http://${hostPort}/sse · Docs: http://${hostPort}/docs`;
  }
}

function applyLocalLlmUI(enabled, statusLabel) {
  if (typeof enabled === 'boolean') {
    state.localLlmEnabled = enabled;
    const cb1 = document.getElementById('toggle-local-llm-enabled');
    if (cb1) cb1.checked = enabled;
    const cb2 = document.getElementById('setting-local-llm-enabled');
    if (cb2) cb2.checked = enabled;
  }
  const badge = document.getElementById('local-llm-user-status');
  if (badge) {
    if (state.localLlmEnabled === false || statusLabel === 'disabled_by_user') {
      badge.textContent = 'Отключена пользователем';
      badge.className = 'mini-badge slate';
    } else if (statusLabel === 'online') {
      badge.textContent = 'Ollama: онлайн';
      badge.className = 'mini-badge emerald';
    } else if (statusLabel === 'not_installed') {
      badge.textContent = 'Ollama не установлена';
      badge.className = 'mini-badge amber';
    } else {
      badge.textContent = 'Ollama: офлайн';
      badge.className = 'mini-badge slate';
    }
  }
}

function applyLoggingSettingsUI(enabled, level) {
  const cb = document.getElementById('setting-logging-enabled');
  if (cb && typeof enabled === 'boolean') cb.checked = enabled;
  const sel = document.getElementById('setting-logging-level');
  if (sel && level) sel.value = String(level).toUpperCase();
}

async function loadPersistedSettings() {
  try {
    const res = await fetch('/v1/ui/settings');
    if (!res.ok) return;
    const d = await res.json();
    const activePort = Number(d.active_port || d.server_port || 8000);
    const configuredPort = Number(d.server_port || activePort);
    applyGatewayPortUI(activePort);
    const portInput = document.getElementById('setting-server-port');
    if (portInput && document.activeElement !== portInput) {
      portInput.value = String(configuredPort);
    }
    const notice = document.getElementById('setting-port-notice');
    if (notice) {
      const notes = [];
      if (d.restart_required) {
        notes.push(`Сохранён порт ${configuredPort} (сейчас активен ${activePort}) — требуется перезапуск.`);
      }
      if (Array.isArray(d.port_warnings)) {
        notes.push(...d.port_warnings);
      }
      if (notes.length > 0) {
        notice.textContent = notes.join(' ');
        notice.classList.remove('hidden');
      } else {
        notice.textContent = '';
        notice.classList.add('hidden');
      }
    }
    applyLocalLlmUI(Boolean(d.local_llm_enabled), d.local_llm_enabled ? undefined : 'disabled_by_user');
    if (d.local_llm_profile) {
      applyLocalLlmProfileUI(d.local_llm_profile, d.local_llm_eco_num_ctx);
    }
    if (typeof d.antigravity_enabled === 'boolean') {
      applyAntigravityUI(d.antigravity_enabled, d.antigravity_status, d.ide_auto_connect_policy);
    }
    applyOllamaAutolaunchUI(Boolean(d.auto_launch_ollama));
    applyLoggingSettingsUI(Boolean(d.logging_enabled), d.logging_level || 'INFO');
    const jsonlCb = document.getElementById('ws-jsonl-toggle');
    if (jsonlCb && typeof d.web_sessions_jsonl_enabled === 'boolean') {
      jsonlCb.checked = d.web_sessions_jsonl_enabled;
    }
  } catch (e) {}
}

async function saveServerPort(andRestart) {
  const portInput = document.getElementById('setting-server-port');
  const notice = document.getElementById('setting-port-notice');
  const rawVal = portInput ? Number(portInput.value) : 8000;
  if (!Number.isInteger(rawVal) || rawVal < 1 || rawVal > 65535) {
    showToast('Порт должен быть целым числом от 1 до 65535', 'err');
    return;
  }
  try {
    const res = await fetch('/v1/ui/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ server_port: rawVal }),
    });
    const d = await res.json();
    if (!res.ok || d.ok === false) {
      throw new Error(d.error || d.detail || `HTTP ${res.status}`);
    }
    const notes = [];
    if (Array.isArray(d.warnings) && d.warnings.length) notes.push(...d.warnings);
    if (d.restart_required && !andRestart) {
      notes.push(`Порт ${d.server_port} сохранён. Перезапустите приложение, чтобы применить его (сейчас активен ${d.active_port}).`);
    }
    if (notice) {
      notice.textContent = notes.join(' ');
      notice.classList.toggle('hidden', notes.length === 0);
    }
    if (andRestart) {
      const rRes = await fetch('/v1/app/restart', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ port: d.server_port }),
      });
      const rData = await rRes.json();
      if (rData.manual_restart) {
        showToast(rData.message || `Порт ${d.server_port} сохранён — перезапустите процесс`, 'info');
      } else {
        showToast(rData.message || `Перезапуск на порту ${d.server_port}...`, 'success');
        setTimeout(() => {
          window.location.href = `http://127.0.0.1:${d.server_port}/`;
        }, 2500);
      }
    } else {
      showToast(`Порт ${d.server_port} сохранён`, 'success');
    }
  } catch (err) {
    showToast('Ошибка сохранения порта: ' + err.message, 'err');
  }
}

async function toggleLocalLlmEnabled(enabled) {
  const targetState = Boolean(enabled);
  try {
    const res = await fetch('/v1/ui/local-llm/toggle', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: targetState }),
    });
    const d = await res.json();
    if (!res.ok || d.ok === false) throw new Error(d.error || d.detail || `HTTP ${res.status}`);
    applyLocalLlmUI(Boolean(d.local_llm_enabled), d.local_llm_status);
    showToast(`Локальная LLM (Ollama): ${d.local_llm_enabled ? 'включена' : 'отключена пользователем'}`, 'success');
    fetchSystemStatus();
  } catch (err) {
    applyLocalLlmUI(!targetState);
    showToast('Ошибка переключения локальной LLM: ' + err.message, 'err');
  }
}

function applyLocalLlmProfileUI(profile, ecoNumCtx) {
  const norm = ['auto', 'eco', 'performance'].includes(String(profile || '').toLowerCase())
    ? String(profile).toLowerCase()
    : 'auto';
  state.localLlmProfile = norm;
  const s1 = document.getElementById('local-llm-profile-select');
  if (s1 && document.activeElement !== s1) s1.value = norm;
  const s2 = document.getElementById('setting-local-llm-profile');
  if (s2 && document.activeElement !== s2) s2.value = norm;
  const ctxInput = document.getElementById('setting-local-llm-eco-ctx');
  if (ctxInput && ecoNumCtx !== undefined && ecoNumCtx !== null && document.activeElement !== ctxInput) {
    ctxInput.value = String(ecoNumCtx);
  }
}

function applyLocalLlmPlacementUI(ollamaObj) {
  const badge = document.getElementById('local-llm-placement-badge');
  const hintEl = document.getElementById('local-llm-placement-hint');
  if (!ollamaObj || typeof ollamaObj !== 'object') return;
  const pl = ollamaObj.placement || ollamaObj.last_placement || null;
  if (badge) {
    if (!ollamaObj.online || ollamaObj.disabled_by_user || !pl || !pl.status_label || pl.placement === 'idle') {
      badge.classList.add('hidden');
      badge.textContent = '';
    } else {
      const cls = (pl.placement === 'gpu' || pl.placement === 'unified_memory')
        ? 'emerald'
        : (pl.placement === 'hybrid' || pl.placement === 'cpu_igpu' ? 'amber' : 'slate');
      const spd = (pl.tok_per_sec !== null && pl.tok_per_sec !== undefined) ? ` · ${pl.tok_per_sec} tok/s` : '';
      const modPrefix = pl.model ? `${pl.model}: ` : '';
      badge.textContent = `${modPrefix}${pl.status_label}${spd}`;
      badge.className = `mini-badge ${cls}`;
    }
  }
  if (hintEl) {
    const hintText = ollamaObj.placement_hint || (pl && pl.hint) || '';
    if (hintText) {
      hintEl.textContent = hintText;
      hintEl.classList.remove('hidden');
    } else {
      hintEl.textContent = '';
      hintEl.classList.add('hidden');
    }
  }
}

async function setLocalLlmProfile(profile, ecoNumCtx) {
  const norm = String(profile || 'auto').toLowerCase();
  const payload = { profile: norm };
  if (ecoNumCtx !== undefined && ecoNumCtx !== null) {
    payload.eco_num_ctx = Number(ecoNumCtx);
  }
  try {
    const res = await fetch('/v1/ui/local-llm/profile', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const d = await res.json();
    if (!res.ok || d.ok === false) throw new Error(d.error || d.detail || `HTTP ${res.status}`);
    applyLocalLlmProfileUI(d.local_llm_profile, d.local_llm_eco_num_ctx);
    const labelMap = { auto: 'Авто', eco: 'Бережный (eco)', performance: 'Максимум (performance)' };
    showToast(`Профиль локальной LLM: ${labelMap[d.local_llm_profile] || d.local_llm_profile}`, 'success');
    fetchSystemStatus();
  } catch (err) {
    showToast('Ошибка смены профиля локальной LLM: ' + err.message, 'err');
  }
}

async function saveLocalLlmEcoCtx(rawVal) {
  const parsed = Number(rawVal);
  const clamped = Number.isFinite(parsed) ? Math.max(512, Math.min(32768, Math.round(parsed))) : 4096;
  await setLocalLlmProfile(state.localLlmProfile || 'auto', clamped);
}

function applyAntigravityUI(enabled, statusLabel, policy) {
  if (typeof enabled === 'boolean') {
    state.antigravityEnabled = enabled;
    const cb1 = document.getElementById('toggle-antigravity-enabled');
    if (cb1) cb1.checked = enabled;
    const cb2 = document.getElementById('setting-antigravity-enabled');
    if (cb2) cb2.checked = enabled;
  }
  const badge = document.getElementById('antigravity-status-badge');
  if (badge) {
    if (state.antigravityEnabled === false || statusLabel === 'disabled_by_user') {
      badge.textContent = 'Отключено пользователем';
      badge.className = 'mini-badge slate';
    } else {
      badge.textContent = 'ВКЛ';
      badge.className = 'mini-badge emerald';
    }
  }
  const polSel = document.getElementById('ide-auto-connect-policy');
  if (polSel && policy && document.activeElement !== polSel) {
    polSel.value = policy;
  }
}

async function toggleAntigravityEnabled(enabled) {
  const targetState = Boolean(enabled);
  try {
    const res = await fetch('/v1/ui/antigravity/toggle', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: targetState }),
    });
    const d = await res.json();
    if (!res.ok || d.ok === false) throw new Error(d.error || d.detail || `HTTP ${res.status}`);
    applyAntigravityUI(Boolean(d.antigravity_enabled), d.antigravity_status, d.auto_connect_policy);
    showToast(`Подключение к Antigravity: ${d.antigravity_enabled ? 'включено' : 'отключено пользователем'}`, 'success');
    fetchSystemStatus();
    refreshIdeDiscovery();
    fetchIdeIntegrations();
  } catch (err) {
    applyAntigravityUI(!targetState);
    showToast('Ошибка переключения Antigravity: ' + err.message, 'err');
  }
}

async function saveIdeAutoConnectPolicy(policy) {
  try {
    const res = await fetch('/v1/ui/ide-settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ auto_connect_policy: policy }),
    });
    const d = await res.json();
    if (!res.ok || d.ok === false) throw new Error(d.error || d.detail || `HTTP ${res.status}`);
    applyAntigravityUI(Boolean(d.antigravity_enabled), d.antigravity_status, d.auto_connect_policy);
    showToast(`Политика автоподключения IDE: ${d.auto_connect_policy}`, 'success');
    refreshIdeDiscovery();
  } catch (err) {
    showToast('Ошибка сохранения политики IDE: ' + err.message, 'err');
  }
}

async function refreshIdeDiscovery() {
  const summaryEl = document.getElementById('ide-discovery-summary');
  try {
    const res = await fetch('/v1/ui/ide-discovery');
    if (!res.ok) return;
    const d = await res.json();
    applyAntigravityUI(Boolean(d.antigravity_enabled), d.antigravity_enabled ? 'enabled' : 'disabled_by_user', d.policy);
    if (summaryEl) {
      const ides = Array.isArray(d.ides) ? d.ides : [];
      const installed = ides.filter(x => x.installed).map(x => x.id);
      const active = Array.isArray(d.active_ides) ? d.active_ides : [];
      const agItem = ides.find(x => x.id === 'antigravity');
      const agText = agItem ? `Antigravity: ${agItem.status}` : 'Antigravity: —';
      summaryEl.textContent = `${agText} · Найдены: ${installed.length ? installed.join(', ') : 'нет'} · Активны: ${active.length ? active.join(', ') : 'нет'}`;
    }
  } catch (e) {}
}

let _ollamaInstallTimer = null;

function _stopOllamaInstallTimer() {
  if (_ollamaInstallTimer) {
    clearInterval(_ollamaInstallTimer);
    _ollamaInstallTimer = null;
  }
}

function _renderOllamaInstallState(st) {
  const btn = document.getElementById('btn-install-ollama-service');
  const cancelBtn = document.getElementById('btn-cancel-ollama-install');
  const wrap = document.getElementById('ollama-install-progress-wrap');
  const bar = document.getElementById('ollama-install-progress-bar');
  const statusEl = document.getElementById('ollama-install-status');
  if (!st) return;

  const isActive = Boolean(st.active);
  const instOk = st.install_ok !== undefined ? st.install_ok : st.ok;
  const pct = Math.max(0, Math.min(100, Number(st.percent || 0)));
  if (wrap) {
    if (isActive || st.done || st.detail || st.error) {
      wrap.classList.remove('hidden');
    }
  }
  if (bar) {
    bar.style.width = `${pct}%`;
    if (st.done && instOk === false) {
      bar.style.background = '#ef4444';
    } else if (st.done && instOk === true) {
      bar.style.background = '#10b981';
    } else {
      bar.style.background = 'var(--accent-indigo, #4f46e5)';
    }
  }
  if (statusEl) {
    const label = st.detail || st.error || (isActive ? 'Установка Ollama...' : '');
    statusEl.textContent = label;
  }
  if (btn) {
    btn.disabled = isActive;
    if (isActive) {
      if (st.stage === 'downloading') {
        btn.textContent = `Скачивание ${Math.round(pct)}%...`;
      } else if (st.stage === 'installing' || st.stage === 'winget') {
        btn.textContent = `Установка ${Math.round(pct)}%...`;
      } else {
        btn.textContent = 'Установка Ollama...';
      }
    } else {
      btn.textContent = 'Установить Ollama';
      if (st.done && instOk) btn.classList.remove('btn-primary');
    }
  }
  if (cancelBtn) {
    if (isActive) cancelBtn.classList.remove('hidden');
    else cancelBtn.classList.add('hidden');
  }
}

async function syncOllamaInstallStatus() {
  try {
    const res = await fetch('/v1/ui/local-llm/install/status');
    if (!res.ok) return;
    const st = await res.json();
    if (st && st.active) {
      _renderOllamaInstallState(st);
      _startOllamaInstallPolling();
    }
  } catch (e) {}
}

function _startOllamaInstallPolling() {
  if (_ollamaInstallTimer) return;
  _ollamaInstallTimer = setInterval(async () => {
    try {
      const res = await fetch('/v1/ui/local-llm/install/status');
      if (!res.ok) return;
      const st = await res.json();
      _renderOllamaInstallState(st);
      if (st.done) {
        _stopOllamaInstallTimer();
        const instOk = st.install_ok !== undefined ? st.install_ok : st.ok;
        if (instOk) {
          showToast(st.detail || 'Ollama установлена', 'success');
          fetchSystemStatus();
          fetchHardwareAdvisor(true);
          fetchAccountsAndModels();
        } else if (st.status === 'cancelled') {
          showToast('Установка Ollama отменена', 'info');
        } else {
          showToast('Установка Ollama: ' + (st.error || st.detail || 'ошибка'), 'err');
        }
      }
    } catch (e) {}
  }, 500);
}

async function installOllamaService() {
  const btn = document.getElementById('btn-install-ollama-service');
  if (btn) {
    btn.disabled = true;
    btn.textContent = 'Запуск установки...';
  }
  _renderOllamaInstallState({
    active: true,
    done: false,
    install_ok: null,
    stage: 'checking',
    percent: 2,
    detail: 'Запуск загрузки и установки Ollama...',
  });
  try {
    const res = await fetch('/v1/ui/local-llm/install/start', { method: 'POST' });
    const d = await res.json();
    if (!res.ok || d.ok === false) {
      throw new Error(d.error || d.detail || `HTTP ${res.status}`);
    }
    _renderOllamaInstallState(d);
    if (d.done) {
      const instOk = d.install_ok !== undefined ? d.install_ok : d.ok;
      if (instOk) {
        showToast(d.detail || 'Ollama установлена', 'success');
        fetchSystemStatus();
        fetchHardwareAdvisor(true);
      } else {
        showToast('Установка Ollama: ' + (d.error || d.detail || 'ошибка'), 'err');
      }
      return;
    }
    _startOllamaInstallPolling();
  } catch (err) {
    _stopOllamaInstallTimer();
    _renderOllamaInstallState({
      active: false,
      done: true,
      install_ok: false,
      percent: 0,
      detail: 'Ошибка: ' + err.message,
      error: err.message,
    });
    showToast('Установка Ollama: ' + err.message, 'err');
  }
}

async function cancelOllamaInstall() {
  try {
    const res = await fetch('/v1/ui/local-llm/install/cancel', { method: 'POST' });
    const d = await res.json();
    _stopOllamaInstallTimer();
    _renderOllamaInstallState(d);
    showToast('Установка Ollama отменена', 'info');
  } catch (err) {
    showToast('Не удалось отменить установку: ' + err.message, 'err');
  }
}

async function saveLoggingSettings() {
  const cb = document.getElementById('setting-logging-enabled');
  const sel = document.getElementById('setting-logging-level');
  const enabled = cb ? Boolean(cb.checked) : true;
  const level = sel ? sel.value : 'INFO';
  try {
    const res = await fetch('/v1/ui/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ logging_enabled: enabled, logging_level: level }),
    });
    const d = await res.json();
    if (!res.ok || d.ok === false) throw new Error(d.error || d.detail || `HTTP ${res.status}`);
    applyLoggingSettingsUI(Boolean(d.logging_enabled), d.logging_level);
    showToast(`Логирование: ${d.logging_enabled ? 'включено (' + d.logging_level + ')' : 'выключено'}`, 'success');
  } catch (err) {
    showToast('Ошибка сохранения настроек логирования: ' + err.message, 'err');
  }
}

function copyGatewayUrl(suffix) {
  const p = Number(state.gatewayPort) || 8000;
  copyPlainText(`http://127.0.0.1:${p}${suffix || ''}`);
}

function applyOllamaAutolaunchUI(enabled) {
  if (typeof enabled === 'boolean') {
    state.autoLaunchOllama = enabled;
    const cb = document.getElementById('toggle-ollama-autolaunch');
    if (cb) cb.checked = enabled;
  }
}

async function toggleOllamaAutolaunch(enabled) {
  const targetState = Boolean(enabled);
  try {
    const res = await fetch('/v1/ui/ollama-autolaunch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: targetState }),
    });
    const d = await res.json();
    if (!res.ok) throw new Error(d.detail || `HTTP ${res.status}`);
    applyOllamaAutolaunchUI(Boolean(d.auto_launch_ollama));
    showToast(`Автозапуск Ollama: ${d.auto_launch_ollama ? 'включён' : 'выключен'}`, 'success');
  } catch (err) {
    applyOllamaAutolaunchUI(!targetState);
    showToast('Ошибка переключения автозапуска Ollama: ' + err.message, 'err');
  }
}

async function fetchAccountsAndModels() {
  try {
    const res = await fetch('/v1/providers/keys');
    if (!res.ok) return;
    const data = await res.json();
    state.accounts = data.accounts || [];
    renderAccountsTable();
    updateChannelsSummary();
    syncConnectedModels();
  } catch (e) {}
}

let _hwPullTimer = null;
let _hwActivePullJobId = null;
let _hwPullAbortCtrl = null;

function _resetPullUI(detailText) {
  const btn = document.getElementById('btn-hw-pull-pair');
  const cancelBtn = document.getElementById('btn-hw-pull-cancel');
  const wrap = document.getElementById('hw-pull-progress-wrap');
  const bar = document.getElementById('hw-pull-progress-bar');
  const st = document.getElementById('hw-advisor-pull-status');
  if (_hwPullTimer) {
    clearInterval(_hwPullTimer);
    _hwPullTimer = null;
  }
  if (_hwPullAbortCtrl) {
    try { _hwPullAbortCtrl.abort(); } catch (e) {}
    _hwPullAbortCtrl = null;
  }
  _hwActivePullJobId = null;
  if (btn) btn.disabled = false;
  if (cancelBtn) cancelBtn.classList.add('hidden');
  if (bar && !detailText) bar.style.width = '0%';
  if (st && detailText) st.textContent = detailText;
  if (wrap && !detailText) wrap.classList.add('hidden');
}

async function fetchHardwareAdvisor(scanOllama = false) {
  try {
    const qs = scanOllama ? '?scan_ollama=true' : '';
    const res = await fetch(`/v1/ui/hardware-advisor${qs}`);
    if (!res.ok) return;
    const d = await res.json();
    const adv = d.advisor;
    if (!adv) return;
    const specsEl = document.getElementById('hw-advisor-specs');
    const pairEl = document.getElementById('hw-advisor-pair');
    const btnEl = document.getElementById('btn-hw-pull-pair');
    const selEl = document.getElementById('hw-preset-select');
    const dlEl = document.getElementById('installed-ollama-datalist');

    if (specsEl) {
      specsEl.textContent = `${adv.gpu_name} (${adv.vram_gb} GB VRAM · ${adv.total_ram_gb} GB RAM)`;
    }
    if (pairEl && adv.recommended) {
      pairEl.textContent = `${adv.recommended.coder}${adv.recommended.analyst && adv.recommended.analyst !== adv.recommended.coder ? ' + ' + adv.recommended.analyst : ''}`;
      pairEl.title = adv.recommended.note || '';
    }
    if (selEl && Array.isArray(adv.presets)) {
      const prevVal = selEl.value;
      selEl.innerHTML = adv.presets.map(p => {
        const recMark = p.recommended ? ' ★ Рекомендовано' : '';
        const instMark = p.installed ? ' ✓' : '';
        const fitMark = p.fits_hardware ? '' : ' [тяжело для текущего VRAM]';
        return `<option value="${escapeHtml(p.id)}" title="${escapeHtml(p.note || '')}">${escapeHtml(p.label)} (${escapeHtml(p.vram_req)}, ~${escapeHtml(p.disk_gb)} ГБ)${recMark}${instMark}${fitMark}</option>`;
      }).join('');
      if (prevVal && adv.presets.some(p => p.id === prevVal)) {
        selEl.value = prevVal;
      } else {
        const recPreset = adv.presets.find(p => p.recommended);
        if (recPreset) selEl.value = recPreset.id;
      }
    }
    if (dlEl && Array.isArray(adv.installed_models)) {
      dlEl.innerHTML = adv.installed_models.map(m => `<option value="${escapeHtml(m)}"></option>`).join('');
    }
    if (btnEl && !_hwActivePullJobId) {
      const bothReady = Boolean(adv.coder_installed && adv.analyst_installed);
      btnEl.textContent = bothReady ? 'Установлено ✓ (переустановить)' : 'Установить выбранное';
    }
    syncOllamaInstallStatus();
  } catch (e) {}
}

async function pullRecommendedPair(overrideModels = null) {
  const btn = document.getElementById('btn-hw-pull-pair');
  const cancelBtn = document.getElementById('btn-hw-pull-cancel');
  const wrap = document.getElementById('hw-pull-progress-wrap');
  const bar = document.getElementById('hw-pull-progress-bar');
  const st = document.getElementById('hw-advisor-pull-status');
  const selEl = document.getElementById('hw-preset-select');
  const presetId = selEl ? selEl.value : '';

  if (btn) btn.disabled = true;
  if (wrap) wrap.classList.remove('hidden');
  if (bar) bar.style.width = '0%';
  if (st) st.textContent = 'Запуск Ollama и подготовка скачивания...';
  _hwPullAbortCtrl = new AbortController();

  const payload = Array.isArray(overrideModels) && overrideModels.length
    ? { models: overrideModels }
    : (presetId ? { preset_id: presetId } : {});

  try {
    const res = await fetch('/v1/ui/hardware-advisor/pull', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal: _hwPullAbortCtrl.signal,
    });
    const d = await res.json();
    if (!res.ok || !d.ok || !d.job_id) {
      if (d && d.install_required) {
        const instBtn = document.getElementById('btn-install-ollama-service');
        if (instBtn) instBtn.classList.add('btn-primary');
      }
      throw new Error(d.error || d.detail || `HTTP ${res.status}`);
    }
    _hwActivePullJobId = d.job_id;
    if (cancelBtn) cancelBtn.classList.remove('hidden');
    if (_hwPullTimer) clearInterval(_hwPullTimer);
    _hwPullTimer = setInterval(async () => {
      if (!_hwActivePullJobId) return;
      try {
        const pr = await fetch(`/v1/ui/hardware-advisor/pull/${encodeURIComponent(_hwActivePullJobId)}`, {
          signal: _hwPullAbortCtrl ? _hwPullAbortCtrl.signal : undefined,
        });
        if (!pr.ok) return;
        const pj = await pr.json();
        const pctVal = Math.max(0, Math.min(100, Number(pj.percent_float || pj.percent || 0)));
        if (bar) bar.style.width = `${pctVal}%`;
        if (st) st.textContent = pj.detail || `${pj.current_model} (${pctVal.toFixed(1)}%)`;
        if (pj.done) {
          const finalMsg = pj.status === 'done'
            ? (pj.detail || 'Локальные модели установлены')
            : (pj.status === 'cancelled' ? 'Скачивание отменено пользователем' : (pj.error || 'Ошибка установки'));
          const toastKind = pj.status === 'done' ? 'success' : (pj.status === 'cancelled' ? 'info' : 'err');
          _resetPullUI(finalMsg);
          showToast(finalMsg, toastKind);
          fetchHardwareAdvisor(true);
          fetchAccountsAndModels();
        }
      } catch (e) {}
    }, 800);
  } catch (e) {
    if (e && e.name === 'AbortError') return;
    _resetPullUI('Ошибка: ' + e.message);
    showToast('Ошибка скачивания: ' + e.message, 'err');
  }
}

async function cancelHardwarePull() {
  const jobId = _hwActivePullJobId;
  if (_hwPullTimer) {
    clearInterval(_hwPullTimer);
    _hwPullTimer = null;
  }
  if (_hwPullAbortCtrl) {
    try { _hwPullAbortCtrl.abort(); } catch (e) {}
    _hwPullAbortCtrl = null;
  }
  if (jobId) {
    try {
      await fetch(`/v1/ui/hardware-advisor/pull/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' });
    } catch (e) {}
  }
  _resetPullUI('Скачивание отменено пользователем');
  showToast('Скачивание локальной модели отменено', 'info');
}

async function scanLocalOllamaModels() {
  showModelsLog('Сканирование локальных моделей Ollama (GET /api/tags)...');
  try {
    const res = await fetch('/v1/ui/local-models/scan?autostart=true');
    const d = await res.json();
    if (!res.ok || !d.ok) {
      throw new Error(d.error || 'Ollama не отвечает на :11434');
    }
    const list = d.models || [];
    const dlEl = document.getElementById('installed-ollama-datalist');
    if (dlEl) {
      dlEl.innerHTML = list.map(m => `<option value="${escapeHtml(m.name)}"></option>`).join('');
    }
    const tagInput = document.getElementById('manual-local-model-tag');
    if (tagInput && !tagInput.value && list.length) {
      tagInput.value = list[0].name;
    }
    const names = list.map(m => `${m.name} (${m.size_gb} ГБ)`).join(', ');
    showModelsLog(list.length ? `Найдено моделей Ollama (${list.length}): ${names}` : 'Ollama онлайн, установленных моделей пока нет.');
    showToast(`Найдено локальных моделей: ${list.length}`, list.length ? 'success' : 'info');
    fetchHardwareAdvisor(true);
    fetchAccountsAndModels();
  } catch (e) {
    showModelsLog('Ошибка сканирования Ollama: ' + e.message);
    showToast('Ошибка сканирования Ollama: ' + e.message, 'err');
  }
}

async function pullManualLocalModel() {
  const tagInput = document.getElementById('manual-local-model-tag');
  const tag = (tagInput?.value || '').trim();
  if (!tag) {
    showToast('Введите тег модели Ollama для скачивания (например, qwen2.5-coder:7b)', 'warn');
    return;
  }
  await pullRecommendedPair([tag]);
}

let _orchModeState = {
  mode: 'auto',
  manual_chain: [
    { contour: 'google:gemini-web', model: 'gemini-4-neon', enabled: true },
    { contour: 'google:gemini-web', model: 'gemini-4-hydrogen', enabled: true },
    { contour: 'local:ollama', model: 'ollama/qwen2.5-coder:14b', enabled: true },
  ],
  role_overrides: {},
  on_step_failure: 'next',
  active_preset: null,
  presets: {},
  max_ide_reworks: 2,
};

function renderManualChainEditor() {
  const container = document.getElementById('manual-chain-steps');
  if (container) {
    const steps = Array.isArray(_orchModeState.manual_chain) ? _orchModeState.manual_chain : [];
    if (steps.length === 0) {
      container.innerHTML = '<div class="field-hint">Цепочка пуста — нажмите «+ Добавить шаг».</div>';
    } else {
      container.innerHTML = steps.map((s, idx) => `
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
          <span class="mini-badge slate" style="min-width:26px;text-align:center;">${idx + 1}</span>
          <input type="checkbox" ${s.enabled !== false ? 'checked' : ''} onchange="_orchModeState.manual_chain[${idx}].enabled = this.checked" title="Включить шаг" />
          <select class="field-input" style="width:170px;height:28px;font-size:12px;padding:2px 6px;" onchange="_orchModeState.manual_chain[${idx}].contour = this.value">
            <option value="google:gemini-web" ${s.contour === 'google:gemini-web' ? 'selected' : ''}>google:gemini-web</option>
            <option value="google:aistudio" ${s.contour === 'google:aistudio' ? 'selected' : ''}>google:aistudio</option>
            <option value="local:ollama" ${s.contour === 'local:ollama' ? 'selected' : ''}>local:ollama</option>
            <option value="google:api" ${s.contour === 'google:api' ? 'selected' : ''}>google:api</option>
          </select>
          <input type="text" class="field-input" style="flex:1;min-width:190px;height:28px;font-size:12px;font-family:var(--font-mono);" value="${escapeHtml(s.model || '')}" oninput="_orchModeState.manual_chain[${idx}].model = this.value" placeholder="gemini-4-neon или ollama/qwen2.5-coder:14b" />
          <button type="button" class="btn btn-ghost btn-sm" onclick="moveManualChainStep(${idx}, -1)" ${idx === 0 ? 'disabled' : ''}>↑</button>
          <button type="button" class="btn btn-ghost btn-sm" onclick="moveManualChainStep(${idx}, 1)" ${idx === steps.length - 1 ? 'disabled' : ''}>↓</button>
          <button type="button" class="btn btn-ghost btn-sm" onclick="removeManualChainStep(${idx})">✕</button>
        </div>
      `).join('');
    }
  }

  const ro = _orchModeState.role_overrides || {};
  for (const role of ['architect', 'coder', 'fixer', 'auditor']) {
    const el = document.getElementById(`manual-role-${role}`);
    if (el && document.activeElement !== el) el.value = ro[role] || '';
  }
  const failSel = document.getElementById('manual-on-step-failure');
  if (failSel) failSel.value = _orchModeState.on_step_failure === 'stop' ? 'stop' : 'next';
  const rwInput = document.getElementById('setting-max-ide-reworks');
  if (rwInput && document.activeElement !== rwInput) rwInput.value = String(_orchModeState.max_ide_reworks || 2);

  const presetSel = document.getElementById('manual-preset-select');
  if (presetSel) {
    const names = Object.keys(_orchModeState.presets || {});
    if (names.length === 0) {
      presetSel.innerHTML = '<option value="">— Нет сохранённых пресетов —</option>';
    } else {
      presetSel.innerHTML = names.map(n => `<option value="${escapeHtml(n)}" ${_orchModeState.active_preset === n ? 'selected' : ''}>${escapeHtml(n)}</option>`).join('');
    }
  }
}

function addManualChainStep() {
  if (!Array.isArray(_orchModeState.manual_chain)) _orchModeState.manual_chain = [];
  _orchModeState.manual_chain.push({ contour: 'google:gemini-web', model: 'gemini-4-neon', enabled: true });
  renderManualChainEditor();
}

function moveManualChainStep(idx, delta) {
  const arr = _orchModeState.manual_chain || [];
  const next = idx + delta;
  if (next < 0 || next >= arr.length) return;
  const tmp = arr[idx];
  arr[idx] = arr[next];
  arr[next] = tmp;
  renderManualChainEditor();
}

function removeManualChainStep(idx) {
  const arr = _orchModeState.manual_chain || [];
  arr.splice(idx, 1);
  renderManualChainEditor();
}

function _collectOrchEditorPayload() {
  const modeSel = document.getElementById('setting-orch-mode');
  const failSel = document.getElementById('manual-on-step-failure');
  const rwInput = document.getElementById('setting-max-ide-reworks');
  const roleOverrides = {};
  for (const role of ['architect', 'coder', 'fixer', 'auditor']) {
    const val = (document.getElementById(`manual-role-${role}`)?.value || '').trim();
    if (val) roleOverrides[role] = val;
  }
  const steps = (_orchModeState.manual_chain || [])
    .filter(s => (s.model || '').trim())
    .map(s => ({ contour: s.contour || 'google:gemini-web', model: s.model.trim(), enabled: s.enabled !== false }));
  return {
    mode: modeSel ? modeSel.value : (_orchModeState.mode || 'auto'),
    manual_chain: steps,
    role_overrides: roleOverrides,
    on_step_failure: failSel ? failSel.value : 'next',
    max_ide_reworks: Math.max(1, Math.min(10, Number(rwInput?.value || 2) || 2)),
  };
}

async function onOrchModeSelectChange(mode) {
  applyModeButtonsUI(mode);
  state.mode = mode;
  await saveOrchestrationMode();
}

async function loadOrchestrationMode() {
  try {
    const res = await fetch('/v1/ui/orchestration-mode');
    if (!res.ok) return;
    const d = await res.json();
    if (!d || d.ok === false) return;
    _orchModeState = {
      mode: d.mode || 'auto',
      manual_chain: Array.isArray(d.manual_chain) && d.manual_chain.length ? d.manual_chain : _orchModeState.manual_chain,
      role_overrides: d.role_overrides || {},
      on_step_failure: d.on_step_failure || 'next',
      active_preset: d.active_preset || null,
      presets: d.presets || {},
      max_ide_reworks: d.max_ide_reworks || 2,
    };
    state.mode = _orchModeState.mode;
    applyModeButtonsUI(_orchModeState.mode);
    renderManualChainEditor();
  } catch (e) {}
}

async function saveOrchestrationMode() {
  const payload = _collectOrchEditorPayload();
  try {
    const res = await fetch('/v1/ui/orchestration-mode', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const d = await res.json();
    if (!res.ok || d.ok === false) throw new Error(d.error || `HTTP ${res.status}`);
    _orchModeState.mode = d.mode;
    _orchModeState.manual_chain = d.manual_chain || [];
    _orchModeState.role_overrides = d.role_overrides || {};
    _orchModeState.on_step_failure = d.on_step_failure || 'next';
    _orchModeState.max_ide_reworks = d.max_ide_reworks || 2;
    state.mode = d.mode;
    applyModeButtonsUI(d.mode);
    renderManualChainEditor();
    showToast(`Режим '${d.mode}' и цепочка сохранены`, 'success');
  } catch (e) {
    showToast('Ошибка сохранения режима оркестрации: ' + e.message, 'err');
  }
}

async function saveManualPreset() {
  const nameInput = document.getElementById('manual-preset-name');
  const name = (nameInput?.value || '').trim();
  if (!name) {
    showToast('Введите имя пресета для сохранения', 'warn');
    return;
  }
  const collected = _collectOrchEditorPayload();
  try {
    const res = await fetch('/v1/ui/orchestration-presets', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name,
        steps: collected.manual_chain,
        role_overrides: collected.role_overrides,
        on_step_failure: collected.on_step_failure,
      }),
    });
    const d = await res.json();
    if (!res.ok || d.ok === false) throw new Error(d.error || `HTTP ${res.status}`);
    _orchModeState.presets = d.presets || {};
    _orchModeState.active_preset = d.active_preset || name;
    if (nameInput) nameInput.value = '';
    renderManualChainEditor();
    showToast(`Пресет '${name}' сохранён`, 'success');
  } catch (e) {
    showToast('Ошибка сохранения пресета: ' + e.message, 'err');
  }
}

async function applyManualPreset() {
  const sel = document.getElementById('manual-preset-select');
  const name = (sel?.value || '').trim();
  if (!name) return;
  try {
    const res = await fetch(`/v1/ui/orchestration-presets/${encodeURIComponent(name)}/apply`, { method: 'POST' });
    const d = await res.json();
    if (!res.ok || d.ok === false) throw new Error(d.error || `HTTP ${res.status}`);
    _orchModeState.mode = d.mode || 'manual';
    _orchModeState.manual_chain = d.manual_chain || [];
    _orchModeState.role_overrides = d.role_overrides || {};
    _orchModeState.on_step_failure = d.on_step_failure || 'next';
    _orchModeState.active_preset = d.active_preset || name;
    state.mode = _orchModeState.mode;
    applyModeButtonsUI(_orchModeState.mode);
    renderManualChainEditor();
    showToast(`Применён пресет '${name}'`, 'success');
  } catch (e) {
    showToast('Ошибка применения пресета: ' + e.message, 'err');
  }
}

async function deleteManualPreset() {
  const sel = document.getElementById('manual-preset-select');
  const name = (sel?.value || '').trim();
  if (!name) return;
  try {
    const res = await fetch(`/v1/ui/orchestration-presets/${encodeURIComponent(name)}`, { method: 'DELETE' });
    const d = await res.json();
    if (!res.ok || d.ok === false) throw new Error(d.error || `HTTP ${res.status}`);
    _orchModeState.presets = d.presets || {};
    _orchModeState.active_preset = d.active_preset || null;
    renderManualChainEditor();
    showToast(`Пресет '${name}' удалён`, 'info');
  } catch (e) {
    showToast('Ошибка удаления пресета: ' + e.message, 'err');
  }
}

async function connectManualLocalModel() {
  const tagInput = document.getElementById('manual-local-model-tag');
  const roleSel = document.getElementById('manual-local-model-role');
  const tag = (tagInput?.value || '').trim();
  const role = roleSel ? roleSel.value : 'executor';
  if (!tag) {
    showToast('Введите тег локальной модели Ollama', 'warn');
    return;
  }
  try {
    const res = await fetch('/v1/ui/local-models/connect', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model: tag, role }),
    });
    const d = await res.json();
    if (!res.ok || !d.ok) {
      throw new Error(d.detail || d.error || `HTTP ${res.status}`);
    }
    showModelsLog(d.message || `Подключена ${d.model}`);
    showToast(d.message || `Подключена ${d.model}`, 'success');
    fetchAccountsAndModels();
    fetchHardwareAdvisor(false);
  } catch (e) {
    showToast('Ошибка подключения модели: ' + e.message, 'err');
  }
}

function renderPoolTotalsBar() {
  const bar = document.getElementById('pool-totals-bar');
  if (!bar) return;
  const totals = state.quotas?.pool_totals || {};
  const entries = Object.entries(totals).filter(([, t]) => (Number(t?.rpd_limit) || 0) > 0 || (Number(t?.rpm_limit) || 0) > 0);
  if (!entries.length) {
    bar.classList.add('hidden');
    bar.innerHTML = '';
    return;
  }
  const pillsHtml = entries.map(([model, t]) => {
    const rpdRem = t?.rpd_remaining ?? 0;
    const rpdLim = t?.rpd_limit ?? 0;
    const rpmRem = t?.rpm_remaining ?? 0;
    const rpmLim = t?.rpm_limit ?? 0;
    return `<span class="pool-total-pill"><strong>${escapeHtml(model)}</strong>: RPD ${escapeHtml(rpdRem)}/${escapeHtml(rpdLim)} · RPM ${escapeHtml(rpmRem)}/${escapeHtml(rpmLim)}</span>`;
  }).join('');
  bar.innerHTML = `<span style="font-weight:600;color:var(--text-secondary);">Остаток по пулу:</span>${pillsHtml}`;
  bar.classList.remove('hidden');
}

function renderAccountsTable() {
  renderPoolTotalsBar();
  const tbody = document.getElementById('accounts-tbody');
  if (!tbody) return;
  const showInactive = document.getElementById('toggle-show-inactive')?.checked ?? false;
  const rows = state.accounts.filter(a => showInactive || a.status !== 'disabled');

  if (!rows.length) {
    tbody.innerHTML = '<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:20px;">Нет подключённых провайдеров. Нажмите «+ Подключить ключ».</td></tr>';
    return;
  }

  tbody.innerHTML = rows.map(acc => {
    const isWeb = acc.kind === 'web_session' || acc.auth_type === 'browser_session';
    const qInfo = state.quotas?.by_account?.[acc.id] || null;
    const zqSet = new Set((qInfo?.zero_quota_models || []).map(x => String(x).toLowerCase()));
    const modelsList = (acc.models || []).filter(m => isChatOrCodeModel(m) && !zqSet.has(String(m).toLowerCase()));
    const modelsHtml = modelsList.length
      ? modelsList.slice(0, 6).map(m => `<span class="model-chip">${escapeHtml(m)}</span>`).join('') + (modelsList.length > 6 ? `<span class="model-chip">+${modelsList.length - 6}</span>` : '')
      : '<span style="color:var(--text-muted);">—</span>';
    const proxyInfo = acc.proxy && acc.proxy !== 'auto' ? acc.proxy : 'auto';
    const rpmLim = acc.rpm_limit !== undefined ? acc.rpm_limit : null;
    const rpmUsed = qInfo?.rpm ?? acc.rpm_used ?? 0;
    const rpdUsed = qInfo?.rpd ?? 0;
    const rpdLim = qInfo?.rpd_limit ?? null;
    const rpdRem = qInfo?.rpd_remaining ?? null;
    let quotaText = proxyInfo;
    if (rpdLim != null && rpdRem != null) {
      const rpmPart = rpmLim ? `${rpmUsed}/${rpmLim} RPM` : `${rpmUsed} RPM`;
      quotaText = `RPD ${rpdRem}/${rpdLim} · ${rpmPart}`;
    } else if (rpmLim) {
      quotaText = `${rpmUsed}/${rpmLim} RPM`;
    } else if (rpmUsed > 0 || rpdUsed > 0) {
      quotaText = `${rpmUsed} RPM / ${rpdUsed} RPD`;
    }
    const pingVal = acc.latency_ms != null ? `${acc.latency_ms} ms` : '—';
    const isStopped = acc.status === 'disabled' || acc.status === 'inactive';

    let statusBadgeHtml = '';
    if (isStopped) {
      statusBadgeHtml = `<span class="mini-badge rose">${escapeHtml(acc.status)}</span>`;
    } else if (acc.mesh_state === 'rejected') {
      const rejReason = acc.mesh_reason || 'невалидный ключ';
      statusBadgeHtml = `<span class="mini-badge rose" title="${escapeHtml(rejReason)}">Отклонён: ${escapeHtml(rejReason)}</span>`;
    } else if (qInfo && qInfo.status === 'rpm_cooldown') {
      const rem = Math.max(1, Number(qInfo.cooldown_remaining_s || 0));
      const untilTs = qInfo.reset_at ? Number(qInfo.reset_at) : (Date.now() / 1000 + rem);
      statusBadgeHtml = `<span class="mini-badge amber quota-countdown" data-until="${escapeHtml(untilTs)}">429 RPM · ${escapeHtml(rem)}s</span>`;
    } else if (qInfo && qInfo.status === 'rpd_exhausted') {
      const hhmm = qInfo.reset_at
        ? new Date(Number(qInfo.reset_at) * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
        : '00:00 PT';
      statusBadgeHtml = `<span class="mini-badge rose">RPD 429 · до ${escapeHtml(hhmm)}</span>`;
    } else if (acc.mesh_state === 'cooldown') {
      const rem = Math.max(1, Number(acc.cooldown_remaining_s || 0));
      const codePart = acc.last_http_status ? `HTTP ${acc.last_http_status}` : 'Cooldown';
      const titleMsg = acc.mesh_reason || codePart;
      statusBadgeHtml = `<span class="mini-badge amber" title="${escapeHtml(titleMsg)}">${escapeHtml(codePart)} · ${escapeHtml(rem)}s</span>`;
    } else {
      const reqCount = Number(acc.mesh_requests || 0);
      const usageSuffix = (rpmUsed > 0 || rpdUsed > 0) ? ` · ${rpmUsed}/${rpdUsed}` : (reqCount > 0 ? ` · ${reqCount} запр.` : '');
      const poolHint = acc.mesh_pool ? `Пул: ${acc.mesh_pool}` : 'Активен';
      statusBadgeHtml = `<span class="mini-badge emerald" title="${escapeHtml(poolHint)}">OK${escapeHtml(usageSuffix)}</span>`;
    }
    const healthChipHtml = (acc.health_score != null)
      ? ` <span class="mini-badge ${Number(acc.health_score) >= 70 ? 'emerald' : (Number(acc.health_score) >= 40 ? 'amber' : 'rose')}" title="CB: ${escapeHtml(acc.cb_state || 'CLOSED')}${acc.parse_rate != null ? ` · парсинг ${Math.round(Number(acc.parse_rate))}%` : ''}">Health ${Math.round(Number(acc.health_score))}% · ${escapeHtml(acc.cb_state || 'CLOSED')}</span>`
      : '';
    const cbResetBtnHtml = (acc.cb_state && acc.cb_state !== 'CLOSED' && acc.health_contour)
      ? `<button type="button" onclick="resetCircuitBreaker('${escapeHtml(acc.health_contour)}')" class="btn btn-ghost btn-sm">Сбросить CB</button>`
      : '';

    return `
      <tr>
        <td>
          <div style="font-weight:600;font-family:var(--font-mono);">${escapeHtml(acc.alias || acc.id)}</div>
          <div style="font-size:10.5px;color:var(--text-muted);font-family:var(--font-mono);">${escapeHtml(acc.id)}</div>
        </td>
        <td>
          <span class="mini-badge ${isWeb ? 'indigo' : 'blue'}">${escapeHtml(acc.provider)}</span>
          <div style="font-size:10.5px;color:var(--text-muted);margin-top:2px;">${escapeHtml(acc.protocol || acc.channel || '')}</div>
        </td>
        <td><div class="model-chip-list">${modelsHtml}</div></td>
        <td><span class="model-chip">${escapeHtml(quotaText)}</span></td>
        <td style="font-family:var(--font-mono);">${escapeHtml(pingVal)}</td>
        <td>${statusBadgeHtml}${healthChipHtml}</td>
        <td style="text-align:right;white-space:nowrap;">
          ${cbResetBtnHtml}
          ${isWeb ? `<button type="button" onclick="startWebAuth('${escapeHtml(acc.provider)}','${escapeHtml(acc.id)}')" class="btn btn-ghost btn-sm">Вход</button>` : ''}
          <button type="button" onclick="pingAccount('${escapeHtml(acc.id)}')" class="btn btn-ghost btn-sm">Пинг</button>
          <button type="button" onclick="toggleAccountStatus('${escapeHtml(acc.id)}')" class="btn ${isStopped ? 'btn-enable-accent' : 'btn-ghost'} btn-sm">${isStopped ? 'Включить' : 'Пауза'}</button>
          <button type="button" onclick="deleteAccount('${escapeHtml(acc.id)}')" class="btn btn-danger-outline btn-sm">Удалить</button>
        </td>
      </tr>
    `;
  }).join('');
  renderZeroQuotaFooter();
}

function renderZeroQuotaFooter() {
  const footer = document.getElementById('zero-quota-footer');
  const summary = document.getElementById('zero-quota-summary');
  if (!footer || !summary) return;
  const hiddenList = state.quotas?.hidden_zero_quota_models || [];
  if (!hiddenList.length) {
    footer.classList.add('hidden');
    return;
  }
  summary.textContent = `Скрыто (0/0 Free Tier): ${hiddenList.length}`;
  summary.title = `Скрытые модели: ${hiddenList.join(', ')}`;
  footer.classList.remove('hidden');
}

async function resetZeroQuotas() {
  try {
    const res = await fetch('/v1/ui/quotas/reset-zero', { method: 'POST' });
    const d = await res.json();
    if (!res.ok) throw new Error(d.detail || `HTTP ${res.status}`);
    if (d.quotas) state.quotas = d.quotas;
    renderAccountsTable();
    await syncConnectedModels(true);
    showToast(`Сброшено скрытых моделей: ${d.reset_count || 0}`, 'success');
  } catch (e) {
    showToast('Ошибка сброса квот: ' + e.message, 'err');
  }
}

function renderBridgeUsage() {
  const bu = state.bridgeUsage || {};
  const badgeEl = document.getElementById('bridge-usage-badge');
  const winEl = document.getElementById('bridge-usage-windows');
  const updEl = document.getElementById('bridge-usage-updated');

  const wins = Array.isArray(bu.windows) ? bu.windows : [];
  if (!wins.length) {
    if (badgeEl) badgeEl.classList.add('hidden');
    if (winEl) {
      winEl.innerHTML = bu.status === 'auth_required'
        ? '<span class="mini-badge rose">Требуется вход в Gemini</span>'
        : (bu.status === 'parse_error'
          ? '<span class="mini-badge amber">Ошибка разбора /usage</span>'
          : 'Нет данных');
    }
    if (updEl) updEl.textContent = '';
    return;
  }

  const summaryText = wins.map(w => `${w.name}: ${w.percent}%`).join(' · ');
  if (badgeEl) {
    badgeEl.textContent = summaryText;
    badgeEl.className = `mini-badge ${bu.rate_limited ? 'rose' : 'emerald'}`;
    badgeEl.classList.remove('hidden');
  }
  if (winEl) {
    winEl.innerHTML = wins.map(w => {
      const cls = w.percent >= 99 ? 'rose' : w.percent >= 80 ? 'amber' : 'emerald';
      const tip = w.reset_text ? ` title="${escapeHtml(w.reset_text)}"` : '';
      return `<span class="mini-badge ${cls}"${tip}>${escapeHtml(w.name)}: ${escapeHtml(w.percent)}%</span>`;
    }).join(' ');
  }
  if (updEl) {
    updEl.textContent = bu.updated_at
      ? `обновлено ${new Date(Number(bu.updated_at) * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`
      : '';
  }
}

async function refreshWebModelsAndCatalog() {
  const btn = document.getElementById('btn-discover-web-models');
  const prevLabel = btn ? btn.textContent : 'Обновить модели';
  if (btn) {
    btn.disabled = true;
    btn.textContent = 'Обновление...';
  }
  try {
    const res = await fetch('/v1/ui/models/discover-web', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ refresh_catalog: true }),
    });
    const d = await res.json();
    const found = Array.isArray(d.discovered) ? d.discovered : [];
    const cat = d.catalog || {};
    const errs = Array.isArray(d.errors) ? d.errors : [];
    if (found.length) {
      showToast(`Найдено веб-моделей: ${found.length} (${found.slice(0, 4).join(', ')})`, 'success');
    } else if (cat.ok) {
      showToast(`Каталог обновлён (${cat.models_count || 0} моделей). CDP: ${errs[0] || 'нет новых моделей'}`, 'info');
    } else {
      showToast(`Список оставлен из кэша. ${errs[0] || cat.error || 'CDP и каталог недоступны'}`, 'warn');
    }
    fetchAccountsAndModels();
    fetchSystemStatus();
  } catch (e) {
    showToast('Ошибка обновления моделей: ' + e.message, 'err');
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = prevLabel;
    }
  }
}

async function refreshBridgeUsage() {
  const btn = document.getElementById('btn-refresh-bridge-usage');
  if (btn) btn.disabled = true;
  try {
    const res = await fetch('/v1/bridge/usage/refresh', { method: 'POST' });
    const d = await res.json();
    if (Array.isArray(d.accounts)) {
      state.accounts = d.accounts;
      renderAccountsTable();
      updateChannelsSummary();
    }
    if (!res.ok) {
      showToast(d.detail || d.code || `Ошибка HTTP ${res.status}`, 'warn');
      return;
    }
    showToast('Запрос fetch_gemini_usage отправлен в Browser Bridge', 'info');
    setTimeout(fetchSystemStatus, 2500);
    fetchAccountsAndModels();
  } catch (e) {
    showToast('Ошибка связи с сервером: ' + e.message, 'err');
  } finally {
    if (btn) btn.disabled = false;
  }
}

function tickQuotaCountdowns() {
  const nowS = Date.now() / 1000;
  document.querySelectorAll('.quota-countdown').forEach(el => {
    const until = Number(el.dataset.until || 0);
    if (!until) return;
    const rem = Math.max(0, Math.ceil(until - nowS));
    el.textContent = rem > 0 ? `429 RPM · ${rem}s` : 'OK';
    if (rem === 0) {
      el.classList.remove('amber');
      el.classList.add('emerald');
    }
  });
}

async function pingAccount(id) {
  try {
    showModelsLog(`Проверка ${id}...`);
    const res = await fetch(`/v1/providers/accounts/${encodeURIComponent(id)}/ping`, { method: 'POST' });
    const data = await res.json();
    showModelsLog(`[PING] ${id}: ${data.message || data.status || 'OK'}`);
    showToast(data.message || `Пинг ${id} выполнен`, res.ok ? 'success' : 'warn');
    fetchAccountsAndModels();
  } catch (e) {
    showToast('Ошибка пинга: ' + e.message, 'err');
  }
}

async function toggleAccountStatus(id) {
  try {
    await fetch(`/v1/providers/accounts/${encodeURIComponent(id)}/toggle`, { method: 'POST' });
    fetchAccountsAndModels();
  } catch (e) {}
}

async function deleteAccount(id) {
  try {
    const res = await fetch(`/v1/providers/accounts/${encodeURIComponent(id)}`, { method: 'DELETE' });
    if (res.ok) {
      showToast(`Аккаунт ${id} удалён`, 'info');
      fetchAccountsAndModels();
    }
  } catch (e) {}
}

async function startWebAuth(provider, accountId) {
  try {
    const params = new URLSearchParams();
    if (accountId) params.set('account_id', accountId);
    params.set('launcher', 'true');
    const qs = params.toString() ? `?${params.toString()}` : '';
    const res = await fetch(`/v1/providers/web-auth/${encodeURIComponent(provider)}${qs}`, { method: 'POST' });
    const d = await res.json();
    if (!res.ok) {
      throw new Error(d.detail || d.message || `HTTP ${res.status}`);
    }
    if (Array.isArray(d.accounts)) {
      state.accounts = d.accounts;
      renderAccountsTable();
      updateChannelsSummary();
    }
    const sessionLabel = d.alias || `${String(provider || '').toUpperCase()} Web Session`;
    showToast(
      `Окно входа открыто. После авторизации в браузере закройте его и нажмите "Пинг" напротив ${sessionLabel}`,
      'info'
    );
    fetchAccountsAndModels();
    if (_webAuthPollTimer) clearInterval(_webAuthPollTimer);
    let ticks = 0;
    _webAuthPollTimer = setInterval(async () => {
      ticks += 1;
      await fetchAccountsAndModels();
      if (ticks > 20) clearInterval(_webAuthPollTimer);
    }, 3000);
  } catch (e) {
    showToast('Ошибка веб-авторизации: ' + e.message, 'err');
  }
}

function promptAddWebAccount() {
  const prov = prompt('Провайдер (aistudio-web, gemini, chatgpt, claude, deepseek, qwen, grok):', 'aistudio-web');
  if (!prov) return;
  const accId = prompt('ID нового веб-аккаунта:', `${prov.trim().toLowerCase()}-work`);
  if (!accId) return;
  startWebAuth(prov.trim().toLowerCase(), accId.trim());
}

async function runModelDiscovery() {
  showModelsLog('Запуск Model Discovery...');
  try {
    const res = await fetch('/v1/ui/discovery', { method: 'POST' });
    const d = await res.json();
    showModelsLog(`Discovery завершён: найдено ${d.models?.length || 0} моделей`);
    syncConnectedModels(true);
    fetchAccountsAndModels();
  } catch (e) {
    showModelsLog('Ошибка Discovery: ' + e.message);
  }
}

async function runConfigHealer() {
  showModelsLog('Запуск Config Healer...');
  try {
    const res = await fetch('/v1/ui/healer/run', { method: 'POST' });
    const d = await res.json();
    showModelsLog(`Config Healer: ${d.fixes?.length || 0} исправлений`);
    fetchAccountsAndModels();
  } catch (e) {
    showModelsLog('Ошибка Healer: ' + e.message);
  }
}

function showModelsLog(msg) {
  const box = document.getElementById('models-action-log');
  const txt = document.getElementById('models-action-text');
  if (box && txt) {
    txt.textContent = msg;
    box.classList.remove('hidden');
  }
}

// Add-Key Modal
const PRESETS_META = {
  deepseek: { url: 'https://api.deepseek.com/v1', proto: 'openai_compatible', placeholder: 'deepseek-chat, deepseek-reasoner' },
  qwen: { url: 'https://dashscope.aliyuncs.com/compatible-mode/v1', proto: 'openai_compatible', placeholder: 'qwen-max, qwen-coder-plus' },
  grok: { url: 'https://api.x.ai/v1', proto: 'openai_compatible', placeholder: 'grok-3, grok-3-mini' },
  openrouter: { url: 'https://openrouter.ai/api/v1', proto: 'openai_compatible', placeholder: 'anthropic/claude-3.7-sonnet' },
  groq: { url: 'https://api.groq.com/openai/v1', proto: 'openai_compatible', placeholder: 'llama-3.3-70b-versatile' },
  gemini: { url: 'https://generativelanguage.googleapis.com/v1beta', proto: 'gemini', placeholder: 'gemini-2.5-pro, gemini-2.5-flash' },
  openai: { url: 'https://api.openai.com/v1', proto: 'openai_compatible', placeholder: 'gpt-4o, o3-mini' },
  anthropic: { url: 'https://api.anthropic.com/v1', proto: 'anthropic', placeholder: 'claude-3-7-sonnet-20250219' },
  custom: { url: '', proto: 'openai_compatible', placeholder: 'model-id-1, model-id-2' },
  ollama: { url: 'http://127.0.0.1:11434', proto: 'openai_compatible', placeholder: 'qwen2.5-coder:14b' },
};

function openAddKeyModal() {
  const m = document.getElementById('modal-add-key');
  if (m) m.classList.remove('hidden');
  onProviderPresetChange();
}

function closeAddKeyModal() {
  const m = document.getElementById('modal-add-key');
  if (m) m.classList.add('hidden');
}

function onProxyModeChange() {
  const mode = document.getElementById('add-key-proxy-mode')?.value;
  const wrap = document.getElementById('add-key-proxy-url-wrap');
  if (wrap) wrap.classList.toggle('hidden', mode !== 'custom');
}

function onProviderProtocolChange() {
  const proto = document.getElementById('add-key-protocol')?.value;
  const isCookies = proto === 'gemini_web_cookies';
  document.getElementById('add-key-base-url-wrap')?.classList.toggle('hidden', isCookies);
  document.getElementById('add-key-secret-wrap')?.classList.toggle('hidden', isCookies);
  document.getElementById('add-key-cookies-fields')?.classList.toggle('hidden', !isCookies);

  const baseEl = document.getElementById('add-key-base-url');
  const nameEl = document.getElementById('add-key-name');
  const modelsEl = document.getElementById('add-key-models');
  const proxyEl = document.getElementById('add-key-proxy-mode');
  if (isCookies) {
    if (nameEl && (!nameEl.value || Object.keys(PRESETS_META).includes(nameEl.value))) {
      nameEl.value = 'gemini-web-1';
    }
    if (modelsEl && !modelsEl.value.trim()) {
      modelsEl.value = 'gemini-web';
    }
    if (proxyEl) {
      proxyEl.value = 'direct';
      onProxyModeChange();
    }
  } else if (proto === 'gemini' && baseEl && !baseEl.value) {
    baseEl.value = PRESETS_META.gemini.url;
  } else if (proto === 'anthropic' && baseEl && !baseEl.value) {
    baseEl.value = PRESETS_META.anthropic.url;
  }
}

function onProviderPresetChange() {
  const prov = document.getElementById('add-key-provider')?.value || 'deepseek';
  const meta = PRESETS_META[prov] || PRESETS_META.custom;
  const baseEl = document.getElementById('add-key-base-url');
  const protoEl = document.getElementById('add-key-protocol');
  const modelsEl = document.getElementById('add-key-models');
  const nameEl = document.getElementById('add-key-name');
  if (baseEl) baseEl.value = meta.url;
  if (protoEl) protoEl.value = meta.proto;
  if (modelsEl) modelsEl.placeholder = meta.placeholder;
  if (nameEl && !nameEl.value) nameEl.value = prov === 'custom' ? 'custom-1' : prov;
  onProviderProtocolChange();
}

function getSelectedProxyValue() {
  const mode = document.getElementById('add-key-proxy-mode')?.value || 'auto';
  if (mode === 'custom') return document.getElementById('add-key-proxy-url')?.value.trim() || 'auto';
  return mode;
}

async function probeAndLoadProviderModels() {
  const statusEl = document.getElementById('add-key-probe-status');
  const btn = document.getElementById('btn-probe-provider');
  const provider = document.getElementById('add-key-name')?.value.trim() || document.getElementById('add-key-provider')?.value || 'custom';
  const protocol = document.getElementById('add-key-protocol')?.value || 'openai_compatible';
  const baseUrl = document.getElementById('add-key-base-url')?.value.trim() || '';
  const apiKey = document.getElementById('add-key-secret')?.value.trim() || '';
  const proxy = getSelectedProxyValue();

  if (btn) btn.disabled = true;
  if (statusEl) {
    statusEl.textContent = 'Проверка подключения и загрузка моделей...';
    statusEl.classList.remove('hidden');
  }
  try {
    const res = await fetch('/v1/providers/probe', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider, protocol, base_url: baseUrl, api_key: apiKey, proxy }),
    });
    const d = await res.json();
    if (!res.ok || d.status === 'error') {
      throw new Error(d.detail || d.message || `HTTP ${res.status}`);
    }
    const cleanModels = (d.models || []).filter(isChatOrCodeModel);
    const modelsInput = document.getElementById('add-key-models');
    if (modelsInput && cleanModels.length) {
      modelsInput.value = cleanModels.join(', ');
    }
    const chips = document.getElementById('add-key-models-chips');
    if (chips) {
      chips.innerHTML = cleanModels.slice(0, 12).map(m => `<span class="model-chip featured">${escapeHtml(m)}</span>`).join('');
    }
    if (statusEl) {
      statusEl.textContent = `200 OK · Найдено ${cleanModels.length} моделей`;
      statusEl.style.color = 'var(--accent-emerald-dark)';
    }
  } catch (err) {
    if (statusEl) {
      statusEl.textContent = `Ошибка: ${err.message}`;
      statusEl.style.color = 'var(--accent-rose)';
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function submitAddKeyForm(e) {
  e.preventDefault();
  const preset = document.getElementById('add-key-provider')?.value || 'custom';
  const protocol = document.getElementById('add-key-protocol')?.value || 'openai_compatible';
  const isCookies = protocol === 'gemini_web_cookies';
  const provider = isCookies ? 'gemini-web' : (document.getElementById('add-key-name')?.value.trim() || preset);
  const accName = document.getElementById('add-key-name')?.value.trim() || (isCookies ? 'gemini-web-1' : provider);
  const baseUrl = isCookies ? '' : (document.getElementById('add-key-base-url')?.value.trim() || '');
  const apiKey = isCookies ? '' : (document.getElementById('add-key-secret')?.value.trim() || '');
  const psid = isCookies ? (document.getElementById('add-key-psid')?.value.trim() || '') : null;
  const psidts = isCookies ? (document.getElementById('add-key-psidts')?.value.trim() || null) : null;
  const alias = document.getElementById('add-key-alias')?.value.trim() || accName;
  const proxy = getSelectedProxyValue();
  const rawModels = document.getElementById('add-key-models')?.value || '';
  const models = rawModels.split(/[,\n]+/).map(s => s.trim()).filter(isChatOrCodeModel);

  try {
    const res = await fetch('/v1/providers/keys', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        provider,
        name: accName,
        protocol,
        base_url: baseUrl,
        api_key: apiKey,
        secure_1psid: psid,
        secure_1psidts: psidts,
        alias,
        proxy,
        models,
      }),
    });
    const d = await res.json();
    if (!res.ok || d.status === 'error') {
      throw new Error(d.detail || d.message || `HTTP ${res.status}`);
    }
    showToast(`Провайдер ${alias} сохранён`, 'success');
    closeAddKeyModal();
    await fetchAccountsAndModels();
    await syncConnectedModels(true);
  } catch (err) {
    showToast('Ошибка сохранения: ' + err.message, 'err');
  }
}

// ------------------------------------------------------------------------
// 11. Orchestration Roles & Modal (/v1/orchestration/config)
// ------------------------------------------------------------------------
async function loadOrchestrationConfig() {
  try {
    const res = await fetch('/v1/orchestration/config');
    if (!res.ok) return;
    const data = await res.json();
    const cfg = data.config || {};
    _orchestrationFullConfig = cfg;
    _orchestrationRoleFallbacks = {
      planner: Array.isArray(cfg.planner?.fallback_order) ? [...cfg.planner.fallback_order] : [],
      coder: Array.isArray(cfg.coder?.fallback_order) ? [...cfg.coder.fallback_order] : [],
      reviewer: Array.isArray(cfg.reviewer?.fallback_order) ? [...cfg.reviewer.fallback_order] : [],
    };
    syncOrchestrationModelSelects();

    const archVal = cfg.planner?.primary || cfg.architect_model || '';
    const coderVal = cfg.coder?.primary || cfg.coder_model || '';
    const revVal = cfg.reviewer?.primary || cfg.auditor_model || '';
    const gateVal = cfg.hard_gate_cmd || 'python -m py_compile';

    if (state.dagStages[0] && archVal) state.dagStages[0].model = archVal;
    if (state.dagStages[1] && coderVal) state.dagStages[1].model = coderVal;
    if (state.dagStages[3] && revVal) state.dagStages[3].model = revVal;

    const pairs = [
      ['orch-architect-model', archVal],
      ['orch-coder-model', coderVal],
      ['orch-reviewer-model', revVal],
      ['right-role-architect', archVal],
      ['right-role-executor', coderVal],
      ['right-role-reviewer', revVal],
    ];
    pairs.forEach(([id, val]) => {
      const el = document.getElementById(id);
      if (el && val) el.value = val;
    });

    const rGate = document.getElementById('right-role-gate');
    if (rGate) rGate.value = gateVal;
    const mGate = document.getElementById('orch-gate-cmd');
    if (mGate) mGate.value = gateVal;
    const fbEl = document.getElementById('orch-fallback-order');
    if (fbEl && cfg.fallback_order) {
      fbEl.value = Array.isArray(cfg.fallback_order) ? cfg.fallback_order.join(', ') : cfg.fallback_order;
    }
    const rwEl = document.getElementById('orch-max-rework');
    if (rwEl && cfg.max_rework !== undefined) rwEl.value = cfg.max_rework;
    const modeEl = document.getElementById('orch-mode');
    if (modeEl && cfg.mode) modeEl.value = cfg.mode;
  } catch (e) {}
}

async function onRightRoleChange(role) {
  const arch = document.getElementById('right-role-architect')?.value;
  const coder = document.getElementById('right-role-executor')?.value;
  const reviewer = document.getElementById('right-role-reviewer')?.value;
  try {
    await fetch('/v1/orchestration/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        architect_model: arch,
        coder_model: coder,
        auditor_model: reviewer,
        planner: arch ? { primary: arch, fallback_order: _orchestrationRoleFallbacks.planner } : undefined,
        coder: coder ? { primary: coder, fallback_order: _orchestrationRoleFallbacks.coder } : undefined,
        reviewer: reviewer ? { primary: reviewer, fallback_order: _orchestrationRoleFallbacks.reviewer } : undefined,
      }),
    });
    showToast(`Роль «${role}» обновлена`, 'success');
  } catch (e) {}
}

async function onRightGateChange() {
  const gate = document.getElementById('right-role-gate')?.value.trim() || 'python -m py_compile';
  try {
    await fetch('/v1/orchestration/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ hard_gate_cmd: gate }),
    });
    showToast('Команда Local Hard Gate сохранена', 'success');
  } catch (e) {}
}

function openOrchestrationModal() {
  const m = document.getElementById('modal-orchestration');
  if (m) {
    m.classList.remove('hidden');
    loadOrchestrationConfig();
  }
}

function closeOrchestrationModal() {
  const m = document.getElementById('modal-orchestration');
  if (m) m.classList.add('hidden');
}

async function saveOrchestrationForm(e) {
  if (e) e.preventDefault();
  const arch = document.getElementById('orch-architect-model')?.value;
  const coder = document.getElementById('orch-coder-model')?.value;
  const reviewer = document.getElementById('orch-reviewer-model')?.value;
  const fallbackRaw = document.getElementById('orch-fallback-order')?.value;
  const gate = document.getElementById('orch-gate-cmd')?.value;
  const rw = document.getElementById('orch-max-rework')?.value;
  const mode = document.getElementById('orch-mode')?.value;
  const fallbackList = fallbackRaw ? fallbackRaw.split(',').map(s => s.trim()).filter(Boolean) : [];
  const nextMode = mode || state.mode || 'auto';

  try {
    const res = await fetch('/v1/orchestration/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        architect_model: arch,
        coder_model: coder,
        auditor_model: reviewer,
        planner: arch ? { primary: arch, fallback_order: _orchestrationRoleFallbacks.planner } : undefined,
        coder: coder ? { primary: coder, fallback_order: _orchestrationRoleFallbacks.coder } : undefined,
        reviewer: reviewer ? { primary: reviewer, fallback_order: _orchestrationRoleFallbacks.reviewer } : undefined,
        fallback_order: fallbackList,
        hard_gate_cmd: gate,
        max_rework: rw ? parseInt(rw, 10) : 2,
        mode: nextMode,
      }),
    });
    const d = await res.json();
    if (!res.ok || d.status === 'error') throw new Error(d.detail || d.message || `HTTP ${res.status}`);
    state.mode = nextMode;
    applyModeButtonsUI(nextMode);
    if (rw !== undefined && rw !== '') {
      state.maxRework = parseInt(rw, 10);
      const rwEl = document.getElementById('rework-val');
      if (rwEl) rwEl.textContent = String(state.maxRework);
    }
    await loadOrchestrationConfig();
    showToast(d.message || 'Настройки оркестрации сохранены', 'success');
    closeOrchestrationModal();
  } catch (err) {
    showToast('Ошибка сохранения: ' + err.message, 'err');
  }
}

// ------------------------------------------------------------------------
// 12. Solutions DB, DLP Sandbox, IDE Integrations, Updates & Uninstall
// ------------------------------------------------------------------------
async function fetchRealHistory() {
  try {
    const res = await fetch('/v1/ui/history?limit=15');
    if (!res.ok) return;
    const data = await res.json();
    state.historyItems = data.history || [];
    renderMiniCharts();
    if (state.activeView === 'solutions') renderSolutionsTab();
  } catch (e) {}
}

function renderSolutionsTab() {
  const grid = document.getElementById('solutions-grid');
  if (!grid) return;
  const q = (document.getElementById('solutions-search')?.value || '').trim().toLowerCase();
  const historyCards = (state.historyItems || []).map(item => ({
    title: item.model_requested || item.model || 'Запрос',
    tag: item.status || 'DONE',
    desc: `Токенов: ${item.total_tokens || 0} · Сэкономлено: ${item.tokens_saved || 0} · ${item.timestamp || ''}`,
  }));
  const corePatterns = [
    { title: 'resolve_http_proxy() для httpx', tag: 'Network', desc: 'Строки direct/auto/none преобразуются в None до открытия AsyncClient.' },
    { title: 'Изоляция 429 по паре (key, model)', tag: 'QuotaMesh', desc: 'Лимит одной модели не отключает остальные модели на том же ключе.' },
    { title: 'DLP-маскирование в RAM', tag: 'Security', desc: 'Секреты и локальные IP подменяются до отправки во внешние API и восстанавливаются в ответе.' },
  ];
  const combined = [...historyCards, ...corePatterns].filter(c =>
    !q || c.title.toLowerCase().includes(q) || c.desc.toLowerCase().includes(q) || c.tag.toLowerCase().includes(q)
  );
  grid.innerHTML = combined.map(c => `
    <div class="surface-card card-pad">
      <div class="node-head">
        <span class="node-title">${escapeHtml(c.title)}</span>
        <span class="mini-badge indigo">${escapeHtml(c.tag)}</span>
      </div>
      <p class="page-desc" style="margin-top:6px;">${escapeHtml(c.desc)}</p>
    </div>
  `).join('') || '<div class="page-desc">Совпадений не найдено.</div>';
}

function insertSampleDlp() {
  const el = document.getElementById('dlp-input');
  if (!el) return;
  el.value = 'OPENAI_KEY=sk-proj-test94819481948194819481\nDB_HOST=192.168.1.45:5432\nAUTH_TOKEN=ghp_1234567890abcdef1234567890abcdef1234';
  runDlpBench();
}

async function runDlpBench() {
  const input = document.getElementById('dlp-input')?.value || '';
  const outEl = document.getElementById('dlp-output');
  const rawEl = document.getElementById('dlp-output-raw');
  const badge = document.getElementById('dlp-count-badge');
  const tbody = document.getElementById('dlp-map-tbody');
  if (!input.trim()) {
    if (outEl) outEl.textContent = '';
    if (rawEl) rawEl.value = '';
    if (badge) badge.textContent = '0 скрыто';
    if (tbody) tbody.innerHTML = '';
    return;
  }
  try {
    const res = await fetch('/v1/ui/dlp/test', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text: input,
        mask_keys: document.getElementById('dlp-pol-keys')?.checked ?? true,
        mask_ips: document.getElementById('dlp-pol-ips')?.checked ?? true,
        mask_hosts: document.getElementById('dlp-pol-hosts')?.checked ?? true,
      }),
    });
    if (!res.ok) return;
    const d = await res.json();
    if (outEl) outEl.textContent = d.sanitized || '';
    if (rawEl) rawEl.value = d.sanitized || '';
    if (badge) badge.textContent = `${d.detected_count || 0} скрыто`;
    if (tbody) {
      tbody.innerHTML = (d.mappings || []).map(m => `
        <tr>
          <td>${escapeHtml(m.token || m.placeholder || '')}</td>
          <td><span class="mini-badge indigo">${escapeHtml(m.category)}</span></td>
          <td>${escapeHtml(m.original || m.original_preview || '')}</td>
          <td style="text-align:right;"><span class="mini-badge emerald">Masked</span></td>
        </tr>
      `).join('');
    }
  } catch (e) {}
}

async function fetchDlpLogs() {
  try {
    await fetch('/v1/ui/dlp/logs');
  } catch (e) {}
}

function switchIdeTab(tab) {
  state.ideTab = tab;
  document.querySelectorAll('.ide-tab-btn').forEach(b => b.classList.toggle('active', b.dataset.ideTab === tab));
  document.getElementById('ide-tab-ui')?.classList.toggle('hidden', tab !== 'ui');
  document.getElementById('ide-tab-cli')?.classList.toggle('hidden', tab !== 'cli');
}

function renderCliTab() {
  const el = document.getElementById('ide-tab-cli');
  if (!el) return;
  el.innerHTML = defaultCliCommands.map(c => `
    <div style="padding:12px 16px;border-bottom:1px solid var(--border);display:flex;align-items:center;justify-content:space-between;gap:12px;">
      <div>
        <div style="font-family:var(--font-mono);font-size:12px;font-weight:600;">${escapeHtml(c.cmd)}</div>
        <div style="font-size:11.5px;color:var(--text-secondary);">${escapeHtml(c.desc)}</div>
      </div>
      <button type="button" onclick="copyPlainText('${escapeHtml(c.cmd)}')" class="btn btn-ghost btn-sm">Копировать</button>
    </div>
  `).join('');
}

async function fetchIdeIntegrations() {
  try {
    const res = await fetch('/v1/integrations/scan');
    if (res.ok) {
      const d = await res.json();
      state.ides = d.targets || [];
      renderIdeTable();
    }
    const bRes = await fetch('/v1/ui/backups');
    if (bRes.ok) {
      const bd = await bRes.json();
      state.backups = bd.backups || [];
      renderBackupLog();
    }
  } catch (e) {}
}

function renderIdeTable() {
  const tbody = document.getElementById('ide-tbody');
  if (!tbody) return;
  if (!state.ides.length) {
    tbody.innerHTML = '<tr><td colspan="4" style="text-align:center;color:var(--text-muted);padding:16px;">IDE не обнаружены</td></tr>';
    return;
  }
  tbody.innerHTML = state.ides.map(ide => {
    const stCls = ide.connected ? 'emerald' : ide.detected ? 'amber' : '';
    const stLabel = ide.connected ? 'Подключено' : ide.detected ? 'Обнаружено' : 'Не найдено';
    return `
      <tr>
        <td><strong>${escapeHtml(ide.name || ide.id)}</strong></td>
        <td><span class="mini-badge ${stCls}">${escapeHtml(stLabel)}</span></td>
        <td style="font-family:var(--font-mono);font-size:11px;color:var(--text-secondary);">${escapeHtml(ide.config_path || '—')}</td>
        <td style="text-align:right;white-space:nowrap;">
          <button type="button" onclick="connectIde('${escapeHtml(ide.id)}')" class="btn btn-primary btn-sm">Подключить</button>
          <button type="button" onclick="pingIde('${escapeHtml(ide.id)}')" class="btn btn-ghost btn-sm">Тест</button>
          <button type="button" onclick="rollbackIde('${escapeHtml(ide.id)}')" class="btn btn-ghost btn-sm">Откатить</button>
        </td>
      </tr>
    `;
  }).join('');
}

function renderBackupLog() {
  const cnt = document.getElementById('backup-count');
  const log = document.getElementById('backup-log');
  if (cnt) cnt.textContent = `${state.backups.length} снимков`;
  if (log) {
    log.innerHTML = state.backups.length
      ? state.backups.slice(0, 10).map(b => `<div>${escapeHtml(b.original_path || b.filename || b)}</div>`).join('')
      : 'Резервных копий пока нет';
  }
}

async function connectIde(id) {
  try {
    const res = await fetch(`/v1/integrations/apply/${encodeURIComponent(id)}`, { method: 'POST' });
    const d = await res.json();
    const firstResult = Array.isArray(d.results) ? d.results[0] : d;
    const isOk = res.ok && (!firstResult || firstResult.success !== false);
    showToast(d.message || `${id} подключён`, isOk ? 'success' : 'err');
    fetchIdeIntegrations();
  } catch (e) {}
}

async function rollbackIde(id) {
  try {
    const res = await fetch(`/v1/integrations/revert/${encodeURIComponent(id)}`, { method: 'POST' });
    const d = await res.json();
    showToast(d.message || `Конфиг ${id} восстановлен`, res.ok ? 'success' : 'err');
    fetchIdeIntegrations();
  } catch (e) {}
}

async function pingIde(id) {
  try {
    const res = await fetch(`/v1/integrations/test/${encodeURIComponent(id)}`);
    const d = await res.json();
    const ok = res.ok && d.connected === true;
    showToast(d.message || `Проверка ${id}: ${ok ? 'OK' : (d.status || 'fail')}`, ok ? 'success' : 'warn');
  } catch (e) {}
}

function renderHardwareManual(hw) {
  const box = document.getElementById('manual-hardware-summary');
  if (!box || !hw) return;
  box.textContent = `GPU: ${hw.gpu_name || '—'} · VRAM: ${hw.vram_gb || 0} GB · RAM: ${hw.ram_gb || 0} GB · Рекомендация: ${hw.recommended_model || 'qwen2.5-coder:14b'}`;
}

function isAutoUpdateEnabled() {
  try {
    const v = localStorage.getItem('zca_auto_update');
    return v === null ? true : v === '1';
  } catch (e) {
    return true;
  }
}

function toggleAutoUpdateEnabled(enabled) {
  try {
    localStorage.setItem('zca_auto_update', enabled ? '1' : '0');
  } catch (e) {}
  if (typeof updateBottomActivityBar === 'function') {
    updateBottomActivityBar(enabled ? 'Автообновление с GitHub включено' : 'Автообновление с GitHub отключено', 'info');
  }
}

async function checkUpdates(opts = {}) {
  const line = document.getElementById('update-status-line');
  const autoBox = document.getElementById('setting-auto-update-enabled');
  if (autoBox) autoBox.checked = isAutoUpdateEnabled();
  if (opts.autoPrompt && !isAutoUpdateEnabled()) return;
  try {
    const res = await fetch('/v1/ui/updates/check');
    if (!res.ok) return;
    const data = await res.json();
    latestUpdateData = data;
    const hasUpdate = Boolean(data.has_update || data.update_available);
    const currVer = data.current_version || data.version || '1.6.1';
    if (hasUpdate) {
      if (line) {
        line.innerHTML = `Доступна новая версия v${escapeHtml(data.latest_version || '')} на GitHub`;
        line.classList.remove('hidden');
      }
      if (typeof updateBottomActivityBar === 'function') {
        updateBottomActivityBar(`Доступно обновление v${data.latest_version || ''} с GitHub`, 'info');
      }
      openUpdateModal(data);
    } else if (!opts.autoPrompt) {
      showToast(`Установлена актуальная версия v${currVer}`, 'success');
    }
  } catch (e) {}
}

function openUpdateModal(data) {
  const d = data || latestUpdateData;
  if (!d) return;
  const m = document.getElementById('modal-update');
  if (!m) return;
  document.getElementById('update-modal-curr-ver').textContent = `v${d.current_version || d.version || '1.6.1'}`;
  document.getElementById('update-modal-new-ver').textContent = `v${d.latest_version || d.version || '1.6.1'}`;
  document.getElementById('update-modal-notes-box').textContent = d.release_notes || 'Исправления и улучшения стабильности.';
  const manualBtn = document.getElementById('btn-manual-download');
  if (manualBtn && d.download_url) manualBtn.href = d.download_url;
  const installBtn = document.getElementById('btn-inapp-update');
  if (installBtn) {
    installBtn.disabled = false;
    installBtn.textContent = 'Обновить сейчас';
  }
  m.classList.remove('hidden');
}

function closeUpdateModal() {
  document.getElementById('modal-update')?.classList.add('hidden');
}

async function installUpdateNow() {
  const cont = document.getElementById('update-progress-container');
  const installBtn = document.getElementById('btn-inapp-update');
  if (cont) cont.classList.remove('hidden');
  if (installBtn) {
    installBtn.disabled = true;
    installBtn.textContent = 'Обновление...';
  }
  try {
    const startRes = await fetch('/v1/system/update/install', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        download_url: latestUpdateData?.download_url || '',
        sha256_digest: latestUpdateData?.sha256_digest || '',
      }),
    });
    const startData = startRes.ok ? await startRes.json().catch(() => ({})) : { status: 'error', message: `HTTP ${startRes.status}` };
    if (startData.status === 'error') {
      document.getElementById('update-progress-label').textContent = startData.message || 'Ошибка обновления';
      if (installBtn) {
        installBtn.disabled = false;
        installBtn.textContent = 'Повторить';
      }
      return;
    }
    if (updatePollTimer) clearInterval(updatePollTimer);
    updatePollTimer = setInterval(async () => {
      try {
        const pRes = await fetch('/v1/system/update/progress');
        if (!pRes.ok) return;
        const p = await pRes.json();
        const pct = Math.round(p.percent !== undefined ? p.percent : (p.progress || 0));
        document.getElementById('update-progress-pct').textContent = `${pct}%`;
        document.getElementById('update-progress-bar').style.width = `${pct}%`;
        document.getElementById('update-progress-label').textContent = p.message || p.status || 'Загрузка...';
        if (p.status === 'error') {
          clearInterval(updatePollTimer);
          if (installBtn) {
            installBtn.disabled = false;
            installBtn.textContent = 'Повторить';
          }
        } else if (pct >= 100 || p.done || p.status === 'applying') {
          clearInterval(updatePollTimer);
        }
      } catch (e) {}
    }, 600);
  } catch (e) {
    if (installBtn) {
      installBtn.disabled = false;
      installBtn.textContent = 'Обновить сейчас';
    }
  }
}

function openUninstallModal() {
  document.getElementById('modal-uninstall')?.classList.remove('hidden');
}

function closeUninstallModal() {
  document.getElementById('modal-uninstall')?.classList.add('hidden');
}

async function executeUninstall() {
  const btn = document.getElementById('btn-confirm-uninstall');
  if (btn) {
    btn.disabled = true;
    btn.textContent = 'Удаление...';
  }
  const keepBackups = document.getElementById('uninstall-keep-backups')?.checked || false;
  try {
    await fetch('/v1/system/uninstall', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ confirm: true, keep_backups: keepBackups }),
    });
    closeUninstallModal();
    setTimeout(() => {
      fetch('/v1/app/quit', { method: 'POST' }).catch(() => {});
      window.close();
    }, 600);
  } catch (e) {
    if (btn) {
      btn.disabled = false;
      btn.textContent = 'Удалить всё и закрыть';
    }
  }
}

// ------------------------------------------------------------------------
// 13. Bootstrap on Load
// ------------------------------------------------------------------------
function updateAdminSection(data) {
  const dirEl = document.getElementById('admin-data-dir');
  if (dirEl) dirEl.textContent = data.data_dir || '~/.zero-copy-agent';

  const brEl = document.getElementById('admin-browser-status');
  if (brEl) {
    const db = data.detected_browser;
    if (db && db.detected) {
      const activeTxt = db.running ? 'активен' : 'готов';
      brEl.innerHTML = `<span class="mini-badge ${db.running ? 'emerald' : 'blue'}">${escapeHtml(db.name || 'browser')} (${escapeHtml(activeTxt)})</span>`;
    } else {
      brEl.innerHTML = '<span class="mini-badge amber">Не обнаружен</span>';
    }
  }

  const olEl = document.getElementById('admin-ollama-status');
  if (olEl) {
    const ol = data.ollama_launcher || {};
    const olOn = Boolean(data.ollama?.online);
    const label = olOn ? 'Онлайн (:11434)' : (ol.installed ? 'Офлайн (установлен)' : 'Не установлен');
    const cls = olOn ? 'emerald' : (ol.installed ? 'amber' : 'slate');
    olEl.innerHTML = `<span class="mini-badge ${cls}">${escapeHtml(label)}</span>`;
  }
}

function togglePoliciesAccordion(forceOpen) {
  const body = document.getElementById('policies-accordion-body');
  const arrow = document.getElementById('policies-arrow');
  const btn = document.querySelector('.accordion-toggle');
  if (!body) return;
  const shouldOpen = typeof forceOpen === 'boolean' ? forceOpen : body.classList.contains('hidden');
  body.classList.toggle('hidden', !shouldOpen);
  if (arrow) arrow.textContent = shouldOpen ? '▾' : '▸';
  if (btn) btn.setAttribute('aria-expanded', shouldOpen ? 'true' : 'false');
  try { localStorage.setItem('zca_policies_open', shouldOpen ? 'true' : 'false'); } catch (e) {}
}

function initOrchResizer() {
  const resizer = document.getElementById('orch-resizer');
  const bottomPane = document.getElementById('orch-bottom-pane');
  const view = document.getElementById('view-orchestrator');
  if (!resizer || !bottomPane || !view) return;

  try {
    const savedH = Number(localStorage.getItem('zca_orch_bottom_h'));
    if (savedH >= 210 && savedH <= 560) {
      bottomPane.style.height = `${savedH}px`;
    }
  } catch (e) {}

  let startY = 0;
  let startH = 0;
  let dragging = false;

  const onMove = (ev) => {
    if (!dragging) return;
    const dy = startY - ev.clientY;
    const maxH = Math.max(240, view.getBoundingClientRect().height - 190);
    const nextH = Math.min(maxH, Math.max(210, startH + dy));
    bottomPane.style.height = `${Math.round(nextH)}px`;
    drawConnections();
  };

  const onUp = () => {
    if (!dragging) return;
    dragging = false;
    resizer.classList.remove('dragging');
    document.body.style.userSelect = '';
    try { localStorage.setItem('zca_orch_bottom_h', String(parseInt(bottomPane.style.height || '0', 10) || 290)); } catch (e) {}
    window.removeEventListener('mousemove', onMove);
    window.removeEventListener('mouseup', onUp);
  };

  resizer.addEventListener('mousedown', (ev) => {
    ev.preventDefault();
    dragging = true;
    startY = ev.clientY;
    startH = bottomPane.getBoundingClientRect().height;
    resizer.classList.add('dragging');
    document.body.style.userSelect = 'none';
    window.addEventListener('mousemove', onMove);
    window.addEventListener('mouseup', onUp);
  });
}

window.addEventListener('DOMContentLoaded', () => {
  renderTraces();
  renderGlobalModelSelect();
  renderMetrics();
  renderCliTab();
  renderMiniCharts();
  initOrchResizer();
  initTraceResizer();
  initUiRedesignV161();
  try {
    const polOpen = localStorage.getItem('zca_policies_open') === 'true';
    togglePoliciesAccordion(polOpen);
  } catch (e) {}

  const stage = document.getElementById('canvas-stage');
  window.addEventListener('resize', drawConnections);
  if (stage && typeof ResizeObserver !== 'undefined') {
    new ResizeObserver(() => drawConnections()).observe(stage);
  }

  fetchSystemStatus();
  loadPersistedSettings();
  loadOrchestrationMode();
  fetchHardwareAdvisor();
  connectActivityStream();
  fetchAccountsAndModels();
  syncConnectedModels();
  fetchIdeIntegrations();
  refreshIdeDiscovery();
  fetchRealHistory();
  loadOrchestrationConfig();

  setInterval(fetchSystemStatus, 4000);
  setInterval(refreshSimpleDashboard, 4000);
  setInterval(tickQuotaCountdowns, 1000);
  setTimeout(refreshSimpleDashboard, 400);
  setTimeout(drawConnections, 80);
  setTimeout(() => checkUpdates({ autoPrompt: true }), 2000);
});

// ------------------------------------------------------------------------
// v1.6.1 UX Redesign: Dual Themes, Simple ("Watch & Enjoy") / Advanced Mode
// ------------------------------------------------------------------------
let _simpleDiffOpenFile = null;
let _simpleDashboardBusy = false;

function applyTheme(theme) {
  const norm = theme === 'dark' ? 'dark' : 'light';
  document.documentElement.dataset.theme = norm;
  if (document.body) document.body.dataset.theme = norm;
  const icon = document.getElementById('theme-toggle-icon');
  if (icon) icon.textContent = norm === 'dark' ? '☀️' : '🌙';
  try { localStorage.setItem('zca_theme', norm); } catch (e) {}
}

function toggleTheme() {
  const cur = (document.body && document.body.dataset.theme) || 'light';
  applyTheme(cur === 'dark' ? 'light' : 'dark');
}

function setUiMode(mode) {
  const norm = mode === 'advanced' ? 'advanced' : 'simple';
  if (document.body) document.body.dataset.uiMode = norm;
  document.querySelectorAll('#ui-mode-switch .ui-mode-btn').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.uiMode === norm);
  });
  const moreDet = document.getElementById('nav-more-details');
  if (moreDet) moreDet.open = (norm === 'advanced');
  try { localStorage.setItem('zca_ui_mode', norm); } catch (e) {}
  if (norm === 'advanced' && state.activeView === 'orchestrator') {
    requestAnimationFrame(drawConnections);
  } else if (norm === 'simple') {
    refreshSimpleDashboard();
  }
}

function updateBottomActivityBar(message, status = 'idle') {
  const msgEl = document.getElementById('activity-bottom-msg');
  const dotEl = document.getElementById('activity-bottom-dot');
  const timeEl = document.getElementById('activity-bottom-time');
  if (msgEl && message) msgEl.textContent = String(message);
  if (dotEl) {
    dotEl.className = 'dot ' + (status === 'error' ? 'error' : (status === 'running' ? 'running' : (status === 'ok' ? 'active' : 'idle')));
  }
  if (timeEl) {
    timeEl.textContent = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  }
}

async function runSimplePrompt(ev) {
  if (ev && ev.preventDefault) ev.preventDefault();
  const simpleInp = document.getElementById('simple-prompt-input');
  const text = simpleInp ? simpleInp.value.trim() : '';
  if (!text) {
    updateBottomActivityBar('Введите задачу для запуска конвейера', 'info');
    return;
  }
  const mainInp = document.getElementById('prompt-input');
  if (mainInp) mainInp.value = text;
  updateBottomActivityBar(`Запуск: ${text.slice(0, 80)}`, 'running');
  if (typeof startRealExecution === 'function') {
    await startRealExecution(text);
  }
  if (simpleInp) simpleInp.value = '';
  setTimeout(refreshSimpleDashboard, 500);
}

async function toggleSimpleInlineDiff(filePath) {
  const box = document.getElementById('simple-inline-diff');
  if (!box) return;
  if (_simpleDiffOpenFile === filePath && !box.classList.contains('hidden')) {
    box.classList.add('hidden');
    _simpleDiffOpenFile = null;
    return;
  }
  _simpleDiffOpenFile = filePath;
  box.classList.remove('hidden');
  box.textContent = `Загрузка diff для ${filePath}...`;
  try {
    const res = await fetch(`/v1/ui/pipeline/live?workspace_dir=.&max_diff_chars=4000`);
    const d = await res.json();
    const diffTxt = d && d.diff && d.diff.diff ? d.diff.diff : '';
    box.textContent = diffTxt || `Нет изменений diff для ${filePath} (или workspace не git-репозиторий).`;
  } catch (e) {
    box.textContent = `Не удалось получить diff: ${e.message}`;
  }
}

function _mapStageStatusClass(stage, currentStage, overallStatus) {
  const s = String(currentStage || '').toLowerCase();
  const st = String(overallStatus || '').toLowerCase();
  if (st === 'approved') return 'done';
  if (st === 'failed' || st === 'fallback_to_ide') return 'error';
  const order = {
    architect: ['decompose', 'architect'],
    executor: ['tier_0', 'execute_module', 'model_batch', 'contract_recovery'],
    gate: ['hard_gate', 'visual_qc'],
    audit: ['review', 'audit'],
  };
  const idxMap = { architect: 0, executor: 1, gate: 2, audit: 3 };
  let activeIdx = -1;
  for (const [k, keys] of Object.entries(order)) {
    if (keys.some(tok => s.includes(tok))) { activeIdx = idxMap[k]; break; }
  }
  const myIdx = idxMap[stage];
  if (activeIdx < 0) return '';
  if (myIdx < activeIdx) return 'done';
  if (myIdx === activeIdx) return 'running';
  return '';
}

async function refreshSimpleDashboard() {
  if (_simpleDashboardBusy) return;
  _simpleDashboardBusy = true;
  try {
    const res = await fetch('/v1/ui/pipeline/live');
    if (!res.ok) return;
    const d = await res.json();

    // 1. Local GPU KPI
    const gpuBadge = document.getElementById('simple-gpu-badge');
    const gpuStatus = document.getElementById('simple-gpu-status');
    const gpuSub = document.getElementById('simple-gpu-sub');
    const lv = d.local_vram || {};
    if (gpuStatus) {
      gpuStatus.textContent = state.ollamaOnline ? (lv.label || 'Ollama онлайн') : 'Ollama офлайн';
    }
    if (gpuBadge) {
      gpuBadge.className = 'mini-badge ' + (state.ollamaOnline ? 'emerald' : 'slate');
      gpuBadge.textContent = state.ollamaOnline ? 'Online' : 'Offline';
    }
    if (gpuSub) {
      const tokS = lv.tok_per_sec ? `${Number(lv.tok_per_sec).toFixed(1)} tok/s` : '— tok/s';
      const vr = lv.vram_ratio !== null && lv.vram_ratio !== undefined ? `VRAM ${Math.round(lv.vram_ratio * 100)}%` : 'VRAM / /api/ps';
      gpuSub.textContent = `${vr} · ${tokS}`;
    }

    // 2. Browser Bridge KPI
    const brBadge = document.getElementById('simple-bridge-badge');
    const brStatus = document.getElementById('simple-bridge-status');
    const brSub = document.getElementById('simple-bridge-sub');
    const chMap = d.channel_health || {};
    const webEntries = Object.entries(chMap).filter(([k]) => k.includes('gemini-web') || k.includes('aistudio'));
    const cdCount = webEntries.filter(([, v]) => v && v.cooldown_active).length;
    if (brStatus) {
      brStatus.textContent = webEntries.length ? `${webEntries.length} узл.` : 'Готов к запуску';
    }
    if (brBadge) {
      brBadge.className = 'mini-badge ' + (cdCount > 0 ? 'amber' : (webEntries.length ? 'emerald' : 'slate'));
      brBadge.textContent = cdCount > 0 ? `Cooldown: ${cdCount}` : (webEntries.length ? 'OK' : 'Idle');
    }
    if (brSub) {
      brSub.textContent = 'gemini-web · aistudio-web';
    }

    // 3. Savings KPI
    const savVal = document.getElementById('simple-savings-value');
    const savSub = document.getElementById('simple-savings-sub');
    const latAvg = document.getElementById('metric-latency-avg');
    if (savVal) savVal.textContent = `${Number(d.tokens_saved || 0).toLocaleString()} tok`;
    if (savSub) savSub.textContent = `p50: ${latAvg ? latAvg.textContent : '—'} ms · $${Number(d.saved_usd || 0).toFixed(2)}`;

    // 4. Pipeline card & stepper
    const pidEl = document.getElementById('simple-pipe-id');
    const pTextEl = document.getElementById('simple-pipe-status-text');
    if (pidEl) {
      pidEl.textContent = d.job_id || 'pipe-idle';
      pidEl.className = 'mini-badge ' + (d.status === 'running' ? 'blue' : (d.status === 'approved' ? 'emerald' : (d.status === 'failed' || d.status === 'fallback_to_ide' ? 'rose' : 'slate')));
    }
    if (pTextEl) {
      pTextEl.textContent = d.fallback_reason ? `Fallback: ${d.fallback_reason.slice(0, 90)}` : `${d.stage || 'idle'} (${d.status || 'idle'})`;
    }
    document.querySelectorAll('#simple-stepper .simple-step').forEach(el => {
      const cls = _mapStageStatusClass(el.dataset.stage, d.stage, d.status);
      el.className = 'simple-step' + (cls ? ` ${cls}` : '');
      const dot = el.querySelector('.dot');
      if (dot) dot.className = 'dot ' + (cls === 'done' ? 'active' : (cls === 'running' ? 'running' : (cls === 'error' ? 'error' : 'idle')));
    });

    // 5. Files list
    const filesWrap = document.getElementById('simple-files-list');
    const files = Array.isArray(d.active_files) ? d.active_files : [];
    if (filesWrap && files.length) {
      const fileState = d.status === 'approved' ? 'готово' : (d.status === 'running' ? 'в работе' : 'rework');
      const badgeCls = d.status === 'approved' ? 'emerald' : (d.status === 'running' ? 'blue' : 'amber');
      filesWrap.innerHTML = files.map(f => (
        `<button type="button" class="simple-file-row" onclick="toggleSimpleInlineDiff('${escapeHtml(f)}')">`
        + `<span>${escapeHtml(f)}</span>`
        + `<span class="mini-badge ${badgeCls}">${fileState}</span>`
        + `</button>`
      )).join('');
    }

    // 6. Model Request / Response & created/edited files feed
    const qaFeed = document.getElementById('simple-qa-feed');
    const qaCount = document.getElementById('simple-qa-count');
    const exchanges = Array.isArray(d.recent_exchanges) ? d.recent_exchanges : [];
    if (qaCount) qaCount.textContent = String(exchanges.length);
    if (qaFeed && exchanges.length) {
      qaFeed.innerHTML = exchanges.map(ex => {
        const st = String(ex.status || '').toLowerCase();
        const badgeCls = st === 'done' ? 'emerald' : (st === 'started' || st === 'running' ? 'blue' : (st === 'cooldown' ? 'amber' : 'rose'));
        const reqTxt = ex.prompt_snippet || (ex.prompt_chars ? `[${ex.prompt_chars} симв. — текст не сохранён]` : '—');
        const respTxt = ex.error ? `Ошибка: ${ex.error}` : (ex.response_snippet || (ex.response_chars ? `[${ex.response_chars} симв. — текст не сохранён]` : 'Ожидание ответа...'));
        const exFiles = Array.isArray(ex.extracted_files) ? ex.extracted_files : [];
        const filesHtml = exFiles.length
          ? `<div class="simple-qa-files"><span class="field-hint">Файлы:</span>${exFiles.map(fp => `<button type="button" class="simple-qa-file-chip" onclick="toggleSimpleInlineDiff('${escapeHtml(fp)}')">${escapeHtml(fp)}</button>`).join('')}</div>`
          : '';
        return (
          `<div class="simple-qa-item">`
          + `<div class="simple-qa-head">`
          + `<div class="simple-qa-meta">`
          + `<span class="mini-badge ${badgeCls}">${escapeHtml(ex.status || '—')}</span>`
          + `<strong>${escapeHtml(ex.model || '—')}</strong>`
          + `<span class="field-hint">${escapeHtml(ex.channel || '')}${ex.stage ? ' · ' + escapeHtml(ex.stage) : ''}</span>`
          + `</div>`
          + `<span class="field-hint">${Number(ex.duration_ms || 0)} ms · ${Number(ex.prompt_chars || 0)}→${Number(ex.response_chars || 0)} симв.</span>`
          + `</div>`
          + `<div class="simple-qa-grid">`
          + `<div class="simple-qa-col"><span class="simple-qa-col-label">Запрос</span><pre class="simple-qa-box">${escapeHtml(reqTxt)}</pre></div>`
          + `<div class="simple-qa-col"><span class="simple-qa-col-label">Ответ</span><pre class="simple-qa-box">${escapeHtml(respTxt)}</pre></div>`
          + `</div>`
          + filesHtml
          + `</div>`
        );
      }).join('');
    }

    // 7. Thin bottom ActivityTracker bar
    const lastErrs = Array.isArray(d.last_errors) ? d.last_errors : [];
    if (lastErrs.length) {
      updateBottomActivityBar(lastErrs[lastErrs.length - 1], d.status === 'running' ? 'running' : (d.status === 'approved' ? 'ok' : 'idle'));
    }
  } catch (e) {
    updateBottomActivityBar('Нет связи с /v1/ui/pipeline/live', 'error');
  } finally {
    _simpleDashboardBusy = false;
  }
}

function initUiRedesignV161() {
  let savedTheme = 'light';
  let savedMode = 'simple';
  try {
    savedTheme = localStorage.getItem('zca_theme') || (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
    savedMode = localStorage.getItem('zca_ui_mode') || 'simple';
  } catch (e) {}
  applyTheme(savedTheme);
  setUiMode(savedMode);
}
