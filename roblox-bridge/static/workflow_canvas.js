/* ==========================================================================
   Workflow canvas (v6.5)
   --------------------------------------------------------------------------
   A pannable board of every agent and every task the bridge knows about, plus
   the two directions of control the operator asked for:

     push  — assign a task to an agent, send a directive, or create new work;
     pull  — take a finished task's result/artifacts off the board, approve it
             or send it back with changes requested.

   Data comes from `GET /api/workflow`; every write posts to `POST /api/workflow`
   (see workflow_core.py). Nothing here owns state: the bus does, and a refresh
   after each mutation keeps the canvas honest.

   The module is dependency-free and exposes a few pure functions on
   `window.WorkflowCanvas` (layout, esc, ageLabel, laneOf) so the JS gate in
   tools/dashboard_harness.js can exercise the model without a browser.
   ========================================================================== */
(function () {
  'use strict';

  const VERSION = '6.5.0';
  const LANE_LABEL = {
    queued: 'Queued', active: 'Active', blocked: 'Blocked', review: 'Needs review', done: 'Done',
  };
  const LANES = ['queued', 'active', 'blocked', 'review', 'done'];
  const POLL_MS = 2500;
  const POS_KEY = 'arena_wf_positions';
  const VIEW_KEY = 'arena_wf_view';

  // Geometry. Kept in one place so layout() stays deterministic for tests.
  const G = {
    agentW: 232, agentH: 94,
    taskW: 248, taskH: 118,
    gapY: 16, agentGap: 70, laneGap: 34,
    top: 46, left: 22, headGap: 22,
  };

  const state = {
    board: null,
    positions: new Map(),   // id -> {x, y} manual placement
    selected: null,
    lane: '',
    query: '',
    offset: 0,
    scale: 1,
    tx: 18,
    ty: 14,
    paused: false,
    active: false,
    mounted: false,
    busy: false,
    inspectedKey: '',
    timer: null,
    tray: [],
    drag: null,
    pan: null,
    lastError: '',
  };

  // ---------------------------------------------------------------- helpers
  function esc(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = String(text);
    return node;
  }

  function svgEl(tag, attrs) {
    const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
    Object.keys(attrs || {}).forEach((key) => node.setAttribute(key, attrs[key]));
    return node;
  }

  function initials(name) {
    const parts = String(name || '?').trim().split(/[\s._-]+/).filter(Boolean);
    if (!parts.length) return '?';
    return (parts.length === 1 ? parts[0].slice(0, 2) : parts[0][0] + parts[1][0]).toUpperCase();
  }

  function ageLabel(seconds) {
    const s = Number(seconds);
    if (!isFinite(s) || s < 0) return '—';
    if (s < 60) return Math.round(s) + 's';
    if (s < 3600) return Math.round(s / 60) + 'm';
    if (s < 86400) return Math.round(s / 3600) + 'h';
    return Math.round(s / 86400) + 'd';
  }

  function minutesLabel(seconds) {
    if (seconds == null || !isFinite(Number(seconds))) return '—';
    const s = Math.max(0, Number(seconds));
    return s >= 60 ? Math.floor(s / 60) + 'm ' + Math.round(s % 60) + 's' : Math.round(s) + 's';
  }

  function laneOf(node) {
    if (!node) return 'queued';
    if (node.kind === 'agent') return 'agents';
    return LANE_LABEL[node.lane] ? node.lane : 'queued';
  }

  function matches(node) {
    if (node.kind === 'agent') return true;
    if (state.lane && node.lane !== state.lane) return false;
    const q = state.query.trim().toLowerCase();
    if (!q) return true;
    const hay = [node.title, node.assigneeName, node.createdBy, (node.tags || []).join(' '),
      node.status, node.priority, (node.artifacts || []).join(' ')].join(' ').toLowerCase();
    return hay.indexOf(q) !== -1;
  }

  function visibleNodes(board) {
    return (board.nodes || []).filter(matches);
  }

  // ----------------------------------------------------------------- layout
  /**
   * Pure: board snapshot -> world size, card boxes, lane headers, edge paths.
   * `manual` is an optional id -> {x,y} map of dragged positions.
   */
  function layout(board, manual) {
    const nodes = visibleNodes(board || { nodes: [] });
    const agents = nodes.filter((n) => n.kind === 'agent');
    const tasks = nodes.filter((n) => n.kind === 'task');
    const cols = {};
    const cards = [];
    let width = 0;
    let height = 0;

    const startY = G.top + G.headGap;
    agents.forEach((node, index) => {
      const box = { id: node.id, node: node, x: G.left, y: startY + index * (G.agentH + G.gapY), w: G.agentW, h: G.agentH };
      cards.push(box);
      height = Math.max(height, box.y + box.h);
    });
    width = Math.max(width, G.left + G.agentW);

    const laneX = G.left + G.agentW + G.agentGap;
    const laneHeads = [];
    LANES.forEach((lane, index) => {
      cols[lane] = [];
      const x = laneX + index * (G.taskW + G.laneGap);
      laneHeads.push({ lane: lane, x: x, y: 12, label: LANE_LABEL[lane],
        count: (tasks.filter((t) => t.lane === lane)).length });
      width = Math.max(width, x + G.taskW);
      const inLane = tasks.filter((t) => t.lane === lane);
      inLane.forEach((node, row) => {
        const box = { id: node.id, node: node, x: x, y: startY + row * (G.taskH + G.gapY), w: G.taskW, h: G.taskH };
        cols[lane].push(box);
        cards.push(box);
        height = Math.max(height, box.y + box.h);
      });
    });

    // Manual placements win over the automatic ones (drag-to-place).
    const byId = {};
    cards.forEach((box) => { byId[box.id] = box; });
    if (manual && typeof manual.forEach === 'function') {
      manual.forEach((pos, id) => {
        if (byId[id] && pos && isFinite(pos.x) && isFinite(pos.y)) {
          byId[id].x = Number(pos.x);
          byId[id].y = Number(pos.y);
          width = Math.max(width, byId[id].x + byId[id].w + G.left);
          height = Math.max(height, byId[id].y + byId[id].h + G.top);
        }
      });
    }

    const edges = [];
    (board && board.edges || []).forEach((edge) => {
      const from = byId[edge.from];
      const to = byId[edge.to];
      if (!from || !to) return;
      const x1 = from.x + from.w;
      const y1 = from.y + from.h / 2;
      const x2 = to.x;
      const y2 = to.y + to.h / 2;
      const bend = Math.max(28, Math.abs(x2 - x1) * 0.45);
      edges.push({
        id: edge.id, kind: edge.kind, from: edge.from, to: edge.to,
        d: 'M' + x1 + ' ' + y1 + ' C' + (x1 + bend) + ' ' + y1 + ',' + (x2 - bend) + ' ' + y2 + ',' + x2 + ' ' + y2,
      });
    });

    return {
      width: Math.ceil(width + G.left), height: Math.ceil(height + G.top),
      cards: cards, lanes: cols, laneHeads: laneHeads, edges: edges,
      counts: { agents: agents.length, tasks: tasks.length },
    };
  }

  // ------------------------------------------------------------------- data
  function boardUrl() {
    const params = ['limit=300', 'offset=' + String(state.offset || 0)];
    if (state.lane) params.push('lane=' + encodeURIComponent(state.lane));
    if (state.query) params.push('query=' + encodeURIComponent(state.query.slice(0, 200)));
    return '/api/workflow?' + params.join('&');
  }

  async function getJson(path) {
    const res = await fetch(path, { cache: 'no-store', headers: authHeaders() });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
    return data;
  }

  function authHeaders() {
    const headers = { 'Content-Type': 'application/json' };
    let token = '';
    try { token = localStorage.getItem('arena_bridge_token') || ''; } catch (_) { token = ''; }
    if (!token && typeof window.getToken === 'function') token = window.getToken() || '';
    if (token) headers.Authorization = 'Bearer ' + token;
    return headers;
  }

  function notify(message) {
    if (typeof window.toast === 'function') window.toast(String(message));
    else if (window.console) window.console.log(message);
  }

  function actorName() {
    try {
      if (typeof window.currentAgent === 'function') return window.currentAgent() || 'operator';
    } catch (_) { /* fall through */ }
    return 'operator';
  }

  // ----------------------------------------------------------------- render
  function renderKpis(board) {
    const host = document.getElementById('wf-kpis');
    if (!host) return;
    const c = board.counts || {};
    const items = [
      ['live', c.agentsOnline || 0, 'agents online', 'wf-kpi--live'],
      ['busy', c.agentsBusy || 0, 'busy now', ''],
      ['queued', c.queued || 0, 'queued', 'wf-kpi--queued'],
      ['active', c.active || 0, 'in progress', 'wf-kpi--active'],
      ['blocked', c.blocked || 0, 'blocked', 'wf-kpi--blocked'],
      ['review', c.review || 0, 'need review', 'wf-kpi--review'],
      ['pulled', c.pulled || 0, 'results pulled', 'wf-kpi--pulled'],
      ['unassigned', c.unassigned || 0, 'unassigned', ''],
    ];
    host.replaceChildren();
    if (!c.agents && !c.open) {
      host.appendChild(el('div', 'wf-kpi', 'No agents or tasks yet — register one, then push work.'));
      return;
    }
    items.forEach(([key, value, label, cls]) => {
      const card = el('div', 'wf-kpi ' + (cls || ''));
      card.dataset.kpi = key;
      card.appendChild(el('b', null, value));
      card.appendChild(el('span', null, label));
      host.appendChild(card);
    });
  }

  function taskCard(node) {
    const card = el('article', 'wf-card wf-card--task');
    card.dataset.nodeId = node.id;
    card.dataset.lane = node.lane;
    card.setAttribute('role', 'button');
    card.setAttribute('tabindex', '0');
    card.setAttribute('aria-label', node.title + ' — ' + (LANE_LABEL[node.lane] || node.lane));

    const top = el('div', 'wf-card-top');
    top.appendChild(el('span', 'wf-pri wf-pri--' + (node.priority || 'normal'), node.priority || 'normal'));
    top.appendChild(el('span', 'wf-age', ageLabel(node.ageSeconds)));
    card.appendChild(top);

    card.appendChild(el('div', 'wf-card-title', node.title || node.taskId));

    const meta = el('div', 'wf-card-meta');
    const dot = el('span', 'wf-dot' + (node.assigneeName ? '' : ' is-offline'));
    meta.appendChild(dot);
    meta.appendChild(el('span', null, node.assigneeName || 'unassigned'));
    if (node.leaseRemainingSeconds != null) {
      meta.appendChild(el('span', 'wf-age', '· lease ' + minutesLabel(node.leaseRemainingSeconds)));
    } else if (node.blockedBy && node.blockedBy.length) {
      meta.appendChild(el('span', 'wf-age', '· waits on ' + node.blockedBy.length));
    }
    card.appendChild(meta);

    const foot = el('div', 'wf-card-foot');
    if (node.needsReview) foot.appendChild(el('span', 'wf-badge wf-badge--review', 'review'));
    if (node.pulledAt) foot.appendChild(el('span', 'wf-badge wf-badge--pulled', 'pulled'));
    (node.tags || []).slice(0, 2).forEach((tag) => foot.appendChild(el('span', 'wf-tag', tag)));
    if (node.artifacts && node.artifacts.length) {
      foot.appendChild(el('span', 'wf-badge', node.artifacts.length + ' file' + (node.artifacts.length === 1 ? '' : 's')));
    }
    if (node.hasResult && node.lane !== 'done') foot.appendChild(el('span', 'wf-badge', 'result'));
    card.appendChild(foot);

    if (node.lane === 'done' || node.lane === 'review' || node.status === 'cancelled') {
      const pull = el('button', 'sm wf-card-pull', node.pulledAt ? 'Pull again' : 'Pull');
      pull.type = 'button';
      pull.dataset.pullTask = node.taskId;
      pull.title = 'Pull this result off the board (copies it into the tray)';
      card.appendChild(pull);
    }
    return card;
  }

  function agentCard(node) {
    const card = el('article', 'wf-card wf-card--agent' + (node.online ? '' : ' offline'));
    card.dataset.nodeId = node.id;
    card.dataset.lane = 'agents';
    card.setAttribute('role', 'button');
    card.setAttribute('tabindex', '0');
    card.setAttribute('aria-label', node.name + ' — ' + (node.status || 'offline'));

    const avatar = el('div', 'wf-avatar' + (node.online ? '' : ' is-offline'), initials(node.name));
    card.appendChild(avatar);
    const text = el('div', 'wf-agent-txt');
    text.appendChild(el('div', 'wf-card-title', node.name));
    const sub = el('div', 'wf-card-sub', (node.role || 'agent') + ' · ' + (node.status || 'offline'));
    text.appendChild(sub);
    const meta = el('div', 'wf-card-meta');
    meta.appendChild(el('span', 'wf-dot' + (node.online ? '' : ' is-offline')));
    meta.appendChild(el('span', null, node.busy ? 'working' : (node.online ? 'idle' : 'offline')));
    meta.appendChild(el('span', 'wf-badge', (node.openTasks || 0) + ' open'));
    if (node.inboxUnread) meta.appendChild(el('span', 'wf-badge', node.inboxUnread + ' unread'));
    text.appendChild(meta);
    card.appendChild(text);
    return card;
  }

  function renderCards(model) {
    const host = document.getElementById('wf-cards');
    if (!host) return;
    const frag = document.createDocumentFragment();
    model.cards.forEach((box) => {
      const card = box.node.kind === 'agent' ? agentCard(box.node) : taskCard(box.node);
      card.style.left = box.x + 'px';
      card.style.top = box.y + 'px';
      card.style.width = box.w + 'px';
      card.style.height = box.h + 'px';
      if (state.selected === box.id) card.classList.add('is-selected');
      frag.appendChild(card);
    });
    host.replaceChildren(frag);
  }

  function renderEdges(model) {
    const svg = document.getElementById('wf-edges');
    if (!svg) return;
    svg.replaceChildren();
    svg.setAttribute('width', model.width);
    svg.setAttribute('height', model.height);
    const defs = svgEl('defs');
    ['assigned', 'created', 'depends_on'].forEach((kind) => {
      const marker = svgEl('marker', {
        id: 'wf-arrow-' + kind, viewBox: '0 0 8 8', refX: '7', refY: '4',
        markerWidth: '7', markerHeight: '7', orient: 'auto-start-reverse',
      });
      marker.appendChild(svgEl('path', { d: 'M0 0 L8 4 L0 8 z', fill: kind === 'depends_on' ? '#ffc857' : (kind === 'created' ? '#7f8ea3' : '#5cc8ff') }));
      defs.appendChild(marker);
    });
    svg.appendChild(defs);
    model.edges.forEach((edge) => {
      const path = svgEl('path', {
        d: edge.d, class: 'wf-edge wf-edge--' + edge.kind, 'marker-end': 'url(#wf-arrow-' + edge.kind + ')',
      });
      path.dataset.edgeId = edge.id;
      if (state.selected && (edge.from === state.selected || edge.to === state.selected)) {
        path.classList.add('is-hot');
      }
      svg.appendChild(path);
    });
  }

  function renderLaneHeads(model) {
    const host = document.getElementById('wf-lane-heads');
    if (!host) return;
    host.replaceChildren();
    model.laneHeads.forEach((head) => {
      const node = el('div', 'wf-lane-head');
      node.dataset.lane = head.lane;
      node.style.left = head.x + 'px';
      node.style.top = head.y + 'px';
      node.appendChild(el('span', null, head.label));
      node.appendChild(el('b', null, head.count));
      host.appendChild(node);
    });
    const agents = el('div', 'wf-lane-head');
    agents.dataset.lane = 'agents';
    agents.style.left = G.left + 'px';
    agents.style.top = '12px';
    agents.appendChild(el('span', null, 'Agents'));
    agents.appendChild(el('b', null, model.counts.agents));
    host.appendChild(agents);
  }

  function applyTransform() {
    const world = document.getElementById('wf-world');
    if (!world) return;
    world.style.transform = 'translate(' + state.tx + 'px,' + state.ty + 'px) scale(' + state.scale + ')';
  }

  function render() {
    if (!state.board) return;
    const model = layout(state.board, state.positions);
    renderKpis(state.board);
    renderLaneHeads(model);
    renderEdges(model);
    renderCards(model);
    applyTransform();
    const empty = document.getElementById('wf-empty');
    if (empty) empty.hidden = !!(model.counts.agents || model.counts.tasks);
    renderInspector();
    renderTray();
    const status = document.getElementById('wf-status');
    if (status) {
      const c = state.board.counts || {};
      const page = state.board.pagination || {};
      const truncation = page.truncated ? ' · Showing ' + page.returned + ' of ' + page.filteredTotal + ' filtered tasks; next offset ' + page.nextOffset : '';
      status.textContent = (state.paused ? 'Paused · ' : 'Live · ')
        + (c.agents || 0) + ' agents, ' + (c.open || 0) + ' open tasks, '
        + (c.review || 0) + ' awaiting review' + truncation + ' · updated ' + new Date().toLocaleTimeString();
      paginationControls();
    }
  }

  // ------------------------------------------------------------ inspector
  function kv(host, pairs) {
    const dl = el('dl', 'wf-kv');
    pairs.forEach(([key, value]) => {
      if (value == null || value === '') return;
      dl.appendChild(el('dt', null, key));
      const dd = el('dd', null, value);
      dl.appendChild(dd);
    });
    host.appendChild(dl);
  }

  function agentOptions(selected) {
    const select = el('select');
    select.appendChild(new Option('Unassigned (queue)', ''));
    ((state.board && state.board.nodes) || []).filter((n) => n.kind === 'agent').forEach((agent) => {
      const option = new Option(agent.name + ' · ' + (agent.role || 'agent'), agent.agentId);
      if (selected === agent.agentId) option.selected = true;
      select.appendChild(option);
    });
    return select;
  }

  function section(host, title) {
    const wrap = el('div', 'wf-inspect-section');
    if (title) wrap.appendChild(el('h4', null, title));
    host.appendChild(wrap);
    return wrap;
  }

  function actionButton(label, primary, onClick) {
    const button = el('button', (primary ? 'primary ' : '') + 'sm', label);
    button.type = 'button';
    button.addEventListener('click', onClick);
    return button;
  }

  async function exportPackage(taskId) {
    try {
      const response = await postJson({ action: 'package_export', taskId: taskId });
      const blob = new Blob([JSON.stringify(response.package, null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = 'arena-work-package-' + String(taskId).replace(/[^a-zA-Z0-9_-]/g, '_') + '.json';
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 0);
      notify('Work package exported; review it before sharing.');
    } catch (err) { setStatus('Package export failed: ' + err.message); notify(err.message); }
  }

  function taskInspector(host, node) {
    host.appendChild(el('h3', 'wf-inspect-title', node.title || node.taskId));
    kv(host, [
      ['Lane', LANE_LABEL[node.lane] || node.lane],
      ['Status', node.status],
      ['Priority', node.priority],
      ['Assignee', node.assigneeName || 'unassigned'],
      ['Created by', node.createdBy || '—'],
      ['Age', ageLabel(node.ageSeconds)],
      ['Lease', node.leaseRemainingSeconds != null ? minutesLabel(node.leaseRemainingSeconds) + ' left' : '—'],
      ['Blocked by', (node.blockedBy || []).join(', ')],
      ['Tags', (node.tags || []).join(', ')],
      ['Pulled', node.pulledAt ? (node.pulledBy || 'operator') + ' · ' + ageLabel((Date.now() / 1000) - node.pulledAt) + ' ago' : '—'],
      ['Review', node.review ? node.review.state + (node.review.note ? ' — ' + node.review.note : '') : '—'],
    ]);

    if (node.resultPreview) {
      const result = section(host, 'Result');
      result.appendChild(el('div', 'wf-note', node.resultPreview));
    }
    if (node.artifacts && node.artifacts.length) {
      const artifacts = section(host, 'Artifacts');
      const list = el('div', 'wf-mini-list');
      node.artifacts.forEach((artifact) => list.appendChild(el('div', 'wf-mini-item', artifact)));
      artifacts.appendChild(list);
    }

    const handoff = section(host, 'Reproducible handoff');
    handoff.appendChild(el('p', 'muted small', 'Export a versioned JSON brief, or import one as an untrusted task draft. Imported text is never executed; import previews before creating a task.'));
    const handoffButtons = el('div', 'wf-actions');
    handoffButtons.appendChild(actionButton('Export work package', false, () => exportPackage(node.taskId)));
    const fileInput = el('input');
    fileInput.type = 'file';
    fileInput.accept = 'application/json,.json';
    fileInput.setAttribute('aria-label', 'Choose a work package JSON file');
    fileInput.addEventListener('change', async () => {
      const file = fileInput.files && fileInput.files[0];
      if (!file) return;
      if (file.size > 128 * 1024) { notify('Package exceeds the 128 KiB limit.'); return; }
      try {
        const pkg = JSON.parse(await file.text());
        const preview = await postJson({ action: 'package_import', package: pkg, dryRun: true });
        const box = section(host, 'Import preview');
        box.appendChild(el('div', 'wf-note', (preview.preview.title || 'Untitled') + ' · ' + preview.preview.priority + ' · ' + preview.preview.acceptanceCriteria.length + ' acceptance checks. References remain unlinked; no instructions run.'));
        box.appendChild(actionButton('Create task from package', true, async () => {
          try {
            const applied = await postJson({ action: 'package_import', package: pkg, dryRun: false, actor: actorName() });
            notify('Imported as a new task: ' + applied.task.title);
            await refresh(true);
            select('task-' + applied.task.id);
          } catch (err) { notify('Package import failed: ' + err.message); }
        }));
      } catch (err) { notify('Package rejected: ' + err.message); }
      fileInput.value = '';
    });
    handoffButtons.appendChild(fileInput);
    handoff.appendChild(handoffButtons);

    const assign = section(host, 'Push this task');
    const select = agentOptions(node.assigneeId || '');
    assign.appendChild(select);
    const row = el('div', 'wf-actions');
    row.appendChild(actionButton('Assign', true, () => {
      if (!select.value) return notify('Pick an agent first.');
      mutate({ action: 'assign', taskId: node.taskId, agentId: select.value, actor: actorName() }, 'Assigned to agent');
    }));
    row.appendChild(actionButton('Claim for me', false, () => {
      const agent = select.value || agentIdFor(actorName());
      if (!agent) return notify('Register an agent (or pick one) before claiming.');
      mutate({ action: 'claim', taskId: node.taskId, agentId: agent }, 'Task claimed');
    }));
    assign.appendChild(row);

    const finish = section(host, 'Pull / review');
    const buttons = el('div', 'wf-actions');
    const finished = node.lane === 'done' || node.lane === 'review' || node.status === 'cancelled';
    if (finished) {
      buttons.appendChild(actionButton(node.pulledAt ? 'Pull again' : 'Pull result', true, () => pullTask(node.taskId)));
    }
    if (node.status === 'done') {
      buttons.appendChild(actionButton('Approve', false, () => {
        mutate({ action: 'review', taskId: node.taskId, decision: 'approved', actor: actorName() }, 'Approved');
      }));
      buttons.appendChild(actionButton('Request changes', false, () => {
        const note = document.getElementById('wf-review-note');
        mutate({
          action: 'review', taskId: node.taskId, decision: 'changes_requested',
          note: note ? note.value : '', actor: actorName(),
        }, 'Sent back for changes');
      }));
    }
    if (buttons.childNodes.length) finish.appendChild(buttons);
    if (!finished) {
      finish.appendChild(el('div', 'muted small', 'Pull becomes available when the task is done or cancelled.'));
    }
    if (node.status === 'done') {
      const note = el('input');
      note.id = 'wf-review-note';
      note.placeholder = 'Why send it back? (optional)';
      finish.appendChild(note);
    }
  }

  function agentInspector(host, node) {
    host.appendChild(el('h3', 'wf-inspect-title', node.name));
    kv(host, [
      ['Role', node.role],
      ['Status', node.status + (node.online ? '' : ' (offline)')],
      ['Last seen', ageLabel(node.ageSeconds) + ' ago'],
      ['Open tasks', String(node.openTasks || 0)],
      ['Unread', String(node.inboxUnread || 0)],
      ['Capabilities', (node.capabilities || []).join(', ')],
    ]);

    const owned = ((state.board && state.board.nodes) || []).filter(
      (n) => n.kind === 'task' && n.assigneeId === node.agentId);
    const list = section(host, 'Tasks on this agent');
    if (!owned.length) {
      list.appendChild(el('div', 'muted small', 'Nothing assigned yet.'));
    } else {
      const mini = el('div', 'wf-mini-list');
      owned.forEach((task) => {
        const item = el('button', 'wf-mini-item');
        item.type = 'button';
        item.appendChild(el('span', null, task.title));
        item.appendChild(el('span', null, LANE_LABEL[task.lane] || task.lane));
        item.addEventListener('click', () => select('task-' + task.taskId));
        mini.appendChild(item);
      });
      list.appendChild(mini);
    }

    const actions = section(host, 'Push onto this agent');
    const row = el('div', 'wf-actions');
    row.appendChild(actionButton('New task', true, () => openComposer({ agentId: node.agentId })));
    row.appendChild(actionButton('Directive', false, () => openDirective({ agentId: node.agentId, name: node.name })));
    actions.appendChild(row);
  }

  function inspectorKey(node) {
    if (!node) return '';
    if (node.kind === 'agent') {
      return [node.id, node.status, node.online, node.openTasks, node.inboxUnread].join('|');
    }
    return [node.id, node.lane, node.status, node.assigneeId, node.priority,
      node.leaseRemainingSeconds == null ? '' : Math.floor(node.leaseRemainingSeconds / 30),
      (node.review && node.review.state) || '', node.pulledAt ? 'p' : ''].join('|');
  }

  function renderInspector(force) {
    const body = document.getElementById('wf-inspect-body');
    const empty = document.getElementById('wf-inspect-empty');
    if (!body || !empty) return;
    const node = ((state.board && state.board.nodes) || []).find((n) => n.id === state.selected);
    const key = inspectorKey(node);
    // Rebuilding every poll would erase a half-typed review note. Rebuild only when
    // the selection or the facts the panel shows actually changed.
    if (!force && key === state.inspectedKey && !body.hidden) return;
    state.inspectedKey = key;
    if (!node) {
      body.hidden = true;
      empty.hidden = false;
      body.replaceChildren();
      return;
    }
    empty.hidden = true;
    body.hidden = false;
    body.replaceChildren();
    if (node.kind === 'agent') agentInspector(body, node);
    else taskInspector(body, node);
  }

  function select(id) {
    state.selected = state.selected === id ? null : id;
    renderInspector(true);
    render();
  }

  function agentIdFor(name) {
    const agents = ((state.board && state.board.nodes) || []).filter((n) => n.kind === 'agent');
    const hit = agents.find((a) => String(a.name).toLowerCase() === String(name).toLowerCase());
    return hit ? hit.agentId : null;
  }

  // ---------------------------------------------------------------- tray
  function renderTray() {
    const tray = document.getElementById('wf-tray');
    const list = document.getElementById('wf-tray-list');
    const count = document.getElementById('wf-tray-count');
    if (!tray || !list) return;
    tray.hidden = state.tray.length === 0;
    if (count) count.textContent = String(state.tray.length);
    list.replaceChildren();
    state.tray.forEach((item) => {
      const wrap = el('div', 'wf-tray-item');
      const head = el('header');
      head.appendChild(el('strong', null, item.title));
      const meta = el('span', 'muted small', 'pulled by ' + item.pulledBy + ' · ' + new Date(item.at * 1000).toLocaleTimeString());
      head.appendChild(meta);
      wrap.appendChild(head);
      if (item.result) wrap.appendChild(el('pre', null, item.result));
      if (item.artifacts && item.artifacts.length) {
        wrap.appendChild(el('div', 'wf-art', item.artifacts.join(' · ')));
      }
      list.appendChild(wrap);
    });
  }

  function addToTray(payload) {
    state.tray = [{
      taskId: payload.taskId || (payload.task && payload.task.id),
      title: (payload.task && payload.task.title) || payload.title || 'result',
      result: payload.result || '',
      artifacts: payload.artifacts || [],
      pulledBy: payload.pulledBy || 'operator',
      at: payload.pulledAt || Date.now() / 1000,
    }].concat(state.tray).slice(0, 12);
    renderTray();
  }

  // ------------------------------------------------------------- mutations
  async function postJson(payload) {
    const res = await fetch('/api/workflow', {
      method: 'POST', headers: authHeaders(), body: JSON.stringify(payload || {}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
    return data;
  }

  async function mutate(payload, note) {
    if (state.busy) return null;
    state.busy = true;
    setStatus((note || 'Working') + '…');
    try {
      const data = await postJson(payload);
      if (payload.action === 'pull_result') addToTray(data);
      // Force: the poll guard below would otherwise skip this refresh because a
      // mutation is in flight, and the board would show pre-mutation state.
      await refresh(true);
      notify(note || 'Done');
      return data;
    } catch (err) {
      setStatus('✗ ' + err.message);
      notify(err.message);
      return null;
    } finally {
      state.busy = false;
      renderInspector();
    }
  }

  function paginationControls() {
    const status = document.getElementById('wf-status');
    if (!status || !state.board || !state.board.pagination) return;
    const p = state.board.pagination;
    if (!p.filteredTotal) return;
    const controls = el('span', 'wf-page-controls');
    controls.appendChild(el('span', 'muted small', 'Tasks ' + (p.offset + 1) + '–' + (p.offset + p.returned) + ' of ' + p.filteredTotal));
    if (p.offset > 0) controls.appendChild(actionButton('Previous page', false, () => {
      state.offset = Math.max(0, state.offset - p.limit); refresh(true);
    }));
    if (p.truncated && p.nextOffset != null) controls.appendChild(actionButton('Next page', false, () => {
      state.offset = p.nextOffset; refresh(true);
    }));
    status.appendChild(controls);
  }

  function setStatus(text) {
    const status = document.getElementById('wf-status');
    if (status) status.textContent = text;
  }

  async function pullTask(taskId) {
    return mutate({ action: 'pull_result', taskId: taskId, actor: actorName() }, 'Result pulled');
  }

  async function refresh(force) {
    if (!force && state.busy && state.board) return;
    try {
      const board = await getJson(boardUrl());
      state.board = board;
      state.lastError = '';
      render();
    } catch (err) {
      state.lastError = err.message;
      setStatus('✗ ' + err.message);
    }
  }

  async function copyBrief() {
    try {
      const data = await postJson({ action: 'brief', format: 'markdown', title: 'Workflow brief' });
      const text = data.markdown || '';
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
      } else if (typeof window.copyText === 'function') {
        window.copyText(text);
      }
      notify('Brief copied — ' + (data.counts && data.counts.open != null ? data.counts.open : 0) + ' open tasks.');
    } catch (err) {
      notify(err.message);
    }
  }

  // ------------------------------------------------------------- composer
  function fillAgents(select, selected) {
    if (!select) return;
    select.replaceChildren(new Option('Unassigned (queue)', ''));
    ((state.board && state.board.nodes) || []).filter((n) => n.kind === 'agent').forEach((agent) => {
      const option = new Option(agent.name + ' · ' + (agent.role || 'agent'), agent.agentId);
      if (selected === agent.agentId) option.selected = true;
      select.appendChild(option);
    });
    if (selected && !select.value) select.value = selected;
  }

  function openComposer(prefill) {
    const box = document.getElementById('wf-composer');
    if (!box) return;
    const pick = prefill || {};
    const title = document.getElementById('wf-push-title');
    const detail = document.getElementById('wf-push-detail');
    const directive = document.getElementById('wf-push-directive');
    const note = document.getElementById('wf-push-note');
    fillAgents(document.getElementById('wf-push-agent'), pick.agentId || '');
    if (title) { title.value = pick.title || ''; title.focus(); }
    if (detail) detail.value = pick.detail || '';
    if (directive) directive.value = pick.directive || '';
    if (note) note.textContent = pick.agentId ? 'Assigned on push.' : 'Lands in the queue.';
    box.hidden = false;
    const directiveBox = document.getElementById('wf-directive');
    if (directiveBox) directiveBox.hidden = true;
  }

  function closeComposer() {
    const box = document.getElementById('wf-composer');
    if (box) box.hidden = true;
  }

  function openDirective(target) {
    const box = document.getElementById('wf-directive');
    if (!box) return;
    const pick = target || {};
    const to = document.getElementById('wf-directive-to');
    const text = document.getElementById('wf-directive-text');
    box.dataset.agentId = pick.agentId || '';
    if (to) to.textContent = pick.name || 'everyone';
    if (text) { text.value = ''; text.focus(); }
    box.hidden = false;
    const composer = document.getElementById('wf-composer');
    if (composer) composer.hidden = true;
  }

  async function submitPush() {
    const title = (document.getElementById('wf-push-title') || {}).value || '';
    if (!title.trim()) return notify('Give the task a title first.');
    const payload = {
      action: 'push_task',
      template: (document.getElementById('wf-push-template') || {}).value || '',
      title: title.trim(),
      detail: (document.getElementById('wf-push-detail') || {}).value || '',
      agentId: (document.getElementById('wf-push-agent') || {}).value || '',
      priority: (document.getElementById('wf-push-priority') || {}).value || 'normal',
      directive: (document.getElementById('wf-push-directive') || {}).value || '',
      pinDirective: !!(document.getElementById('wf-push-pin') || {}).checked,
      actor: actorName(),
    };
    const result = await mutate(payload, 'Task pushed');
    if (result) {
      closeComposer();
      const titleInput = document.getElementById('wf-push-title');
      const detailInput = document.getElementById('wf-push-detail');
      const directiveInput = document.getElementById('wf-push-directive');
      if (titleInput) titleInput.value = '';
      if (detailInput) detailInput.value = '';
      if (directiveInput) directiveInput.value = '';
      if (result.task) select('task-' + result.task.id);
    }
  }

  async function submitDirective() {
    const box = document.getElementById('wf-directive');
    const text = (document.getElementById('wf-directive-text') || {}).value || '';
    if (!text.trim()) return notify('Write the directive first.');
    const result = await mutate({
      action: 'push_directive',
      message: text.trim(),
      agentId: (box && box.dataset.agentId) || '',
      pin: !!(document.getElementById('wf-directive-pin') || {}).checked,
      actor: actorName(),
    }, 'Directive sent');
    if (result) {
      const input = document.getElementById('wf-directive-text');
      if (input) input.value = '';
    }
  }

  // --------------------------------------------------------------- events
  function onCardPointerDown(event) {
    const pullButton = event.target.closest('[data-pull-task]');
    if (pullButton) {
      event.stopPropagation();
      pullTask(pullButton.dataset.pullTask);
      return;
    }
    const card = event.target.closest('.wf-card');
    if (!card) return;
    const id = card.dataset.nodeId;
    const box = layout(state.board || { nodes: [] }, state.positions).cards.find((c) => c.id === id);
    if (!box) return;
    state.drag = {
      id: id, moved: false, pointerId: event.pointerId,
      startX: event.clientX, startY: event.clientY, origX: box.x, origY: box.y,
    };
    card.classList.add('is-dragging');
    try { card.setPointerCapture(event.pointerId); } catch (_) { /* older browser */ }
  }

  function onCardPointerMove(event) {
    const drag = state.drag;
    if (!drag) return;
    const dx = (event.clientX - drag.startX) / state.scale;
    const dy = (event.clientY - drag.startY) / state.scale;
    if (!drag.moved && Math.abs(dx) + Math.abs(dy) < 4) return;
    drag.moved = true;
    state.positions.set(drag.id, { x: drag.origX + dx, y: drag.origY + dy });
    const card = document.querySelector('.wf-card[data-node-id="' + cssEscape(drag.id) + '"]');
    if (card) {
      card.style.left = (drag.origX + dx) + 'px';
      card.style.top = (drag.origY + dy) + 'px';
    }
  }

  function onCardPointerUp(event) {
    const drag = state.drag;
    if (!drag) return;
    state.drag = null;
    const card = document.querySelector('.wf-card[data-node-id="' + cssEscape(drag.id) + '"]');
    if (card) card.classList.remove('is-dragging');
    if (drag.moved) {
      savePositions();
      render();
    } else {
      select(drag.id);
    }
    if (drag.pointerId != null) {
      try { card && card.releasePointerCapture(drag.pointerId); } catch (_) { /* noop */ }
    }
    void event;
  }

  function cssEscape(value) {
    if (window.CSS && typeof window.CSS.escape === 'function') return window.CSS.escape(String(value));
    return String(value).replace(/["\\]/g, '\\$&');
  }

  function onCanvasPointerDown(event) {
    if (event.target.closest('.wf-card')) return;
    state.pan = {
      pointerId: event.pointerId, startX: event.clientX, startY: event.clientY,
      tx: state.tx, ty: state.ty, moved: false,
    };
    const canvas = document.getElementById('wf-canvas');
    if (canvas) {
      canvas.classList.add('panning');
      try { canvas.setPointerCapture(event.pointerId); } catch (_) { /* noop */ }
    }
  }

  function onCanvasPointerMove(event) {
    const pan = state.pan;
    if (!pan) return;
    const dx = event.clientX - pan.startX;
    const dy = event.clientY - pan.startY;
    if (!pan.moved && Math.abs(dx) + Math.abs(dy) < 3) return;
    pan.moved = true;
    state.tx = pan.tx + dx;
    state.ty = pan.ty + dy;
    applyTransform();
  }

  function onCanvasPointerUp() {
    if (!state.pan) return;
    const moved = state.pan.moved;
    state.pan = null;
    const canvas = document.getElementById('wf-canvas');
    if (canvas) canvas.classList.remove('panning');
    saveView();
    if (!moved) {
      // A click on the background clears the selection.
      if (state.selected) select(null);
    }
  }

  function onWheel(event) {
    const canvas = document.getElementById('wf-canvas');
    if (!canvas || !canvas.contains(event.target)) return;
    if (event.ctrlKey || event.metaKey) {
      event.preventDefault();
      zoom(event.deltaY < 0 ? 1.12 : 1 / 1.12);
      return;
    }
    event.preventDefault();
    state.tx -= event.deltaX;
    state.ty -= event.deltaY;
    applyTransform();
  }

  function zoom(factor) {
    const next = Math.min(2.2, Math.max(0.42, state.scale * factor));
    const canvas = document.getElementById('wf-canvas');
    if (canvas) {
      // Zoom around the middle of the viewport so the board stays in view.
      const cx = canvas.clientWidth / 2;
      const cy = canvas.clientHeight / 2;
      state.tx = cx - ((cx - state.tx) * next) / state.scale;
      state.ty = cy - ((cy - state.ty) * next) / state.scale;
    }
    state.scale = next;
    applyTransform();
    saveView();
  }

  function fit() {
    const canvas = document.getElementById('wf-canvas');
    if (!canvas || !state.board) return;
    const model = layout(state.board, state.positions);
    const sx = (canvas.clientWidth - 36) / Math.max(1, model.width);
    const sy = (canvas.clientHeight - 36) / Math.max(1, model.height);
    state.scale = Math.min(1.15, Math.max(0.35, Math.min(sx, sy)));
    state.tx = Math.max(10, (canvas.clientWidth - model.width * state.scale) / 2);
    state.ty = Math.max(10, (canvas.clientHeight - model.height * state.scale) / 2);
    applyTransform();
    saveView();
  }

  function savePositions() {
    try {
      const out = {};
      state.positions.forEach((pos, id) => { out[id] = { x: Math.round(pos.x), y: Math.round(pos.y) }; });
      localStorage.setItem(POS_KEY, JSON.stringify(out));
    } catch (_) { /* storage may be off */ }
  }

  function loadPositions() {
    try {
      const raw = JSON.parse(localStorage.getItem(POS_KEY) || '{}');
      Object.keys(raw || {}).forEach((id) => {
        const pos = raw[id];
        if (pos && isFinite(pos.x) && isFinite(pos.y)) state.positions.set(id, { x: pos.x, y: pos.y });
      });
    } catch (_) { /* ignore */ }
  }

  function saveView() {
    try {
      localStorage.setItem(VIEW_KEY, JSON.stringify({ scale: state.scale, tx: state.tx, ty: state.ty }));
    } catch (_) { /* ignore */ }
  }

  function loadView() {
    try {
      const view = JSON.parse(localStorage.getItem(VIEW_KEY) || '{}');
      if (isFinite(view.scale) && view.scale > 0) state.scale = view.scale;
      if (isFinite(view.tx)) state.tx = view.tx;
      if (isFinite(view.ty)) state.ty = view.ty;
    } catch (_) { /* ignore */ }
  }

  function onKeydown(event) {
    const tag = (event.target && event.target.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select') return;
    if (event.key === '+' || event.key === '=') { zoom(1.12); event.preventDefault(); }
    else if (event.key === '-' || event.key === '_') { zoom(1 / 1.12); event.preventDefault(); }
    else if (event.key === '0') { fit(); event.preventDefault(); }
    else if (event.key === 'f') { fit(); event.preventDefault(); }
    else if (event.key === 'Escape') { select(null); closeComposer(); }
    else if (event.key === 'Enter' || event.key === ' ') {
      const card = event.target.closest && event.target.closest('.wf-card');
      if (card) { select(card.dataset.nodeId); event.preventDefault(); }
    }
  }

  // ----------------------------------------------------------------- mount
  function mount() {
    if (state.mounted) return true;
    const canvas = document.getElementById('wf-canvas');
    if (!canvas) return false;
    state.mounted = true;
    loadPositions();
    loadView();

    canvas.addEventListener('pointerdown', onCardPointerDown);
    canvas.addEventListener('pointermove', onCardPointerMove);
    canvas.addEventListener('pointerup', onCardPointerUp);
    canvas.addEventListener('pointercancel', onCanvasPointerUp);
    canvas.addEventListener('pointerdown', onCanvasPointerDown);
    canvas.addEventListener('pointermove', onCanvasPointerMove);
    canvas.addEventListener('pointerup', onCanvasPointerUp);
    canvas.addEventListener('wheel', onWheel, { passive: false });
    canvas.addEventListener('keydown', onKeydown);
    window.addEventListener('resize', () => { if (state.active) applyTransform(); });

    const bind = (id, event, handler) => {
      const node = document.getElementById(id);
      if (node) node.addEventListener(event, handler);
    };
    bind('wf-zoom-in', 'click', () => zoom(1.12));
    bind('wf-zoom-out', 'click', () => zoom(1 / 1.12));
    bind('wf-fit', 'click', fit);
    bind('wf-relayout', 'click', () => {
      state.positions.clear();
      savePositions();
      render();
      fit();
      notify('Cards back on the automatic grid.');
    });
    bind('wf-brief', 'click', copyBrief);
    bind('wf-pause', 'click', togglePause);
    bind('wf-compose', 'click', () => openComposer(null));
    bind('wf-push-submit', 'click', submitPush);
    bind('wf-push-cancel', 'click', closeComposer);
    bind('wf-directive-send', 'click', submitDirective);
    bind('wf-tray-clear', 'click', () => { state.tray = []; renderTray(); });
    bind('wf-lane-filter', 'change', (event) => { state.lane = event.target.value; state.offset = 0; refresh(true); });
    let searchTimer = null;
    bind('wf-search', 'input', (event) => {
      state.query = String(event.target.value || '').slice(0, 200);
      state.offset = 0;
      render();
      window.clearTimeout(searchTimer);
      searchTimer = window.setTimeout(() => refresh(true), 220);
    });

    fillAgents(document.getElementById('wf-push-agent'), '');
    state.timer = window.setInterval(() => {
      if (state.active && !state.paused && !document.hidden) refresh();
    }, POLL_MS);
    return true;
  }

  function togglePause() {
    state.paused = !state.paused;
    const button = document.getElementById('wf-pause');
    if (button) {
      button.textContent = state.paused ? 'Resume' : 'Pause';
      button.setAttribute('aria-pressed', String(state.paused));
    }
    const pill = document.getElementById('wf-live-pill');
    if (pill) {
      pill.textContent = state.paused ? 'paused' : 'live';
      pill.classList.toggle('off', state.paused);
    }
    if (!state.paused) refresh();
    else render();
  }

  /** Called by dashboard.js showTab(): start/stop polling with the tab. */
  function activate(on) {
    const want = on !== false;
    if (want && !state.mounted && !mount()) return;
    state.active = want;
    if (want) {
      refresh();
      if (!state.board) setStatus('Loading the board…');
    }
  }

  const api = {
    VERSION: VERSION,
    state: state,
    esc: esc,
    ageLabel: ageLabel,
    minutesLabel: minutesLabel,
    initials: initials,
    laneOf: laneOf,
    layout: layout,
    mount: mount,
    activate: activate,
    refresh: refresh,
    render: render,
    select: select,
    openComposer: openComposer,
    openDirective: openDirective,
    pullTask: pullTask,
    copyBrief: copyBrief,
    mutate: mutate,
  };
  window.WorkflowCanvas = api;

  function boot() {
    if (document.getElementById('tab-workflow')) {
      // Mount lazily on first activation, but restore the view angle now.
      loadView();
    }
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
}());
