/* 问答页：会话管理 + fetch/ReadableStream 解析 SSE + 引用跳转高亮 + 快捷提问 */
(function () {
  'use strict';

  var KB = window.FinanceKB;
  var Auth = KB.Auth;
  var el = KB.el;

  var NODE_PROGRESS = {
    n1_understand_route: 18,
    n2_chitchat: 65,
    n3a_hybrid_search: 42,
    n3b_hyde_search: 46,
    n3c_web_search: 48,
    n4_fuse_rerank_gate: 65,
    n5_generate_output: 88,
    n6_persist_log: 100
  };
  var NODE_LABELS = {
    n1_understand_route: '理解上下文与合规路由',
    n2_chitchat: '回复中',
    n3a_hybrid_search: '混合向量检索',
    n3b_hyde_search: 'HyDE 假设检索',
    n3c_web_search: '博查联网搜索',
    n4_fuse_rerank_gate: '融合精排与依据核验',
    n5_generate_output: '生成带引用回答',
    n6_persist_log: '归档会话记录'
  };

  var scrollEl = document.getElementById('chatScroll') || document.getElementById('messages');
  var messagesEl = document.getElementById('messages');
  var emptyHint = document.getElementById('emptyHint');
  var sessionListEl = document.getElementById('sessionList');
  var inputEl = document.getElementById('queryInput');
  var sendBtn = document.getElementById('sendBtn');
  var chatForm = document.getElementById('chatForm');

  var sessions = [];
  var currentId = null;
  var busy = false;
  var deleting = false;

  /* ---------- 轻量纯 DOM SVG 图标 ---------- */

  function createAiAvatar() {
    var wrap = el('div', 'ai-avatar');
    wrap.setAttribute('aria-hidden', 'true');
    var ns = 'http://www.w3.org/2000/svg';
    var svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('width', '16');
    svg.setAttribute('height', '16');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '2.1');
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    var p1 = document.createElementNS(ns, 'path');
    p1.setAttribute('d', 'M12 2L4 5v6.09c0 5.05 3.41 9.76 8 10.91 4.59-1.15 8-5.86 8-10.91V5l-8-3z');
    var p2 = document.createElementNS(ns, 'path');
    p2.setAttribute('d', 'M9 12l2 2 4-4');
    svg.appendChild(p1);
    svg.appendChild(p2);
    wrap.appendChild(svg);
    return wrap;
  }

  /* ---------- 输入框自动增高 ---------- */

  function autoResizeInput() {
    inputEl.style.height = 'auto';
    inputEl.style.height = Math.min(inputEl.scrollHeight, 150) + 'px';
  }

  /* ---------- 会话列表（按用户隔离，存 localStorage） ---------- */

  function storageKey() { return 'sessions_' + Auth.userId(); }

  /* 从 localStorage 读取当前登录用户的会话列表 */
  function loadSessions() {
    try {
      sessions = JSON.parse(localStorage.getItem(storageKey()) || '[]');
      if (!Array.isArray(sessions)) { sessions = []; }
    } catch (err) {
      sessions = [];
    }
  }

  function saveSessions() {
    localStorage.setItem(storageKey(), JSON.stringify(sessions));
  }

  function newSessionId() {
    return 's_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 8);
  }

  function findSession(id) {
    return sessions.filter(function (item) { return item.id === id; })[0];
  }

  function createDeleteButton(session) {
    var btn = el('button', 'session-delete');
    btn.type = 'button';
    btn.title = '删除会话';
    btn.setAttribute('aria-label', '删除会话：' + (session.title || '新对话'));
    btn.innerHTML =
      '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
      'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      '<polyline points="3 6 5 6 21 6"/>' +
      '<path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/>' +
      '<path d="M10 11v6"/><path d="M14 11v6"/>' +
      '</svg>';
    btn.addEventListener('click', function (event) {
      event.stopPropagation();
      deleteSession(session.id);
    });
    return btn;
  }

  function renderSessionList() {
    sessionListEl.textContent = '';
    sessions.forEach(function (session) {
      var title = session.title || '新对话';
      var item = el('li', 'session-item' + (session.id === currentId ? ' active' : ''));
      item.title = title;
      item.appendChild(el('span', 'session-item-text', title));
      item.appendChild(createDeleteButton(session));
      item.addEventListener('click', function () { selectSession(session.id); });
      sessionListEl.appendChild(item);
    });
  }

  /* 新建一条会话并立即切换为当前活跃会话 */
  function createSession() {
    var session = { id: newSessionId(), title: '新对话', updatedAt: Date.now() };
    sessions.unshift(session);
    saveSessions();
    currentId = session.id;
    messagesEl.textContent = '';
    updateEmptyHint();
    renderSessionList();
    return session;
  }

  /* ---------- 消息渲染 ---------- */

  function scrollToBottom() {
    scrollEl.scrollTop = scrollEl.scrollHeight;
  }

  function updateEmptyHint() {
    emptyHint.hidden = messagesEl.children.length > 0;
  }

  function appendUser(text) {
    var row = el('div', 'message user');
    row.appendChild(el('div', 'bubble', text));
    messagesEl.appendChild(row);
    updateEmptyHint();
    scrollToBottom();
  }

  function appendSystem(text) {
    var row = el('div', 'message assistant');
    row.appendChild(createAiAvatar());
    row.appendChild(el('div', 'bubble system', text));
    messagesEl.appendChild(row);
    updateEmptyHint();
    scrollToBottom();
  }

  /* 创建助手回复气泡（含进度条、流式正文、数字校验告警与引用证据卡片容器） */
  function createAssistantBubble() {
    var row = el('div', 'message assistant');
    row.appendChild(createAiAvatar());

    var bubble = el('div', 'bubble');
    var progress = el('div', 'progress');
    var dot = el('span', 'progress-dot');
    var progressText = el('span', 'progress-text', '正在思考…');
    var bar = el('div', 'progress-bar');
    var fill = el('div', 'progress-fill');
    bar.appendChild(fill);
    progress.appendChild(dot);
    progress.appendChild(progressText);
    progress.appendChild(bar);

    var answer = el('div', 'answer');
    var warnings = el('div', 'warnings');
    var citations = el('div', 'citations');
    var meta = el('div', 'meta');
    warnings.hidden = true;
    citations.hidden = true;

    bubble.appendChild(progress);
    bubble.appendChild(answer);
    bubble.appendChild(warnings);
    bubble.appendChild(citations);
    bubble.appendChild(meta);
    row.appendChild(bubble);
    messagesEl.appendChild(row);
    updateEmptyHint();

    return {
      setProgress: function (node, message) {
        fill.style.width = (NODE_PROGRESS[node] || 15) + '%';
        var label = NODE_LABELS[node] || node;
        progressText.textContent = message ? (label + ' · ' + message) : label;
      },
      setAnswer: function (text) {
        KB.renderAnswer(answer, text);
        scrollToBottom();
      },
      setCitations: function (items) {
        KB.renderCitations(citations, items);
        scrollToBottom();
      },
      setFinal: function (data) {
        progress.hidden = true;
        KB.renderAnswer(answer, data.answer || '');
        if (data.is_refused) { bubble.classList.add('refused'); }
        if (data.check_warnings && data.check_warnings.length) {
          warnings.textContent = '数字一致性校验提示：' + data.check_warnings.join('；');
          warnings.hidden = false;
        }
        var parts = [];
        if (typeof data.latency_ms === 'number') {
          parts.push('耗时 ' + (data.latency_ms / 1000).toFixed(2) + 's');
        }
        if (data.rewritten_query) { parts.push('改写检索：' + data.rewritten_query); }
        meta.textContent = parts.join(' · ');
        scrollToBottom();
      },
      setError: function (message) {
        progress.hidden = true;
        bubble.classList.add('error');
        if (!answer.textContent) {
          answer.textContent = message;
        } else {
          meta.textContent = message;
        }
      }
    };
  }

  function appendHistory(message) {
    if (message.role === 'user') {
      appendUser(message.content || '');
      return;
    }
    var bubble = createAssistantBubble();
    bubble.setFinal({
      answer: message.content || '',
      is_refused: message.intent === 'advice' || message.intent === 'out_of_scope',
      check_warnings: [],
      latency_ms: null,
      rewritten_query: ''
    });
    bubble.setCitations(message.citations || []);
  }

  /* ---------- 点击 [n] 角标自动展开并高亮对应引用卡片 ---------- */

  messagesEl.addEventListener('click', function (event) {
    var btn = event.target.closest('.cite[data-cite]');
    if (!btn) { return; }
    var citeNo = btn.getAttribute('data-cite');
    var bubble = btn.closest('.bubble');
    if (!bubble) { return; }
    var details = bubble.querySelector('details.citations-details');
    if (details) { details.open = true; }
    var card = bubble.querySelector('.citation-card[data-cite-card="' + citeNo + '"]');
    if (!card) { return; }
    card.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    card.classList.remove('highlight');
    void card.offsetWidth;
    card.classList.add('highlight');
    setTimeout(function () { card.classList.remove('highlight'); }, 1800);
  });

  /* ---------- 会话操作 ---------- */

  function setBusy(value) {
    busy = value;
    sendBtn.disabled = value;
    sendBtn.classList.toggle('is-busy', value);
  }

  /* 切换历史会话：向后端拉取该会话的聊天记录（后端会校验 user_id 防水平越权） */
  async function selectSession(id) {
    if (busy) { return; }
    currentId = id;
    messagesEl.textContent = '';
    updateEmptyHint();
    renderSessionList();
    var res = await Auth.fetch('/api/chat/history/' + encodeURIComponent(id));
    if (res.status === 401) { Auth.clear(); location.replace('login.html'); return; }
    if (!res.ok) {
      appendSystem(await KB.readError(res));
      return;
    }
    var list = await res.json();
    list.forEach(appendHistory);
    updateEmptyHint();
    scrollToBottom();
  }

  /* 删除指定历史会话：先删后端 MongoDB 记录，再移除本地侧边栏会话项 */
  async function deleteSession(id) {
    if (busy || deleting || !id) { return; }
    var session = findSession(id);
    if (!session) { return; }
    var title = session.title || '新对话';
    if (!window.confirm('确定删除会话“' + title + '”吗？删除后将无法恢复。')) {
      return;
    }
    deleting = true;
    try {
      var res = await Auth.fetch('/api/chat/history/' + encodeURIComponent(id), { method: 'DELETE' });
      if (res.status === 401) { Auth.clear(); location.replace('login.html'); return; }
      if (!res.ok) {
        appendSystem(await KB.readError(res));
        return;
      }
    } catch (err) {
      appendSystem('网络异常，删除会话失败');
      return;
    } finally {
      deleting = false;
    }

    sessions = sessions.filter(function (item) { return item.id !== id; });
    saveSessions();
    if (id === currentId) {
      currentId = null;
      messagesEl.textContent = '';
      updateEmptyHint();
      if (sessions.length) {
        await selectSession(sessions[0].id);
      } else {
        createSession();
      }
    } else {
      renderSessionList();
    }
  }

  /* 清空当前会话在 MongoDB 中的历史记录 */
  async function clearSession() {
    if (busy || !currentId) { return; }
    if (messagesEl.children.length > 0 && !window.confirm('确定清空当前会话的历史记录吗？')) {
      return;
    }
    var res = await Auth.fetch('/api/chat/history/' + encodeURIComponent(currentId), { method: 'DELETE' });
    if (res.status === 401) { Auth.clear(); location.replace('login.html'); return; }
    if (!res.ok) {
      appendSystem(await KB.readError(res));
      return;
    }
    var data = await res.json();
    messagesEl.textContent = '';
    appendSystem('已清空当前会话历史（共移除 ' + data.deleted + ' 条记录）');
  }

  /* 发送用户提问：通过 fetch SSE 连接 /api/chat/stream，实时接收进度、打字机正文与引用卡片 */
  async function send(query) {
    if (busy || !query) { return; }
    if (!currentId) { createSession(); }
    var session = findSession(currentId);
    setBusy(true);
    appendUser(query);
    var bubble = createAssistantBubble();
    var streamed = '';
    try {
      var res = await Auth.fetch('/api/chat/stream', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session_id: currentId, query: query })
      });
      if (!res.ok) {
        bubble.setError(await KB.readError(res));
        if (res.status === 401) { Auth.clear(); location.replace('login.html'); }
        return;
      }
      await KB.readSSE(res, {
        progress: function (data) { bubble.setProgress(data.node, data.message || ''); },
        delta: function (data) { streamed += data.text || ''; bubble.setAnswer(streamed); },
        citations: function (data) { bubble.setCitations(data.items || []); },
        final: function (data) {
          bubble.setFinal(data);
          if (session) {
            if (!session.title || session.title === '新对话' || session.title === '新会话') {
              session.title = query.length > 20 ? query.slice(0, 20) + '…' : query;
            }
            session.updatedAt = Date.now();
            sessions.sort(function (a, b) { return (b.updatedAt || 0) - (a.updatedAt || 0); });
            saveSessions();
            renderSessionList();
          }
        },
        error: function (data) { bubble.setError(data.message || '服务繁忙，请稍后再试'); }
      });
    } catch (err) {
      bubble.setError('网络异常，连接中断');
    } finally {
      setBusy(false);
      inputEl.focus();
    }
  }

  /* ---------- 事件绑定 ---------- */

  chatForm.addEventListener('submit', function (event) {
    event.preventDefault();
    var query = inputEl.value.trim();
    if (!query || busy) { return; }
    inputEl.value = '';
    autoResizeInput();
    send(query);
  });

  inputEl.addEventListener('input', autoResizeInput);

  inputEl.addEventListener('keydown', function (event) {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      chatForm.requestSubmit();
    }
  });

  document.querySelectorAll('.prompt-card[data-query]').forEach(function (card) {
    card.addEventListener('click', function () {
      var q = card.getAttribute('data-query');
      if (q && !busy) { send(q); }
    });
  });

  document.getElementById('newSessionBtn').addEventListener('click', function () {
    if (busy) { return; }
    createSession();
    inputEl.focus();
  });

  document.getElementById('clearSessionBtn').addEventListener('click', clearSession);

  Auth.guard(['user', 'admin']).then(function (me) {
    if (!me) { return; }
    KB.bindTopbar(me);
    loadSessions();
    if (sessions.length) {
      selectSession(sessions[0].id);
    } else {
      createSession();
    }
    inputEl.focus();
  });
})();