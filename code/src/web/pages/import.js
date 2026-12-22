/* 知识库管理页（仅管理员）：KPI 概览、上传导入（SSE 实时进度）、资料列表筛选与上下线切换 */
(function () {
  'use strict';

  var KB = window.FinanceKB;
  var Auth = KB.Auth;
  var el = KB.el;

  var DOC_TYPE_LABELS = {
    policy: '政策法规',
    fund: '基金产品',
    risk: '风险揭示',
    faq: '常见问答',
    other: '其他资料'
  };

  var IMPORT_STATUS_LABELS = {
    done: '已完成',
    processing: '处理中',
    failed: '失败',
    queued: '排队中'
  };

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

  var statTotal = document.getElementById('statTotal');
  var statEffective = document.getElementById('statEffective');
  var statExpired = document.getElementById('statExpired');
  var statChunks = document.getElementById('statChunks');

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
    dropzone.classList.toggle('has-file', !!selectedFile);
    fileNameEl.textContent = selectedFile
      ? '已选择：' + selectedFile.name + '（' + formatSize(selectedFile.size) + '）'
      : DEFAULT_HINT;
    uploadMessage.hidden = true;
  }

  function log(text) {
    var line = el('div', '', text);
    progressLog.appendChild(line);
    progressLog.scrollTop = progressLog.scrollHeight;
  }

  /* ---------- KPI 全库统计（不受下方筛选条件影响） ---------- */

  function updateKpiFromItems(items) {
    var effective = 0;
    var expired = 0;
    var chunks = 0;
    items.forEach(function (doc) {
      if (doc.status === 'expired') { expired += 1; } else { effective += 1; }
      var actual = typeof doc.milvus_chunk_count === 'number'
        ? doc.milvus_chunk_count
        : Number(doc.chunk_count || 0);
      chunks += actual;
    });
    statTotal.textContent = String(items.length);
    statEffective.textContent = String(effective);
    statExpired.textContent = String(expired);
    statChunks.textContent = String(chunks);
  }

  async function loadStats() {
    try {
      var res = await Auth.fetch('/api/documents');
      if (!res.ok) { return; }
      var data = await res.json();
      updateKpiFromItems(data.items || []);
    } catch (err) { /* ignore */ }
  }

  /* ---------- 上传与导入进度 ---------- */

  async function upload() {
    if (!selectedFile) {
      setMessage(uploadMessage, '请先选择需要导入的文件', true);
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
          loadStats();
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
      await Promise.all([loadDocuments(), loadStats()]);
    } catch (err) {
      setMessage(docsMessage, '网络异常，状态未更新', true);
      button.disabled = false;
    }
  }

  async function deleteDoc(doc, button) {
    var title = doc.file_title || doc.doc_id || '该资料';
    if (!window.confirm('确认彻底删除「' + title + '」？\n将同步删除 Milvus 向量切片、MongoDB 台账记录与 MinIO 文件，删除后不可恢复。')) {
      return;
    }
    button.disabled = true;
    docsMessage.hidden = true;
    try {
      var res = await Auth.fetch('/api/documents/' + encodeURIComponent(doc.doc_id), {
        method: 'DELETE'
      });
      if (res.status === 401) { Auth.clear(); location.replace('login.html'); return; }
      if (!res.ok) {
        setMessage(docsMessage, await KB.readError(res), true);
        button.disabled = false;
        return;
      }
      var result = await res.json();
      await Promise.all([loadDocuments(), loadStats()]);
      setMessage(
        docsMessage,
        '已彻底删除「' + title + '」（同步清理 Milvus 切片 ' + (result.deleted_chunks || 0) + ' 条）',
        false
      );
    } catch (err) {
      setMessage(docsMessage, '网络异常，删除失败', true);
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

      row.appendChild(el('td', 'doc-title-cell', doc.file_title || doc.doc_id || ''));

      var dtype = (doc.doc_type || 'other').toLowerCase();
      var tagClass = DOC_TYPE_LABELS[dtype] ? dtype : 'other';
      var typeCell = el('td', 'nowrap');
      typeCell.appendChild(el('span', 'doc-tag ' + tagClass, DOC_TYPE_LABELS[tagClass]));
      row.appendChild(typeCell);

      row.appendChild(el('td', '', doc.source_org || '—'));
      row.appendChild(el('td', 'nowrap', doc.effective_date || '—'));

      var statusCell = el('td', 'nowrap');
      var pill = el('span', 'status-pill' + (expired ? ' expired' : ''));
      pill.appendChild(el('span', 'status-dot' + (expired ? ' expired' : '')));
      pill.appendChild(document.createTextNode(expired ? '已下线' : '生效中'));
      statusCell.appendChild(pill);
      row.appendChild(statusCell);

      var expectedChunks = Number(doc.chunk_count || 0);
      var milvusChunks = doc.milvus_chunk_count;
      var chunkCell = el('td', 'nowrap');
      if (doc.vector_synced === false) {
        var label = milvusChunks === 0
          ? '向量缺失 (0/' + expectedChunks + ')'
          : '切片偏差 (' + milvusChunks + '/' + expectedChunks + ')';
        var warn = el('span', 'sync-pill warn', label);
        warn.title = 'Milvus 实际切片数（' + milvusChunks + '）与台账记录（' + expectedChunks + '）不一致，请重新导入或彻底删除';
        chunkCell.appendChild(warn);
      } else if (milvusChunks === null || milvusChunks === undefined) {
        chunkCell.textContent = String(expectedChunks) + '（未对账）';
      } else {
        chunkCell.textContent = String(milvusChunks);
      }
      row.appendChild(chunkCell);

      var importCell = el('td', 'nowrap');
      var rawImport = doc.import_status || '—';
      importCell.appendChild(el('span', 'import-pill', IMPORT_STATUS_LABELS[rawImport] || rawImport));
      row.appendChild(importCell);

      var actionCell = el('td', 'nowrap action-cell');
      var vectorMissing = doc.vector_synced === false && milvusChunks === 0;
      var toggleBtn = el('button', 'btn btn-sm ' + (expired ? 'btn-outline' : 'btn-ghost'), expired ? '恢复上线' : '下线');
      toggleBtn.type = 'button';
      if (expired && vectorMissing) {
        toggleBtn.disabled = true;
        toggleBtn.title = 'Milvus 向量已缺失，请重新导入后再上线';
      } else {
        toggleBtn.addEventListener('click', function () { toggleStatus(doc, toggleBtn); });
      }
      actionCell.appendChild(toggleBtn);

      var delBtn = el('button', 'btn btn-sm btn-danger', '彻底删除');
      delBtn.type = 'button';
      delBtn.addEventListener('click', function () { deleteDoc(doc, delBtn); });
      actionCell.appendChild(delBtn);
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
      var items = data.items || [];
      docsMessage.hidden = true;
      renderDocuments(items);
      if (!query) { updateKpiFromItems(items); }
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
  document.getElementById('refreshBtn').addEventListener('click', function () {
    loadDocuments();
    if (filterType.value || filterStatus.value) { loadStats(); }
  });

  Auth.guard().then(function (me) {
    if (!me) { return; }
    if (me.role !== 'admin') {
      document.body.textContent = '';
      var box = el('div', 'card message-box error', '需要管理员权限，正在返回问答页…');
      box.style.margin = '60px auto';
      box.style.maxWidth = '420px';
      box.style.textAlign = 'center';
      document.body.appendChild(box);
      setTimeout(function () { location.replace('chat.html'); }, 1200);
      return;
    }
    KB.bindTopbar(me);
    loadDocuments();
  });
})();