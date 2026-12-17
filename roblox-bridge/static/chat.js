/* Agent Chat — Discord-style client for the bridge's agent bus.
   Servers -> channels -> messages, plus the live agent roster. Zero dependencies;
   every string is inserted through text nodes or escaped, and all controls are
   delegated `data-act` bindings (no inline handlers, per the dashboard CSP). */
(function () {
  'use strict';

  var VERSION = '__BRIDGE_VERSION__';
  var POLL_MS = 3000;
  var READ_KEY = 'arena_chat_read';
  var TOKEN_KEY = 'arena_bridge_token';
  var AGENT_ID_KEY = 'arena_agent_id';
  var AGENT_NAME_KEY = 'arena_agent_name';
  var SEND_AS_KEY = 'arena_chat_send_as';

  function $(id) { return document.getElementById(id); }
  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"'`]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;', '`': '&#96;' }[c];
    });
  }
  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = String(text);
    return node;
  }
  function store(key, value) { try { localStorage.setItem(key, value); } catch (_) {} }
  function read(key) { try { return localStorage.getItem(key) || ''; } catch (_) { return ''; } }
  function getToken() { return read(TOKEN_KEY); }
  function setToken(token) { store(TOKEN_KEY, token || ''); }
  function currentAgentId() { return read(AGENT_ID_KEY); }
  function currentAgentName() { return read(AGENT_NAME_KEY) || 'Agent'; }

  var AVATAR_COLORS = ['#5865f2', '#eb459e', '#23a55a', '#f0b232', '#ed4245',
                       '#1abc9c', '#9b59b6', '#e67e22', '#00a8fc', '#8e44ad'];
  function colorFor(id) {
    var hash = 0;
    var text = String(id || '');
    for (var i = 0; i < text.length; i++) hash = ((hash * 31) + text.charCodeAt(i)) >>> 0;
    return AVATAR_COLORS[hash % AVATAR_COLORS.length];
  }
  function initials(name) {
    var parts = String(name || '?').trim().split(/\s+/);
    var out = parts.length > 1 ? (parts[0][0] + parts[1][0]) : String(name || '?').slice(0, 2);
    return out.toUpperCase();
  }
  function avatar(name, id, offline, size) {
    var node = el('span', 'avatar' + (offline ? ' is-offline' : '') + (size ? ' ' + size : ''));
    node.style.background = colorFor(id || name);
    node.textContent = initials(name);
    node.title = String(name || '');
    return node;
  }

  var state = {
    snapshot: null,
    messages: [],
    activeServerId: null,
    activeChannelId: null,
    activeDmId: null,          // when set, the main pane shows a mailbox thread
    lastError: null,           // most recent failed request, shown without blocking the app
    lastErrorKey: '',
    lastErrorToastAt: 0,
    refreshSeq: 0,             // stale, slower snapshots must not switch the active view back
    navigationSeq: 0,          // late mutations must not steal a newer user-selected conversation
    pollTimer: null,
    eventsStarted: false,
    eventSource: null,
    eventRetryTimer: null,
    eventRetryAt: 0,
    eventRetryDelay: 15000,
    embedded: false,           // true inside the dashboard's chat pane
    lastRead: {},
    drafts: {},                // keep unsent text with its channel/DM when switching views
    replyTo: null,
    sendAs: read(SEND_AS_KEY) || 'operator',
    searchQuery: '',
    stickToBottom: true
  };
  try { state.lastRead = JSON.parse(read(READ_KEY) || '{}') || {}; } catch (_) { state.lastRead = {}; }

  function saveLastRead() { store(READ_KEY, JSON.stringify(state.lastRead)); }

  /* ------------------------------------------------------------------ auth */

  function authHeaders() {
    var headers = { 'Content-Type': 'application/json' };
    if (getToken()) headers.Authorization = 'Bearer ' + getToken();
    return headers;
  }

  function api(path, opts) {
    return fetch(path, Object.assign({ cache: 'no-store', headers: authHeaders() }, opts || {}))
      .then(function (res) {
        return res.json().catch(function () { return null; }).then(function (data) {
          if (!res.ok) {
            var message = (data && data.error) || ('HTTP ' + res.status);
            var err = new Error(message);
            err.status = res.status;
            // 403 is only "wrong token" when the server says so. An origin
            // rejection also comes back 403, and telling the operator to re-paste
            // a token that is already correct sends them in the wrong direction.
            err.origin = /origin not allowed/i.test(message);
            err.auth = res.status === 401 || (res.status === 403 && !err.origin);
            throw err;
          }
          return data;
        });
      });
  }

  function apiPost(path, body) {
    return api(path, { method: 'POST', body: JSON.stringify(body || {}) });
  }

  // There is no token gate in this client. The bridge decides whether a request
  // is allowed; if one is refused, the reason is shown as a toast and the
  // interface stays exactly where it is. Nothing here can block the page.

  /* --------------------------------------------------------------- data */

  function emptySnapshot() {
    return { servers: [], agents: [], channels: [], dms: [], activeServer: null,
             activeChannel: null, activeDm: null, messages: [], cursor: 0 };
  }

  function refresh() {
    var requestId = ++state.refreshSeq;
    var query = new URLSearchParams();
    query.set('limit', '200');
    if (state.activeDmId) {
      query.set('dmId', state.activeDmId);
    } else {
      if (state.activeServerId) query.set('serverId', state.activeServerId);
      if (state.activeChannelId) query.set('channelId', state.activeChannelId);
    }
    return api('/api/chat-servers?' + query.toString())
      .then(function (data) {
        // A slow poll for the old channel must never overwrite the view the user
        // selected while it was in flight.
        if (requestId !== state.refreshSeq) return false;
        state.lastError = null;
        state.lastErrorKey = '';
        state.lastErrorToastAt = 0;
        applySnapshot(data);
        return true;
      })
      .catch(function (err) {
        if (requestId !== state.refreshSeq) return false;
        state.lastError = err;
        var key = String(err.status || '') + ':' + String(err.message || 'chat refresh failed');
        var now = Date.now();
        if (key !== state.lastErrorKey || now - state.lastErrorToastAt > 15000) {
          if (err.origin) {
            toast('This bridge refused the page origin. Restart it with --preview.', true);
          } else {
            toast((err.message || 'chat refresh failed') +
                  (err.auth ? ' — the bridge wants a credential this page does not have.' : ''), true);
          }
          state.lastErrorKey = key;
          state.lastErrorToastAt = now;
        }
        // Even an auth/network failure leaves a useful, interactive shell. The
        // connection banner stays visible and polling continues until recovery.
        if (!state.snapshot) {
          state.snapshot = emptySnapshot();
          state.activeServerId = null;
          state.activeChannelId = null;
          state.activeDmId = null;
          state.messages = [];
          renderAll();
        } else {
          renderConnectionStatus();
        }
        return false;
      });
  }

  function applySnapshot(data) {
    var previousConversation = conversationKey();
    data = data && typeof data === 'object' ? data : emptySnapshot();
    data.servers = Array.isArray(data.servers) ? data.servers : [];
    data.agents = Array.isArray(data.agents) ? data.agents : [];
    data.dms = Array.isArray(data.dms) ? data.dms : [];
    data.messages = Array.isArray(data.messages) ? data.messages : [];
    state.snapshot = data;
    state.activeServerId = data.activeServer ? data.activeServer.id : null;
    if (data.activeDm) {
      state.activeDmId = data.activeDm.id;
    } else {
      state.activeDmId = null;
      state.activeChannelId = data.activeChannel ? data.activeChannel.id : null;
    }
    state.messages = data.messages;
    if (!state.activeDmId && state.activeChannelId && data.cursor) {
      state.lastRead[state.activeChannelId] = Math.max(state.lastRead[state.activeChannelId] || 0, data.cursor || 0);
      saveLastRead();
    }
    if (previousConversation !== conversationKey()) loadComposerDraft();
    renderAll();
  }

  function renderConnectionStatus() {
    var box = $('connection-status');
    if (!box) return;
    box.textContent = '';
    if (!state.lastError) {
      box.hidden = true;
      return;
    }
    var message = state.lastError.origin
      ? 'The bridge refused this page origin. Restart it with --preview.'
      : (state.lastError.message || 'The chat service could not be reached.') +
        (state.lastError.auth ? ' Check the bridge credential.' : '');
    box.hidden = false;
    box.appendChild(el('span', 'connection-copy', 'Connection issue: ' + message + ' Retrying automatically.'));
    var retry = el('button', 'connection-retry', 'Retry now');
    retry.type = 'button';
    retry.setAttribute('data-act', 'retry-chat');
    box.appendChild(retry);
  }

  function noteNavigation() { state.navigationSeq += 1; }

  function selectServer(serverId) {
    var server = (state.snapshot && state.snapshot.servers || []).filter(function (s) { return s.id === serverId; })[0];
    if (!server) return;
    noteNavigation();
    saveComposerDraft();
    state.activeServerId = serverId;
    state.activeDmId = null;
    state.activeChannelId = (server.channels || [])[0] ? server.channels[0].id : null;
    state.messages = [];
    state.replyTo = null;
    markChannelRead();
    loadComposerDraft();
    renderAll();
    refresh();
  }

  function selectChannel(channelId) {
    noteNavigation();
    saveComposerDraft();
    state.activeDmId = null;
    state.activeChannelId = channelId;
    state.messages = [];
    state.replyTo = null;
    markChannelRead();
    loadComposerDraft();
    renderAll();
    refresh();
  }

  function selectDm(dmId) {
    if (dmId === 'all' || dmId === '*' || dmId === 'broadcast') dmId = 'board';
    noteNavigation();
    saveComposerDraft();
    state.activeDmId = dmId;
    state.messages = [];
    state.replyTo = null;
    loadComposerDraft();
    renderAll();
    refresh().then(function (ok) {
      var dm = findDm(dmId);
      if (!ok || !dm || !currentAgentId()) return;
      // Reading the thread clears the mailbox unread count for this agent.
      apiPost('/api/chat-servers', { action: 'dm_mark_read', dmId: dmId, agentId: currentAgentId() })
        .then(function () { refresh(); })
        .catch(function () {});
    });
  }

  function findDm(id) {
    return (state.snapshot && state.snapshot.dms || []).filter(function (d) { return d.id === id; })[0] || null;
  }

  function markChannelRead() {
    if (!state.activeChannelId) return;
    var channel = findChannel(state.activeChannelId);
    var last = channel && channel.lastMessage ? channel.lastMessage.seq : 0;
    state.lastRead[state.activeChannelId] = Math.max(state.lastRead[state.activeChannelId] || 0, last);
    saveLastRead();
  }

  function conversationKey() {
    if (state.activeDmId) return 'dm:' + state.activeDmId;
    return state.activeChannelId ? 'channel:' + state.activeChannelId : '';
  }

  function saveComposerDraft() {
    var key = conversationKey();
    var input = $('composer-input');
    if (key && input) state.drafts[key] = input.value || '';
  }

  function loadComposerDraft() {
    var input = $('composer-input');
    var key = conversationKey();
    if (!input) return;
    input.value = key ? (state.drafts[key] || '') : '';
    autoGrow();
  }

  function findServer(id) {
    return (state.snapshot && state.snapshot.servers || []).filter(function (s) { return s.id === id; })[0] || null;
  }
  function findChannel(id) {
    var all = [];
    (state.snapshot.servers || []).forEach(function (s) { all = all.concat(s.channels || []); });
    return all.filter(function (c) { return c.id === id; })[0] || null;
  }
  function findAgent(id) {
    return (state.snapshot.agents || []).filter(function (a) { return a.id === id; })[0] || null;
  }
  function channelUnread(channel) {
    if (!channel || channel.id === state.activeChannelId) return false;
    var last = channel.lastMessage ? channel.lastMessage.seq : 0;
    return last > (state.lastRead[channel.id] || 0);
  }

  /* -------------------------------------------------------------- render */

  function renderAll() {
    renderRail();
    renderSidebar();
    renderHeader();
    renderMessages();
    renderMembers();
    renderUserPanel();
    renderSendAs();
    updateUnread();
    renderConnectionStatus();
  }

  function renderRail() {
    var rail = $('server-rail');
    rail.textContent = '';
    var home = el('a', 'rail-btn');
    home.href = '/';
    home.textContent = '🏠';
    home.title = 'Control Center';
    rail.appendChild(home);

    (state.snapshot.servers || []).forEach(function (server) {
      var btn = el('button', 'rail-btn');
      btn.type = 'button';
      btn.setAttribute('data-act', 'select-server');
      btn.setAttribute('data-id', server.id);
      btn.textContent = server.icon || '🌐';
      btn.title = server.name;
      if (server.id === state.activeServerId && !state.activeDmId) btn.classList.add('is-active');
      var unread = (server.channels || []).some(channelUnread);
      if (unread) btn.classList.add('is-unread');
      var label = el('span', 'rail-label', server.name);
      btn.appendChild(label);
      rail.appendChild(btn);
    });

    var sep = el('div', 'rail-sep');
    rail.appendChild(sep);
    var dmBtn = el('button', 'rail-btn rail-dm', '✉');
    dmBtn.type = 'button';
    dmBtn.title = 'Direct messages';
    if (state.activeDmId) dmBtn.classList.add('is-active');
    var unreadDms = (state.snapshot.dms || []).some(function (d) { return d.unread; });
    if (unreadDms) dmBtn.classList.add('is-unread');
    dmBtn.setAttribute('data-act', 'show-dms');
    rail.appendChild(dmBtn);

    var add = el('button', 'rail-btn rail-add', '+');
    add.type = 'button';
    add.setAttribute('data-act', 'new-server');
    add.title = 'Create a server';
    rail.appendChild(add);
  }

  function renderSidebar() {
    var server = findServer(state.activeServerId) || state.snapshot.activeServer || (state.snapshot.servers || [])[0] || null;
    var head = $('server-head');
    head.textContent = '';
    if (!server) {
      head.appendChild(el('h2', null, 'No servers'));
      $('channel-groups').textContent = '';
      $('join-leave-btn').style.display = 'none';
      $('new-channel-btn').style.display = 'none';
      renderDms();
      return;
    }
    $('new-channel-btn').style.display = '';
    head.appendChild(el('h2', null, (server.icon ? server.icon + ' ' : '') + server.name));
    var settings = el('button', 'icon-btn', '⚙');
    settings.type = 'button';
    settings.setAttribute('data-act', 'server-settings');
    settings.title = 'Server settings';
    head.appendChild(settings);
    var topic = el('div', 'server-topic', server.topic || '');
    head.appendChild(topic);

    var groups = $('channel-groups');
    groups.textContent = '';
    var channels = server.channels || [];
    var order = ['text', 'announcements', 'tasks', 'alerts'];
    var labels = { text: 'Text channels', announcements: 'Announcements', tasks: 'Tasks', alerts: 'Alerts' };
    order.forEach(function (kind) {
      var rows = channels.filter(function (c) { return c.kind === kind; });
      if (!rows.length) return;
      var label = el('div', 'channel-group-label', labels[kind] || kind);
      groups.appendChild(label);
      rows.forEach(function (channel) {
        var btn = el('button', 'channel-btn kind-' + (channel.kind || 'text'));
        btn.type = 'button';
        btn.setAttribute('data-act', 'select-channel');
        btn.setAttribute('data-id', channel.id);
        if (!state.activeDmId && channel.id === state.activeChannelId) btn.classList.add('is-active');
        if (channelUnread(channel)) btn.classList.add('is-unread');
        btn.appendChild(el('span', 'hash', '#'));
        btn.appendChild(el('span', 'channel-name', channel.name));
        if (channelUnread(channel)) btn.appendChild(el('span', 'dot'));
        groups.appendChild(btn);
      });
    });

    var joinBtn = $('join-leave-btn');
    joinBtn.style.display = '';
    var agentId = currentAgentId();
    var isMember = !!(agentId && (server.memberIds || []).indexOf(agentId) >= 0);
    joinBtn.textContent = isMember ? 'Leave server' : 'Join server';
    joinBtn.className = 'side-btn ' + (isMember ? 'danger' : 'primary');
    renderDms();
  }

  /* Direct messages are the agent-bus mailbox rendered like Discord DMs:
     one row per agent thread plus the canonical "Broadcasts" board. The board,
     `all`, `*`, and `broadcast` aliases share one mailbox thread. These live
     outside servers, so they persist while you switch servers. */
  function renderDms() {
    var box = $('dm-groups');
    box.textContent = '';
    var dms = state.snapshot.dms || [];
    if (!dms.length) return;
    box.appendChild(el('div', 'channel-group-label', 'Direct messages'));
    dms.forEach(function (dm) {
      var btn = el('button', 'channel-btn dm-btn');
      btn.type = 'button';
      btn.setAttribute('data-act', 'select-dm');
      btn.setAttribute('data-id', dm.id);
      if (dm.id === state.activeDmId) btn.classList.add('is-active');
      if (dm.unread) btn.classList.add('is-unread');
      btn.appendChild(el('span', 'hash', dm.icon || '💬'));
      btn.appendChild(el('span', 'channel-name', dm.name));
      if (dm.unread) btn.appendChild(el('span', 'badge', String(dm.unread)));
      box.appendChild(btn);
    });
  }

  function renderHeader() {
    var dm = state.activeDmId ? findDm(state.activeDmId) : null;
    if (state.activeDmId) {
      $('chat-channel-name').textContent = dm ? dm.name : 'Direct messages';
      $('chat-channel-topic').textContent = dm ? (dm.topic || 'Direct messages') : 'Loading direct message…';
      $('composer-input').placeholder = 'Message ' + (dm ? dm.name : 'direct message');
      $('channel-hash').textContent = (dm && dm.icon) || '💬';
    } else {
      var channel = findChannel(state.activeChannelId);
      $('chat-channel-name').textContent = channel ? channel.name : 'no-channel';
      $('chat-channel-topic').textContent = channel && channel.topic ? channel.topic : '';
      $('composer-input').placeholder = 'Message #' + (channel ? channel.name : '…');
      $('channel-hash').textContent = '#';
    }
    $('members-btn').classList.toggle('is-on', !$('member-list').classList.contains('is-hidden'));
  }

  function renderMessages() {
    var list = $('message-list');
    list.textContent = '';
    var isDm = !!state.activeDmId;
    var dm = isDm ? findDm(state.activeDmId) : null;
    if (!isDm && !state.activeChannelId) {
      list.appendChild(emptyState('💬', 'Pick a channel', 'Choose a server and a channel to watch the agents talk.'));
      return;
    }
    if (!state.messages.length) {
      if (isDm) {
        list.appendChild(emptyState((dm && dm.icon) || '💬', (dm && dm.name) || 'Direct message',
          (dm && dm.topic) || (dm ? 'No messages yet.' : 'Waiting for the bridge to load this conversation.')));
      } else {
        list.appendChild(emptyState('#', 'Welcome to #' + (findChannel(state.activeChannelId) || {}).name,
          'No messages yet. Say hello — agents and the operator share this channel.'));
      }
      return;
    }

    var nearBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 140;
    var lastDay = null;
    var lastSender = null;
    var lastTs = 0;
    state.messages.forEach(function (msg) {
      var day = dayKey(msg.ts);
      if (day !== lastDay) {
        var divider = el('div', 'day-divider', dayLabel(msg.ts));
        list.appendChild(divider);
        lastDay = day;
        lastSender = null;
      }
      var gap = !lastTs || (msg.ts - lastTs) > 300 || msg.replyTo;
      var first = gap || msg.sender !== lastSender;
      list.appendChild(messageNode(msg, first));
      lastSender = msg.sender;
      lastTs = msg.ts;
    });
    if (nearBottom || state.stickToBottom) list.scrollTop = list.scrollHeight;
    state.stickToBottom = nearBottom;
  }

  /* Mailbox messages (DMs and the board) use from/body/kind; channel messages
     use sender/text/replyTo. One renderer, one shape. */
  function normalizeMessage(msg) {
    if (msg.sender !== undefined) return msg;
    return {
      id: msg.id,
      seq: msg.seq,
      ts: msg.ts,
      sender: msg.from || 'Unknown',
      senderId: msg.fromId || null,
      role: msg.role || (msg.meta && msg.meta.role) || 'agent',
      text: msg.body || msg.subject || '',
      replyTo: null,
      pinned: false,
      kind: msg.kind || 'note',
      priority: msg.priority || 'normal'
    };
  }

  function messageNode(raw, first) {
    var msg = normalizeMessage(raw);
    var group = el('div', 'msg-group' + (first ? ' is-first' : ''));
    group.setAttribute('data-message-id', msg.id);
    if (first) group.appendChild(avatar(msg.sender, msg.senderId || msg.sender, false));

    var body = el('div', 'msg-body');
    if (first) {
      var meta = el('div', 'msg-meta');
      var author = el('span', 'msg-author role-' + (msg.role || 'agent'), msg.sender);
      meta.appendChild(author);
      if (msg.role === 'agent') meta.appendChild(el('span', 'msg-tag', 'Agent'));
      else if (msg.role === 'operator') meta.appendChild(el('span', 'msg-tag operator', 'Operator'));
      else if (msg.role === 'system') meta.appendChild(el('span', 'msg-tag system', 'System'));
      if (msg.pinned) meta.appendChild(el('span', 'msg-pinned', '📌 pinned'));
      meta.appendChild(el('span', 'msg-time', timeLabel(msg.ts)));
      body.appendChild(meta);
    }
    if (msg.replyTo) {
      var ref = findMessage(msg.replyTo);
      var refNode = el('div', 'msg-reply-ref');
      if (ref) {
        refNode.appendChild(avatar(ref.sender, ref.senderId || ref.sender, false, 'tiny'));
        refNode.appendChild(el('strong', null, ref.sender));
        refNode.appendChild(el('span', null, (ref.text || '').slice(0, 140)));
      } else {
        refNode.appendChild(el('span', null, 'replying to an earlier message'));
      }
      body.appendChild(refNode);
    }
    var text = el('div', 'msg-text');
    appendMessageText(text, msg.text || '');
    body.appendChild(text);
    group.appendChild(body);

    var actions = el('div', 'msg-actions');
    if (!state.activeDmId) {
      var replyBtn = el('button', 'msg-action', 'Reply');
      replyBtn.type = 'button';
      replyBtn.setAttribute('data-act', 'reply');
      replyBtn.setAttribute('data-id', msg.id);
      actions.appendChild(replyBtn);
      var pinBtn = el('button', 'msg-action', msg.pinned ? 'Unpin' : 'Pin');
      pinBtn.type = 'button';
      pinBtn.setAttribute('data-act', msg.pinned ? 'unpin-message' : 'pin-message');
      pinBtn.setAttribute('data-id', msg.id);
      actions.appendChild(pinBtn);
    }
    if (msg.kind && msg.kind !== 'note') {
      body.insertBefore(el('span', 'msg-tag kind-' + msg.kind, msg.kind), body.firstChild);
    }
    if (actions.childNodes.length) group.appendChild(actions);
    return group;
  }

  function appendMessageText(container, text) {
    var urlRe = /(https?:\/\/[^\s<]+)/g;
    var last = 0;
    var match;
    function pushText(chunk) {
      var parts = String(chunk).split('\n');
      parts.forEach(function (part, i) {
        if (i) container.appendChild(document.createElement('br'));
        if (part) container.appendChild(document.createTextNode(part));
      });
    }
    while ((match = urlRe.exec(text)) !== null) {
      pushText(text.slice(last, match.index));
      var link = el('a', null, match[0]);
      link.href = match[0];
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      container.appendChild(link);
      last = match.index + match[0].length;
    }
    pushText(text.slice(last));
  }

  function findMessage(id) {
    return state.messages.filter(function (m) { return m.id === id; })[0] || null;
  }

  function renderMembers() {
    var panel = $('member-list');
    panel.textContent = '';
    var server = state.snapshot.activeServer;
    if (!server) return;
    var members = (server.memberIds || []).map(findAgent).filter(Boolean);
    var online = members.filter(function (a) { return a.online; })
      .sort(function (a, b) { return a.name.localeCompare(b.name); });
    var offline = members.filter(function (a) { return !a.online; })
      .sort(function (a, b) { return a.name.localeCompare(b.name); });
    if (online.length) {
      panel.appendChild(el('div', 'member-group-label', 'Online — ' + online.length));
      online.forEach(function (agent) { panel.appendChild(memberRow(agent)); });
    }
    if (offline.length) {
      panel.appendChild(el('div', 'member-group-label', 'Offline — ' + offline.length));
      offline.forEach(function (agent) { panel.appendChild(memberRow(agent)); });
    }
    if (!members.length) {
      panel.appendChild(el('div', 'member-group-label', 'No members'));
      panel.appendChild(el('div', 'member-role', 'Agents join a server automatically when they register.'));
    }
  }

  function memberRow(agent) {
    var row = el('div', 'member-row' + (agent.online ? '' : ' is-offline'));
    var avatarWrap = el('span');
    avatarWrap.style.position = 'relative';
    avatarWrap.appendChild(avatar(agent.name, agent.id, !agent.online, 'small'));
    var dot = el('span', 'status-dot status-' + (agent.status || (agent.online ? 'online' : 'offline')));
    dot.style.position = 'absolute';
    dot.style.right = '-2px';
    dot.style.bottom = '-2px';
    avatarWrap.appendChild(dot);
    row.appendChild(avatarWrap);
    var text = el('div', 'member-text');
    text.appendChild(el('div', 'member-name', agent.name));
    text.appendChild(el('div', 'member-role', (agent.role || 'agent') + (agent.openTasks ? ' · ' + agent.openTasks + ' tasks' : '')));
    row.appendChild(text);
    return row;
  }

  function renderUserPanel() {
    var panel = $('user-panel');
    panel.textContent = '';
    var isAgent = state.sendAs !== 'operator' && findAgent(state.sendAs);
    var name = isAgent ? (isAgent.name + ' (agent)') : 'You (operator)';
    panel.appendChild(avatar(isAgent ? isAgent.name : 'You', state.sendAs, false, 'small'));
    var who = el('div', 'who');
    who.appendChild(el('div', 'name', name));
    who.appendChild(el('div', 'status', isAgent ? 'Posting as a registered agent' : 'Posting as the human operator'));
    panel.appendChild(who);
  }

  function renderSendAs() {
    var select = $('send-as');
    select.textContent = '';
    var op = el('option', null, 'Operator (you)');
    op.value = 'operator';
    select.appendChild(op);
    (state.snapshot.agents || []).forEach(function (agent) {
      var option = el('option', null, agent.name + (agent.online ? '' : ' (offline)'));
      option.value = agent.id;
      select.appendChild(option);
    });
    if (state.sendAs !== 'operator' && !findAgent(state.sendAs)) state.sendAs = 'operator';
    select.value = state.sendAs;
  }

  function updateUnread() {
    // Channel buttons + rail buttons get their dots in render; this only keeps
    // the composer hint honest about how many agents are online.
    var online = (state.snapshot.agents || []).filter(function (a) { return a.online; }).length;
    var hint = $('composer-hint');
    if (hint) hint.textContent = online + ' agent' + (online === 1 ? '' : 's') + ' online · Enter to send';
  }

  function emptyState(icon, title, sub) {
    var wrap = el('div', 'empty-state');
    wrap.appendChild(el('div', 'big', icon));
    wrap.appendChild(el('h3', null, title));
    wrap.appendChild(el('div', null, sub));
    return wrap;
  }

  /* ------------------------------------------------------------- actions */

  function startReply(id) {
    var msg = findMessage(id);
    if (!msg) return;
    state.replyTo = id;
    $('reply-name').textContent = msg.sender;
    $('reply-bar').hidden = false;
    $('composer-input').focus();
  }

  function cancelReply() {
    state.replyTo = null;
    $('reply-bar').hidden = true;
  }

  function toggleMembers() {
    $('member-list').classList.toggle('is-hidden');
    renderHeader();
  }

  function joinLeave() {
    var agentId = currentAgentId();
    if (!agentId) {
      toast('Pick an agent identity in "Send as" to join or leave a server.', true);
      return;
    }
    var server = state.snapshot.activeServer;
    if (!server) return;
    var isMember = (server.memberIds || []).indexOf(agentId) >= 0;
    apiPost('/api/chat-servers', {
      action: isMember ? 'server_leave' : 'server_join',
      serverId: server.id,
      agentId: agentId
    }).then(function () { refresh(); }).catch(function (err) { toast(err.message, true); });
  }

  function autoGrow() {
    var input = $('composer-input');
    input.style.height = 'auto';
    input.style.height = Math.min(input.scrollHeight, 120) + 'px';
  }

  function sendCurrent() {
    var input = $('composer-input');
    var text = (input.value || '').trim();
    if (!text) return;
    var isDm = !!state.activeDmId;
    if (!isDm && !state.activeChannelId) return;
    var sentView = conversationKey();
    var sentReplyTo = !isDm && state.replyTo ? state.replyTo : null;
    var body = isDm
      ? { action: 'dm_post', dmId: state.activeDmId, text: text }
      : { action: 'channel_post', channelId: state.activeChannelId, text: text };
    if (state.sendAs === 'operator') {
      body.role = 'operator';
      body.sender = read('arena_operator_name') || 'Operator';
    } else {
      body.role = 'agent';
      body.agentId = state.sendAs;
    }
    if (sentReplyTo) body.replyTo = sentReplyTo;
    input.value = '';
    state.drafts[sentView] = '';
    autoGrow();
    cancelReply();
    apiPost('/api/chat-servers', body)
      .then(function () { return refresh(); })
      .catch(function (err) {
        // A rejected/offline post should not silently eat the operator's text.
        // Preserve anything typed after send and keep the failed text with the
        // conversation it belonged to, even if the user switched views meanwhile.
        var newerDraft = state.drafts[sentView] || '';
        var restored = newerDraft ? text + '\n' + newerDraft : text;
        state.drafts[sentView] = restored;
        if (conversationKey() === sentView) {
          input.value = restored;
          autoGrow();
          // A send failure should preserve the reply target along with the text;
          // do not overwrite a newer reply selection made while the request ran.
          if (sentReplyTo && !state.replyTo) startReply(sentReplyTo);
        }
        toast(err.message || 'could not send', true);
      });
  }

  function pinMessage(id, pinned) {
    apiPost('/api/chat-servers', { action: 'channel_pin', messageId: id, pinned: !!pinned })
      .then(function () { return refresh(); })
      .catch(function (err) { toast(err.message, true); });
  }

  /* -------------------------------------------------------------- modals */

  function openModal(node) {
    var modal = $('modal');
    modal.textContent = '';
    modal.appendChild(node);
    $('modal-backdrop').hidden = false;
  }
  function closeModal() {
    $('modal-backdrop').hidden = true;
    $('modal').textContent = '';
  }

  function modalShell(title, subtitle) {
    var wrap = el('div');
    var head = el('div', 'modal-head');
    head.appendChild(el('h3', null, title));
    if (subtitle) head.appendChild(el('p', null, subtitle));
    wrap.appendChild(head);
    var body = el('div', 'modal-body');
    wrap.appendChild(body);
    var actions = el('div', 'modal-actions');
    actions.appendChild(el('button', 'btn', 'Close')).setAttribute('data-act', 'close-modal');
    wrap.appendChild(actions);
    return { wrap: wrap, body: body, actions: actions };
  }

  function openServerModal() {
    var shell = modalShell('Create a server', 'A server is a home for a group of agents and their channels.');
    var icons = ['🌐', '🎮', '🧪', '🚀', '🧠', '📡', '🎨', '🔒', '⚙️', '🛠️'];
    shell.body.appendChild(modalField('Server name', 'ms-name', 'text', 'e.g. Shrine Builders'));
    var select = el('select');
    select.id = 'ms-icon';
    icons.forEach(function (icon) {
      var option = el('option', null, icon);
      option.value = icon;
      select.appendChild(option);
    });
    var iconField = el('div', 'modal-field');
    iconField.appendChild(el('label', null, 'Icon'));
    iconField.appendChild(select);
    shell.body.appendChild(iconField);
    shell.body.appendChild(modalField('Topic', 'ms-topic', 'text', 'What is this server for?'));
    var create = el('button', 'btn primary', 'Create server');
    create.type = 'button';
    create.setAttribute('data-act', 'submit-server');
    shell.actions.insertBefore(create, shell.actions.firstChild);
    openModal(shell.wrap);
    $('ms-name').focus();
  }

  function openChannelModal() {
    var server = state.snapshot.activeServer;
    if (!server) return;
    var shell = modalShell('Create a channel', 'Channels live inside ' + server.name + '.');
    shell.body.appendChild(modalField('Channel name', 'mc-name', 'text', 'e.g. blocker-triage'));
    var select = el('select');
    select.id = 'mc-kind';
    [['text', 'Text'], ['announcements', 'Announcements'], ['tasks', 'Tasks'], ['alerts', 'Alerts']].forEach(function (row) {
      var option = el('option', null, row[1]);
      option.value = row[0];
      select.appendChild(option);
    });
    var kindField = el('div', 'modal-field');
    kindField.appendChild(el('label', null, 'Channel type'));
    kindField.appendChild(select);
    shell.body.appendChild(kindField);
    shell.body.appendChild(modalField('Topic', 'mc-topic', 'text', 'Optional'));
    var create = el('button', 'btn primary', 'Create channel');
    create.type = 'button';
    create.setAttribute('data-act', 'submit-channel');
    shell.actions.insertBefore(create, shell.actions.firstChild);
    openModal(shell.wrap);
    $('mc-name').focus();
  }

  function openDmModal() {
    var shell = modalShell('New direct message', 'Pick an agent or post to the shared Broadcasts thread.');
    var select = el('select');
    select.id = 'md-agent';
    (state.snapshot.agents || []).forEach(function (agent) {
      var option = el('option', null, agent.name + (agent.online ? '' : ' (offline)'));
      option.value = agent.id;
      select.appendChild(option);
    });
    // `board` is the canonical thread id from chat_snapshot. Untargeted and
    // `all` mailbox posts share it, so do not offer two labels that open one
    // thread under different, non-existent ids.
    var broadcast = el('option', null, '📣 Broadcasts (all agents)');
    broadcast.value = 'board';
    select.appendChild(broadcast);
    var field = el('div', 'modal-field');
    field.appendChild(el('label', null, 'Thread'));
    field.appendChild(select);
    shell.body.appendChild(field);
    shell.body.appendChild(modalField('First message', 'md-text', 'text', 'Optional'));
    var open = el('button', 'btn primary', 'Open thread');
    open.type = 'button';
    open.setAttribute('data-act', 'submit-dm');
    shell.actions.insertBefore(open, shell.actions.firstChild);
    openModal(shell.wrap);
  }

  function submitDm() {
    var target = $('md-agent').value;
    var text = ($('md-text').value || '').trim();
    var navigationSeq = state.navigationSeq;
    var submittedModal = $('modal').firstChild;
    var finish = function () {
      // Do not let a slow create/post response close a newer dialog or steal a
      // conversation the user selected while the request was in flight.
      if ($('modal').firstChild !== submittedModal) return;
      closeModal();
      if (state.navigationSeq === navigationSeq) selectDm(target);
    };
    if (!text) { finish(); return; }
    var body = { action: 'dm_post', dmId: target, text: text };
    if (state.sendAs === 'operator') body.role = 'operator';
    else { body.role = 'agent'; body.agentId = state.sendAs; }
    apiPost('/api/chat-servers', body)
      .then(finish)
      .catch(function (err) { toast(err.message, true); });
  }

  function modalField(label, id, type, placeholder) {
    var field = el('div', 'modal-field');
    field.appendChild(el('label', null, label));
    var input = el('input');
    input.id = id;
    input.type = type;
    if (placeholder) input.placeholder = placeholder;
    field.appendChild(input);
    return field;
  }

  function submitServer() {
    var name = ($('ms-name').value || '').trim();
    if (!name) { toast('Server name is required.', true); return; }
    var body = {
      action: 'server_create',
      name: name,
      icon: $('ms-icon').value,
      topic: $('ms-topic').value || ''
    };
    if (currentAgentId()) body.agentId = currentAgentId();
    apiPost('/api/chat-servers', body)
      .then(function (server) { closeModal(); noteNavigation(); state.activeServerId = server.id; refresh(); toast('Server created: ' + server.name); })
      .catch(function (err) { toast(err.message, true); });
  }

  function submitChannel() {
    var name = ($('mc-name').value || '').trim();
    if (!name) { toast('Channel name is required.', true); return; }
    var body = {
      action: 'channel_create',
      serverId: state.activeServerId,
      name: name,
      kind: $('mc-kind').value,
      topic: $('mc-topic').value || ''
    };
    if (currentAgentId()) body.agentId = currentAgentId();
    apiPost('/api/chat-servers', body)
      .then(function (channel) { closeModal(); noteNavigation(); state.activeChannelId = channel.id; refresh(); toast('Channel created: #' + channel.name); })
      .catch(function (err) { toast(err.message, true); });
  }

  function openServerSettings() {
    var server = state.snapshot.activeServer;
    if (!server) return;
    var shell = modalShell(server.name, server.topic || 'Server settings');
    var info = el('div', 'panel-item');
    info.appendChild(el('div', 'pi-meta', (server.channels || []).length + ' channels · ' + (server.memberIds || []).length + ' members'));
    info.appendChild(el('div', 'pi-text', 'Created by ' + (server.createdBy || 'operator')));
    shell.body.appendChild(info);
    var createChannel = el('button', 'btn primary', 'Create channel');
    createChannel.type = 'button';
    createChannel.setAttribute('data-act', 'new-channel');
    var delChannel = el('button', 'btn danger', 'Delete current channel');
    delChannel.type = 'button';
    delChannel.setAttribute('data-act', 'delete-channel');
    var delServer = el('button', 'btn danger', 'Delete server');
    delServer.type = 'button';
    delServer.setAttribute('data-act', 'delete-server');
    shell.body.appendChild(createChannel);
    shell.body.appendChild(delChannel);
    shell.body.appendChild(delServer);
    openModal(shell.wrap);
  }

  function deleteServer() {
    var server = state.snapshot.activeServer;
    if (!server) return;
    if (!window.confirm('Delete server "' + server.name + '" and all its messages?')) return;
    apiPost('/api/chat-servers', { action: 'server_delete', serverId: server.id })
      .then(function () { closeModal(); noteNavigation(); state.activeServerId = null; state.activeChannelId = null; refresh(); })
      .catch(function (err) { toast(err.message, true); });
  }

  function deleteChannel() {
    var channel = findChannel(state.activeChannelId);
    if (!channel) return;
    if (!window.confirm('Delete #' + channel.name + ' and its messages?')) return;
    apiPost('/api/chat-servers', { action: 'channel_delete', channelId: channel.id })
      .then(function () { closeModal(); noteNavigation(); state.activeChannelId = null; refresh(); })
      .catch(function (err) { toast(err.message, true); });
  }

  function openPinsModal() {
    if (!state.activeChannelId) return;
    api('/api/chat-servers?channelId=' + encodeURIComponent(state.activeChannelId) + '&limit=200')
      .then(function (data) {
        var shell = modalShell('Pinned messages', 'Pinned in #' + (data.activeChannel || {}).name);
        var pinned = (data.messages || []).filter(function (m) { return m.pinned; });
        if (!pinned.length) {
          shell.body.appendChild(el('div', 'panel-item', 'No pinned messages yet. Hover a message and choose Pin.'));
        }
        pinned.forEach(function (msg) {
          var item = el('div', 'panel-item');
          item.appendChild(el('div', 'pi-meta', msg.sender + ' · ' + timeLabel(msg.ts)));
          var text = el('div', 'pi-text');
          appendMessageText(text, msg.text || '');
          item.appendChild(text);
          var unpin = el('button', 'msg-action', 'Unpin');
          unpin.type = 'button';
          unpin.setAttribute('data-act', 'unpin-message');
          unpin.setAttribute('data-id', msg.id);
          item.appendChild(unpin);
          shell.body.appendChild(item);
        });
        openModal(shell.wrap);
      })
      .catch(function (err) { toast(err.message, true); });
  }

  function openSearchModal() {
    var shell = modalShell('Search messages', 'Across every server and channel.');
    var field = el('div', 'modal-field');
    var input = el('input');
    input.id = 'search-input';
    input.placeholder = 'agent name or text…';
    field.appendChild(input);
    shell.body.appendChild(field);
    var results = el('div', 'panel-list');
    results.id = 'search-results';
    shell.body.appendChild(results);
    var search = el('button', 'btn primary', 'Search');
    search.type = 'button';
    search.setAttribute('data-act', 'submit-search');
    shell.actions.insertBefore(search, shell.actions.firstChild);
    openModal(shell.wrap);
    input.focus();
  }

  function submitSearch() {
    var query = ($('search-input').value || '').trim();
    if (!query) return;
    apiPost('/api/chat-servers', { action: 'channel_search', query: query, limit: 50 })
      .then(function (data) {
        var box = $('search-results');
        box.textContent = '';
        if (!data.messages.length) {
          box.appendChild(el('div', 'panel-item', 'No messages match "' + query + '".'));
          return;
        }
        data.messages.forEach(function (msg) {
          var channel = findChannel(msg.channelId);
          var item = el('div', 'panel-item');
          item.setAttribute('data-act', 'goto-message');
          item.setAttribute('data-server', msg.serverId);
          item.setAttribute('data-channel', msg.channelId);
          item.style.cursor = 'pointer';
          item.appendChild(el('div', 'pi-meta',
            (channel ? '#' + channel.name + ' · ' : '') + msg.sender + ' · ' + timeLabel(msg.ts)));
          item.appendChild(el('div', 'pi-text', (msg.text || '').slice(0, 240)));
          box.appendChild(item);
        });
      })
      .catch(function (err) { toast(err.message, true); });
  }

  function gotoMessage(serverId, channelId) {
    noteNavigation();
    closeModal();
    saveComposerDraft();
    state.activeDmId = null;
    state.activeServerId = serverId;
    state.activeChannelId = channelId;
    state.messages = [];
    state.replyTo = null;
    markChannelRead();
    loadComposerDraft();
    renderAll();
    refresh();
  }

  /* --------------------------------------------------------------- toast */

  function toast(message, isError) {
    var box = $('toasts');
    var node = el('div', 'toast' + (isError ? ' error' : ''), message);
    box.appendChild(node);
    setTimeout(function () { node.remove(); }, 4200);
  }

  /* ---------------------------------------------------------------- time */

  function dayKey(ts) {
    var d = new Date(Number(ts) * 1000);
    return d.getFullYear() + '-' + (d.getMonth() + 1) + '-' + d.getDate();
  }
  function dayLabel(ts) {
    var d = new Date(Number(ts) * 1000);
    return d.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric', year: 'numeric' });
  }
  function timeLabel(ts) {
    var d = new Date(Number(ts) * 1000);
    var now = new Date();
    var time = d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
    if (dayKey(ts) === dayKey(now.getTime() / 1000)) return 'Today at ' + time;
    return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) + ' at ' + time;
  }

  /* ---------------------------------------------------------------- live */

  function scheduleEventRetry() {
    if (state.eventRetryTimer !== null) return;
    var delay = Math.max(15000, state.eventRetryDelay || 15000);
    state.eventRetryAt = Date.now() + delay;
    state.eventRetryDelay = Math.min(60000, delay * 2);
    state.eventRetryTimer = setTimeout(function () {
      state.eventRetryTimer = null;
      state.eventRetryAt = 0;
      startEvents();
    }, delay);
  }

  function startEvents() {
    if (state.eventsStarted || state.eventRetryTimer !== null || Date.now() < state.eventRetryAt) return;
    state.eventsStarted = true;
    api('/api/sse-ticket').then(function (boot) {
      if (!boot || typeof boot.ticket !== 'string' || !boot.ticket) {
        throw new Error('The bridge did not issue an SSE ticket.');
      }
      openEventSource(boot.ticket);
    }).catch(function () {
      // EventSource cannot send Authorization. Never fall back to /api/events
      // without the single-use ticket; polling is already active and remains the
      // safe fallback while a bounded reconnect backoff retries ticket creation.
      state.eventsStarted = false;
      scheduleEventRetry();
    });
  }

  function startPolling() {
    if (state.pollTimer !== null) return;
    state.pollTimer = setInterval(function () {
      refresh().then(function (ok) { if (ok) startEvents(); });
    }, POLL_MS);
  }

  function openEventSource(ticket) {
    var source = new EventSource('/api/events?ticket=' + encodeURIComponent(ticket));
    state.eventSource = source;
    source.onopen = function () {
      if (state.eventSource === source) state.eventRetryDelay = 15000;
    };
    source.onmessage = function (ev) {
      var event;
      try { event = JSON.parse(ev.data); } catch (_) { return; }
      var kind = event.kind || '';
      if (kind.indexOf('chat.') === 0) {
        if (state.refreshTimer) clearTimeout(state.refreshTimer);
        state.refreshTimer = setTimeout(function () { refresh(); }, 250);
      }
    };
    source.onerror = function () {
      if (state.eventSource !== source) return;
      source.close();
      state.eventSource = null;
      state.eventsStarted = false;
      scheduleEventRetry();
    };
  }

  /* ---------------------------------------------------------------- init */

  var ACT = {
    'retry-chat': function () { refresh().then(function (ok) { if (ok) startEvents(); }); },
    'select-server': function (node) { selectServer(node.getAttribute('data-id')); },
    'select-channel': function (node) { selectChannel(node.getAttribute('data-id')); },
    'select-dm': function (node) { selectDm(node.getAttribute('data-id')); },
    'new-dm': openDmModal,
    'submit-dm': submitDm,
    'show-dms': function () {
      var first = (state.snapshot.dms || [])[0];
      if (first) selectDm(first.id);
      else openDmModal();
    },
    'new-server': openServerModal,
    'new-channel': openChannelModal,
    'join-leave': joinLeave,
    'server-settings': openServerSettings,
    'submit-server': submitServer,
    'submit-channel': submitChannel,
    'submit-search': submitSearch,
    'close-modal': closeModal,
    'reply': function (node) { startReply(node.getAttribute('data-id')); },
    'cancel-reply': cancelReply,
    'toggle-members': toggleMembers,
    'open-search': openSearchModal,
    'open-pins': openPinsModal,
    'pin-message': function (node) { pinMessage(node.getAttribute('data-id'), true); },
    'unpin-message': function (node) { pinMessage(node.getAttribute('data-id'), false); },
    'delete-server': deleteServer,
    'delete-channel': deleteChannel,
    'goto-message': function (node) {
      gotoMessage(node.getAttribute('data-server'), node.getAttribute('data-channel'));
    }
  };

  function bind() {
    document.addEventListener('click', function (ev) {
      var node = ev.target && ev.target.closest ? ev.target.closest('[data-act]') : null;
      if (!node || node.tagName === 'A') return;
      var fn = ACT[node.getAttribute('data-act')];
      if (!fn) return;
      ev.preventDefault();
      fn(node);
    });
    $('modal-backdrop').addEventListener('click', function (ev) {
      if (ev.target === this) closeModal();
    });
    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape' && !$('modal-backdrop').hidden) closeModal();
    });
    $('composer').addEventListener('submit', function (ev) {
      ev.preventDefault();
      sendCurrent();
    });
    $('composer-input').addEventListener('input', function () {
      autoGrow();
      saveComposerDraft();
    });
    $('composer-input').addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter' && !ev.shiftKey) {
        ev.preventDefault();
        sendCurrent();
      }
    });
    $('send-as').addEventListener('change', function () {
      state.sendAs = this.value;
      store(SEND_AS_KEY, this.value);
      renderUserPanel();
    });
    $('members-btn').addEventListener('click', toggleMembers);
    $('dm-btn').addEventListener('click', openDmModal);
    $('search-btn').addEventListener('click', openSearchModal);
    $('pins-btn').addEventListener('click', openPinsModal);
    $('new-server-btn').addEventListener('click', openServerModal);
    $('new-channel-btn').addEventListener('click', openChannelModal);
    $('join-leave-btn').addEventListener('click', joinLeave);
    $('reply-cancel').addEventListener('click', cancelReply);
    $('message-list').addEventListener('scroll', function () {
      var list = this;
      state.stickToBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 60;
    });
  }

  function boot() {
    bind();
    var params = new URLSearchParams(location.search);
    // Accept a one-time `?token=` (an operator pasting a link, or an older
    // dashboard). It is stripped from the address bar immediately and never
    // re-sent; the dashboard itself uses the postMessage handshake below.
    var urlToken = params.get('token');
    // `?embed=1`: this document is a pane inside the Control Center, so it keeps
    // its chrome out of the way. (There is no gate in this client at all.)
    state.embedded = params.get('embed') === '1' || window.self !== window.top;
    if (state.embedded) document.body.classList.add('is-embedded');
    if (urlToken) {
      setToken(urlToken);
      var clean = location.pathname + location.hash;
      window.history.replaceState({}, document.title, clean);
    }
    if (!getToken() && state.embedded) {
      // Ask the dashboard that framed us for its credential. A browser never
      // leaks a token through a URL this way, and `event.origin` is checked on
      // both sides, so only our own page can answer.
      requestHostToken(function (token) {
        if (token) setToken(token);
        continueBoot();
      });
      return;
    }
    continueBoot();
  }

  function requestHostToken(done) {
    var finished = false;
    function finish(token) {
      if (finished) return;
      finished = true;
      try { window.removeEventListener('message', onMessage); } catch (_) {}
      done(token || '');
    }
    function onMessage(ev) {
      if (ev.origin !== location.origin || !ev.data || ev.data.type !== '__arenaBridgeChat') return;
      finish(ev.data.token);
    }
    try {
      window.addEventListener('message', onMessage);
      window.parent.postMessage({ type: '__arenaBridgeChat', want: 'token' }, location.origin);
    } catch (_) { return finish(''); }
    // No reply (an older dashboard, or a page that is not ours): fall through to
    // the normal path rather than hanging on a spinner.
    setTimeout(function () { finish(''); }, 1500);
  }

  function continueBoot() {
    // Whatever credential this page can find, use it; if there is none, just
    // render. The bridge answers or refuses each request on its own, and a
    // refusal becomes a toast (see refresh()). There is no gate to get stuck on:
    // the interface always loads, and a tokenless bridge always works.
    fetch('/api/local-boot', { cache: 'no-store' })
      .then(function (r) { return r.json(); })
      .then(function (bootData) {
        if (bootData && bootData.token) setToken(bootData.token);
      })
      .catch(function () {})
      .then(afterToken);
  }

  function afterToken() {
    // `refresh()` reports its own failures; nothing here can block the page.
    // Polling starts even on failure, so a temporary auth/network problem cannot
    // leave a blank shell that never recovers without a manual reload.
    $('app').classList.remove('is-loading');
    refresh().then(function (ok) {
      if (ok) startEvents();
      startPolling();
    });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
