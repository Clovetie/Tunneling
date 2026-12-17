/* ==========================================================================
   Facility schematic view (v6.5 / V7 WIP)
   --------------------------------------------------------------------------
   A decorative visualization of live AgentBus / workflow state.
   Every avatar animation is simulated only and is never evidence of real
   work. Only messages authored through `agent_bus {action:"public_intent"}`
   by a registered agent receive the `PUBLIC INTENT` label.

   Rendering builds DOM nodes via createElement / createElementNS +
   textContent exclusively — never HTML string sinks.
   ========================================================================== */
(function () {
  'use strict';

  const VERSION = '7.5.0';
  const POLL_MS = 6000;
  const MANAGER_STORAGE_KEY = 'arena_facility_manager_v1';
  const FACILITY_RISK_PE = { ZAYIN: 4, TETH: 8, HE: 14, WAW: 22, ALEPH: 32 };
  const FACILITY_WORK_TYPES = ['instinct', 'insight', 'attachment', 'repression'];
  const FACILITY_SPRITES = {
    'ink-gull': { name: 'Ink Gull', src: '/static/images/anomaly-ink-gull.png' },
    'porcelain-choir': { name: 'Porcelain Choir', src: '/static/images/anomaly-porcelain-choir.png' },
    'root-watcher': { name: 'Root Watcher', src: '/static/images/anomaly-root-watcher.png' },
  };
  const GEAR_CHOICES = {
    weapon: ['', 'Quietus baton', 'Lantern carbine', 'Glass-thread cutter', 'Rootbound maul'],
    suit: ['', 'Containment weave', 'Charcoal ward', 'Porcelain shell', 'Mycelium mantle'],
    gift: ['', 'Red thread charm', 'Silent bell pin', 'Seed of resolve', 'Night-shift badge'],
  };
  const SECTOR_ORDER = ['active', 'review', 'blocked', 'queued', 'done'];
  const SECTOR_LABELS = {
    active: 'Active chambers',
    review: 'Needs review',
    blocked: 'Blocked chambers',
    queued: 'Queued chambers',
    done: 'Approved / done',
  };

  const $ = (id) => document.getElementById(id);

  function defaultManagerState(nowSeconds) {
    return {
      schema: 'arena-facility-manager/1', day: 1, phase: 'active', quota: 40, endedQuota: null,
      startedAt: nowSeconds, endedAt: null, history: [], loadouts: {},
    };
  }

  function normalizeManagerState(raw, nowSeconds) {
    const now = Number.isFinite(Number(nowSeconds)) ? Number(nowSeconds) : Date.now() / 1000;
    const fallback = defaultManagerState(now);
    if (!raw || typeof raw !== 'object' || raw.schema !== 'arena-facility-manager/1') return fallback;
    const day = Number.isInteger(raw.day) && raw.day > 0 && raw.day <= 1000000 ? raw.day : 1;
    const quota = Number.isFinite(Number(raw.quota)) ? Math.max(1, Math.min(10000, Math.round(Number(raw.quota)))) : 40;
    const phase = raw.phase === 'intermission' ? 'intermission' : 'active';
    const startedAt = Number.isFinite(Number(raw.startedAt)) && Number(raw.startedAt) > 0
      ? Number(raw.startedAt) : now;
    const endedAt = phase === 'intermission' && raw.endedAt != null
      && Number.isFinite(Number(raw.endedAt)) && Number(raw.endedAt) > 0
      ? Number(raw.endedAt) : null;
    const endedQuota = phase === 'intermission'
      ? (raw.endedQuota != null && Number.isFinite(Number(raw.endedQuota))
        ? Math.max(1, Math.min(10000, Math.round(Number(raw.endedQuota)))) : quota)
      : null;
    const history = Array.isArray(raw.history) ? raw.history.slice(-30).filter(row => row && typeof row === 'object').map(row => ({
      day: Math.max(1, Math.min(1000000, Math.round(Number(row.day) || 1))),
      earned: Math.max(0, Math.round(Number(row.earned) || 0)),
      quota: Math.max(1, Math.min(10000, Math.round(Number(row.quota) || 40))),
      endedAt: row.endedAt != null && Number.isFinite(Number(row.endedAt)) && Number(row.endedAt) > 0
        ? Number(row.endedAt) : null,
    })) : [];
    const loadouts = {};
    if (raw.loadouts && typeof raw.loadouts === 'object' && !Array.isArray(raw.loadouts)) {
      Object.keys(raw.loadouts).slice(0, 200).forEach(id => {
        const row = raw.loadouts[id];
        if (!row || typeof row !== 'object' || id.length > 160) return;
        const clean = {};
        Object.keys(GEAR_CHOICES).forEach(slot => {
          const value = String(row[slot] || '');
          if (GEAR_CHOICES[slot].includes(value)) clean[slot] = value;
        });
        if (Object.values(clean).some(Boolean)) loadouts[id] = clean;
      });
    }
    return { schema: 'arena-facility-manager/1', day, phase, quota, endedQuota, startedAt, endedAt, history, loadouts };
  }

  function readManagerState() {
    const now = Date.now() / 1000;
    try {
      const raw = localStorage.getItem(MANAGER_STORAGE_KEY);
      return raw ? normalizeManagerState(JSON.parse(raw), now) : defaultManagerState(now);
    } catch (_) { return defaultManagerState(now); }
  }

  function saveManagerState() {
    try {
      localStorage.setItem(MANAGER_STORAGE_KEY, JSON.stringify(state.manager));
      return true;
    } catch (_) { return false; }
  }

  function handleManagerStorage(event) {
    if (!event || (event.key !== MANAGER_STORAGE_KEY && event.key !== null)) return false;
    const now = Date.now() / 1000;
    let next;
    if (event.key === null || event.newValue === null) {
      next = defaultManagerState(now);
    } else {
      let raw;
      try { raw = JSON.parse(String(event.newValue)); }
      catch (_) {
        setStatus('Ignored invalid manager-state update from another tab.');
        return false;
      }
      if (!raw || typeof raw !== 'object' || Array.isArray(raw)
          || raw.schema !== 'arena-facility-manager/1') {
        setStatus('Ignored incompatible manager-state update from another tab.');
        return false;
      }
      next = normalizeManagerState(raw, now);
    }
    state.manager = next;
    render();
    renderLoadoutEditor();
    setStatus(event.key === null || event.newValue === null
      ? 'Manager state cleared in another tab.'
      : 'Manager state synchronized from another Facility tab.');
    return true;
  }

  function facilityTags(task) {
    return Array.isArray(task && task.tags) ? task.tags.map(tag => String(tag)) : [];
  }

  function isFacilityAbnormality(task) {
    return facilityTags(task).includes('facility-abnormality');
  }

  function isFacilitySuppression(task) {
    return facilityTags(task).includes('facility-suppression');
  }

  function facilityRisk(task) {
    const tag = facilityTags(task).find(value => value.indexOf('facility-risk:') === 0);
    const risk = tag ? tag.slice('facility-risk:'.length).toUpperCase() : 'ZAYIN';
    return Object.prototype.hasOwnProperty.call(FACILITY_RISK_PE, risk) ? risk : 'ZAYIN';
  }

  function facilityWorkType(task) {
    const tag = facilityTags(task).find(value => value.indexOf('facility-work:') === 0);
    const work = tag ? tag.slice('facility-work:'.length).toLowerCase() : 'insight';
    return FACILITY_WORK_TYPES.includes(work) ? work : 'insight';
  }

  function facilityForm(task) {
    const tag = facilityTags(task).find(value => value.indexOf('facility-form:') === 0);
    const form = tag ? tag.slice('facility-form:'.length).toLowerCase() : '';
    if (FACILITY_SPRITES[form]) return form;
    const key = String((task && (task.taskId || task.id)) || 'unknown');
    let hash = 0;
    for (let i = 0; i < key.length; i += 1) hash = ((hash * 31) + key.charCodeAt(i)) >>> 0;
    return Object.keys(FACILITY_SPRITES)[hash % Object.keys(FACILITY_SPRITES).length];
  }

  function taskNeedsSuppression(task) {
    // Only an explicit manager-declared breach should open the suppression
    // workflow; a dependency-blocked or adopted blocked task still needs review.
    return facilityTags(task).includes('facility-breach');
  }

  function quotaProgress(tasks, manager, nowSeconds) {
    const m = manager || defaultManagerState(Date.now() / 1000);
    const now = Number.isFinite(Number(nowSeconds)) ? Number(nowSeconds) : Date.now() / 1000;
    const end = m.phase === 'intermission' && m.endedAt != null && Number.isFinite(Number(m.endedAt)) ? Number(m.endedAt) : now;
    let earned = 0;
    let approved = 0;
    (tasks || []).forEach(task => {
      if (!isFacilityAbnormality(task)) return;
      const review = task.review || {};
      const at = Number(review.at);
      if (review.state !== 'approved' || !Number.isFinite(at) || at < Number(m.startedAt || 0) || at > end) return;
      earned += FACILITY_RISK_PE[facilityRisk(task)] || FACILITY_RISK_PE.ZAYIN;
      approved += 1;
    });
    const target = Math.max(1, Math.min(10000, Math.round(Number(m.quota) || 40)));
    return { earned, target, remaining: Math.max(0, target - earned), approved, complete: earned >= target };
  }

  const state = {
    manager: readManagerState(),
    agents: [],
    tasks: [],
    activity: [],
    messages: [],
    pinned: [],
    counts: {},
    pagination: null,
    selected: null,        // { kind: 'task'|'agent', id: string, item: object }
    pulledResults: {},     // taskId -> { result, artifacts, pulledAt, pulledBy }
    laneFilter: '',
    showDone: true,
    showLinks: true,
    tlFilter: 'all',       // all | intent | directive | chat | events
    tlAllScope: false,
    zoom: 1,
    paused: false,
    active: false,
    mounted: false,
    detailKey: '',
    timer: null,
    pan: null,
    lastRefresh: null,
  };

  // ------------------------------------------------------------------ auth/io
  function headers() {
    const h = { 'Content-Type': 'application/json' };
    let t = '';
    try { t = localStorage.getItem('arena_bridge_token') || ''; } catch (_) { /* ignore */ }
    if (!t && window.getToken) t = window.getToken() || '';
    if (t) h.Authorization = 'Bearer ' + t;
    return h;
  }

  async function api(url, opts) {
    const r = await fetch(url, Object.assign({ cache: 'no-store', headers: headers() }, opts || {}));
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      let msg = d.error || ('HTTP ' + r.status);
      if (r.status === 403 && !/read.?only|scope/i.test(msg)) {
        msg = msg + ' (read-only mode or insufficient token scope)';
      }
      const err = new Error(msg);
      err.status = r.status;
      throw err;
    }
    return d;
  }

  function actorName() {
    const inp = $('op-sender') || $('chat-sender');
    const val = inp && inp.value ? String(inp.value).trim() : '';
    return val || 'Operator';
  }

  function setStatus(msg) {
    const el = $('facility-status');
    if (el) el.textContent = msg == null ? '' : String(msg);
  }

  function text(tag, value, cls) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (value != null) e.textContent = String(value);
    return e;
  }

  function svgEl(tag, attrs) {
    const e = document.createElementNS('http://www.w3.org/2000/svg', tag);
    Object.keys(attrs || {}).forEach((k) => e.setAttribute(k, String(attrs[k])));
    return e;
  }

  function fmtDuration(seconds) {
    if (seconds == null || !isFinite(Number(seconds))) return '';
    const s = Math.max(0, Math.round(Number(seconds)));
    if (s < 60) return s + 's';
    if (s < 3600) return Math.floor(s / 60) + 'm ' + (s % 60) + 's';
    return Math.floor(s / 3600) + 'h ' + Math.floor((s % 3600) / 60) + 'm';
  }

  function fmtAge(seconds) {
    if (seconds == null || !isFinite(Number(seconds))) return 'unknown';
    const s = Math.max(0, Math.round(Number(seconds)));
    if (s < 60) return s + 's ago';
    if (s < 3600) return Math.round(s / 60) + 'm ago';
    if (s < 86400) return Math.round(s / 3600) + 'h ago';
    return Math.round(s / 86400) + 'd ago';
  }

  function currentQuota() {
    const manager = state.manager.phase === 'intermission'
      ? Object.assign({}, state.manager, { quota: state.manager.endedQuota || state.manager.quota })
      : state.manager;
    return quotaProgress(state.tasks, manager, Date.now() / 1000);
  }

  function fillLoadoutAgentSelect() {
    const sel = $('facility-loadout-agent');
    if (!sel) return;
    const previous = sel.value || '';
    sel.replaceChildren(new Option('Select a registered agent', ''));
    state.agents.forEach(agent => {
      const id = agent.agentId || agent.id;
      const option = new Option((agent.name || id) + ' · ' + (agent.online ? 'online' : 'offline'), id);
      option.disabled = false;
      sel.appendChild(option);
    });
    const retained = previous && state.agents.some(agent => (agent.agentId || agent.id) === previous);
    if (retained) sel.value = previous;
    else if (previous) renderLoadoutEditor();
  }

  function renderLoadoutEditor() {
    const sel = $('facility-loadout-agent');
    const summary = $('facility-gear-current');
    const agentId = sel && sel.value;
    if (!agentId) {
      ['weapon', 'suit', 'gift'].forEach(slot => {
        const control = $('facility-gear-' + slot);
        if (control) control.value = '';
      });
      if (summary) summary.textContent = 'Select a registered agent to inspect their loadout.';
      return;
    }
    const agent = agentById(agentId);
    const gear = state.manager.loadouts[agentId] || {};
    ['weapon', 'suit', 'gift'].forEach(slot => {
      const control = $('facility-gear-' + slot);
      if (control) control.value = gear[slot] || '';
    });
    if (summary) {
      const rows = [gear.weapon, gear.suit, gear.gift].filter(Boolean);
      summary.textContent = (agent ? agent.name : agentId) + ': '
        + (rows.length ? rows.join(' · ') : 'no equipment issued');
    }
  }

  function renderManagerConsole() {
    const manager = state.manager;
    const progress = currentQuota();
    const day = $('facility-day-number');
    const phase = $('facility-day-phase');
    const earned = $('facility-quota-earned');
    const targetLabel = $('facility-quota-target-label');
    const targetInputLabel = $('facility-quota-input-label');
    const target = $('facility-quota-target');
    const bar = $('facility-quota-progress');
    const note = $('facility-quota-note');
    const endButton = $('facility-end-day');
    const startButton = $('facility-start-day');
    const dayStatus = $('facility-day-status');
    if (day) day.textContent = String(manager.day).padStart(2, '0');
    if (phase) {
      phase.textContent = manager.phase === 'active' ? 'DAY ACTIVE' : 'DEPLOYMENT WINDOW';
      phase.classList.toggle('is-intermission', manager.phase === 'intermission');
    }
    if (earned) earned.textContent = String(progress.earned);
    if (targetLabel) targetLabel.textContent = String(progress.target);
    if (targetInputLabel) targetInputLabel.textContent = manager.phase === 'active' ? 'Set quota' : 'Next day quota';
    if (target && target.value !== String(manager.quota)) target.value = String(manager.quota);
    if (bar) {
      bar.max = String(progress.target);
      bar.value = String(Math.min(progress.earned, progress.target));
      bar.setAttribute('aria-valuetext', progress.earned + ' of ' + progress.target + ' PE');
    }
    if (note) {
      let message;
      if (manager.phase === 'intermission') message = 'Day closed at '
        + progress.earned + ' / ' + progress.target + ' PE. Next day target: '
        + manager.quota + ' PE. Active agent work continues.';
      else if (progress.complete) message = 'Quota met. The day remains open until you end it.';
      else message = progress.remaining + ' PE remaining. Only manager-approved abnormality work earns quota.';
      if (state.pagination && state.pagination.truncated) {
        message += ' Board is paginated; PE may be incomplete until all tasks are loaded.';
      }
      note.textContent = message;
    }
    if (endButton) endButton.hidden = manager.phase !== 'active';
    if (startButton) {
      startButton.hidden = manager.phase !== 'intermission';
      startButton.textContent = 'Begin Day ' + (manager.day + 1);
    }
    if (dayStatus) dayStatus.textContent = manager.phase === 'active'
      ? 'Day ' + manager.day + ' · work continues'
      : 'Day ' + manager.day + ' closed · agents still working';
    fillLoadoutAgentSelect();
    renderDayHistory();
  }

  function renderDayHistory() {
    const list = $('facility-history-list');
    const count = $('facility-history-count');
    if (!list) return;
    list.replaceChildren();
    const history = Array.isArray(state.manager.history) ? state.manager.history : [];
    const rows = history.slice(-8).reverse();
    const exportButton = $('facility-history-export');
    if (exportButton) exportButton.disabled = history.length === 0;
    if (count) count.textContent = history.length
      ? history.length + ' closed day' + (history.length === 1 ? '' : 's')
      : 'No closed days yet';
    if (!rows.length) {
      list.appendChild(text('li', 'Close your first day to create a quota record.', 'muted small'));
      return;
    }
    rows.forEach(row => {
      const item = document.createElement('li');
      item.className = 'facility-history-row';
      const head = text('div', null, 'facility-history-row-head');
      head.appendChild(text('strong', 'DAY ' + String(row.day).padStart(2, '0')));
      const met = row.earned >= row.quota;
      head.appendChild(text('span', met ? 'QUOTA MET' : (Math.max(0, row.quota - row.earned) + ' PE SHORT'),
        'facility-history-result' + (met ? ' is-met' : ' is-short')));
      item.appendChild(head);
      item.appendChild(text('div', row.earned + ' / ' + row.quota + ' PE earned', 'facility-history-pe'));
      const ended = row.endedAt == null ? NaN : Number(row.endedAt);
      const date = new Date(ended * 1000);
      const stamp = text('time', Number.isFinite(ended) && Number.isFinite(date.getTime())
        ? date.toLocaleString() : 'Close time unavailable', 'facility-history-date');
      stamp.dateTime = Number.isFinite(date.getTime()) ? date.toISOString() : '';
      item.appendChild(stamp);
      list.appendChild(item);
    });
  }

  function buildDayHistoryCsv(history) {
    const fields = [['day', 'earned_pe', 'quota_pe', 'shortfall_pe', 'quota_met', 'closed_at_utc']];
    (Array.isArray(history) ? history.slice(-30) : []).forEach(row => {
      if (!row || typeof row !== 'object') return;
      const day = Math.max(1, Math.min(1000000, Math.round(Number(row.day) || 1)));
      const earnedValue = Number(row.earned);
      const earned = Number.isFinite(earnedValue) ? Math.max(0, Math.round(earnedValue)) : 0;
      const quotaValue = Number(row.quota);
      const quota = Number.isFinite(quotaValue) ? Math.max(1, Math.min(10000, Math.round(quotaValue))) : 40;
      const endedAt = Number(row.endedAt);
      const closedAt = Number.isFinite(endedAt) && endedAt > 0
        && Number.isFinite(new Date(endedAt * 1000).getTime())
        ? new Date(endedAt * 1000).toISOString() : '';
      fields.push([day, earned, quota, Math.max(0, quota - earned), earned >= quota ? 'yes' : 'no', closedAt]);
    });
    return fields.map(row => row.map(value => '"' + String(value).replace(/"/g, '""') + '"').join(',')).join('\r\n') + '\r\n';
  }

  function exportDayHistory() {
    const history = Array.isArray(state.manager.history) ? state.manager.history : [];
    if (!history.length) {
      setStatus('There are no closed days to export yet.');
      return false;
    }
    if (typeof Blob !== 'function' || !window.URL
        || typeof window.URL.createObjectURL !== 'function') {
      setStatus('CSV export is unavailable in this browser.');
      return false;
    }
    let url = '';
    let link = null;
    let appended = false;
    try {
      const blob = new Blob([buildDayHistoryCsv(history)], { type: 'text/csv;charset=utf-8' });
      url = window.URL.createObjectURL(blob);
      link = document.createElement('a');
      link.href = url;
      link.download = 'facility-quota-ledger-' + new Date().toISOString().slice(0, 10) + '.csv';
      link.hidden = true;
      if (!document.body) throw new Error('document body is unavailable');
      document.body.appendChild(link);
      appended = true;
      link.click();
      setStatus('Downloaded ' + history.length + ' quota record' + (history.length === 1 ? '' : 's') + ' as CSV.');
      return true;
    } catch (error) {
      setStatus('CSV export failed: ' + (error && error.message ? error.message : 'browser download unavailable'));
      return false;
    } finally {
      if (appended && document.body) document.body.removeChild(link);
      if (url && typeof window.URL.revokeObjectURL === 'function') {
        window.setTimeout(() => window.URL.revokeObjectURL(url), 1000);
      }
    }
  }

  function setQuotaTarget(value) {
    const amount = Number(value);
    if (!Number.isFinite(amount) || amount < 1) return false;
    state.manager.quota = Math.max(1, Math.min(10000, Math.round(amount)));
    const saved = saveManagerState();
    renderManagerConsole();
    setStatus(saved ? (state.manager.phase === 'intermission'
      ? 'Next day quota set to ' + state.manager.quota + ' PE. Day ' + state.manager.day + ' remains closed at its recorded target.'
      : 'Quota set to ' + state.manager.quota + ' PE for Day ' + state.manager.day + '.')
      : 'Quota updated for this session, but browser storage is unavailable.');
    return true;
  }

  function endDay() {
    if (state.manager.phase !== 'active') return false;
    const progress = currentQuota();
    const prompt = 'End Day ' + state.manager.day + ' at ' + progress.earned + ' / ' + progress.target
      + ' PE? This closes only the local quota window; all agent tasks and leases continue.';
    if (typeof window.confirm === 'function' && !window.confirm(prompt)) return false;
    const now = Date.now() / 1000;
    state.manager.history.push({ day: state.manager.day, earned: progress.earned,
      quota: progress.target, endedAt: now });
    state.manager.history = state.manager.history.slice(-30);
    state.manager.endedAt = now;
    state.manager.endedQuota = progress.target;
    state.manager.phase = 'intermission';
    const saved = saveManagerState();
    renderManagerConsole();
    setStatus(saved ? 'Day ' + state.manager.day + ' ended. Agents continue their active work; equip loadouts, then begin the next day.'
      : 'Day ended for this session, but browser storage is unavailable. Agent tasks were not changed.');
    return true;
  }

  function startNextDay() {
    if (state.manager.phase !== 'intermission') return false;
    state.manager.day = Math.min(1000000, state.manager.day + 1);
    state.manager.phase = 'active';
    state.manager.startedAt = Date.now() / 1000;
    state.manager.endedAt = null;
    state.manager.endedQuota = null;
    const saved = saveManagerState();
    renderManagerConsole();
    setStatus(saved ? 'Day ' + state.manager.day + ' started. Existing tasks and leases carried on without interruption.'
      : 'New day started for this session, but browser storage is unavailable. Agent tasks were not changed.');
    return true;
  }

  function saveLoadout() {
    const sel = $('facility-loadout-agent');
    const agentId = sel && sel.value;
    if (!agentId || !agentById(agentId)) { setStatus('Select a registered agent before issuing equipment.'); return false; }
    const gear = {};
    ['weapon', 'suit', 'gift'].forEach(slot => {
      const control = $('facility-gear-' + slot);
      const value = String((control && control.value) || '');
      if (GEAR_CHOICES[slot].includes(value) && value) gear[slot] = value;
    });
    if (Object.keys(gear).length) state.manager.loadouts[agentId] = gear;
    else delete state.manager.loadouts[agentId];
    const saved = saveManagerState();
    renderLoadoutEditor();
    render();
    setStatus(saved ? 'Loadout saved for ' + (agentById(agentId).name || agentId) + ' in this browser.'
      : 'Loadout updated for this session, but browser storage is unavailable.');
    return true;
  }

  function clearLoadout() {
    const sel = $('facility-loadout-agent');
    const agentId = sel && sel.value;
    if (!agentId) { setStatus('Select an agent first.'); return false; }
    delete state.manager.loadouts[agentId];
    const saved = saveManagerState();
    renderLoadoutEditor();
    render();
    setStatus(saved ? 'Equipment returned to storage for ' + (agentById(agentId) || {}).name + '.'
      : 'Loadout cleared for this session, but browser storage is unavailable.');
    return true;
  }

  function makeStamp(ts, prefix) {
    const d = new Date(Number(ts) * 1000);
    const label = (prefix ? prefix + ' ' : '') + d.toLocaleString();
    const el = text('time', label);
    el.dateTime = isFinite(d.getTime()) ? d.toISOString() : '';
    return el;
  }

  // -------------------------------------------------------------- pure helpers
  function isPublicIntent(m) {
    return !!(m && m.role === 'agent' && m.meta && m.meta.kind==='public_intent' && m.meta.authored === true);
  }

  function subtaskProgress(task) {
    const p = task && task.subtaskProgress;
    if (p && typeof p.total === 'number') {
      return { total: p.total, done: p.done || 0, active: p.active || 0, todo: p.todo || 0 };
    }
    const list = (task && task.subtasks) || [];
    let done = 0;
    let active = 0;
    list.forEach((s) => {
      if (s && s.status === 'done') done += 1;
      else if (s && s.status === 'in_progress') active += 1;
    });
    return { total: list.length, done, active, todo: Math.max(0, list.length - done - active) };
  }

  function computeDependents(tasks, taskId) {
    if (!taskId) return [];
    return (tasks || []).filter((t) =>
      (t.dependsOn || []).includes(taskId) || (t.blockedBy || []).includes(taskId)
    );
  }

  function taskMatches(task, query, laneFilter, showDone) {
    const lane = task.lane || 'queued';
    if (laneFilter && lane !== laneFilter) return false;
    if (!laneFilter && !showDone && lane === 'done') return false;
    if (!query) return true;
    const subText = (task.subtasks || []).map((s) => (s.title || '') + ' ' + (s.assigneeName || '')).join(' ');
    const hay = [
      task.title, task.taskId, task.lane, task.status, task.priority,
      task.assigneeName, (task.assigneeNames || []).join(' '),
      (task.tags || []).join(' '), subText,
    ].join(' ').toLowerCase();
    return hay.includes(query);
  }

  function agentMatches(agent, query) {
    if (!query) return true;
    const hay = [agent.name, agent.agentId, agent.role, agent.status,
      (agent.capabilities || []).join(' ')].join(' ').toLowerCase();
    return hay.includes(query);
  }

  function buildSectors(tasks, query, laneFilter, showDone) {
    const q = String(query || '').trim().toLowerCase();
    const grouped = {};
    SECTOR_ORDER.forEach((l) => { grouped[l] = []; });
    (tasks || []).forEach((task) => {
      if (!taskMatches(task, q, laneFilter, showDone)) return;
      const lane = SECTOR_LABELS[task.lane] ? task.lane : 'queued';
      grouped[lane].push(task);
    });
    return SECTOR_ORDER
      .filter((lane) => (!laneFilter || lane === laneFilter) && (showDone || laneFilter === 'done' || lane !== 'done'))
      .map((lane) => ({ lane, label: SECTOR_LABELS[lane], tasks: grouped[lane] }))
      .filter((sec) => sec.tasks.length > 0 || (laneFilter && sec.lane === laneFilter));
  }

  function summarizeDelivery(messages) {
    const out = { total: 0, sent: 0, delivered: 0, acknowledged: 0 };
    (messages || []).forEach((m) => {
      if (!m || m.role !== 'operator') return;
      out.total += 1;
      const ds = String(m.deliveryState || (m.repliedByAgent ? 'acknowledged' : (m.deliveredToAgent ? 'delivered' : 'sent'))).toLowerCase();
      if (ds === 'acknowledged') out.acknowledged += 1;
      else if (ds === 'delivered') out.delivered += 1;
      else out.sent += 1;
    });
    return out;
  }

  function agentIdsForTask(task) {
    const ids = new Set();
    if (!task) return ids;
    if (task.assigneeId) ids.add(task.assigneeId);
    if (task.assignee) ids.add(task.assignee);
    (task.assignees || []).forEach((id) => { if (id) ids.add(id); });
    Object.keys(task.participants || {}).forEach((id) => { if (id) ids.add(id); });
    return ids;
  }

  function filterTimeline(messages, activity, opts) {
    const o = opts || {};
    const selected = o.allScope ? null : o.selected;
    const kindFilter = o.filter || 'all';
    const items = [];

    if (kindFilter !== 'events') {
      (messages || []).forEach((m) => {
        if (!m) return;
        const intent = isPublicIntent(m);
        const isDir = m.role === 'operator';
        const isChat = m.role === 'agent' && !intent;
        if (kindFilter === 'intent' && !intent) return;
        if (kindFilter === 'directive' && !isDir) return;
        if (kindFilter === 'chat' && !isChat) return;

        if (selected && selected.item) {
          if (selected.kind === 'agent') {
            const aid = selected.item.agentId || selected.item.id;
            const matchAgent = m.toAgent === aid || m.agentId === aid ||
              (!m.toAgent && isDir) || (m.role === 'agent' && !m.agentId && m.sender === selected.item.name);
            if (!matchAgent) return;
          } else if (selected.kind === 'task') {
            const t = selected.item;
            const metaTask = m.meta && m.meta.taskId;
            const linkedAgents = agentIdsForTask(t);
            const matchTask = metaTask === t.taskId ||
              (!metaTask && (
                (isDir && (!m.toAgent || linkedAgents.has(m.toAgent))) ||
                (m.role === 'agent' && m.agentId && linkedAgents.has(m.agentId))
              ));
            if (!matchTask) return;
          }
        }
        items.push({ entryType: 'message', ts: Number(m.ts || 0), seq: Number(m.seq || 0), raw: m });
      });
    }

    if (kindFilter === 'all' || kindFilter === 'events') {
      (activity || []).forEach((ev) => {
        if (!ev || ev.kind === 'chat.message') return;
        const data = ev.data || {};
        if (selected && selected.item) {
          if (selected.kind === 'task' && data.taskId !== selected.item.taskId) return;
          if (selected.kind === 'agent') {
            const aid = selected.item.agentId || selected.item.id;
            if (data.agentId !== aid && data.previousAssignee !== aid && data.actor !== aid) return;
          }
        }
        items.push({ entryType: 'event', ts: Number(ev.ts || 0), seq: Number(ev.seq || 0), raw: ev });
      });
    }

    items.sort((a, b) => (b.ts - a.ts) || (b.seq - a.seq));
    return items.slice(0, 120);
  }

  function agentNameById(id) {
    if (!id) return '';
    const hit = state.agents.find((a) => a.agentId === id || a.id === id);
    return hit ? hit.name : String(id);
  }

  function taskById(id) {
    return state.tasks.find((t) => t.taskId === id) || null;
  }

  function agentById(id) {
    return state.agents.find((a) => a.agentId === id || a.id === id) || null;
  }

  function linkedTaskIdsForSelection() {
    const linked = new Set();
    if (!state.selected || !state.selected.item) return linked;
    if (state.selected.kind === 'task') {
      const t = state.selected.item;
      (t.dependsOn || []).forEach((id) => linked.add(id));
      (t.blockedBy || []).forEach((id) => linked.add(id));
      computeDependents(state.tasks, t.taskId).forEach((d) => linked.add(d.taskId));
    } else if (state.selected.kind === 'agent') {
      const aid = state.selected.item.agentId || state.selected.item.id;
      state.tasks.forEach((t) => {
        if (agentIdsForTask(t).has(aid)) linked.add(t.taskId);
      });
    }
    return linked;
  }

  // ---------------------------------------------------------------- rendering
  function renderKpis() {
    const host = $('facility-kpis');
    if (!host) return;
    host.replaceChildren();
    const c = state.counts || {};
    const deliv = summarizeDelivery(state.messages);
    const online = c.agentsOnline != null ? c.agentsOnline : state.agents.filter((a) => a.online).length;
    const totalAgents = c.agents != null ? c.agents : state.agents.length;
    const cards = [
      { value: online + '/' + totalAgents, label: 'Agents online', cls: online > 0 ? 'is-online' : '' },
      { value: String(c.agentsBusy != null ? c.agentsBusy : state.agents.filter((a) => a.busy && a.online).length), label: 'Working', cls: 'is-active' },
      { value: String(c.active != null ? c.active : state.tasks.filter((t) => t.lane === 'active').length), label: 'Active', cls: 'is-active' },
      { value: String(c.review != null ? c.review : state.tasks.filter((t) => t.lane === 'review').length), label: 'Needs review', cls: 'is-review' },
      { value: String(c.blocked != null ? c.blocked : state.tasks.filter((t) => t.lane === 'blocked').length), label: 'Blocked', cls: 'is-blocked' },
      { value: String(c.queued != null ? c.queued : state.tasks.filter((t) => t.lane === 'queued').length), label: 'Queued', cls: '' },
      { value: String(c.done != null ? c.done : state.tasks.filter((t) => t.lane === 'done').length), label: 'Done', cls: 'is-done' },
      { value: String(deliv.sent), label: 'Undelivered', cls: deliv.sent > 0 ? 'is-review' : '' },
    ];
    cards.forEach((item) => {
      const box = text('div', null, 'facility-kpi ' + item.cls);
      box.appendChild(text('strong', item.value));
      box.appendChild(text('span', item.label));
      host.appendChild(box);
    });
    const trunc = $('facility-truncated');
    if (trunc) {
      const p = state.pagination;
      if (p && p.truncated) {
        trunc.hidden = false;
        trunc.textContent = 'Showing ' + p.returned + ' of ' + p.filteredTotal + ' tasks';
      } else {
        trunc.hidden = true;
        trunc.textContent = '';
      }
    }
  }

  function renderContainmentAlerts() {
    const host = $('facility-alerts');
    if (!host) return;
    const incidents = state.tasks.filter(taskNeedsSuppression);
    host.replaceChildren();
    host.hidden = incidents.length === 0;
    if (!incidents.length) return;
    const intro = text('div', null, 'facility-alert-copy');
    intro.appendChild(text('strong', 'Containment alarm · ' + incidents.length + ' incident' + (incidents.length === 1 ? '' : 's')));
    intro.appendChild(text('span', 'Blocked abnormality work is not silently treated as success. Open the file, record the failure, and issue a suppression task.'));
    host.appendChild(intro);
    incidents.slice(0, 8).forEach(task => {
      const row = makeBtn((task.title || task.taskId) + ' · ' + task.taskId, 'facility-alert-item', () => selectTask(task, true));
      row.setAttribute('aria-label', 'Open containment incident ' + (task.title || task.taskId));
      host.appendChild(row);
    });
    if (incidents.length > 8) host.appendChild(text('span', '+' + (incidents.length - 8) + ' more incidents', 'muted small'));
  }

  function applyZoom() {
    const world = $('facility-world');
    const lbl = $('facility-zoom-label');
    if (world) {
      world.style.transform = state.zoom === 1 ? '' : ('scale(' + state.zoom.toFixed(2) + ')');
      world.style.width = state.zoom < 1 ? (100 / state.zoom).toFixed(1) + '%' : '';
    }
    if (lbl) lbl.textContent = Math.round(state.zoom * 100) + '%';
  }

  function buildAgentPod(agent) {
    const aid = agent.agentId || agent.id;
    const isSel = state.selected && state.selected.kind === 'agent' && state.selected.id === aid;
    const isLinked = state.selected && state.selected.kind === 'task' && agentIdsForTask(state.selected.item).has(aid);
    const pod = document.createElement('button');
    pod.type = 'button';
    pod.className = 'facility-room is-agent-pod'
      + (agent.online ? '' : ' is-offline')
      + (isSel ? ' is-selected' : '')
      + (!isSel && isLinked ? ' is-linked' : '');
    pod.dataset.agentId = aid;
    pod.setAttribute('aria-pressed', String(Boolean(isSel)));

    const top = text('div', null, 'facility-room-top');
    top.appendChild(text('span', agent.role || 'agent'));
    top.appendChild(text('span', agent.online ? (agent.busy ? 'working' : 'idle') : 'offline'));
    pod.appendChild(top);

    pod.appendChild(text('strong', agent.name || aid, 'facility-room-title'));
    pod.appendChild(text('div', (agent.online ? 'online' : 'offline/stale') + ' · ' + (agent.status || 'unknown'), 'facility-room-meta'));

    const badges = text('div', null, 'facility-room-badges');
    if (agent.openTasks) badges.appendChild(text('span', agent.openTasks + ' open', 'facility-badge'));
    if (agent.inboxUnread) badges.appendChild(text('span', agent.inboxUnread + ' unread', 'facility-badge is-review'));
    const loadout = state.manager.loadouts[aid];
    if (loadout && Object.values(loadout).some(Boolean)) {
      const equipped = [loadout.weapon, loadout.suit, loadout.gift].filter(Boolean);
      badges.appendChild(text('span', 'E.G.O. · ' + equipped.join(' / '), 'facility-badge is-gear'));
    }
    if (badges.children.length) pod.appendChild(badges);

    const avWrap = text('div', null, 'facility-avatars');
    const av = text('span', agent.name || aid, 'facility-agent ' + (agent.online ? (agent.busy ? 'busy' : '') : 'offline'));
    av.title = 'Decorative avatar; movement does not represent real activity';
    avWrap.appendChild(av);
    pod.appendChild(avWrap);

    pod.addEventListener('click', () => selectAgent(agent, true));
    return pod;
  }

  function buildChamberCard(task, linkedSet) {
    const lane = task.lane || 'queued';
    const isSel = state.selected && state.selected.kind === 'task' && state.selected.id === task.taskId;
    const isLinked = !isSel && linkedSet.has(task.taskId);
    const isAnomaly = isFacilityAbnormality(task);
    const breached = taskNeedsSuppression(task);
    const form = facilityForm(task);
    const sprite = FACILITY_SPRITES[form];
    const risk = facilityRisk(task);
    const work = facilityWorkType(task);
    const room = document.createElement('button');
    room.type = 'button';
    room.className = 'facility-room lane-' + lane + ' facility-abnormality-card'
      + (isSel ? ' is-selected' : '')
      + (isLinked ? ' is-linked' : '')
      + (isAnomaly ? ' is-filed' : ' is-unfiled')
      + (breached ? ' is-breached' : '');
    room.dataset.id = task.taskId;
    room.setAttribute('aria-pressed', String(Boolean(isSel)));

    const top = text('div', null, 'facility-room-top');
    top.appendChild(text('span', task.taskId));
    top.appendChild(text('span', isAnomaly ? risk : 'UNFILED', 'facility-badge facility-risk-tag risk-' + risk.toLowerCase()));
    room.appendChild(top);

    const art = text('div', null, 'facility-abnormality-art' + (breached ? ' is-breached' : ''));
    const img = document.createElement('img');
    img.src = sprite.src;
    img.alt = '';
    img.setAttribute('aria-hidden', 'true');
    img.loading = 'lazy';
    img.title = 'Original local sprite · ' + sprite.name;
    art.appendChild(img);
    art.appendChild(text('span', breached ? 'BREACH' : risk, 'facility-art-stamp'));
    room.appendChild(art);
    room.appendChild(text('strong', task.title || task.taskId, 'facility-room-title'));
    room.appendChild(text('div', work.toUpperCase() + ' · ' + sprite.name + (isAnomaly ? '' : ' · unfiled record'), 'facility-anomaly-meta'));

    const who = (task.assigneeNames && task.assigneeNames.length)
      ? task.assigneeNames.join(', ')
      : (task.assigneeName || 'unassigned');
    room.appendChild(text('div', (task.lane || task.status || 'unknown') + ' · ' + who, 'facility-room-meta'));

    const badges = text('div', null, 'facility-room-badges');
    if (breached) badges.appendChild(text('span', 'SUPPRESSION REQUIRED', 'facility-badge is-breach'));
    if (isFacilitySuppression(task)) badges.appendChild(text('span', 'SUPPRESSION ORDER', 'facility-badge is-gear'));
    if (task.needsReview) badges.appendChild(text('span', 'needs review', 'facility-badge is-review'));
    if (task.pulledAt) badges.appendChild(text('span', 'pulled', 'facility-badge is-pulled'));
    if (task.leaseRemainingSeconds != null) {
      const warn = task.leaseRemainingSeconds < 60 ? ' is-warn' : '';
      badges.appendChild(text('span', 'lease ' + fmtDuration(task.leaseRemainingSeconds), 'facility-badge' + warn));
    }
    if ((task.blockedBy || []).length) {
      badges.appendChild(text('span', 'blocked ×' + task.blockedBy.length, 'facility-badge is-dep'));
    }
    if (task.hasResult && lane !== 'done') {
      badges.appendChild(text('span', 'result', 'facility-badge is-pulled'));
    }
    const prog = subtaskProgress(task);
    if (prog.total > 0) {
      badges.appendChild(text('span', prog.done + '/' + prog.total + ' sub', 'facility-badge'));
    }
    if (badges.children.length) room.appendChild(badges);

    if (prog.total > 0) {
      const bar = text('div', null, 'facility-progress');
      const fill = text('div', null, 'facility-progress-fill');
      fill.style.width = Math.round((prog.done / prog.total) * 100) + '%';
      bar.appendChild(fill);
      room.appendChild(bar);
      (task.subtasks || []).slice(0, 4).forEach((s) => {
        const icon = s.status === 'done' ? '✓ ' : (s.status === 'in_progress' ? '▶ ' : '• ');
        room.appendChild(text(
          'div',
          icon + (s.title || s.id) + ' · ' + (s.assigneeName || 'unassigned'),
          'facility-subtask' + (s.status === 'done' ? ' is-done' : '')
        ));
      });
      if ((task.subtasks || []).length > 4) {
        room.appendChild(text('div', '+' + (task.subtasks.length - 4) + ' more subtasks', 'facility-subtask'));
      }
    }

    const ownerIds = agentIdsForTask(task);
    const owners = state.agents.filter((a) => ownerIds.has(a.agentId) || a.name === task.assigneeName);
    if (owners.length) {
      const avWrap = text('div', null, 'facility-avatars');
      owners.forEach((a) => {
        const cls = lane === 'blocked' ? 'blocked' : (a.online ? 'busy' : 'offline');
        const av = text('span', a.name, 'facility-agent ' + cls);
        av.title = 'Decorative avatar; not an action log';
        avWrap.appendChild(av);
      });
      room.appendChild(avWrap);
    }

    room.addEventListener('click', () => selectTask(task, true));
    return room;
  }

  function renderLinks() {
    const svg = $('facility-links');
    const world = $('facility-world');
    if (!svg || !world) return;
    svg.replaceChildren();
    if (!state.showLinks) return;

    const wWidth = world.scrollWidth || world.offsetWidth || 0;
    const wHeight = world.scrollHeight || world.offsetHeight || 0;
    if (!wWidth || !wHeight) return;
    svg.setAttribute('width', String(wWidth));
    svg.setAttribute('height', String(wHeight));

    const worldRect = world.getBoundingClientRect ? world.getBoundingClientRect() : null;
    if (!worldRect || (!worldRect.width && !worldRect.height)) return;
    const scale = state.zoom || 1;

    const centerOf = (node) => {
      if (!node || !node.getBoundingClientRect) return null;
      const r = node.getBoundingClientRect();
      if (!r.width && !r.height) return null;
      return {
        x: (r.left - worldRect.left + r.width / 2) / scale,
        y: (r.top - worldRect.top + r.height / 2) / scale,
      };
    };

    const taskEls = new Map();
    const agentEls = new Map();
    const rooms = $('facility-rooms');
    if (!rooms || !rooms.querySelectorAll) return;
    Array.prototype.forEach.call(rooms.querySelectorAll('[data-id]'), (el) => taskEls.set(el.dataset.id, el));
    Array.prototype.forEach.call(rooms.querySelectorAll('[data-agent-id]'), (el) => agentEls.set(el.dataset.agentId, el));

    const drawCurve = (p1, p2, cls) => {
      if (!p1 || !p2) return;
      const dx = (p2.x - p1.x) * 0.35;
      const d = 'M ' + p1.x.toFixed(1) + ' ' + p1.y.toFixed(1)
        + ' C ' + (p1.x + dx).toFixed(1) + ' ' + p1.y.toFixed(1)
        + ', ' + (p2.x - dx).toFixed(1) + ' ' + p2.y.toFixed(1)
        + ', ' + p2.x.toFixed(1) + ' ' + p2.y.toFixed(1);
      svg.appendChild(svgEl('path', { d, class: 'facility-link-path ' + cls }));
    };

    const selTaskId = state.selected && state.selected.kind === 'task' ? state.selected.id : null;
    const selAgentId = state.selected && state.selected.kind === 'agent' ? state.selected.id : null;

    state.tasks.forEach((t) => {
      const targetEl = taskEls.get(t.taskId);
      if (!targetEl) return;
      const pTo = centerOf(targetEl);
      (t.dependsOn || []).forEach((depId) => {
        const srcEl = taskEls.get(depId);
        if (!srcEl) return;
        const hot = selTaskId === t.taskId || selTaskId === depId;
        drawCurve(centerOf(srcEl), pTo, 'is-dep' + (hot ? ' is-hot' : ''));
      });
      if (selTaskId === t.taskId || selAgentId) {
        agentIdsForTask(t).forEach((aid) => {
          if (selAgentId && aid !== selAgentId && selTaskId !== t.taskId) return;
          const aEl = agentEls.get(aid);
          if (!aEl) return;
          drawCurve(centerOf(aEl), pTo, 'is-assign is-hot');
        });
      }
    });
  }

  function render() {
    const host = $('facility-rooms');
    if (!host) return;
    host.replaceChildren();
    const searchEl = $('facility-search');
    const q = String((searchEl && searchEl.value) || '').trim().toLowerCase();
    const map = $('facility-map');
    const reduced = $('facility-reduced');
    if (map) {
      map.classList.toggle('facility-paused', Boolean(state.paused || (reduced && reduced.checked)));
    }
    applyZoom();
    renderManagerConsole();
    renderKpis();
    renderContainmentAlerts();

    const linkedSet = linkedTaskIdsForSelection();

    // Wing 1: Operations Deck (registered agents)
    const visibleAgents = state.agents.filter((a) => agentMatches(a, q));
    if (visibleAgents.length || !q) {
      const deck = text('section', null, 'facility-sector facility-sector--agents');
      const head = text('div', null, 'facility-sector-head');
      const title = text('span', null, 'facility-sector-title');
      title.appendChild(text('span', null, 'facility-dot is-done'));
      title.appendChild(document.createTextNode ? document.createTextNode('Operations deck · Agents') : text('span', 'Operations deck · Agents'));
      head.appendChild(title);
      head.appendChild(text('span', visibleAgents.filter((a) => a.online).length + ' online / ' + visibleAgents.length, 'facility-sector-count'));
      deck.appendChild(head);
      if (visibleAgents.length) {
        const grid = text('div', null, 'facility-sector-grid facility-sector-grid--agents');
        visibleAgents.forEach((agent) => grid.appendChild(buildAgentPod(agent)));
        deck.appendChild(grid);
      } else {
        deck.appendChild(text('div', 'No registered agents yet. Agents appear here after calling agent_bus {action:"register"}.', 'muted small'));
      }
      host.appendChild(deck);
    }

    // Wing 2: Task Chambers grouped by derived lane
    const sectors = buildSectors(state.tasks, q, state.laneFilter, state.showDone);
    if (sectors.length) {
      sectors.forEach((sec) => {
        const box = text('section', null, 'facility-sector facility-sector--' + sec.lane);
        const head = text('div', null, 'facility-sector-head');
        const title = text('span', null, 'facility-sector-title');
        title.appendChild(text('span', null, 'facility-dot is-' + sec.lane));
        title.appendChild(text('span', sec.label));
        head.appendChild(title);
        head.appendChild(text('span', String(sec.tasks.length), 'facility-sector-count'));
        box.appendChild(head);
        if (sec.tasks.length) {
          const grid = text('div', null, 'facility-sector-grid');
          sec.tasks.forEach((task) => grid.appendChild(buildChamberCard(task, linkedSet)));
          box.appendChild(grid);
        } else {
          box.appendChild(text('div', 'No chambers in this sector.', 'muted small'));
        }
        host.appendChild(box);
      });
    } else {
      host.appendChild(text('div', q ? 'No chambers match your search.' : 'No work orders on the board. Use "Register abnormality" to start a containment file.', 'facility-empty'));
    }

    const stEl = $('facility-state');
    if (stEl) {
      stEl.textContent = state.lastRefresh ? ('refreshed ' + state.lastRefresh) : 'ready';
    }
    fillAgentSelect($('facility-new-agent'), '');
    if (typeof window.requestAnimationFrame === 'function') {
      window.requestAnimationFrame(renderLinks);
    } else {
      renderLinks();
    }
  }

  function fillAgentSelect(sel, selectedId) {
    if (!sel) return;
    const prev = selectedId !== undefined ? selectedId : sel.value;
    sel.replaceChildren(new Option('Unassigned (queue)', ''));
    state.agents.forEach((a) => {
      const opt = new Option(a.name + ' · ' + (a.role || 'agent') + (a.online ? '' : ' (offline)'), a.agentId);
      if (prev && prev === a.agentId) opt.selected = true;
      sel.appendChild(opt);
    });
  }

  // ---------------------------------------------------------------- inspector
  function buildKv(pairs) {
    const dl = text('dl', null, 'wf-kv');
    pairs.forEach(([k, v]) => {
      if (v == null || v === '') return;
      dl.appendChild(text('dt', k));
      dl.appendChild(text('dd', v));
    });
    return dl;
  }

  function detailFingerprint(sel) {
    if (!sel || !sel.item) return 'none';
    const x = sel.item;
    if (sel.kind === 'agent') {
      return ['a', x.agentId, x.online, x.status, x.busy, x.openTasks, x.inboxUnread].join('|');
    }
    const subSig = (x.subtasks || []).map((s) => s.id + ':' + s.status + ':' + (s.assignee || '')).join(',');
    const pulled = state.pulledResults[x.taskId] ? String(state.pulledResults[x.taskId].pulledAt || 1) : '';
    return ['t', x.taskId, x.status, x.lane, x.assigneeId, (x.assignees || []).join(','),
      x.priority, x.resultPreview, x.pulledAt, (x.review && x.review.state) || '',
      x.leaseRemainingSeconds == null ? '' : Math.floor(x.leaseRemainingSeconds / 15),
      x.leaseExpiries || 0, subSig, pulled].join('|');
  }

  function scrollCardIntoView(attr, value) {
    const rooms = $('facility-rooms');
    if (!rooms || !rooms.querySelectorAll) return;
    const nodes = rooms.querySelectorAll('[' + attr + ']');
    for (let i = 0; i < nodes.length; i += 1) {
      if (nodes[i].getAttribute && nodes[i].getAttribute(attr) === value) {
        if (typeof nodes[i].scrollIntoView === 'function') {
          try { nodes[i].scrollIntoView({ behavior: 'smooth', block: 'nearest', inline: 'nearest' }); } catch (_) { /* ignore */ }
        }
        return;
      }
    }
  }

  function makeBtn(label, cls, onClick) {
    const b = text('button', label, 'sm' + (cls ? ' ' + cls : ''));
    b.type = 'button';
    b.addEventListener('click', onClick);
    return b;
  }

  async function runWorkflow(payload, okMsg) {
    setStatus('Working…');
    try {
      const res = await api('/api/workflow', { method: 'POST', body: JSON.stringify(payload) });
      setStatus(okMsg || 'Done');
      await refresh(true);
      return res;
    } catch (e) {
      setStatus('Action failed: ' + e.message);
      return null;
    }
  }

  function linkedSuppressionOrders(taskId) {
    const marker = 'facility-source:' + taskId;
    return state.tasks.filter(candidate => isFacilitySuppression(candidate) && facilityTags(candidate).includes(marker));
  }

  function addFacilityTaskControls(host, task) {
    if (!host || !task) return;
    const sec = text('div', null, 'facility-sec facility-case-file');
    sec.appendChild(text('h4', isFacilitySuppression(task) ? 'Suppression assignment' : 'Abnormality file'));

    if (isFacilitySuppression(task)) {
      const sourceTag = facilityTags(task).find(tag => tag.indexOf('facility-source:') === 0);
      const source = sourceTag ? taskById(sourceTag.slice('facility-source:'.length)) : null;
      sec.appendChild(text('p', 'This is a real AgentBus task. Its linked containment file can only be sealed after this order is completed and manager-approved.', 'muted small'));
      if (source) sec.appendChild(makeBtn('Open source abnormality · ' + source.taskId, '', () => selectTask(source, true)));
      host.appendChild(sec);
      return;
    }

    if (!isFacilityAbnormality(task)) {
      sec.appendChild(text('p', 'This existing workflow task is not yet counted as Facility work. Register it with a manager-selected risk and work profile; its current status, assignment, and lease remain unchanged.', 'muted small'));
      const choices = text('div', null, 'facility-adopt-grid');
      const riskPicker = document.createElement('select');
      riskPicker.id = 'facility-adopt-risk';
      riskPicker.setAttribute('aria-label', 'Select abnormality risk class');
      Object.keys(FACILITY_RISK_PE).forEach(risk => riskPicker.appendChild(new Option(risk + ' · ' + FACILITY_RISK_PE[risk] + ' PE', risk)));
      const workPicker = document.createElement('select');
      workPicker.id = 'facility-adopt-work';
      workPicker.setAttribute('aria-label', 'Select work procedure');
      FACILITY_WORK_TYPES.forEach(work => workPicker.appendChild(new Option(work.charAt(0).toUpperCase() + work.slice(1), work)));
      const formPicker = document.createElement('select');
      formPicker.id = 'facility-adopt-form';
      formPicker.setAttribute('aria-label', 'Select original sprite profile');
      Object.keys(FACILITY_SPRITES).forEach(form => formPicker.appendChild(new Option(FACILITY_SPRITES[form].name, form)));
      riskPicker.value = 'ZAYIN';
      workPicker.value = 'insight';
      formPicker.value = facilityForm(task);
      [[riskPicker, 'Risk'], [workPicker, 'Procedure'], [formPicker, 'Sprite']].forEach(([control, label]) => {
        const field = text('label', null, 'wf-field');
        field.appendChild(text('span', label));
        field.appendChild(control);
        choices.appendChild(field);
      });
      sec.appendChild(choices);
      sec.appendChild(makeBtn('Register as abnormality', 'primary', async () => {
        const res = await runWorkflow({ action: 'facility_adopt', taskId: task.taskId,
          risk: riskPicker.value, workType: workPicker.value, form: formPicker.value,
          day: state.manager.day, actor: actorName() }, 'Abnormality registered. Existing agent work was not changed.');
        if (res && res.task) selectTask(taskById(task.taskId) || res.task, false);
      }));
      host.appendChild(sec);
      return;
    }

    const risk = facilityRisk(task);
    const work = facilityWorkType(task);
    const form = FACILITY_SPRITES[facilityForm(task)];
    const riskLine = text('div', null, 'facility-file-stats');
    riskLine.appendChild(text('span', 'RISK · ' + risk, 'facility-file-risk risk-' + risk.toLowerCase()));
    riskLine.appendChild(text('span', 'WORK · ' + work.toUpperCase()));
    riskLine.appendChild(text('span', 'APPROVED REWARD · ' + FACILITY_RISK_PE[risk] + ' PE'));
    sec.appendChild(riskLine);
    sec.appendChild(text('div', 'Original sprite file · ' + form.name + ' · Day tag ' + (facilityTags(task).find(tag => tag.indexOf('facility-day:') === 0) || 'facility-day:unknown').slice('facility-day:'.length), 'muted small'));

    if (facilityTags(task).includes('facility-contained')) {
      sec.appendChild(text('div', 'CONTAINMENT SEALED · Awaiting the manager’s final review for quota credit.', 'facility-contained-banner'));
      host.appendChild(sec);
      return;
    }

    const breached = taskNeedsSuppression(task);
    const orders = linkedSuppressionOrders(task.taskId);
    const activeOrder = orders.find(order => order.status !== 'done' && order.status !== 'cancelled');
    const approvedOrder = orders.find(order => order.status === 'done' && (order.review || {}).state === 'approved');
    if (breached) {
      sec.appendChild(text('div', 'BREACH / INSTABILITY · Original task is held in the blocked lane. Declare a suppression order for an online agent.', 'facility-breach-banner'));
    } else if (task.status === 'done' || task.status === 'cancelled') {
      sec.appendChild(text('div', 'Work is finished. Use the normal manager review controls below; changes requested reopen the abnormality work.', 'muted small'));
      host.appendChild(sec);
      return;
    } else {
      sec.appendChild(text('div', 'If a result is unsafe, failed, or unstable, record the breach here. Active leases are released only when you explicitly declare it.', 'muted small'));
    }

    const reason = document.createElement('textarea');
    reason.id = 'facility-breach-reason';
    reason.rows = 2;
    reason.maxLength = 1000;
    reason.placeholder = breached ? 'Containment objective / suppression brief' : 'What failed or became unstable?';
    sec.appendChild(reason);

    if (!breached) {
      sec.appendChild(makeBtn('Declare breach · release leases', 'danger', async () => {
        const report = String(reason.value || '').trim();
        if (!report) { setStatus('Enter a brief incident report before declaring a breach.'); return; }
        if (typeof window.confirm === 'function' && !window.confirm('Declare a breach for ' + (task.title || task.taskId)
            + '? Active leases for this task will be released so suppression can be assigned.')) return;
        await runWorkflow({ action: 'facility_breach', taskId: task.taskId, reason: report,
          actor: actorName() }, 'Breach declared. The task is blocked and its active leases were released.');
      }));
      host.appendChild(sec);
      return;
    }

    if (activeOrder) {
      sec.appendChild(text('div', 'Suppression order ' + activeOrder.taskId + ' · ' + (activeOrder.lane || activeOrder.status), 'facility-order-banner'));
      sec.appendChild(makeBtn('Open suppression order', '', () => selectTask(activeOrder, true)));
    } else if (approvedOrder) {
      sec.appendChild(text('div', 'Suppression order ' + approvedOrder.taskId + ' is completed and approved.', 'facility-contained-banner'));
      sec.appendChild(makeBtn('Seal containment', 'primary', async () => {
        if (typeof window.confirm === 'function' && !window.confirm('Seal ' + (task.title || task.taskId)
            + ' using approved suppression order ' + approvedOrder.taskId + '? The abnormality will move to manager review.')) return;
        await runWorkflow({ action: 'facility_seal', taskId: task.taskId,
          suppressionTaskId: approvedOrder.taskId, note: String(reason.value || '').trim(),
          actor: actorName() }, 'Containment sealed. Review the abnormality file to award its quota PE.');
      }));
      sec.appendChild(makeBtn('Open suppression order', '', () => selectTask(approvedOrder, true)));
    } else {
      const agentPicker = document.createElement('select');
      agentPicker.id = 'facility-suppression-agent';
      agentPicker.setAttribute('aria-label', 'Choose online agent for suppression order');
      agentPicker.appendChild(new Option('Select online suppression agent', ''));
      state.agents.filter(agent => agent.online).forEach(agent => {
        const id = agent.agentId || agent.id;
        agentPicker.appendChild(new Option((agent.name || id) + ' · ' + (agent.role || 'agent'), id));
      });
      sec.appendChild(agentPicker);
      if (!state.agents.some(agent => agent.online)) {
        sec.appendChild(text('div', 'No online agents are available. The breach stays visible; reconnect an agent before issuing an order.', 'muted small'));
      }
      sec.appendChild(makeBtn('Issue real suppression task', 'danger', async () => {
        const agentId = agentPicker.value;
        const report = String(reason.value || '').trim();
        if (!agentId) { setStatus('Choose an online agent for the suppression order.'); return; }
        if (!report) { setStatus('Describe the containment objective before issuing suppression.'); return; }
        if (typeof window.confirm === 'function' && !window.confirm('Create a critical AgentBus suppression task for ' + agentNameById(agentId) + '?')) return;
        const res = await runWorkflow({ action: 'facility_suppression_order', taskId: task.taskId,
          agentId, reason: report, day: state.manager.day, actor: actorName() },
          'Suppression order assigned to ' + agentNameById(agentId) + '.');
        if (res && res.task) selectTask(taskById(res.task.id) || task, false);
      }));
    }
    host.appendChild(sec);
  }

  function renderTaskDetail(host, task) {
    const prog = subtaskProgress(task);
    host.appendChild(buildKv([
      ['Task ID', task.taskId],
      ['Status', (task.status || 'unknown') + ' (' + (task.lane || 'unknown') + ')'],
      ['Priority', task.priority || 'normal'],
      ['Template', task.template || ''],
      ['Age', fmtAge(task.ageSeconds)],
      ['Lease', task.leaseRemainingSeconds != null ? fmtDuration(task.leaseRemainingSeconds) : 'none'],
      ['Expiries', task.leaseExpiries ? String(task.leaseExpiries) : ''],
      ['Subtasks', prog.total ? (prog.done + ' of ' + prog.total + ' done') : 'none'],
      ['Tags', (task.tags || []).join(', ')],
    ]));
    addFacilityTaskControls(host, task);

    if (task.detailPreview) {
      const sec = text('div', null, 'facility-sec');
      sec.appendChild(text('h4', 'Brief'));
      sec.appendChild(text('pre', task.detailPreview, 'facility-result-box'));
      host.appendChild(sec);
    }

    if ((task.acceptanceCriteria || []).length) {
      const sec = text('div', null, 'facility-sec');
      sec.appendChild(text('h4', 'Acceptance criteria'));
      const ul = text('ul', null, 'facility-criteria');
      task.acceptanceCriteria.forEach((c) => ul.appendChild(text('li', c)));
      sec.appendChild(ul);
      host.appendChild(sec);
    }

    // Assigned & collaborating agents (click-through)
    const linkedAgentIds = Array.from(agentIdsForTask(task));
    const ownerSec = text('div', null, 'facility-sec');
    ownerSec.appendChild(text('h4', 'Assigned agents'));
    if (linkedAgentIds.length) {
      const list = text('div', null, 'facility-jump-list');
      linkedAgentIds.forEach((aid) => {
        const ag = agentById(aid);
        const roleTag = aid === task.assigneeId ? 'owner' : 'collaborator';
        const btn = text('button', null, 'facility-jump');
        btn.type = 'button';
        btn.appendChild(text('span', ag ? ag.name : aid));
        btn.appendChild(text('span', roleTag + (ag ? (' · ' + (ag.online ? 'online' : 'offline')) : ''), 'facility-jump-tag'));
        btn.addEventListener('click', () => {
          if (ag) selectAgent(ag, true);
        });
        list.appendChild(btn);
      });
      ownerSec.appendChild(list);
    } else {
      ownerSec.appendChild(text('div', 'Unassigned — pick an agent below to assign or claim.', 'muted small'));
    }
    host.appendChild(ownerSec);

    // Subtasks & participant leases
    if ((task.subtasks || []).length) {
      const subSec = text('div', null, 'facility-sec');
      subSec.appendChild(text('h4', 'Subtasks (' + prog.done + '/' + prog.total + ')'));
      task.subtasks.forEach((s) => {
        const row = text('div', null, 'facility-sub-item' + (s.status === 'done' ? ' is-done' : ''));
        const head = text('div', null, 'facility-sub-head');
        const icon = s.status === 'done' ? '✓ ' : (s.status === 'in_progress' ? '▶ ' : '• ');
        head.appendChild(text('strong', icon + (s.title || s.id)));
        head.appendChild(text('span', s.status || 'todo', 'facility-jump-tag'));
        row.appendChild(head);
        const metaLine = (s.assigneeName || 'unassigned')
          + (s.leaseRemainingSeconds != null ? (' · lease ' + fmtDuration(s.leaseRemainingSeconds)) : '');
        row.appendChild(text('div', metaLine, 'muted small'));
        if (s.result) row.appendChild(text('div', 'Result: ' + s.result, 'small'));
        if (s.status === 'in_progress' && s.assignee) {
          const actRow = text('div', null, 'wf-actions');
          const ag = agentById(s.assignee);
          if (ag) actRow.appendChild(makeBtn('Inspect ' + ag.name, '', () => selectAgent(ag, true)));
          actRow.appendChild(makeBtn('Complete subtask', '', async () => {
            await runWorkflow({
              action: 'complete_subtask',
              taskId: task.taskId,
              subtaskId: s.id,
              agentId: s.assignee,
              result: 'Completed via Facility review',
            }, 'Subtask ' + s.id + ' marked done.');
          }));
          row.appendChild(actRow);
        }
        subSec.appendChild(row);
      });
      host.appendChild(subSec);
    }

    // Dependencies click-through (blockers + downstream dependents)
    const deps = Array.from(new Set([].concat(task.dependsOn || [], task.blockedBy || [])));
    const dependents = computeDependents(state.tasks, task.taskId);
    const depSec = text('div', null, 'facility-sec');
    depSec.appendChild(text('h4', 'Dependencies'));
    if (!deps.length && !dependents.length) {
      depSec.appendChild(text('div', 'No upstream or downstream dependencies.', 'muted small'));
    } else {
      const list = text('div', null, 'facility-jump-list');
      deps.forEach((depId) => {
        const dep = taskById(depId);
        const isBlocking = (task.blockedBy || []).includes(depId);
        const btn = text('button', null, 'facility-jump');
        btn.type = 'button';
        btn.appendChild(text('span', (isBlocking ? '⛔ ' : '↗ ') + (dep ? dep.title : depId)));
        btn.appendChild(text('span', dep ? (dep.lane || dep.status) : 'off-page', 'facility-jump-tag'));
        btn.disabled = !dep;
        if (dep) btn.addEventListener('click', () => selectTask(dep, true));
        list.appendChild(btn);
      });
      dependents.forEach((child) => {
        const btn = text('button', null, 'facility-jump');
        btn.type = 'button';
        btn.appendChild(text('span', '↳ unlocks: ' + (child.title || child.taskId)));
        btn.appendChild(text('span', child.lane || child.status, 'facility-jump-tag'));
        btn.addEventListener('click', () => selectTask(child, true));
        list.appendChild(btn);
      });
      depSec.appendChild(list);
    }
    host.appendChild(depSec);

    // Result & artifacts click-through
    const resSec = text('div', null, 'facility-sec');
    resSec.appendChild(text('h4', 'Result & artifacts'));
    const pulled = state.pulledResults[task.taskId];
    const shownResult = (pulled && pulled.result != null) ? pulled.result : (task.resultPreview || '');
    if (shownResult) {
      resSec.appendChild(text('pre', shownResult, 'facility-result-box'));
    } else {
      resSec.appendChild(text('div', 'Result: not supplied yet.', 'muted small'));
    }
    const arts = (pulled && pulled.artifacts) || task.artifacts || [];
    if (arts.length) {
      const artWrap = text('div', null, 'facility-room-badges');
      arts.forEach((a) => artWrap.appendChild(text('span', String(a), 'facility-badge')));
      resSec.appendChild(artWrap);
    }
    if (task.pulledAt) {
      resSec.appendChild(makeStamp(task.pulledAt, 'Pulled by ' + (task.pulledBy || 'operator') + ' ·'));
    }
    const finished = task.status === 'done' || task.status === 'cancelled';
    const resBtns = text('div', null, 'wf-actions');
    if (finished) {
      resBtns.appendChild(makeBtn(task.pulledAt ? 'Pull again' : 'Pull full result', 'primary', async () => {
        const res = await runWorkflow({
          action: 'pull_result', taskId: task.taskId, actor: actorName(),
        }, 'Result pulled for ' + task.taskId + '.');
        if (res) {
          state.pulledResults[task.taskId] = {
            result: res.result || '', artifacts: res.artifacts || [],
            pulledAt: res.pulledAt, pulledBy: res.pulledBy,
          };
          renderDetail(true);
        }
      }));
    }
    if (shownResult) {
      resBtns.appendChild(makeBtn('Copy result', '', async () => {
        try {
          if (navigator.clipboard && navigator.clipboard.writeText) await navigator.clipboard.writeText(shownResult);
          setStatus('Result copied to clipboard.');
        } catch (e) { setStatus('Copy failed: ' + e.message); }
      }));
    }
    if (resBtns.children.length) resSec.appendChild(resBtns);
    host.appendChild(resSec);

    // Assignment & review click-through
    const ctrlSec = text('div', null, 'facility-sec');
    ctrlSec.appendChild(text('h4', finished ? 'Review verdict' : 'Assign / claim'));
    if (task.review && task.review.state) {
      const ok = task.review.state === 'approved';
      const vBox = text('div', null, 'facility-verdict ' + (ok ? 'is-approved' : 'is-changes'));
      vBox.appendChild(text('strong', (ok ? 'Approved' : 'Changes requested') + ' by ' + (task.review.by || 'operator')));
      if (task.review.note) vBox.appendChild(text('div', task.review.note));
      if (task.review.at) vBox.appendChild(makeStamp(task.review.at));
      ctrlSec.appendChild(vBox);
    }
    if (!finished) {
      const picker = document.createElement('select');
      picker.id = 'facility-assign-picker';
      picker.setAttribute('aria-label', 'Select agent to assign or claim');
      fillAgentSelect(picker, task.assigneeId || '');
      ctrlSec.appendChild(picker);
      const row = text('div', null, 'wf-actions');
      row.appendChild(makeBtn('Assign', '', () => {
        if (!picker.value) { setStatus('Pick an agent first.'); return; }
        runWorkflow({ action: 'assign', taskId: task.taskId, agentId: picker.value, actor: actorName() }, 'Assigned.');
      }));
      row.appendChild(makeBtn('Claim / join', 'primary', () => {
        if (!picker.value) { setStatus('Pick an agent first.'); return; }
        runWorkflow({ action: 'claim', taskId: task.taskId, agentId: picker.value }, 'Lease claimed.');
      }));
      ctrlSec.appendChild(row);
    } else if (task.status === 'done') {
      const note = document.createElement('input');
      note.id = 'facility-review-note';
      note.placeholder = 'Review note (optional, required context when requesting changes)';
      ctrlSec.appendChild(note);
      const row = text('div', null, 'wf-actions');
      row.appendChild(makeBtn('Approve', 'primary', () => {
        runWorkflow({
          action: 'review', taskId: task.taskId, decision: 'approved',
          note: note.value || '', actor: actorName(),
        }, 'Chamber approved.');
      }));
      row.appendChild(makeBtn('Request changes', '', () => {
        runWorkflow({
          action: 'review', taskId: task.taskId, decision: 'changes_requested',
          note: note.value || '', actor: actorName(),
        }, 'Reopened for changes.');
      }));
      ctrlSec.appendChild(row);
    }
    host.appendChild(ctrlSec);

    // Portable work-package export (server-redacted arena-work-package/1, never executes text)
    const pkgSec = text('div', null, 'facility-sec');
    pkgSec.appendChild(text('h4', 'Work package'));
    const pkgRow = text('div', null, 'wf-actions');
    pkgRow.appendChild(makeBtn('Export JSON', '', async () => {
      setStatus('Exporting redacted package…');
      try {
        const res = await api('/api/workflow', {
          method: 'POST',
          body: JSON.stringify({ action: 'package_export', taskId: task.taskId }),
        });
        const raw = JSON.stringify(res.package || res, null, 2);
        if (typeof Blob !== 'undefined' && typeof URL !== 'undefined' && URL.createObjectURL) {
          const blob = new Blob([raw], { type: 'application/json' });
          const link = document.createElement('a');
          link.href = URL.createObjectURL(blob);
          link.download = (task.taskId || 'task') + '.package.json';
          link.click();
          if (URL.revokeObjectURL) setTimeout(() => URL.revokeObjectURL(link.href), 2000);
          setStatus('Exported redacted work package for ' + task.taskId + '.');
        } else if (navigator && navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(raw);
          setStatus('Copied redacted work package JSON.');
        } else {
          setStatus('Package ready (' + raw.length + ' bytes).');
        }
      } catch (e) {
        setStatus('Export failed: ' + e.message);
      }
    }));
    pkgSec.appendChild(pkgRow);
    host.appendChild(pkgSec);
  }

  function renderAgentDetail(host, agent) {
    const id = agent.agentId || agent.id;
    host.appendChild(buildKv([
      ['Agent ID', id],
      ['Presence', agent.online ? 'online' : 'offline/stale'],
      ['Role', agent.role || 'agent'],
      ['Status', agent.status || 'unknown'],
      ['Last seen', fmtAge(agent.ageSeconds)],
      ['Open tasks', String(agent.openTasks || 0)],
      ['Unread inbox', String(agent.inboxUnread || 0)],
      ['Capabilities', (agent.capabilities || []).join(', ')],
    ]));

    const tasks = state.tasks.filter((t) => agentIdsForTask(t).has(id) || t.assigneeName === agent.name);
    const sec = text('div', null, 'facility-sec');
    sec.appendChild(text('h4', 'Assigned chambers (' + tasks.length + ')'));
    if (tasks.length) {
      const list = text('div', null, 'facility-jump-list');
      tasks.forEach((t) => {
        const p = (t.participants || {})[id];
        const sub = (t.subtasks || []).find((s) => s.id === (p || {}).activeSubtaskId);
        const btn = text('button', null, 'facility-jump');
        btn.type = 'button';
        btn.appendChild(text('span', (t.title || t.taskId) + (sub ? (' → ' + sub.title) : '')));
        btn.appendChild(text('span', t.lane || t.status, 'facility-jump-tag'));
        btn.addEventListener('click', () => selectTask(t, true));
        list.appendChild(btn);
      });
      sec.appendChild(list);
    } else {
      sec.appendChild(text('div', 'No assigned chambers on the current page.', 'muted small'));
    }
    host.appendChild(sec);
    host.appendChild(text('div', 'Visual travel/working effects are simulated only and do not prove active execution.', 'facility-sim-note'));
  }

  function renderDetail(force) {
    const titleEl = $('facility-detail-title');
    const kindEl = $('facility-detail-kind');
    const host = $('facility-detail');
    const sendBtn = $('facility-send');
    const canvasBtn = $('facility-open-canvas');
    if (!host || !titleEl) return;

    const fp = detailFingerprint(state.selected);
    if (!force && fp === state.detailKey) return;
    state.detailKey = fp;

    host.replaceChildren();
    if (!state.selected || !state.selected.item) {
      titleEl.textContent = 'Select an agent or chamber';
      if (kindEl) { kindEl.hidden = true; kindEl.textContent = ''; }
      if (canvasBtn) canvasBtn.hidden = true;
      if (sendBtn) sendBtn.disabled = true;
      host.className = 'facility-detail muted';
      host.textContent = 'Task state and agent status are read from the bridge. No synthetic updates are shown.';
      return;
    }

    host.className = 'facility-detail';
    if (canvasBtn) canvasBtn.hidden = false;

    if (state.selected.kind === 'task') {
      const task = state.selected.item;
      const identity = isFacilitySuppression(task) ? 'SUPPRESSION ORDER'
        : (isFacilityAbnormality(task) ? facilityRisk(task) + ' ABNORMALITY' : 'UNFILED TASK');
      if (kindEl) { kindEl.hidden = false; kindEl.textContent = identity + ' · ' + (task.lane || task.status || 'task'); }
      titleEl.textContent = task.title || task.taskId;
      if (sendBtn) sendBtn.disabled = true;
      renderTaskDetail(host, task);
    } else {
      const agent = state.selected.item;
      if (kindEl) { kindEl.hidden = false; kindEl.textContent = 'AGENT · ' + (agent.online ? 'ONLINE' : 'OFFLINE'); }
      titleEl.textContent = agent.name || agent.agentId;
      if (sendBtn) sendBtn.disabled = !agent.online;
      renderAgentDetail(host, agent);
    }
  }

  function selectTask(task, scroll) {
    if (!task) { clearSelection(); return; }
    state.selected = { kind: 'task', id: task.taskId, item: task };
    render();
    renderDetail(true);
    renderTimeline();
    if (scroll) scrollCardIntoView('data-id', task.taskId);
  }

  function selectAgent(agent, scroll) {
    if (!agent) { clearSelection(); return; }
    const id = agent.agentId || agent.id;
    state.selected = { kind: 'agent', id, item: agent };
    render();
    renderDetail(true);
    renderTimeline();
    if (scroll) scrollCardIntoView('data-agent-id', id);
  }

  function clearSelection() {
    state.selected = null;
    render();
    renderDetail(true);
    renderTimeline();
  }

  function focusNode(nodeId) {
    if (!nodeId) return;
    if (String(nodeId).startsWith('task-')) {
      const t = taskById(String(nodeId).slice(5));
      if (t) selectTask(t, true);
    } else if (String(nodeId).startsWith('agent-')) {
      const a = agentById(String(nodeId).slice(6));
      if (a) selectAgent(a, true);
    }
  }

  // ----------------------------------------------------------------- timeline
  function renderPins() {
    const host = $('facility-pins');
    if (!host) return;
    host.replaceChildren();
    if (!state.pinned || !state.pinned.length) {
      host.hidden = true;
      return;
    }
    host.hidden = false;
    host.appendChild(text('strong', 'Pinned directives (' + state.pinned.length + ')', 'small'));
    state.pinned.forEach((p) => {
      const row = text('div', null, 'facility-pin-row');
      row.appendChild(text('span', (p.sender || 'Operator') + ': ' + (p.text || '')));
      row.appendChild(makeBtn('Unpin', '', async () => {
        try {
          await api('/api/chat', { method: 'POST', body: JSON.stringify({ action: 'ack', unpinId: p.id }) });
          setStatus('Directive unpinned.');
          await refreshChat();
        } catch (e) { setStatus('Unpin failed: ' + e.message); }
      }));
      host.appendChild(row);
    });
  }

  function renderDeliverySummary() {
    const host = $('facility-delivery-summary');
    if (!host) return;
    host.replaceChildren();
    const s = summarizeDelivery(state.messages);
    if (!s.total) {
      host.appendChild(text('span', 'No operator directives recorded yet.', 'muted small'));
      return;
    }
    host.appendChild(text('span', s.sent + ' sent', 'facility-deliv facility-deliv--sent'));
    host.appendChild(text('span', s.delivered + ' delivered', 'facility-deliv facility-deliv--delivered'));
    host.appendChild(text('span', s.acknowledged + ' acknowledged', 'facility-deliv facility-deliv--acknowledged'));
  }

  function formatEventText(ev) {
    const d = ev.data || {};
    const parts = [];
    if (d.title) parts.push(d.title);
    if (d.taskId && !d.title) parts.push(d.taskId);
    if (d.subtaskId) parts.push('subtask ' + d.subtaskId);
    if (d.agentId) parts.push('by ' + agentNameById(d.agentId));
    if (d.previousAssignee) parts.push('from ' + agentNameById(d.previousAssignee));
    if (d.decision) parts.push('verdict: ' + d.decision);
    return parts.join(' · ') || 'bus event';
  }

  function renderTimeline() {
    const box = $('facility-timeline');
    if (!box) return;
    renderPins();
    renderDeliverySummary();
    box.replaceChildren();

    const entries = filterTimeline(state.messages, state.activity, {
      selected: state.selected,
      filter: state.tlFilter,
      allScope: state.tlAllScope,
    });

    entries.forEach((item) => {
      if (item.entryType === 'event') {
        const ev = item.raw;
        const row = document.createElement('article');
        row.className = 'facility-msg is-event';
        const top = text('div', null, 'facility-msg-top');
        top.appendChild(text('strong', 'EVENT · ' + (ev.kind || 'bus')));
        row.appendChild(top);
        row.appendChild(text('div', formatEventText(ev)));
        if (ev.data && ev.data.taskId) {
          const linked = taskById(ev.data.taskId);
          if (linked) {
            const jump = makeBtn('↗ ' + (linked.title || linked.taskId), 'facility-chip', () => selectTask(linked, true));
            row.appendChild(jump);
          }
        }
        if (ev.ts) row.appendChild(makeStamp(ev.ts));
        box.appendChild(row);
        return;
      }

      const m = item.raw;
      const publicIntent = isPublicIntent(m);
      const isOp = m.role === 'operator';
      const ds = isOp ? (m.deliveryState || (m.repliedByAgent ? 'acknowledged' : (m.deliveredToAgent ? 'delivered' : 'sent'))) : '';
      const label = isOp
        ? 'OPERATOR DIRECTIVE · ' + ds
        : (publicIntent ? 'PUBLIC INTENT' : 'AGENT MESSAGE');

      const row = document.createElement('article');
      row.className = 'facility-msg' + (isOp ? ' directive' : (publicIntent ? ' is-intent' : ''));
      const top = text('div', null, 'facility-msg-top');
      top.appendChild(text('strong', label + ' · ' + (m.sender || 'unknown')));
      if (isOp) {
        top.appendChild(text('span', ds, 'facility-deliv facility-deliv--' + ds));
      }
      row.appendChild(top);
      row.appendChild(text('div', m.text));

      const meta = text('div', null, 'facility-msg-meta');
      if (isOp && m.toAgent) meta.appendChild(text('span', '→ ' + agentNameById(m.toAgent)));
      if (isOp && !m.toAgent) meta.appendChild(text('span', '→ broadcast'));
      if (m.pinned) meta.appendChild(text('span', 'pinned'));
      if (isOp && m.deliveredAt) meta.appendChild(makeStamp(m.deliveredAt, 'delivered'));
      if (isOp && m.acknowledgedAt) meta.appendChild(makeStamp(m.acknowledgedAt, 'acked'));
      if (isOp && m.deliveredVia) meta.appendChild(text('span', 'via ' + m.deliveredVia));
      if (m.meta && m.meta.taskId) {
        const linked = taskById(m.meta.taskId);
        if (linked) {
          meta.appendChild(makeBtn('↗ ' + (linked.title || linked.taskId), 'facility-chip', () => selectTask(linked, true)));
        } else {
          meta.appendChild(text('span', 'task ' + m.meta.taskId));
        }
      }
      if (meta.children.length) row.appendChild(meta);
      if (m.ts) row.appendChild(makeStamp(m.ts));
      box.appendChild(row);
    });

    if (!box.children.length) {
      box.appendChild(text('div', 'No published updates or directives for this filter.', 'muted small'));
    }
  }

  async function refreshChat() {
    try {
      const d = await api('/api/chat?limit=150');
      state.messages = d.messages || [];
      state.pinned = d.pinnedDirectives || [];
      renderTimeline();
      renderKpis();
    } catch (e) {
      const box = $('facility-timeline');
      if (box) {
        box.replaceChildren(text('div', 'Timeline unavailable: ' + e.message, 'muted small'));
      }
    }
  }

  function syncSelection() {
    if (!state.selected) return;
    if (state.selected.kind === 'task') {
      const fresh = taskById(state.selected.id);
      if (fresh) state.selected.item = fresh;
      else state.selected = null;
    } else if (state.selected.kind === 'agent') {
      const fresh = agentById(state.selected.id);
      if (fresh) state.selected.item = fresh;
      else state.selected = null;
    }
  }

  async function refresh(forceDetail) {
    try {
      const d = await api('/api/workflow?limit=500');
      state.tasks = (d.nodes || []).filter((n) => n.kind === 'task');
      state.agents = (d.nodes || []).filter((n) => n.kind === 'agent');
      state.activity = d.activity || [];
      state.counts = d.counts || {};
      state.pagination = d.pagination || null;
      state.lastRefresh = new Date().toLocaleTimeString();
      syncSelection();
      render();
      renderDetail(Boolean(forceDetail));
      await refreshChat();
    } catch (e) {
      const st = $('facility-state');
      if (st) st.textContent = 'unavailable';
      setStatus('Refresh failed: ' + e.message);
    }
  }

  // ------------------------------------------------------------------ actions
  async function send() {
    if (!state.selected || state.selected.kind !== 'agent') return;
    const input = $('facility-directive');
    const msg = String((input && input.value) || '').trim();
    if (!msg) return;
    const priEl = $('facility-dir-priority');
    const pinEl = $('facility-dir-pin');
    setStatus('Sending…');
    try {
      const d = await api('/api/chat', {
        method: 'POST',
        body: JSON.stringify({
          action: 'send',
          role: 'operator',
          sender: actorName(),
          text: msg,
          priority: (priEl && priEl.value) || 'high',
          pinned: Boolean(pinEl && pinEl.checked),
          toAgent:(state.selected.item.agentId||state.selected.item.id),
        }),
      });
      setStatus('Sent ' + ((d.message || {}).id || '') + ' (state: ' + ((d.message || {}).deliveryState || 'sent') + ')');
      if (input) input.value = '';
      if (pinEl) pinEl.checked = false;
      await refreshChat();
    } catch (e) {
      setStatus('Send failed: ' + e.message);
    }
  }

  function buildFacilityTaskPayload(input) {
    const values = input || {};
    const title = String(values.title || '').trim();
    if (!title) throw new Error('title is required');
    const workRaw = String(values.workType || 'insight').toLowerCase();
    const workType = FACILITY_WORK_TYPES.includes(workRaw) ? workRaw : 'insight';
    const riskRaw = String(values.risk || 'ZAYIN').toUpperCase();
    const risk = Object.prototype.hasOwnProperty.call(FACILITY_RISK_PE, riskRaw) ? riskRaw : 'ZAYIN';
    const formRaw = String(values.form || 'ink-gull').toLowerCase();
    const form = FACILITY_SPRITES[formRaw] ? formRaw : 'ink-gull';
    const dayValue = Number(values.day == null ? state.manager.day : values.day);
    const day = Number.isInteger(dayValue) ? Math.max(1, Math.min(1000000, dayValue)) : state.manager.day;
    const requestedSubtasks = Array.isArray(values.subtasks)
      ? values.subtasks.map(value => String(value || '').trim()).filter(Boolean)
      : String(values.subtasks || '').split(/\r?\n/).map(value => value.trim()).filter(Boolean);
    const subtasks = requestedSubtasks.length ? requestedSubtasks : [
      'Review containment conditions and the assigned ' + workType + ' procedure',
      'Perform one bounded work cycle and record observations',
      'Submit the outcome, residual risk, and containment status',
    ];
    const workBrief = String(values.detail || '').trim();
    const detail = 'Facility file: ' + risk + ' risk · ' + workType.toUpperCase()
      + ' procedure · ' + FACILITY_SPRITES[form].name + ' sprite · manager day ' + day + '.'
      + (workBrief ? '\n\n' + workBrief : '');
    const priorityForRisk = { ZAYIN: 'normal', TETH: 'normal', HE: 'high', WAW: 'high', ALEPH: 'critical' };
    return {
      action: 'push_task', title, priority: priorityForRisk[risk],
      tags: ['facility-mode', 'facility-abnormality', 'facility-risk:' + risk,
        'facility-work:' + workType, 'facility-form:' + form, 'facility-day:' + day],
      agentId: String(values.agentId || ''), detail,
      acceptanceCriteria: [
        'The work result records the procedure performed and observations.',
        'Residual risk is stated; unstable or unsafe outcomes are reported as a breach.',
        'Manager approval is required before this abnormality earns quota PE.',
      ],
      subtasks,
      directive: String(values.directive || '').trim(),
      pinDirective: Boolean(values.pinDirective),
      actor: String(values.actor || 'operator'),
    };
  }

  async function submitChamber() {
    const titleEl = $('facility-new-title');
    const title = String((titleEl && titleEl.value) || '').trim();
    if (!title) { setStatus('Abnormality designation is required.'); return; }
    const payload = buildFacilityTaskPayload({
      title,
      workType: $('facility-new-template') && $('facility-new-template').value,
      risk: $('facility-new-risk') && $('facility-new-risk').value,
      form: $('facility-new-form') && $('facility-new-form').value,
      detail: $('facility-new-detail') && $('facility-new-detail').value,
      subtasks: $('facility-new-subtasks') && $('facility-new-subtasks').value,
      agentId: $('facility-new-agent') && $('facility-new-agent').value,
      directive: $('facility-new-directive') && $('facility-new-directive').value,
      pinDirective: $('facility-new-pin') && $('facility-new-pin').checked,
      actor: actorName(), day: state.manager.day,
    });
    const res = await runWorkflow(payload, 'Abnormality work order created.');
    if (res && res.task) {
      if (titleEl) titleEl.value = '';
      ['facility-new-detail', 'facility-new-subtasks', 'facility-new-directive'].forEach((id) => {
        const el = $(id);
        if (el) el.value = '';
      });
      const comp = $('facility-composer');
      const btn = $('facility-compose-btn');
      if (comp) comp.hidden = true;
      if (btn) btn.setAttribute('aria-expanded', 'false');
      const fresh = taskById(res.task.id);
      if (fresh) selectTask(fresh, true);
    }
  }

  async function sweepStale() {
    setStatus('Sweeping stale leases…');
    try {
      const r = await api('/api/bus', { method: 'POST', body: JSON.stringify({ action: 'sweep' }) });
      const msg = 'Sweep complete: ' + (r.tasksReaped || 0) + ' task(s), '
        + (r.subtasksReaped || 0) + ' subtask(s) released.';
      setStatus(msg);
      await refresh(true);
    } catch (e) {
      setStatus('Sweep failed: ' + e.message);
    }
  }

  function resetView() {
    state.zoom = 1;
    applyZoom();
    const map = $('facility-map');
    if (map && typeof map.scrollTo === 'function') {
      try { map.scrollTo({ left: 0, top: 0, behavior: 'smooth' }); } catch (_) { /* ignore */ }
    }
    renderLinks();
  }

  function openInCanvas() {
    if (!state.selected) return;
    const nodeId = (state.selected.kind === 'task' ? 'task-' : 'agent-') + state.selected.id;
    if (typeof window.showTab === 'function') {
      const btn = document.querySelector && document.querySelector('[data-act="showTab"][data-args*="workflow"]');
      window.showTab('workflow', btn || null);
    }
    if (window.WorkflowCanvas && typeof window.WorkflowCanvas.select === 'function') {
      window.WorkflowCanvas.state.selected = null;
      window.WorkflowCanvas.select(nodeId);
    }
  }

  // ---------------------------------------------------------------- lifecycle
  function mount() {
    if (state.mounted) return true;
    const map = $('facility-map');
    if (!map) return false;
    // Facility is lazy-mounted; pick up manager changes made in another tab
    // since this script was first evaluated, then show the local console before
    // the first AgentBus refresh completes.
    state.manager = readManagerState();
    renderManagerConsole();
    state.mounted = true;

    const bind = (id, ev, fn) => { const el = $(id); if (el) el.addEventListener(ev, fn); };

    bind('facility-pause', 'click', () => {
      state.paused = !state.paused;
      const b = $('facility-pause');
      if (b) {
        b.setAttribute('aria-pressed', String(state.paused));
        b.textContent = state.paused ? 'Resume animation' : 'Pause animation';
      }
      render();
    });
    bind('facility-reduced', 'change', render);
    bind('facility-show-done', 'change', (e) => { state.showDone = Boolean(e.target.checked); render(); });
    bind('facility-links-toggle', 'click', () => {
      state.showLinks = !state.showLinks;
      const b = $('facility-links-toggle');
      if (b) b.setAttribute('aria-pressed', String(state.showLinks));
      renderLinks();
    });
    bind('facility-search', 'input', render);
    bind('facility-refresh', 'click', () => refresh(true));
    bind('facility-send', 'click', send);
    bind('facility-sweep', 'click', sweepStale);
    bind('facility-open-canvas', 'click', openInCanvas);
    bind('facility-reset-view', 'click', resetView);
    bind('facility-end-day', 'click', endDay);
    bind('facility-start-day', 'click', startNextDay);
    bind('facility-quota-target', 'change', (e) => setQuotaTarget(e.target.value));
    bind('facility-history-export', 'click', exportDayHistory);
    bind('facility-loadout-agent', 'change', renderLoadoutEditor);
    bind('facility-gear-save', 'click', saveLoadout);
    bind('facility-gear-clear', 'click', clearLoadout);
    bind('facility-zoom-in', 'click', () => { state.zoom = Math.min(1.5, Number((state.zoom + 0.1).toFixed(2))); render(); });
    bind('facility-zoom-out', 'click', () => { state.zoom = Math.max(0.6, Number((state.zoom - 0.1).toFixed(2))); render(); });

    [['left', -140, 0], ['right', 140, 0], ['up', 0, -140], ['down', 0, 140]].forEach(([dir, x, y]) => {
      const btn = $('facility-pan-'+dir);
      if (btn) btn.addEventListener('click', () => {
        if (typeof map.scrollBy === 'function') map.scrollBy({ left: x, top: y, behavior: 'smooth' });
      });
    });

    bind('facility-compose-btn', 'click', () => {
      const comp = $('facility-composer');
      const btn = $('facility-compose-btn');
      if (!comp) return;
      comp.hidden = !comp.hidden;
      if (btn) btn.setAttribute('aria-expanded', String(!comp.hidden));
      if (!comp.hidden) {
        fillAgentSelect($('facility-new-agent'), '');
        const t = $('facility-new-title');
        if (t && t.focus) t.focus();
      }
    });
    bind('facility-compose-close', 'click', () => {
      const comp = $('facility-composer');
      const btn = $('facility-compose-btn');
      if (comp) comp.hidden = true;
      if (btn) btn.setAttribute('aria-expanded', 'false');
    });
    bind('facility-compose-submit', 'click', submitChamber);

    // Lane filter chips
    bind('facility-lane-filters', 'click', (e) => {
      const btn = e.target && e.target.closest && e.target.closest('[data-fac-lane]');
      if (!btn) return;
      state.laneFilter = btn.dataset.facLane || '';
      const bar = $('facility-lane-filters');
      if (bar && bar.querySelectorAll) {
        Array.prototype.forEach.call(bar.querySelectorAll('[data-fac-lane]'), (c) => {
          c.classList.toggle('is-active', c === btn);
        });
      }
      render();
    });

    // Timeline filter chips & scope toggle
    bind('facility-timeline-filters', 'click', (e) => {
      const btn = e.target && e.target.closest && e.target.closest('[data-tl-filter]');
      if (!btn) return;
      state.tlFilter = btn.dataset.tlFilter || 'all';
      const bar = $('facility-timeline-filters');
      if (bar && bar.querySelectorAll) {
        Array.prototype.forEach.call(bar.querySelectorAll('[data-tl-filter]'), (c) => {
          c.classList.toggle('is-active', c === btn);
        });
      }
      renderTimeline();
    });
    bind('facility-timeline-scope', 'click', () => {
      state.tlAllScope = !state.tlAllScope;
      const b = $('facility-timeline-scope');
      if (b) {
        b.setAttribute('aria-pressed', String(state.tlAllScope));
        b.textContent = state.tlAllScope ? 'All facility' : 'Context';
      }
      renderTimeline();
    });

    // Keyboard pan / zoom / escape inside focused map
    map.addEventListener('keydown', (e) => {
      const tag = String((e.target && e.target.tagName) || '').toLowerCase();
      if (tag === 'input' || tag === 'textarea' || tag === 'select') return;
      const step = 120;
      if (e.key === 'ArrowLeft') { e.preventDefault(); map.scrollBy({ left: -step, top: 0, behavior: 'smooth' }); }
      else if (e.key === 'ArrowRight') { e.preventDefault(); map.scrollBy({ left: step, top: 0, behavior: 'smooth' }); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); map.scrollBy({ left: 0, top: -step, behavior: 'smooth' }); }
      else if (e.key === 'ArrowDown') { e.preventDefault(); map.scrollBy({ left: 0, top: step, behavior: 'smooth' }); }
      else if (e.key === '+' || e.key === '=') { e.preventDefault(); state.zoom = Math.min(1.5, Number((state.zoom + 0.1).toFixed(2))); render(); }
      else if (e.key === '-' || e.key === '_') { e.preventDefault(); state.zoom = Math.max(0.6, Number((state.zoom - 0.1).toFixed(2))); render(); }
      else if (e.key === '0') { e.preventDefault(); resetView(); }
      else if (e.key === 'Escape') { clearSelection(); }
    });

    // Drag-to-pan on empty background space
    map.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      if (e.target && e.target.closest && e.target.closest('button,input,select,textarea,a')) return;
      state.pan = { x: e.clientX, y: e.clientY, left: map.scrollLeft, top: map.scrollTop };
      map.classList.add('is-panning');
    });
    map.addEventListener('pointermove', (e) => {
      if (!state.pan) return;
      map.scrollLeft = state.pan.left - (e.clientX - state.pan.x);
      map.scrollTop = state.pan.top - (e.clientY - state.pan.y);
    });
    const endPan = () => { state.pan = null; map.classList.remove('is-panning'); };
    map.addEventListener('pointerup', endPan);
    map.addEventListener('pointercancel', endPan);
    map.addEventListener('wheel', (e) => {
      if (!e.ctrlKey && !e.metaKey) return;
      e.preventDefault();
      const delta = e.deltaY < 0 ? 0.1 : -0.1;
      state.zoom = Math.max(0.6, Math.min(1.5, Number((state.zoom + delta).toFixed(2))));
      render();
    }, { passive: false });

    if (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      const r = $('facility-reduced');
      if (r) r.checked = true;
    }
    if (window.addEventListener) {
      window.addEventListener('storage', handleManagerStorage);
      window.addEventListener('resize', () => { if (state.active) renderLinks(); });
      window.addEventListener('keydown', (e) => {
        if (!state.active || e.key !== 'Escape') return;
        const form = $('facility-composer') || $('facility-push-form');
        if (form && !form.hidden) {
          form.hidden = true;
          const btn = $('facility-compose-btn') || $('facility-push-toggle');
          if (btn) btn.setAttribute('aria-expanded', 'false');
          setStatus('Closed abnormality composer.');
        }
      });
    }
    return true;
  }

  function activate(on) {
    const want = on !== false;
    if (want && !state.mounted && !mount()) return;
    state.active = want;
    clearInterval(state.timer);
    state.timer = null;
    if (want) {
      refresh(true);
      state.timer = setInterval(() => {
        if (state.active && !document.hidden) refresh(false);
      }, POLL_MS);
    }
  }

  window.Facility = {
    VERSION,
    state,
    normalizeManagerState,
    handleManagerStorage,
    buildDayHistoryCsv,
    exportDayHistory,
    quotaProgress,
    isFacilityAbnormality,
    isFacilitySuppression,
    taskNeedsSuppression,
    facilityRisk,
    facilityWorkType,
    facilityForm,
    isPublicIntent,
    subtaskProgress,
    computeDependents,
    buildSectors,
    summarizeDelivery,
    filterTimeline,
    renderManagerConsole,
    renderContainmentAlerts,
    endDay,
    startNextDay,
    setQuotaTarget,
    saveLoadout,
    clearLoadout,
    buildFacilityTaskPayload,
    mount,
    activate,
    refresh,
    render,
    renderDetail,
    renderTimeline,
    selectTask,
    selectAgent,
    clearSelection,
    focusNode,
    resetView,
  };
}());
