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
  var fileQueueEl = document.getElementById('fileQueue');
  var fileTitleInput = document.getElementById('file_title');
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

  var queueItems = []; // { file: File, status: 'pending'|'running'|'done'|'error', label: string }
  var isUploading = false;
  var DEFAULT_HINT = '支持 .pdf / .docx / .md / .txt，可一次选择多个文件，单个不超过 50MB';
  var DEFAULT_TITLE_PLACEHOLDER = '例如：个人养老金实施办法';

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

  /* 渲染待导入文件队列与各文件状态（单文件支持改标题，多文件自动用原名串行入库） */
  function renderQueue() {
    var count = queueItems.length;
    dropzone.classList.toggle('has-file', count > 0);
    if (count === 0) {
      fileNameEl.textContent = DEFAULT_HINT;
      fileQueueEl.hidden = true;
      fileQueueEl.textContent = '';
    } else if (count === 1) {
      fileNameEl.textContent = '已选择：' + queueItems[0].file.name + '（' + formatSize(queueItems[0].file.size) + '）';
      fileQueueEl.hidden = false;
    } else {
      var totalSize = queueItems.reduce(function (acc, it) { return acc + it.file.size; }, 0);
      fileNameEl.textContent = '已选择 ' + count + ' 个文件（共 ' + formatSize(totalSize) + '），将逐个串行入库';
      fileQueueEl.hidden = false;
    }

    // 多文件批量导入时禁用单文件自定义标题，避免多个文件重名覆盖
    var multi = count > 1;
    fileTitleInput.disabled = multi;
    fileTitleInput.placeholder = multi ? '批量导入时自动使用各文件原名' : DEFAULT_TITLE_PLACEHOLDER;

    uploadBtn.textContent = count > 1 ? '批量上传并智能入库（' + count + ' 个文件）' : '上传并开始智能入库';

    if (count === 0) { return; }

    fileQueueEl.textContent = '';
    var header = el('div', 'queue-head');
    header.appendChild(el('span', 'queue-head-title', '待导入队列（' + count + '）'));
    if (!isUploading) {
      var clearBtn = el('button', 'queue-clear', '清空');
      clearBtn.type = 'button';
      clearBtn.addEventListener('click', function () {
        queueItems = [];
        fileInput.value = '';
        uploadMessage.hidden = true;
        renderQueue();
      });
      header.appendChild(clearBtn);
    }
    fileQueueEl.appendChild(header);

    var list = el('div', 'queue-list');
    queueItems.forEach(function (item, idx) {
      var row = el('div', 'queue-item');
      var info = el('div', 'queue-info');
      info.appendChild(el('span', 'queue-name', item.file.name));
      info.appendChild(el('span', 'queue-size', formatSize(item.file.size)));
      row.appendChild(info);

      var right = el('div', 'queue-right');
      right.appendChild(el('span', 'queue-status ' + item.status, item.label));
      if (!isUploading) {
        var rm = el('button', 'queue-remove', '×');
        rm.type = 'button';
        rm.title = '移出队列';
        rm.addEventListener('click', function () {
          queueItems.splice(idx, 1);
          renderQueue();
        });
        right.appendChild(rm);
      }
      row.appendChild(right);
      list.appendChild(row);
    });
    fileQueueEl.appendChild(list);
  }

  /* 将选中的文件去重后追加到待导入队列 */
  function addFiles(fileList) {
    if (isUploading || !fileList || !fileList.length) { return; }
    // 如果上一批已全部跑完，再次选文件时自动开启新队列
    if (queueItems.length && queueItems.every(function (it) { return it.status === 'done' || it.status === 'error'; })) {
      queueItems = [];
    }
    var existing = {};
    queueItems.forEach(function (it) {
      existing[it.file.name + '|' + it.file.size + '|' + it.file.lastModified] = true;
    });
    Array.prototype.forEach.call(fileList, function (file) {
      var key = file.name + '|' + file.size + '|' + file.lastModified;
      if (!existing[key]) {
        existing[key] = true;
        queueItems.push({ file: file, status: 'pending', label: '待导入' });
      }
    });
    uploadMessage.hidden = true;
    renderQueue();
  }

  function log(text) {
    var line = el('div', '', text);
    progressLog.appendChild(line);
    progressLog.scrollTop = progressLog.scrollHeight;
  }

  /* ---------- KPI 全库统计（不受下方筛选条件影响） ---------- */

  /* 根据全库台账数据刷新顶部 KPI 统计卡片（总文档、生效中、已下线、Milvus 实际切片数） */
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

  /* ---------- 上传与导入进度（支持单文件与多文件串行批量导入） ---------- */

  /* 执行单个文件的上传并订阅 /api/import/progress/{task_id} 的 fetch SSE 实时节点进度 */
  async function uploadSingleItem(item, index, total, sharedOverrides) {
    var form = new FormData();
    form.append('file', item.file);
    Object.keys(sharedOverrides).forEach(function (key) {
      form.append(key, sharedOverrides[key]);
    });

    item.status = 'running';
    item.label = '上传中…';
    renderQueue();
    log('[' + (index + 1) + '/' + total + '] 开始导入：' + item.file.name);

    var res = await Auth.fetch('/api/import/upload', { method: 'POST', body: form });
    if (res.status === 401) {
      Auth.clear();
      location.replace('login.html');
      return { ok: false, authExpired: true };
    }
    if (!res.ok) {
      var errText = await KB.readError(res);
      item.status = 'error';
      item.label = '失败';
      renderQueue();
      log('[' + (index + 1) + '/' + total + '] 上传失败：' + errText);
      return { ok: false, message: errText };
    }

    var created = await res.json();
    log('[' + (index + 1) + '/' + total + '] 任务已创建：' + created.task_id);

    var stream = await Auth.fetch('/api/import/progress/' + encodeURIComponent(created.task_id));
    if (!stream.ok) {
      var streamErr = await KB.readError(stream);
      item.status = 'error';
      item.label = '失败';
      renderQueue();
      log('[' + (index + 1) + '/' + total + '] 进度连接失败：' + streamErr);
      return { ok: false, message: streamErr };
    }

    var outcome = { ok: false, message: '导入未返回终态' };
    await KB.readSSE(stream, {
      progress: function (data) {
        var pct = Number(data.progress || 0);
        var overall = Math.round(((index + pct / 100) / total) * 100);
        progressFill.style.width = overall + '%';
        item.label = '导入中 ' + pct + '%';
        renderQueue();
        log('[' + (index + 1) + '/' + total + ' · ' + pct + '%] ' + (data.message || data.node || ''));
      },
      final: function (data) {
        var overall = Math.round(((index + 1) / total) * 100);
        progressFill.style.width = overall + '%';
        var chunks = data.inserted_count === undefined ? '' : (' · ' + data.inserted_count + ' 切片');
        item.status = 'done';
        item.label = '已完成' + chunks;
        renderQueue();
        log('[' + (index + 1) + '/' + total + '] ' + (data.message || '导入完成'));
        outcome = { ok: true, message: data.message || '导入完成' };
      },
      error: function (data) {
        item.status = 'error';
        item.label = '失败';
        renderQueue();
        var msg = data.detail || data.message || '导入失败';
        log('[' + (index + 1) + '/' + total + '] 导入失败：' + msg);
        outcome = { ok: false, message: msg };
      }
    });
    return outcome;
  }

  /* 批量导入主入口：按队列顺序逐个串行上传并入库，每完成一份即时刷新台账与 KPI */
  async function upload() {
    if (!queueItems.length) {
      setMessage(uploadMessage, '请先选择需要导入的文件', true);
      return;
    }
    var pending = queueItems.filter(function (it) { return it.status !== 'done'; });
    if (!pending.length) {
      setMessage(uploadMessage, '队列中的文件已全部导入完成，请重新选择文件', false);
      return;
    }

    var multi = queueItems.length > 1;
    var sharedOverrides = {};
    ['doc_type', 'source_org', 'effective_date', 'status'].forEach(function (key) {
      var value = document.getElementById(key).value.trim();
      if (value) { sharedOverrides[key] = value; }
    });
    if (!multi) {
      var titleVal = fileTitleInput.value.trim();
      if (titleVal) { sharedOverrides.file_title = titleVal; }
    }

    isUploading = true;
    uploadBtn.disabled = true;
    uploadMessage.hidden = true;
    progressPanel.hidden = false;
    progressFill.style.width = '0%';
    progressLog.textContent = '';
    renderQueue();

    var successCount = 0;
    var failCount = 0;
    var lastMessage = '';
    try {
      for (var i = 0; i < pending.length; i++) {
        var result = await uploadSingleItem(pending[i], i, pending.length, sharedOverrides);
        if (result.authExpired) { return; }
        if (result.ok) {
          successCount += 1;
          lastMessage = result.message;
          loadDocuments();
          loadStats();
        } else {
          failCount += 1;
          lastMessage = result.message;
        }
      }
      progressFill.style.width = '100%';
      if (pending.length === 1) {
        setMessage(uploadMessage, lastMessage || (failCount ? '导入失败' : '导入完成'), failCount > 0);
      } else {
        setMessage(
          uploadMessage,
          '批量导入完成：成功 ' + successCount + ' 个，失败 ' + failCount + ' 个',
          failCount > 0
        );
      }
    } catch (err) {
      setMessage(uploadMessage, '网络异常，连接中断', true);
    } finally {
      isUploading = false;
      uploadBtn.disabled = false;
      fileInput.value = '';
      renderQueue();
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

  dropzone.addEventListener('click', function () { if (!isUploading) { fileInput.click(); } });
  fileInput.addEventListener('change', function () { addFiles(fileInput.files); fileInput.value = ''; });
  dropzone.addEventListener('dragover', function (event) {
    event.preventDefault();
    if (!isUploading) { dropzone.classList.add('dragover'); }
  });
  dropzone.addEventListener('dragleave', function () { dropzone.classList.remove('dragover'); });
  dropzone.addEventListener('drop', function (event) {
    event.preventDefault();
    dropzone.classList.remove('dragover');
    if (event.dataTransfer.files.length) { addFiles(event.dataTransfer.files); }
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