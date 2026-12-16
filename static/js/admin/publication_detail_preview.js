/*
 * Publication change form: "Preview" for the detail content fields and the
 * "AI Generate" dialog.
 *
 * AI flow (one dialog, mounted inside #container so the admin button styles apply):
 *   choose model -> Generate -> review (English / Chinese side by side) ->
 *   optional: Edit (Markdown) / Revise with feedback -> Save to publication.
 * Long calls show a spinner with elapsed time and can be cancelled; buttons are disabled
 * while busy; a failed revision keeps the previous result; Esc / x / backdrop close it.
 */
(function () {
  'use strict';

  function isZh() {
    return /^\/zh/i.test(window.location.pathname || '');
  }

  function chineseEnabled() {
    return window.HOMEPAGE_ADMIN_CHINESE_ENABLED !== false;
  }

  var ZH = isZh();
  var msg = {
    preview: ZH ? '预览' : 'Preview',
    aiGenerate: ZH ? 'AI 生成' : 'AI Generate',
    rendering: ZH ? '生成中…' : 'Rendering...',
    title: ZH ? 'AI 生成论文详情' : 'AI Publication Detail',
    model: ZH ? '模型' : 'Model',
    generate: ZH ? '生成' : 'Generate',
    regenerate: ZH ? '重新生成' : 'Regenerate',
    loadingModels: ZH ? '正在读取可用模型…' : 'Loading models...',
    noProvider: ZH ? '没有可用的 AI 模型：请先在“AI 配置”中添加并启用一个模型。' : 'No AI model available: add and enable one under AI Configurations first.',
    lastCheckFailed: ZH ? '上次检测失败' : 'last check failed',
    defaultMark: ZH ? '默认' : 'default',
    generating: ZH ? '正在读取论文信息和文件，并调用模型生成…' : 'Reading the publication and its files, generating with the model...',
    revising: ZH ? '正在按意见修改…' : 'Revising with your feedback...',
    elapsed: ZH ? '已用时 {s} 秒' : '{s}s elapsed',
    saving: ZH ? '正在保存…' : 'Saving...',
    saved: ZH ? '已保存到详情内容，并开启详情页。' : 'Saved to the detail content; the detail page is enabled.',
    cancelled: ZH ? '已取消。' : 'Cancelled.',
    failed: ZH ? '操作失败' : 'Operation failed',
    needsSaved: ZH ? '请先保存该论文条目，再使用 AI 生成。' : 'Save this publication first, then use AI generation.',
    en: 'English',
    zh: '中文',
    edit: ZH ? '编辑' : 'Edit',
    doneEditing: ZH ? '完成编辑' : 'Done editing',
    feedbackLabel: ZH ? '修改意见' : 'Feedback',
    feedbackPlaceholder: ZH ? '例如：更突出方法贡献，压缩背景介绍。' : 'e.g. emphasise the method contributions and shorten the background.',
    revise: ZH ? '按意见修改' : 'Revise',
    cancel: ZH ? '取消' : 'Cancel',
    close: ZH ? '关闭' : 'Close',
    save: ZH ? '保存到论文' : 'Save to publication',
    empty: ZH ? '（无内容）' : '(empty)',
    confirmClose: ZH ? '生成还在进行中，确定取消并关闭吗？' : 'Generation is still running. Cancel it and close?',
    discard: ZH ? '生成的内容尚未保存，确定关闭吗？' : 'The generated content has not been saved. Close anyway?'
  };

  // ------------------------------------------------------------------ helpers

  function csrfToken() {
    var field = document.querySelector("input[name='csrfmiddlewaretoken']");
    if (field && field.value) return field.value;
    var match = document.cookie.match(/(?:^|;\s*)myhomepage_csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : '';
  }

  function adminPublicationUrl(action) {
    var match = (window.location.pathname || '').match(/^(.*\/publication\/)([^/]+)\/change\/?$/);
    if (!match) return '';
    return match[1] + match[2] + '/' + action + '/';
  }

  function previewUrl() {
    var marker = '/publication/';
    var path = window.location.pathname;
    var idx = path.indexOf(marker);
    if (idx < 0) return '';
    return path.slice(0, idx + marker.length) + 'preview-detail/';
  }

  function readJson(response) {
    return response.json().catch(function () { return {}; }).then(function (data) {
      if (!response.ok) throw new Error(data.error || data.detail || (response.status + ' ' + response.statusText));
      return data;
    });
  }

  function postJson(url, payload, signal) {
    return fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      signal: signal,
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
      body: JSON.stringify(payload || {})
    }).then(readJson);
  }

  function postForm(url, payload) {
    var body = new URLSearchParams();
    Object.keys(payload || {}).forEach(function (key) { body.append(key, payload[key]); });
    return fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: {
        'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8',
        'X-CSRFToken': csrfToken()
      },
      body: body.toString()
    }).then(readJson);
  }

  function fieldValue(id) {
    var el = document.getElementById(id);
    return el ? el.value || '' : '';
  }

  function metadataFromForm() {
    return {
      title: fieldValue('id_title'),
      authors: fieldValue('id_authors'),
      journal: fieldValue('id_journal'),
      year: fieldValue('id_year'),
      date: fieldValue('id_date'),
      doi: fieldValue('id_doi'),
      url: fieldValue('id_url'),
      keywords: fieldValue('id_keywords'),
      raw_bibtex: fieldValue('id_raw_bibtex')
    };
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function button(label, className) {
    var b = el('button', 'button ' + (className || ''), label);
    b.type = 'button';
    return b;
  }

  function storeGet(key) {
    try { return window.localStorage.getItem(key); } catch (e) { return null; }
  }

  function storeSet(key, value) {
    try { window.localStorage.setItem(key, value); } catch (e) { /* ignore */ }
  }

  // ------------------------------------------------------------------ AI dialog

  var dialog = null;

  function buildDialog() {
    var d = { state: 'idle', result: null, editing: false, controller: null, timer: null, dirty: false };

    d.mask = el('div', 'ai-gen-mask');
    d.mask.hidden = true;
    d.box = el('div', 'ai-gen-dialog');
    d.box.setAttribute('role', 'dialog');
    d.box.setAttribute('aria-modal', 'true');
    d.box.setAttribute('aria-labelledby', 'ai-gen-title');
    d.mask.appendChild(d.box);

    var head = el('div', 'ai-gen-head');
    var h = el('h2', '', msg.title);
    h.id = 'ai-gen-title';
    d.closeBtn = el('button', 'ai-gen-close', '×');
    d.closeBtn.type = 'button';
    d.closeBtn.setAttribute('aria-label', msg.close);
    head.appendChild(h);
    head.appendChild(d.closeBtn);
    d.box.appendChild(head);

    var body = el('div', 'ai-gen-body');
    d.box.appendChild(body);

    d.setup = el('div', 'ai-gen-setup');
    var label = el('label', 'ai-gen-model');
    label.appendChild(el('span', '', msg.model));
    d.select = el('select');
    label.appendChild(d.select);
    d.setup.appendChild(label);
    d.generateBtn = button(msg.generate, 'ai-gen-primary');
    d.setup.appendChild(d.generateBtn);
    body.appendChild(d.setup);

    d.status = el('div', 'ai-gen-status');
    d.status.setAttribute('role', 'status');
    d.spinner = el('span', 'ai-gen-spinner');
    d.statusText = el('span', 'ai-gen-status-text');
    d.elapsed = el('span', 'ai-gen-elapsed');
    d.status.appendChild(d.spinner);
    d.status.appendChild(d.statusText);
    d.status.appendChild(d.elapsed);
    body.appendChild(d.status);

    d.resultBox = el('div', 'ai-gen-result');
    d.resultBox.hidden = true;
    d.columns = el('div', 'ai-gen-columns' + (chineseEnabled() ? '' : ' is-single'));
    d.cols = {};
    [['en', msg.en], ['zh', msg.zh]].forEach(function (pair) {
      if (pair[0] === 'zh' && !chineseEnabled()) return;
      var col = el('section', 'ai-gen-col');
      col.appendChild(el('h3', '', pair[1]));
      var view = el('div', 'ai-gen-view publication-detail-preview-body');
      var editor = el('textarea', 'ai-gen-editor');
      editor.hidden = true;
      editor.spellcheck = false;
      editor.addEventListener('input', function () { d.dirty = true; });
      col.appendChild(view);
      col.appendChild(editor);
      d.columns.appendChild(col);
      d.cols[pair[0]] = { view: view, editor: editor };
    });
    d.resultBox.appendChild(d.columns);

    var fb = el('div', 'ai-gen-feedback');
    var fbLabel = el('label', '', msg.feedbackLabel);
    d.feedback = el('textarea');
    d.feedback.rows = 2;
    d.feedback.placeholder = msg.feedbackPlaceholder;
    fbLabel.appendChild(d.feedback);
    fb.appendChild(fbLabel);
    d.reviseBtn = button(msg.revise, 'ai-gen-secondary');
    fb.appendChild(d.reviseBtn);
    d.resultBox.appendChild(fb);
    body.appendChild(d.resultBox);

    var foot = el('div', 'ai-gen-foot');
    d.editBtn = button(msg.edit, 'ai-gen-secondary');
    d.cancelBtn = button(msg.close, 'ai-gen-secondary');
    d.saveBtn = button(msg.save, 'ai-gen-primary');
    foot.appendChild(d.editBtn);
    foot.appendChild(el('span', 'ai-gen-spacer'));
    foot.appendChild(d.cancelBtn);
    foot.appendChild(d.saveBtn);
    d.box.appendChild(foot);
    d.foot = foot;

    // Inside #container: the admin theme styles .button there.
    (document.getElementById('container') || document.body).appendChild(d.mask);

    d.closeBtn.addEventListener('click', function () { requestClose(d); });
    d.cancelBtn.addEventListener('click', function () {
      if (d.state === 'generating') cancelRequest(d); else requestClose(d);
    });
    d.mask.addEventListener('mousedown', function (event) {
      if (event.target === d.mask) requestClose(d);
    });
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape' && !d.mask.hidden) {
        event.preventDefault();
        requestClose(d);
      }
    });
    d.select.addEventListener('change', function () { storeSet('aiGen.provider', d.select.value); });
    d.generateBtn.addEventListener('click', function () { generate(d, ''); });
    d.reviseBtn.addEventListener('click', function () {
      var text = d.feedback.value.trim();
      if (!text) { d.feedback.focus(); return; }
      generate(d, text);
    });
    d.editBtn.addEventListener('click', function () { toggleEdit(d); });
    d.saveBtn.addEventListener('click', function () { save(d); });
    return d;
  }

  function setStatus(d, text, kind) {
    d.statusText.textContent = text || '';
    d.status.className = 'ai-gen-status' + (kind ? ' is-' + kind : '');
    d.status.hidden = !text;
  }

  function startTimer(d) {
    var started = Date.now();
    d.elapsed.textContent = '';
    d.timer = window.setInterval(function () {
      d.elapsed.textContent = msg.elapsed.replace('{s}', Math.round((Date.now() - started) / 1000));
    }, 1000);
  }

  function stopTimer(d) {
    if (d.timer) window.clearInterval(d.timer);
    d.timer = null;
    d.elapsed.textContent = '';
  }

  function setState(d, state) {
    d.state = state;
    var busy = state === 'generating' || state === 'saving' || state === 'loading';
    var hasResult = !!d.result;
    d.box.classList.toggle('is-busy', busy);
    d.generateBtn.disabled = busy || !d.select.options.length;
    d.select.disabled = busy;
    d.generateBtn.textContent = hasResult ? msg.regenerate : msg.generate;
    d.reviseBtn.disabled = busy || !hasResult;
    d.editBtn.disabled = busy || !hasResult;
    d.saveBtn.disabled = busy || !hasResult;
    d.feedback.disabled = busy;
    d.resultBox.hidden = !hasResult;
    d.editBtn.hidden = !hasResult;
    d.saveBtn.hidden = !hasResult;
    // While generating, "Cancel" stops the request; otherwise it closes the dialog.
    d.cancelBtn.textContent = state === 'generating' ? msg.cancel : msg.close;
    d.cancelBtn.disabled = state === 'saving';
  }

  function currentMarkdown(d) {
    var out = { detail_content: '', detail_content_zh: '' };
    if (!d.result) return out;
    out.detail_content = d.editing ? d.cols.en.editor.value : d.result.detail_content;
    out.detail_content_zh = d.cols.zh
      ? (d.editing ? d.cols.zh.editor.value : d.result.detail_content_zh)
      : (d.result.detail_content_zh || '');
    return out;
  }

  function showResult(d, data) {
    d.result = {
      detail_content: data.detail_content || '',
      detail_content_zh: data.detail_content_zh || ''
    };
    d.cols.en.view.innerHTML = data.html || '';  // server-rendered Markdown (raw HTML escaped)
    if (!data.html) d.cols.en.view.textContent = msg.empty;
    if (d.cols.zh) {
      d.cols.zh.view.innerHTML = data.html_zh || '';
      if (!data.html_zh) d.cols.zh.view.textContent = msg.empty;
    }
    d.dirty = true;
    setEditing(d, false);
  }

  function setEditing(d, editing) {
    d.editing = editing;
    Object.keys(d.cols).forEach(function (key) {
      var col = d.cols[key];
      if (editing) {
        col.editor.value = key === 'en' ? d.result.detail_content : d.result.detail_content_zh;
      }
      col.view.hidden = editing;
      col.editor.hidden = !editing;
    });
    d.editBtn.textContent = editing ? msg.doneEditing : msg.edit;
  }

  function toggleEdit(d) {
    if (!d.result) return;
    if (!d.editing) {
      setEditing(d, true);
      d.cols.en.editor.focus();
      return;
    }
    // Leaving edit mode: keep the edits and re-render the previews.
    var md = currentMarkdown(d);
    d.result.detail_content = md.detail_content;
    d.result.detail_content_zh = md.detail_content_zh;
    var url = previewUrl();
    var renders = Object.keys(d.cols).map(function (key) {
      var text = key === 'en' ? md.detail_content : md.detail_content_zh;
      return postForm(url, { content: text }).then(function (res) {
        d.cols[key].view.innerHTML = res.html || '';
        if (!res.html) d.cols[key].view.textContent = msg.empty;
      });
    });
    setState(d, 'loading');
    Promise.all(renders).catch(function (error) {
      setStatus(d, error.message || msg.failed, 'error');
    }).then(function () {
      setEditing(d, false);
      setState(d, 'ready');
    });
  }

  function generate(d, feedback) {
    var url = adminPublicationUrl('generate-detail');
    if (!url || !d.select.value) return;
    var previous = d.result ? currentMarkdown(d) : {};
    d.controller = window.AbortController ? new AbortController() : null;
    setState(d, 'generating');
    setStatus(d, feedback ? msg.revising : msg.generating, 'busy');
    startTimer(d);
    postJson(url, {
      provider_id: d.select.value,
      metadata: metadataFromForm(),
      feedback: feedback || '',
      previous: previous
    }, d.controller && d.controller.signal).then(function (data) {
      showResult(d, data);
      d.feedback.value = '';
      setStatus(d, '', '');
    }).catch(function (error) {
      // A failed revision keeps the previous result on screen.
      if (error && error.name === 'AbortError') {
        setStatus(d, msg.cancelled, '');
      } else {
        setStatus(d, (error && error.message) || msg.failed, 'error');
      }
    }).then(function () {
      stopTimer(d);
      d.controller = null;
      setState(d, 'ready');
    });
  }

  function cancelRequest(d) {
    if (d.controller) d.controller.abort();
  }

  function save(d) {
    if (!d.result) return;
    var md = currentMarkdown(d);
    var payload = { detail_content: md.detail_content };
    if (chineseEnabled()) payload.detail_content_zh = md.detail_content_zh;
    setState(d, 'saving');
    setStatus(d, msg.saving, 'busy');
    postJson(adminPublicationUrl('save-detail'), payload).then(function () {
      var enField = document.getElementById('id_detail_content');
      var zhField = document.getElementById('id_detail_content_zh');
      var enableField = document.getElementById('id_enable_detail');
      if (enField) enField.value = md.detail_content;
      if (zhField && chineseEnabled()) zhField.value = md.detail_content_zh;
      if (enableField) enableField.checked = true;
      d.dirty = false;
      close(d);
      flashNote(msg.saved);
      [enField, zhField].forEach(function (field) {
        if (!field) return;
        field.classList.add('ai-gen-updated');
        window.setTimeout(function () { field.classList.remove('ai-gen-updated'); }, 2500);
      });
    }).catch(function (error) {
      setStatus(d, (error && error.message) || msg.failed, 'error');
      setState(d, 'ready');
    });
  }

  function requestClose(d) {
    if (d.state === 'saving') return;
    if (d.state === 'generating') {
      if (!window.confirm(msg.confirmClose)) return;
      cancelRequest(d);
    } else if (d.result && d.dirty && !window.confirm(msg.discard)) {
      return;
    }
    close(d);
  }

  function close(d) {
    d.mask.hidden = true;
    document.documentElement.classList.remove('ai-gen-open');
    if (d.opener) d.opener.focus();
  }

  function loadProviders(d) {
    var url = adminPublicationUrl('ai-providers');
    setState(d, 'loading');
    setStatus(d, msg.loadingModels, 'busy');
    fetch(url, { credentials: 'same-origin' }).then(readJson).then(function (data) {
      var providers = data.providers || [];
      d.select.innerHTML = '';
      providers.forEach(function (p) {
        var option = el('option');
        option.value = String(p.id);
        var bits = [p.name + ' · ' + (p.model_name || p.provider)];
        if (p.is_default) bits.push(msg.defaultMark);
        if (p.last_check_ok === false) bits.push(msg.lastCheckFailed);
        option.textContent = bits.join(' — ');
        d.select.appendChild(option);
      });
      var remembered = storeGet('aiGen.provider');
      if (remembered && d.select.querySelector('option[value="' + remembered + '"]')) d.select.value = remembered;
      setStatus(d, providers.length ? '' : msg.noProvider, providers.length ? '' : 'error');
    }).catch(function (error) {
      setStatus(d, (error && error.message) || msg.failed, 'error');
    }).then(function () {
      setState(d, 'ready');
    });
  }

  function openDialog(opener) {
    if (!adminPublicationUrl('ai-providers')) {
      window.alert(msg.needsSaved);
      return;
    }
    if (!dialog) dialog = buildDialog();
    var d = dialog;
    d.opener = opener;
    d.result = null;
    d.dirty = false;
    d.feedback.value = '';
    setEditing(d, false);
    d.mask.hidden = false;
    document.documentElement.classList.add('ai-gen-open');
    loadProviders(d);
    window.setTimeout(function () { d.select.focus(); }, 0);
  }

  function flashNote(text) {
    var anchor = document.querySelector('.publication-detail-ai-button');
    if (!anchor) return;
    var note = el('span', 'ai-gen-note', text);
    anchor.parentNode.appendChild(note);
    window.setTimeout(function () { note.remove(); }, 5000);
  }

  // ------------------------------------------------------------------ Markdown preview

  var previewMask = null;

  function ensurePlainPreviewModal() {
    if (previewMask) return previewMask;
    previewMask = el('div', 'publication-detail-preview-mask');
    previewMask.id = 'publication-plain-preview-mask';
    previewMask.innerHTML = [
      '<div class="publication-detail-preview-panel">',
      '<div class="publication-detail-preview-head">',
      '<h3></h3>',
      '<button type="button" class="publication-detail-preview-close">&times;</button>',
      '</div>',
      '<div class="publication-plain-preview-body publication-detail-preview-body"></div>',
      '</div>'
    ].join('');
    previewMask.querySelector('h3').textContent = ZH ? '详情内容预览' : 'Detail Content Preview';
    previewMask.querySelector('.publication-detail-preview-close').setAttribute('aria-label', msg.close);
    document.body.appendChild(previewMask);
    previewMask.addEventListener('click', function (event) {
      if (event.target === previewMask || event.target.classList.contains('publication-detail-preview-close')) {
        previewMask.style.display = 'none';
      }
    });
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') previewMask.style.display = 'none';
    });
    return previewMask;
  }

  function previewField(textarea, btn) {
    var url = previewUrl();
    if (!url) return;
    btn.disabled = true;
    var oldText = btn.textContent;
    btn.textContent = msg.rendering;
    postForm(url, { content: textarea.value || '' })
      .then(function (data) {
        var mask = ensurePlainPreviewModal();
        mask.style.display = 'flex';
        var target = mask.querySelector('.publication-plain-preview-body');
        target.innerHTML = data.html || '';
        if (!data.html) target.textContent = msg.empty;
      })
      .catch(function (error) {
        var mask = ensurePlainPreviewModal();
        mask.style.display = 'flex';
        mask.querySelector('.publication-plain-preview-body').textContent = error.message || msg.failed;
      })
      .then(function () {
        btn.disabled = false;
        btn.textContent = oldText;
      });
  }

  // Keep the action row in the same column as the field: when the label sits beside the
  // field (wide screens), a row appended to the flex row would wrap back under the label.
  function placeRowUnderField(textarea, row) {
    var column = el('div', 'field-with-actions');
    column.style.cssText = 'display:flex;flex-direction:column;align-items:flex-start;min-width:0;max-width:100%;';
    textarea.parentNode.insertBefore(column, textarea);
    column.appendChild(textarea);
    column.appendChild(row);
  }

  function ensureActionRow(textarea, withAi) {
    if (!textarea || textarea.dataset.previewReady) return;
    textarea.dataset.previewReady = '1';

    var row = el('div', 'publication-detail-action-row');
    var control = textarea.parentNode ? textarea.parentNode.querySelector('.auto-translate-control') : null;
    if (control) row.appendChild(control);

    var previewButton = button(msg.preview, 'publication-detail-preview-button');
    previewButton.addEventListener('click', function () { previewField(textarea, previewButton); });
    row.appendChild(previewButton);

    // One "AI Generate" button: it writes both languages at once.
    if (withAi) {
      var aiButton = button(msg.aiGenerate, 'publication-detail-ai-button');
      aiButton.addEventListener('click', function () { openDialog(aiButton); });
      row.appendChild(aiButton);
    }
    placeRowUnderField(textarea, row);
  }

  document.addEventListener('DOMContentLoaded', function () {
    window.setTimeout(function () {
      ensureActionRow(document.getElementById('id_detail_content'), true);
      if (chineseEnabled()) ensureActionRow(document.getElementById('id_detail_content_zh'), false);
    }, 0);
  });
})();
