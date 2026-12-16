/*
 * Admin form submission for slow connections.
 *
 * 1. Changed fields only: on the change page of an existing object, fields the user did
 *    not touch are not sent. Their names go in "_unchanged_fields" and the server fills
 *    them in from the database (myHomePage/partial_save.py). Inline formsets and any
 *    control outside a Django field row are always sent in full.
 * 2. Upload progress: a POST form with chosen files is sent by XMLHttpRequest so the
 *    overlay can show "x MB of y MB, 42%" and offer Cancel. A redirect after saving
 *    comes back as {"redirect": url} (X-Upload-Progress header) and the page goes there;
 *    any other answer (validation errors, ...) replaces the page, as a normal submit would.
 */
(function () {
  'use strict';

  var zh = (document.documentElement.lang || '').toLowerCase().indexOf('zh') === 0 ||
    /^\/zh(-hans|-cn)?\//.test(window.location.pathname);
  var T = zh ? {
    uploading: '正在上传…',
    processing: '上传完成，服务器正在处理…',
    saving: '正在保存…',
    of: ' / ',
    cancel: '取消上传',
    failed: '上传失败：网络中断或服务器无响应，请重试。',
    cancelled: '已取消上传。'
  } : {
    uploading: 'Uploading…',
    processing: 'Upload complete, processing on the server…',
    saving: 'Saving…',
    of: ' of ',
    cancel: 'Cancel upload',
    failed: 'Upload failed: the connection dropped or the server did not answer. Please try again.',
    cancelled: 'Upload cancelled.'
  };

  var SKIP_NAMES = /^(csrfmiddlewaretoken|_save|_continue|_addanother|_saveasnew|_saveasdraft|_unchanged_fields)$/;
  var snapshots = new WeakMap();  // form -> { fieldName: serialised value }
  var busy = false;

  // ------------------------------------------------------------ changed fields only
  function isChangePage(form) {
    return document.body.classList.contains('change-form') &&
      /\/change\/?$/.test(window.location.pathname) &&
      form.matches('form[id$="_form"]') &&
      (form.getAttribute('method') || '').toLowerCase() === 'post';
  }

  function fieldNameOf(control) {
    if (control.closest('.inline-group, .js-inline-admin-formset')) return null;
    var el = control.parentElement;
    while (el && el !== control.form) {
      // Only Django's own field containers: other scripts add wrappers such as
      // "field-with-actions" that are not field names.
      if (el.classList && (el.classList.contains('form-row') || el.classList.contains('fieldBox'))) {
        for (var i = 0; i < el.classList.length; i++) {
          var match = /^field-(.+)$/.exec(el.classList[i]);
          // A row holding several fields (fieldBox) is ambiguous: keep climbing only
          // from a single-field element.
          if (match && (el.classList.contains('fieldBox') || countFieldClasses(el) === 1)) return match[1];
        }
      }
      el = el.parentElement;
    }
    return null;
  }

  function countFieldClasses(el) {
    var n = 0;
    for (var i = 0; i < el.classList.length; i++) if (/^field-/.test(el.classList[i])) n++;
    return n;
  }

  function controlValue(c) {
    var type = (c.type || '').toLowerCase();
    if (type === 'checkbox' || type === 'radio') return c.checked ? '1:' + c.value : '0';
    if (type === 'file') return 'files:' + (c.files ? c.files.length : 0);
    if (c.tagName === 'SELECT') {
      return Array.prototype.filter.call(c.options, function (o) { return o.selected; })
        .map(function (o) { return o.value; }).join('\u0001');
    }
    return c.value;
  }

  function groups(form) {
    var result = {};
    Array.prototype.forEach.call(form.elements, function (c) {
      if (!c.name || SKIP_NAMES.test(c.name) || /^(submit|button|reset|image)$/i.test(c.type || '')) return;
      var field = fieldNameOf(c);
      if (!field) return;
      (result[field] = result[field] || []).push(c);
    });
    return result;
  }

  function serialise(controls) {
    return JSON.stringify(controls.map(function (c) { return [c.name, c.disabled, controlValue(c)]; }));
  }

  function takeSnapshot(form) {
    var g = groups(form);
    var snap = {};
    Object.keys(g).forEach(function (name) { snap[name] = serialise(g[name]); });
    snapshots.set(form, snap);
  }

  // Disables the controls of untouched fields; returns a function that re-enables them.
  function omitUnchanged(form) {
    var snap = snapshots.get(form);
    var old = form.querySelector('input[name="_unchanged_fields"]');
    if (old) old.remove();
    if (!snap || !isChangePage(form)) return function () {};
    var g = groups(form);
    var omitted = [];
    var disabled = [];
    Object.keys(g).forEach(function (name) {
      if (snap[name] === undefined || snap[name] !== serialise(g[name])) return;
      omitted.push(name);
      g[name].forEach(function (c) {
        if (!c.disabled) { c.disabled = true; disabled.push(c); }
      });
    });
    if (omitted.length) {
      var marker = document.createElement('input');
      marker.type = 'hidden';
      marker.name = '_unchanged_fields';
      marker.value = omitted.join(',');
      form.appendChild(marker);
    }
    return function restore() {
      disabled.forEach(function (c) { c.disabled = false; });
      var m = form.querySelector('input[name="_unchanged_fields"]');
      if (m) m.remove();
    };
  }

  // ------------------------------------------------------------ upload progress
  function chosenBytes(form) {
    var total = 0;
    var any = false;
    form.querySelectorAll('input[type="file"]').forEach(function (input) {
      if (input.disabled || !input.files) return;
      Array.prototype.forEach.call(input.files, function (f) { any = true; total += f.size; });
    });
    return any ? total : -1;
  }

  function size(bytes) {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(0) + ' KB';
    return (bytes / 1024 / 1024).toFixed(bytes < 100 * 1024 * 1024 ? 1 : 0) + ' MB';
  }

  function progressUI() {
    var card = document.querySelector('#page-loader .page-loader-card');
    if (!card) return null;
    var box = card.querySelector('.upload-progress');
    if (!box) {
      box = document.createElement('div');
      box.className = 'upload-progress';
      box.innerHTML = '<div class="upload-progress-track"><div class="upload-progress-bar"></div></div>' +
        '<div class="upload-progress-meta"></div><button type="button" class="upload-progress-cancel"></button>';
      card.appendChild(box);
    }
    box.querySelector('.upload-progress-cancel').textContent = T.cancel;
    return box;
  }

  function setProgress(box, loaded, total) {
    if (!box) return;
    var pct = total ? Math.min(100, Math.floor(loaded * 100 / total)) : 0;
    box.classList.remove('is-processing');
    box.querySelector('.upload-progress-bar').style.width = pct + '%';
    box.querySelector('.upload-progress-meta').textContent = size(loaded) + T.of + size(total) + ' · ' + pct + '%';
  }

  function clearProgress() {
    var box = document.querySelector('#page-loader .upload-progress');
    if (box) box.remove();
  }

  function notify(message) {
    var host = document.querySelector('#content') || document.body;
    var list = document.createElement('ul');
    list.className = 'messagelist upload-progress-message';
    var item = document.createElement('li');
    item.className = 'error';
    item.textContent = message;
    list.appendChild(item);
    host.insertBefore(list, host.firstChild);
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  function upload(form, data, totalBytes) {
    busy = true;
    var xhr = new XMLHttpRequest();
    var box = null;

    function fail(message) {
      busy = false;
      clearProgress();
      if (window.PageLoader) window.PageLoader.hide();
      document.body.classList.remove('admin-save-in-progress');
      form.removeAttribute('aria-busy');
      form.querySelectorAll('button[type=submit], input[type=submit]').forEach(function (b) { b.disabled = false; });
      notify(message);
    }

    xhr.open('POST', form.action || window.location.href);
    xhr.setRequestHeader('X-Upload-Progress', '1');
    xhr.upload.addEventListener('progress', function (e) {
      setProgress(box, e.loaded, e.lengthComputable ? e.total : totalBytes);
    });
    xhr.upload.addEventListener('load', function () {
      if (!box) return;
      setProgress(box, 1, 1);
      box.classList.add('is-processing');
      box.querySelector('.upload-progress-meta').textContent = T.processing;
    });
    xhr.addEventListener('load', function () {
      var type = xhr.getResponseHeader('Content-Type') || '';
      if (type.indexOf('application/json') === 0) {
        try {
          var answer = JSON.parse(xhr.responseText);
          if (answer && answer.redirect) { window.location.assign(answer.redirect); return; }
        } catch (err) { /* fall through: show it like a page */ }
      }
      if (xhr.responseURL && xhr.responseURL !== window.location.href) {
        try { window.history.replaceState(null, '', xhr.responseURL); } catch (err) { /* cross-origin */ }
      }
      document.open();
      document.write(xhr.responseText);
      document.close();
    });
    xhr.addEventListener('error', function () { fail(T.failed); });
    xhr.addEventListener('timeout', function () { fail(T.failed); });
    xhr.addEventListener('abort', function () { fail(T.cancelled); });

    // After save_overlay.js / page-loader.js have reacted to the (cancelled) submit event.
    window.setTimeout(function () {
      if (window.PageLoader) {
        window.PageLoader.show({ title: T.uploading, text: '', immediate: true, persist: true });
      }
      box = progressUI();
      if (box) {
        box.querySelector('.upload-progress-cancel').addEventListener('click', function () { xhr.abort(); });
        setProgress(box, 0, totalBytes);
      }
      xhr.send(data);
    }, 0);
  }

  function formDataFor(form, submitter) {
    var data;
    try {
      data = submitter ? new FormData(form, submitter) : new FormData(form);
    } catch (err) {
      data = new FormData(form);
      if (submitter && submitter.name) data.append(submitter.name, submitter.value || '');
    }
    return data;
  }

  // ------------------------------------------------------------ wiring
  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    if (busy) { event.preventDefault(); return; }
    if (event.defaultPrevented || (form.target && form.target !== '_self')) return;
    if ((form.getAttribute('method') || 'get').toLowerCase() !== 'post') return;

    var restore = omitUnchanged(form);
    var bytes = form.enctype === 'multipart/form-data' ? chosenBytes(form) : -1;
    if (bytes < 0 || !window.XMLHttpRequest || !window.FormData) {
      // Normal navigation; the browser has not read the fields yet, so the omitted
      // controls stay disabled until the page is left (restored on back/forward).
      window.addEventListener('pageshow', restore, { once: true });
      return;
    }
    var data = formDataFor(form, event.submitter);
    restore();
    event.preventDefault();
    upload(form, data, bytes);
  });

  // Snapshot field values as delivered by the server, before the user edits anything.
  function init() {
    document.querySelectorAll('form').forEach(function (form) {
      if (isChangePage(form)) takeSnapshot(form);
    });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
}());
