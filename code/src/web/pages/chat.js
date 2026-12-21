/* 问答页：会话管理 + fetch/ReadableStream 解析 SSE，实时渲染进度、流式答案、引用与告警 */
(function () {
  'use strict';

  var KB = window.FinanceKB;
  var Auth = KB.Auth;
  var el = KB.el;

  var NODE_PROGRESS = {
    n1_query_rewrite: 10,
    n2_intent_classify: 20,
    n2b_chitchat: 60,
    n4_hybrid_search: 40,
    n5_rerank_cutoff: 55,
    n6_confidence_gate: 65,
    n7_build_prompt: 70,
    n8_generate_answer: 85,
    n9_post_check: 95,
    n10_persist_log: 100
  };
  var NODE_LABELS = {
    n1_query_rewrite: '理解问题',
    n2_intent_classify: '识别意图',
    n2b_chitchat: '回复中',
    n4_hybrid_search: '检索知识库',
    n5_rerank_cutoff: '重排序',
    n6_confidence_gate: '判断依据',
    n7_build_prompt: '整理资料',
    n8_generate_answer: '生成回答',
    n9_post_check: '核对引用',
    n10_persist_log: '保存记录'
  };

  var messagesEl = document.getElementById('messages');
  var emptyHint = document.getElementById('emptyHint');
  var sessionListEl = document.getElementById('sessionList');
  var inputEl = document.getElementById('queryInput');
  var sendBtn = document.getElementById('sendBtn');
  var chatForm = document.getElementById('chatForm');

  var sessions = [];
  var currentId = null;
  var busy = false;

  /* ---------- 会话列表（按用户隔离，存在 localStorage） ---------- */

  function storageKey() { return 'sessions_' + Auth.userId(); }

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

  function renderSessionList() {
    sessionListEl.textContent = '';
    sessions.forEach(function (session) {
      var title = session.title || '新会话';
      var item = el('li', 'session-item' + (session.id === currentId ? ' active' : ''), title);
      item.title = title;
      item.addEventListener('click', function () { selectSession(session.id); });
      sessionListEl.appendChild(item);
    });
  }

  function createSession() {
    var session = { id: newSessionId(), title: '新会话', updatedAt: Date.now() };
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
    messagesEl.scrollTop = messagesEl.scrollHeight;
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
    row.appendChild(el('div', 'bubble system', text));
    messagesEl.appendChild(row);
    updateEmptyHint();
    scrollToBottom();
  }

  function createAssistantBubble() {
    var row = el('div', 'message assistant');
    var bubble = el('div', 'bubble');
    var progress = el('div', 'progress');
    var bar = el('div', 'progress-bar');
    var fill = el('div', 'progress-fill');
    var progressText = el('div', 'progress-text', '正在提交…');
    bar.appendChild(fill);
    progress.appendChild(bar);
    progress.appendChild(progressText);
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
        fill.style.width = (NODE_PROGRESS[node] || 0) + '%';
        progressText.textContent = (NODE_LABELS[node] || node) + ' · ' + message;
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
          warnings.textContent = '后校验告警：' + data.check_warnings.join('；');
          warnings.hidden = false;
        }
        var parts = [];
        if (typeof data.latency_ms === 'number') { parts.push('耗时 ' + data.latency_ms + ' ms'); }
        if (data.rewritten_query) { parts.push('已理解问题：' + data.rewritten_query); }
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

  /* ---------- 会话操作 ---------- */

  function setBusy(value) {
    busy = value;
    sendBtn.disabled = value;
    sendBtn.textContent = value ? '生成中…' : '发送';
  }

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

  async function clearSession() {
    if (busy || !currentId) { return; }
    var res = await Auth.fetch('/api/chat/history/' + encodeURIComponent(currentId), { method: 'DELETE' });
    if (res.status === 401) { Auth.clear(); location.replace('login.html'); return; }
    if (!res.ok) {
      appendSystem(await KB.readError(res));
      return;
    }
    var data = await res.json();
    messagesEl.textContent = '';
    appendSystem('已清空当前会话历史（删除 ' + data.deleted + ' 条）');
  }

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
            if (!session.title || session.title === '新会话') {
              session.title = query.length > 22 ? query.slice(0, 22) + '…' : query;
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
    send(query);
  });

  inputEl.addEventListener('keydown', function (event) {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      chatForm.requestSubmit();
    }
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
