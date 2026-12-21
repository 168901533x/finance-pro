/* 知识库管理页（仅管理员）：上传导入（SSE 实时进度）、资料列表筛选、上下线切换 */
(function () {
  'use strict';

  var KB = window.FinanceKB;
  var Auth = KB.Auth;
  var el = KB.el;

  var dropzone = document.getElementById('dropzone');
  var fileInput = document.getElementById('fileInput');
  var fileNameEl = document.getElementById('fileName');
  var uploadBtn = document.getElementById('uploadBtn');
  var uploadMessage = document.getElementById('uploadMessage');
  var progressPanel = document.getElementById('progressPanel');
  var progressFill = document.getElementById('progressFill');
  var progressLog = document.getElementById('progressLog');
  var docsBody = document.getElementById('docsBody');
  var docsMessage = document.getElementById('docsMessage');
  var filterType = document.getElementById('filterType');
  var filterStatus = document.getElementById('filterStatus');

  var selectedFile = null;
  var DEFAULT_HINT = '支持 .pdf / .docx / .md / .txt，单个不超过 50MB';

  function setMessage(box, text, isError) {
    box.textContent = text;
    box.classList.toggle('error', !!isError);
    box.classList.toggle('ok', !isError);
    box.hidden = false;
  }

  function formatSize(bytes) {
    if (bytes < 1024) { return bytes + ' B'; }
    if (bytes < 1024 * 1024) { return (bytes / 1024).toFixed(1) + ' KB'; }
    return (bytes / 1024 / 1024).toFixed(1) + ' MB';
  }

  function pickFile(file) {
    selectedFile = file || null;
    fileNameEl.textContent = selectedFile ? selectedFile.name + '（' + formatSize(selectedFile.size) + '）' : DEFAULT_HINT;
    uploadMessage.hidden = true;
  }

  function log(text) {
    var line = el('div', '', text);
    progressLog.appendChild(line);
    progressLog.scrollTop = progressLog.scrollHeight;
  }

  /* ---------- 上传与导入进度 ---------- */

  async function upload() {
    if (!selectedFile) {
      setMessage(uploadMessage, '请先选择文件', true);
      return;
    }
    var form = new FormData();
    form.append('file', selectedFile);
    ['doc_type', 'file_title', 'source_org', 'effective_date', 'status'].forEach(function (key) {
      var value = document.getElementById(key).value.trim();
      if (value) { form.append(key, value); }
    });

    uploadBtn.disabled = true;
    uploadMessage.hidden = true;
    progressPanel.hidden = true;
    progressFill.style.width = '0%';
    progressLog.textContent = '';
    try {
      var res = await Auth.fetch('/api/import/upload', { method: 'POST', body: form });
      if (res.status === 401) { Auth.clear(); location.replace('login.html'); return; }
      if (!res.ok) {
        setMessage(uploadMessage, await KB.readError(res), true);
        return;
      }
      var created = await res.json();
      progressPanel.hidden = false;
      log('任务已创建：' + created.task_id);

      var stream = await Auth.fetch('/api/import/progress/' + encodeURIComponent(created.task_id));
      if (!stream.ok) {
        setMessage(uploadMessage, await KB.readError(stream), true);
        return;
      }
      await KB.readSSE(stream, {
        progress: function (data) {
          progressFill.style.width = (data.progress || 0) + '%';
          log('[' + (data.progress || 0) + '%] ' + (data.message || data.node || ''));
        },
        final: function (data) {
          progressFill.style.width = '100%';
          log(data.message || '导入完成');
          setMessage(uploadMessage, data.message || '导入完成', false);
          loadDocuments();
        },
        error: function (data) {
          log('导入失败：' + (data.detail || data.message || ''));
          setMessage(uploadMessage, data.message || '导入失败', true);
        }
      });
    } catch (err) {
      setMessage(uploadMessage, '网络异常，连接中断', true);
    } finally {
      uploadBtn.disabled = false;
    }
  }

  /* ---------- 资料列表 ---------- */

  function emptyRow(text) {
    var row = el('tr');
    var cell = el('td', 'empty-row', text);
    cell.colSpan = 8;
    row.appendChild(cell);
    return row;
  }

  async function toggleStatus(doc, button) {
    button.disabled = true;
    docsMessage.hidden = true;
    var next = doc.status === 'expired' ? 'effective' : 'expired';
    try {
      var res = await Auth.fetch('/api/documents/' + encodeURIComponent(doc.doc_id) + '/status', {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ status: next })
      });
      if (res.status === 401) { Auth.clear(); location.replace('login.html'); return; }
      if (!res.ok) {
        setMessage(docsMessage, await KB.readError(res), true);
        button.disabled = false;
        return;
      }
      await loadDocuments();
    } catch (err) {
      setMessage(docsMessage, '网络异常，状态未更新', true);
      button.disabled = false;
    }
  }

  function renderDocuments(items) {
    docsBody.textContent = '';
    if (!items.length) {
      docsBody.appendChild(emptyRow('没有符合条件的资料'));
      return;
    }
    items.forEach(function (doc) {
      var expired = doc.status === 'expired';
      var row = el('tr');
      row.appendChild(el('td', '', doc.file_title || doc.doc_id || ''));
      row.appendChild(el('td', 'nowrap', doc.doc_type || ''));
      row.appendChild(el('td', '', doc.source_org || '—'));
      row.appendChild(el('td', 'nowrap', doc.effective_date || '—'));
      var statusCell = el('td', 'nowrap');
      statusCell.appendChild(el('span', 'status-dot' + (expired ? ' expired' : '')));
      statusCell.appendChild(document.createTextNode(expired ? '已下线（expired）' : '已上线（effective）'));
      row.appendChild(statusCell);
      row.appendChild(el('td', 'nowrap', String(doc.chunk_count === undefined ? 0 : doc.chunk_count)));
      row.appendChild(el('td', 'nowrap', doc.import_status || '—'));
      var actionCell = el('td', 'nowrap');
      var button = el('button', 'btn btn-sm ' + (expired ? 'btn-outline' : 'btn-danger'), expired ? '上线' : '下线');
      button.type = 'button';
      button.addEventListener('click', function () { toggleStatus(doc, button); });
      actionCell.appendChild(button);
      row.appendChild(actionCell);
      docsBody.appendChild(row);
    });
  }

  async function loadDocuments() {
    var params = new URLSearchParams();
    if (filterType.value) { params.set('doc_type', filterType.value); }
    if (filterStatus.value) { params.set('status', filterStatus.value); }
    var query = params.toString();
    try {
      var res = await Auth.fetch('/api/documents' + (query ? '?' + query : ''));
      if (res.status === 401) { Auth.clear(); location.replace('login.html'); return; }
      if (!res.ok) {
        docsBody.textContent = '';
        docsBody.appendChild(emptyRow(await KB.readError(res)));
        return;
      }
      var data = await res.json();
      docsMessage.hidden = true;
      renderDocuments(data.items || []);
    } catch (err) {
      docsBody.textContent = '';
      docsBody.appendChild(emptyRow('网络异常，无法加载资料列表'));
    }
  }

  /* ---------- 事件绑定 ---------- */

  dropzone.addEventListener('click', function () { fileInput.click(); });
  fileInput.addEventListener('change', function () { pickFile(fileInput.files[0]); });
  dropzone.addEventListener('dragover', function (event) {
    event.preventDefault();
    dropzone.classList.add('dragover');
  });
  dropzone.addEventListener('dragleave', function () { dropzone.classList.remove('dragover'); });
  dropzone.addEventListener('drop', function (event) {
    event.preventDefault();
    dropzone.classList.remove('dragover');
    if (event.dataTransfer.files.length) { pickFile(event.dataTransfer.files[0]); }
  });
  uploadBtn.addEventListener('click', upload);
  filterType.addEventListener('change', loadDocuments);
  filterStatus.addEventListener('change', loadDocuments);
  document.getElementById('refreshBtn').addEventListener('click', loadDocuments);

  Auth.guard().then(function (me) {
    if (!me) { return; }
    if (me.role !== 'admin') {
      document.body.textContent = '';
      var box = el('div', 'message-box error', '需要管理员权限，正在返回问答页…');
      box.style.margin = '40px auto';
      box.style.maxWidth = '420px';
      document.body.appendChild(box);
      setTimeout(function () { location.replace('chat.html'); }, 1200);
      return;
    }
    KB.bindTopbar(me);
    loadDocuments();
  });
})();
