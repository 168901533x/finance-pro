/*
 * 公共工具：登录态、带 Bearer Token 的 fetch、SSE 解析（fetch + ReadableStream）、安全纯 DOM 渲染。
 * 所有受保护接口统一带 Authorization: Bearer <token>；不使用原生 EventSource；严禁拼接 innerHTML。
 */
(function () {
  'use strict';

  var KEYS = { token: 'token', username: 'username', role: 'role', userId: 'user_id' };

  var DOC_TYPE_LABELS = {
    policy: '政策法规',
    fund: '基金产品',
    risk: '风险揭示',
    faq: '常见问答',
    other: '参考资料'
  };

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

  var FILE_HINT = '当前是直接打开的本地文件，无法调用后端接口。请先启动后端服务，再通过服务地址访问（例如 http://127.0.0.1:8000/login.html）。';

  function showFatal(message) {
    document.body.textContent = '';
    var box = el('div', 'message-box error', message);
    box.style.margin = '48px auto';
    box.style.maxWidth = '440px';
    document.body.appendChild(box);
  }

  /* ---------- 纯 DOM 安全渲染（严禁 innerHTML） ---------- */

  /* 创建带类名与纯文本内容的 DOM 节点，统一避免 innerHTML 注入风险 */
  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) { node.className = className; }
    if (text !== undefined && text !== null) { node.textContent = text; }
    return node;
  }

  /* 解析正文中的 [n] 引用角标并渲染为可点击按钮，点击后定位对应来源卡片 */
  function appendCitationNodes(parent, text) {
    text.split(/(\[\d+\])/g).forEach(function (part) {
      var m = /^\[(\d+)\]$/.exec(part);
      if (m) {
        var btn = el('button', 'cite', part);
        btn.type = 'button';
        btn.setAttribute('data-cite', m[1]);
        btn.title = '查看来源 ' + part;
        parent.appendChild(btn);
      } else if (part) {
        parent.appendChild(document.createTextNode(part));
      }
    });
  }

  /* 解析行内 Markdown（加粗 **...**、行内代码 `...`）并嵌套处理引用角标 */
  function appendInlineNodes(parent, text) {
    text.split(/(\*\*[^*\n]+\*\*|`[^`\n]+`)/g).forEach(function (part) {
      if (!part) { return; }
      if (part.length > 4 && part.slice(0, 2) === '**' && part.slice(-2) === '**') {
        var strong = el('strong');
        appendCitationNodes(strong, part.slice(2, -2));
        parent.appendChild(strong);
      } else if (part.length > 2 && part[0] === '`' && part[part.length - 1] === '`') {
        parent.appendChild(el('code', 'answer-code', part.slice(1, -1)));
      } else {
        appendCitationNodes(parent, part);
      }
    });
  }

  var RISK_PREFIX = '以上内容仅供参考';

  /* 安全解析回答文本：支持标题、加粗、行内代码、有序/无序列表、[n] 可点击角标与合规风险提示条 */
  function renderAnswer(container, text) {
    container.textContent = '';
    var lines = (text || '').replace(/\r\n/g, '\n').split('\n');
    var listEl = null;
    var listType = '';

    function closeList() {
      listEl = null;
      listType = '';
    }

    lines.forEach(function (rawLine) {
      var trimmed = rawLine.trim();
      if (!trimmed) {
        closeList();
        return;
      }

      if (trimmed.indexOf(RISK_PREFIX) === 0) {
        closeList();
        var riskBox = el('div', 'risk-warning');
        appendInlineNodes(riskBox, trimmed);
        container.appendChild(riskBox);
        return;
      }

      if (/^[-*_]{3,}$/.test(trimmed)) {
        closeList();
        container.appendChild(el('hr', 'answer-hr'));
        return;
      }

      var headingMatch = /^#{1,6}\s+(.+)$/.exec(trimmed);
      if (headingMatch) {
        closeList();
        var h = el('div', 'answer-h');
        appendInlineNodes(h, headingMatch[1]);
        container.appendChild(h);
        return;
      }

      var ulMatch = /^(?:[-*•])\s+(.+)$/.exec(trimmed);
      if (ulMatch) {
        if (listType !== 'ul') {
          listEl = el('ul', 'answer-list');
          listType = 'ul';
          container.appendChild(listEl);
        }
        var uli = el('li');
        appendInlineNodes(uli, ulMatch[1]);
        listEl.appendChild(uli);
        return;
      }

      var olMatch = /^\d+[.、]\s+(.+)$/.exec(trimmed);
      if (olMatch) {
        if (listType !== 'ol') {
          listEl = el('ol', 'answer-list');
          listType = 'ol';
          container.appendChild(listEl);
        }
        var oli = el('li');
        appendInlineNodes(oli, olMatch[1]);
        listEl.appendChild(oli);
        return;
      }

      closeList();
      var p = el('p', 'answer-p');
      appendInlineNodes(p, trimmed);
      container.appendChild(p);
    });
  }

  /* 引用列表：折叠卡片（支持 doc_type 彩色微标与点击 [n] 联动高亮） */
  function renderCitations(container, items) {
    container.textContent = '';
    if (!items || !items.length) { container.hidden = true; return; }

    var details = el('details', 'citations-details');
    details.appendChild(el('summary', '', '来源核验 · 引用 ' + items.length + ' 篇权威资料'));

    var grid = el('div', 'citation-grid');
    items.forEach(function (item) {
      var card = el('div', 'citation-card');
      card.setAttribute('data-cite-card', String(item.n));

      var head = el('div', 'citation-head');
      head.appendChild(el('span', 'citation-n', '[' + item.n + ']'));
      head.appendChild(el('span', 'citation-title', item.file_title || '未知文件'));

      var dtype = (item.doc_type || 'other').toLowerCase();
      var tagClass = DOC_TYPE_LABELS[dtype] ? dtype : 'other';
      head.appendChild(el('span', 'doc-tag ' + tagClass, DOC_TYPE_LABELS[tagClass]));
      card.appendChild(head);

      var meta = [
        item.section_path || '章节未标注',
        item.effective_date ? '生效日期 ' + item.effective_date : '生效日期未标注'
      ].filter(Boolean).join(' · ');
      card.appendChild(el('div', 'citation-meta', meta));
      card.appendChild(el('div', 'citation-snippet', item.snippet || ''));
      if (item.images && item.images.length) {
        var gallery = el('div', 'citation-images');
        item.images.forEach(function (src) {
          if (typeof src !== 'string' || src.indexOf('/api/images/') !== 0) { return; }
          var link = document.createElement('a');
          link.className = 'citation-img-link';
          link.href = src;
          link.target = '_blank';
          link.rel = 'noopener noreferrer';
          link.title = '点击新标签页查看高清原图';
          var img = document.createElement('img');
          img.className = 'citation-img';
          img.src = src;
          img.alt = (item.file_title || '资料') + ' 图表';
          img.loading = 'lazy';
          link.appendChild(img);
          gallery.appendChild(link);
        });
        if (gallery.childNodes.length) { card.appendChild(gallery); }
      }
      grid.appendChild(card);
    });

    details.appendChild(grid);
    container.appendChild(details);
    container.hidden = false;
  }

  /* ---------- 错误提示 ---------- */

  async function readError(res, fallback) {
    var detail = '';
    try {
      var data = await res.json();
      if (data && typeof data.detail === 'string') { detail = data.detail; }
    } catch (err) { /* ignore */ }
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
    if (!dataLines.length) { return; }
    var data;
    try {
      data = JSON.parse(dataLines.join('\n'));
    } catch (err) {
      return;
    }
    if (handlers[event]) { handlers[event](data); }
  }

  /* 核心 fetch SSE 流读取器：逐块解码响应流，按双换行(\n\n)切分事件并分发回调 */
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

  /* 绑定顶栏：用户名、首字母头像、角色徽标、退出登录 */
  function bindTopbar(me) {
    var nameNode = document.getElementById('username');
    var avatarNode = document.getElementById('userAvatar');
    var roleNode = document.getElementById('roleBadge');
    var logout = document.getElementById('logoutBtn');
    if (nameNode) { nameNode.textContent = me.username; }
    if (avatarNode) { avatarNode.textContent = (me.username || 'U').slice(0, 1); }
    if (roleNode) {
      roleNode.textContent = me.role === 'admin' ? '管理员' : '普通用户';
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