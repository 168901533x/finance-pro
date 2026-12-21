/*
 * 公共工具：登录态、带 Bearer Token 的 fetch、SSE 解析（fetch + ReadableStream）、安全渲染。
 * 所有受保护接口统一带 Authorization: Bearer <token>；不使用无法携带自定义 Header 的原生 EventSource。
 */
(function () {
  'use strict';

  var KEYS = { token: 'token', username: 'username', role: 'role', userId: 'user_id' };

  var Auth = {
    token: function () { return localStorage.getItem(KEYS.token); },
    username: function () { return localStorage.getItem(KEYS.username) || ''; },
    role: function () { return localStorage.getItem(KEYS.role) || ''; },
    userId: function () { return localStorage.getItem(KEYS.userId) || ''; },

    save: function (data) {
      localStorage.setItem(KEYS.token, data.token);
      localStorage.setItem(KEYS.username, data.username);
      localStorage.setItem(KEYS.role, data.role);
      localStorage.setItem(KEYS.userId, String(data.user_id));
    },

    clear: function () {
      Object.keys(KEYS).forEach(function (key) { localStorage.removeItem(KEYS[key]); });
    },

    headers: function (extra) {
      var headers = Object.assign({}, extra || {});
      var token = Auth.token();
      if (token) { headers['Authorization'] = 'Bearer ' + token; }
      return headers;
    },

    fetch: function (url, options) {
      var opts = Object.assign({}, options || {});
      opts.headers = Auth.headers(opts.headers);
      return fetch(url, opts);
    },

    /* 校验登录态；roles 给定时同时校验角色。校验不通过时跳转并返回 null。 */
    guard: async function (roles) {
      if (location.protocol === 'file:') { showFatal(FILE_HINT); return null; }
      if (!Auth.token()) { location.replace('login.html'); return null; }
      var res;
      try {
        res = await Auth.fetch('/api/auth/me');
      } catch (err) {
        showFatal('网络异常，无法连接服务');
        return null;
      }
      if (res.status === 401) { Auth.clear(); location.replace('login.html'); return null; }
      if (!res.ok) { showFatal('服务暂不可用（' + res.status + '）'); return null; }
      var me = await res.json();
      Auth.save({ token: Auth.token(), user_id: me.user_id, username: me.username, role: me.role });
      if (roles && roles.indexOf(me.role) === -1) {
        location.replace(me.role === 'admin' ? 'import.html' : 'chat.html');
        return null;
      }
      return me;
    },

    logout: function () {
      Auth.clear();
      location.replace('login.html');
    }
  };

  // 直接双击打开本地 HTML（file://）时无法调用后端接口，给出明确提示
  var FILE_HINT = '当前是直接打开的本地文件，无法调用后端接口。请先启动后端服务，再通过服务地址访问（例如 http://127.0.0.1:8000/login.html）。';

  function showFatal(message) {
    document.body.textContent = '';
    var box = el('div', 'message-box error', message);
    box.style.margin = '40px auto';
    box.style.maxWidth = '420px';
    document.body.appendChild(box);
  }

  /* ---------- DOM 与安全渲染（只用 textContent，不拼 innerHTML） ---------- */

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) { node.className = className; }
    if (text !== undefined && text !== null) { node.textContent = text; }
    return node;
  }

  var RISK_PREFIX = '以上内容仅供参考';

  /* 把回答文本渲染成 DOM：[n] 编号高亮，固定风险提示语单独成段 */
  function renderAnswer(container, text) {
    container.textContent = '';
    (text || '').split('\n').forEach(function (line) {
      if (!line.trim()) { return; }
      var isRisk = line.indexOf(RISK_PREFIX) === 0;
      var row = el('div', isRisk ? 'risk-warning' : 'answer-line');
      line.split(/(\[\d+\])/g).forEach(function (part) {
        if (/^\[\d+\]$/.test(part)) {
          row.appendChild(el('span', 'cite', part));
        } else if (part) {
          row.appendChild(document.createTextNode(part));
        }
      });
      container.appendChild(row);
    });
  }

  /* 引用列表：折叠卡片（文件名、章节路径、生效日期、片段预览） */
  function renderCitations(container, items) {
    container.textContent = '';
    if (!items || !items.length) { container.hidden = true; return; }
    var details = el('details', 'citations');
    details.appendChild(el('summary', '', '引用资料（' + items.length + ' 条）'));
    items.forEach(function (item) {
      var card = el('div', 'citation-card');
      var head = el('div', 'citation-head');
      head.appendChild(el('span', 'citation-n', '[' + item.n + ']'));
      head.appendChild(el('span', 'citation-title', item.file_title || '未知文件'));
      card.appendChild(head);
      var meta = [
        item.section_path || '章节未标注',
        item.effective_date ? '生效日期 ' + item.effective_date : '生效日期未标注',
        item.doc_type || ''
      ].filter(Boolean).join(' · ');
      card.appendChild(el('div', 'citation-meta', meta));
      card.appendChild(el('div', 'citation-snippet', item.snippet || ''));
      details.appendChild(card);
    });
    container.appendChild(details);
    container.hidden = false;
  }

  /* ---------- 错误提示 ---------- */

  async function readError(res, fallback) {
    var detail = '';
    try {
      var data = await res.json();
      if (data && typeof data.detail === 'string') { detail = data.detail; }
    } catch (err) { /* 响应体不是 JSON，忽略 */ }
    switch (res.status) {
      case 400: return detail || '请求参数有误';
      case 401: return detail || '登录已过期，请重新登录';
      case 403: return detail || '没有权限执行该操作';
      case 404: return detail || '资源不存在';
      case 409: return detail || '用户名已被注册';
      case 422: return '请检查输入内容（密码至少 6 位）';
      case 503: return '服务暂不可用，请稍后再试';
      default: return fallback || ('操作失败（' + res.status + '）');
    }
  }

  /* ---------- SSE：fetch + ReadableStream 逐块解析 ---------- */

  function dispatchBlock(block, handlers) {
    var event = 'message';
    var dataLines = [];
    block.split('\n').forEach(function (line) {
      if (line.indexOf('event:') === 0) {
        event = line.slice(6).trim();
      } else if (line.indexOf('data:') === 0) {
        dataLines.push(line.slice(5).replace(/^ /, ''));
      }
    });
    if (!dataLines.length) { return; } // 注释行（如 ": ping"）
    var data;
    try {
      data = JSON.parse(dataLines.join('\n'));
    } catch (err) {
      return;
    }
    if (handlers[event]) { handlers[event](data); }
  }

  async function readSSE(response, handlers) {
    var reader = response.body.getReader();
    var decoder = new TextDecoder('utf-8');
    var buffer = '';
    for (;;) {
      var chunk = await reader.read();
      if (chunk.done) { break; }
      buffer += decoder.decode(chunk.value, { stream: true });
      var index;
      while ((index = buffer.indexOf('\n\n')) !== -1) {
        var block = buffer.slice(0, index);
        buffer = buffer.slice(index + 2);
        dispatchBlock(block, handlers);
      }
    }
    buffer += decoder.decode();
    if (buffer.trim()) { dispatchBlock(buffer, handlers); }
  }

  /* 绑定顶栏：用户名、角色徽标、退出登录 */
  function bindTopbar(me) {
    var nameNode = document.getElementById('username');
    var roleNode = document.getElementById('roleBadge');
    var logout = document.getElementById('logoutBtn');
    if (nameNode) { nameNode.textContent = me.username; }
    if (roleNode) {
      roleNode.textContent = me.role === 'admin' ? '管理员' : '用户';
      roleNode.classList.toggle('admin', me.role === 'admin');
    }
    if (logout) { logout.addEventListener('click', Auth.logout); }
    var adminLink = document.getElementById('adminLink');
    if (adminLink) { adminLink.hidden = me.role !== 'admin'; }
  }

  window.FinanceKB = {
    Auth: Auth,
    el: el,
    showFatal: showFatal,
    FILE_HINT: FILE_HINT,
    renderAnswer: renderAnswer,
    renderCitations: renderCitations,
    readError: readError,
    readSSE: readSSE,
    bindTopbar: bindTopbar
  };
})();
