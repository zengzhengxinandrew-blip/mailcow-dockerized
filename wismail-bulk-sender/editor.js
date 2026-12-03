(function () {
  'use strict';

  const form = document.getElementById('template-form');
  if (!form) return;
  const source = document.getElementById('body-html');
  const visual = document.getElementById('visual-panel');
  const editor = document.getElementById('visual-editor');
  const status = document.getElementById('editor-status');
  const plain = document.getElementById('body-text');
  const textMode = document.getElementById('text-mode');
  const textModeStatus = document.getElementById('text-mode-status');
  const modeButtons = Array.from(form.querySelectorAll('[data-editor-mode]'));
  const allowed = new Set(['p', 'br', 'div', 'span', 'strong', 'b', 'em', 'i', 'u', 's', 'font',
    'h1', 'h2', 'h3', 'blockquote', 'ul', 'ol', 'li', 'a', 'hr', 'img',
    'table', 'thead', 'tbody', 'tr', 'td', 'th']);
  const discarded = new Set(['script', 'style', 'iframe', 'object', 'embed', 'svg',
    'math', 'form', 'input', 'button', 'video', 'audio', 'link', 'meta']);
  let mode = 'source';
  const advancedLink = document.querySelector('.template-nav a[href="#template-advanced"]');
  if (advancedLink) advancedLink.addEventListener('click', () => {
    document.getElementById('template-advanced').open = true;
  });
  let lastRange = null;
  document.addEventListener('selectionchange', () => {
    const selection = window.getSelection();
    if (selection && selection.rangeCount && editor.contains(selection.anchorNode)) {
      lastRange = selection.getRangeAt(0).cloneRange();
    }
  });
  function restoreRange() {
    if (!lastRange || !editor.contains(lastRange.commonAncestorContainer)) return;
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(lastRange);
  }

  if (!source.value.trim() && plain.value.trim()) {
    const wrapper = document.createElement('div');
    wrapper.textContent = plain.value;
    source.value = '<p>' + wrapper.innerHTML.replace(/\r?\n/g, '<br>') + '</p>';
  }

  function textFromHtml(raw) {
    const template = document.createElement('template');
    template.innerHTML = raw;
    const parts = [];
    function visit(node) {
      if (node.nodeType === Node.TEXT_NODE) { parts.push(node.nodeValue); return; }
      if (node.nodeType !== Node.ELEMENT_NODE) return;
      const tag = node.tagName.toLowerCase();
      if (discarded.has(tag)) return;
      if (tag === 'br') { parts.push('\n'); return; }
      if (tag === 'img') {
        const alt = (node.getAttribute('alt') || '').trim();
        if (alt) parts.push('[图片：' + alt + ']');
        return;
      }
      const block = ['p', 'div', 'h1', 'h2', 'h3', 'blockquote', 'ul', 'ol', 'li', 'tr'].includes(tag);
      if (block) parts.push('\n');
      if (tag === 'li') parts.push('- ');
      Array.from(node.childNodes).forEach(visit);
      if (tag === 'td' || tag === 'th') parts.push('  |  ');
      if (tag === 'a') {
        const href = safeLink(node.getAttribute('href') || '');
        if (href && node.textContent.trim() !== href) parts.push(' (' + href + ')');
      }
      if (block) parts.push('\n');
    }
    Array.from(template.content.childNodes).forEach(visit);
    return parts.join('').split(/\r?\n/).map(line => line.replace(/[ \t]+/g, ' ').trim())
      .join('\n').replace(/\n{3,}/g, '\n\n').trim();
  }

  function refreshPlainText() {
    if (textMode.value === 'auto') plain.value = textFromHtml(mode === 'visual' ? editor.innerHTML : source.value);
    plain.readOnly = textMode.value !== 'manual';
    textModeStatus.textContent = textMode.value === 'manual' ? '手动版本：修改正文后请核对纯文本' : '自动生成';
  }

  document.getElementById('text-edit').addEventListener('click', () => {
    refreshPlainText();
    textMode.value = 'manual';
    refreshPlainText();
    plain.focus();
  });
  document.getElementById('text-regenerate').addEventListener('click', () => {
    textMode.value = 'auto';
    refreshPlainText();
  });

  function safeLink(raw) {
    const value = raw.trim();
    if (!/^(https?:\/\/|mailto:)/i.test(value) || /[\x00-\x20\\]/.test(value)) return '';
    try {
      const url = new URL(value);
      if (!['http:', 'https:', 'mailto:'].includes(url.protocol)) return '';
      if (url.protocol !== 'mailto:' && (!url.hostname || url.username || url.password)) return '';
      return value;
    } catch (_error) {
      return '';
    }
  }

  function safeImage(raw) {
    const value = raw.trim();
    if (!/^https:\/\//i.test(value) || /[\x00-\x20\\]/.test(value)) return '';
    try {
      const url = new URL(value);
      return url.protocol === 'https:' && url.hostname && !url.username && !url.password ? value : '';
    } catch (_error) {
      return '';
    }
  }

  function safeStyle(raw) {
    const safe = [];
    raw.split(';').forEach(part => {
      const split = part.indexOf(':');
      if (split < 0) return;
      const key = part.slice(0, split).trim().toLowerCase();
      const value = part.slice(split + 1).trim();
      if (key === 'text-align' && /^(left|center|right|justify)$/i.test(value)) safe.push(key + ':' + value);
      if (key === 'font-family' && /^(Arial|Georgia|Microsoft YaHei)(,\s*(sans-serif|serif))?$/i.test(value)) safe.push(key + ':' + value);
      if (key === 'font-size' && /^(1[0-9]|[2-4][0-9])px$/i.test(value)) safe.push(key + ':' + value);
      if (['color', 'background-color'].includes(key) &&
          (/^#[0-9a-f]{3}([0-9a-f]{3})?$/i.test(value) || /^rgb\(\d{1,3},\s*\d{1,3},\s*\d{1,3}\)$/i.test(value))) {
        safe.push(key + ':' + value);
      }
    });
    return safe.join(';');
  }

  function cleanHtml(raw) {
    const parsed = document.createElement('template');
    parsed.innerHTML = raw;
    const output = document.createElement('div');
    let changed = false;

    function copy(node, parent) {
      if (node.nodeType === Node.TEXT_NODE) {
        parent.appendChild(document.createTextNode(node.nodeValue));
        return;
      }
      if (node.nodeType !== Node.ELEMENT_NODE) {
        changed = true;
        return;
      }
      const tag = node.tagName.toLowerCase();
      if (discarded.has(tag)) {
        changed = true;
        return;
      }
      if (!allowed.has(tag)) {
        changed = true;
        Array.from(node.childNodes).forEach(child => copy(child, parent));
        return;
      }
      const element = document.createElement(tag);
      if (tag === 'a') {
        const href = safeLink(node.getAttribute('href') || '');
        if (href) element.setAttribute('href', href);
        else if (node.hasAttribute('href')) changed = true;
      }
      if (tag === 'img') {
        const src = safeImage(node.getAttribute('src') || '');
        if (!src) { changed = true; return; }
        element.setAttribute('src', src);
        element.setAttribute('alt', (node.getAttribute('alt') || '').slice(0, 200));
        const width = Number(node.getAttribute('width'));
        if (Number.isInteger(width) && width >= 100 && width <= 800) element.setAttribute('width', String(width));
      }
      if (tag === 'font') {
        const face = node.getAttribute('face') || '';
        const color = node.getAttribute('color') || '';
        const size = node.getAttribute('size') || '';
        if (/^(Arial|Georgia|Microsoft YaHei)$/i.test(face)) element.setAttribute('face', face);
        if (/^#[0-9a-f]{3}([0-9a-f]{3})?$/i.test(color)) element.setAttribute('color', color);
        if (/^[1-5]$/.test(size)) element.setAttribute('size', size);
      }
      if (tag === 'table') {
        element.setAttribute('border', '1');
        element.setAttribute('cellpadding', '8');
        element.setAttribute('width', '100%');
      }
      const style = safeStyle(node.getAttribute('style') || '');
      if (style) element.setAttribute('style', style);
      Array.from(node.attributes).forEach(attribute => {
        const name = attribute.name.toLowerCase();
        if ((tag === 'a' && name === 'href') ||
            (tag === 'img' && ['src', 'alt', 'width'].includes(name)) ||
            (tag === 'font' && ['face', 'color', 'size'].includes(name)) ||
            (tag === 'table' && ['border', 'cellpadding', 'width'].includes(name)) ||
            (name === 'style' && style)) return;
        changed = true;
      });
      Array.from(node.childNodes).forEach(child => copy(child, element));
      parent.appendChild(element);
    }

    Array.from(parsed.content.childNodes).forEach(node => copy(node, output));
    return { html: output.innerHTML, changed: changed };
  }

  function setMode(next) {
    if (next === mode) return;
    if (next === 'visual') {
      const cleaned = cleanHtml(source.value);
      if (cleaned.changed && !window.confirm('可视化编辑只保留基础排版和安全链接。切换后再保存会覆盖不支持的 HTML 内容，确定继续吗？')) return;
      editor.innerHTML = cleaned.html;
      source.hidden = true;
      visual.hidden = false;
      mode = 'visual';
      status.textContent = '可直接编辑排版；保存时会同步到 HTML 正文。';
    } else {
      source.value = cleanHtml(editor.innerHTML).html;
      source.hidden = false;
      visual.hidden = true;
      mode = 'source';
    }
    refreshPlainText();
    modeButtons.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.editorMode === mode)));
  }

  modeButtons.forEach(button => button.addEventListener('click', () => setMode(button.dataset.editorMode)));
  form.querySelectorAll('[data-editor-command], [data-editor-link]').forEach(button => {
    button.addEventListener('mousedown', event => event.preventDefault());
    button.addEventListener('click', () => {
      if (mode !== 'visual') return;
      const selection = window.getSelection();
      if (button.hasAttribute('data-editor-link')) {
        if (!selection || selection.isCollapsed || !editor.contains(selection.anchorNode)) {
          status.textContent = '先选中需要添加链接的文字。';
          return;
        }
        const range = selection.getRangeAt(0).cloneRange();
        const href = window.prompt('输入完整的 https://、http:// 或 mailto: 链接', 'https://');
        if (href === null) return;
        const safe = safeLink(href);
        if (!safe) {
          status.textContent = '链接需以 https://、http:// 或 mailto: 开头。';
          return;
        }
        editor.focus();
        selection.removeAllRanges();
        selection.addRange(range);
        document.execCommand('createLink', false, safe);
      } else {
        editor.focus();
        document.execCommand(button.dataset.editorCommand, false, button.dataset.editorValue || null);
      }
      status.textContent = '';
    });
  });

  function applyCommand(command, value) {
    if (mode !== 'visual') return;
    editor.focus();
    restoreRange();
    document.execCommand(command, false, value || null);
    refreshPlainText();
  }
  [['editor-font', 'fontName'], ['editor-size', 'fontSize'], ['editor-color', 'foreColor']].forEach(([id, command]) => {
    const control = document.getElementById(id);
    control.addEventListener('change', () => {
      if (control.value) applyCommand(command, control.value);
      if (control.tagName === 'SELECT') control.selectedIndex = 0;
    });
  });
  document.getElementById('editor-variable').addEventListener('change', event => {
    if (event.target.value) applyCommand('insertText', event.target.value);
    event.target.selectedIndex = 0;
  });
  document.getElementById('editor-symbol').addEventListener('click', () => {
    const value = window.prompt('输入需要插入的符号或表情', '✓');
    if (value && value.length <= 20) applyCommand('insertText', value);
  });
  document.getElementById('editor-table').addEventListener('click', () => {
    const rows = Number(window.prompt('表格行数（1–10）', '2'));
    const columns = Number(window.prompt('表格列数（1–8）', '2'));
    if (!Number.isInteger(rows) || rows < 1 || rows > 10 ||
        !Number.isInteger(columns) || columns < 1 || columns > 8) {
      status.textContent = '表格行数为 1–10，列数为 1–8。';
      return;
    }
    const body = Array.from({ length: rows }, () => '<tr>' + '<td>内容</td>'.repeat(columns) + '</tr>').join('');
    applyCommand('insertHTML', '<table border="1" cellpadding="8" width="100%"><tbody>' + body + '</tbody></table><p><br></p>');
  });
  editor.spellcheck = true;
  document.getElementById('editor-find').addEventListener('click', () => {
    const query = window.prompt('查找正文中的文字');
    if (!query) return;
    const walker = document.createTreeWalker(editor, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
      const position = node.nodeValue.toLocaleLowerCase().indexOf(query.toLocaleLowerCase());
      if (position < 0) continue;
      const range = document.createRange();
      range.setStart(node, position);
      range.setEnd(node, position + query.length);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      editor.focus();
      node.parentElement.scrollIntoView({ block: 'nearest' });
      return;
    }
    status.textContent = '正文中没有找到这段文字。';
  });
  document.getElementById('editor-preview').addEventListener('click', () => {
    const dialog = document.createElement('dialog');
    dialog.className = 'editor-preview-dialog';
    const close = document.createElement('button');
    close.type = 'button';
    close.textContent = '关闭预览';
    const frame = document.createElement('iframe');
    frame.title = '邮件正文预览';
    frame.setAttribute('sandbox', '');
    const body = cleanHtml(editor.innerHTML).html;
    frame.srcdoc = '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src https: data:; style-src \'unsafe-inline\'">' + body;
    close.addEventListener('click', () => dialog.close());
    dialog.addEventListener('close', () => dialog.remove());
    dialog.append(close, frame);
    document.body.appendChild(dialog);
    dialog.showModal();
  });

  const imageInput = document.getElementById('image-upload-input');
  const imageButton = document.getElementById('image-upload-button');
  let imageRange = null;
  let activeImage = null;
  function insertImage(url, alt, range) {
    const img = document.createElement('img');
    img.src = url;
    img.alt = alt;
    img.width = 600;
    const selection = window.getSelection();
    editor.focus();
    if (range && editor.contains(range.commonAncestorContainer)) {
      range.deleteContents();
      range.insertNode(img);
      range.setStartAfter(img);
      range.collapse(true);
      selection.removeAllRanges();
      selection.addRange(range);
    } else {
      editor.appendChild(img);
    }
    activeImage = img;
    refreshPlainText();
  }
  imageButton.addEventListener('mousedown', event => event.preventDefault());
  imageButton.addEventListener('click', () => {
    if (mode !== 'visual') return;
    const selection = window.getSelection();
    imageRange = selection && selection.rangeCount && editor.contains(selection.anchorNode)
      ? selection.getRangeAt(0).cloneRange() : null;
    imageInput.click();
  });
  editor.addEventListener('click', event => {
    activeImage = event.target.closest('img');
    if (activeImage && !editor.contains(activeImage)) activeImage = null;
  });
  document.getElementById('image-resize-button').addEventListener('click', () => {
    if (!activeImage || mode !== 'visual') {
      status.textContent = '请先点击正文中的一张图片。';
      return;
    }
    const answer = window.prompt('图片显示宽度（100–800 像素）', activeImage.getAttribute('width') || '600');
    if (answer === null) return;
    const width = Number(answer);
    if (!Number.isInteger(width) || width < 100 || width > 800) {
      status.textContent = '宽度需为 100–800 的整数。';
      return;
    }
    activeImage.setAttribute('width', String(width));
    status.textContent = '已调整图片显示宽度。';
    refreshPlainText();
  });
  imageInput.addEventListener('change', () => {
    const file = imageInput.files[0];
    imageInput.value = '';
    if (!file) return;
    const alt = window.prompt('填写图片替代文字（图片无法显示时会展示）', file.name.replace(/\.[^.]+$/, ''));
    if (alt === null) return;
    if (!alt.trim() || alt.length > 200) {
      status.textContent = '请填写不超过 200 字的图片替代文字。';
      return;
    }
    const data = new FormData();
    data.append('csrf', form.querySelector('[name="csrf"]').value);
    data.append('file', file);
    const request = new XMLHttpRequest();
    request.open('POST', new URL('media/upload', window.location.href));
    request.upload.onprogress = event => {
      status.textContent = event.lengthComputable
        ? '图片上传中 ' + Math.round(event.loaded * 100 / event.total) + '%' : '图片上传中…';
    };
    request.onload = () => {
      let result;
      try { result = JSON.parse(request.responseText); } catch (_error) { result = {}; }
      if (request.status !== 201 || !result.url) {
        status.textContent = result.error || '上传失败，请重试。';
        return;
      }
      insertImage(result.url, alt.trim(), imageRange);
      status.textContent = '图片已插入正文。请保存模板；如不再需要，可在图片库删除未使用的图片。';
    };
    request.onerror = () => { status.textContent = '上传失败，请检查网络后重试。'; };
    request.send(data);
  });
  document.querySelectorAll('.image-insert').forEach(button => button.addEventListener('click', () => {
    if (mode !== 'visual') setMode('visual');
    if (mode !== 'visual') return;
    const alt = window.prompt('填写图片替代文字', button.dataset.imageName.replace(/\.[^.]+$/, ''));
    if (alt === null) return;
    if (!alt.trim() || alt.length > 200) { status.textContent = '请填写不超过 200 字的图片替代文字。'; return; }
    insertImage(button.dataset.imageUrl, alt.trim(), null);
    editor.scrollIntoView({ block: 'nearest' });
    status.textContent = '已从图片库插入正文。';
  }));
  document.querySelectorAll('.image-delete').forEach(button => {
    button.closest('form').addEventListener('submit', event => {
      if (!window.confirm('永久删除这张图片？被模板或发送任务引用的图片无法删除。')) event.preventDefault();
    });
  });

  function uploadForm(endpoint, data, statusNode, complete) {
    data.append('csrf', form.querySelector('[name="csrf"]').value);
    const request = new XMLHttpRequest();
    request.open('POST', new URL(endpoint, window.location.href));
    request.upload.onprogress = event => {
      statusNode.textContent = event.lengthComputable
        ? '处理中 ' + Math.round(event.loaded * 100 / event.total) + '%' : '处理中…';
    };
    request.onload = () => {
      let result;
      try { result = JSON.parse(request.responseText); } catch (_error) { result = {}; }
      if (request.status < 200 || request.status >= 300) {
        statusNode.textContent = result.error || '操作失败，请重试。';
        return;
      }
      complete(result);
    };
    request.onerror = () => { statusNode.textContent = '网络中断，请重试。'; };
    request.send(data);
  }
  const importStatus = document.getElementById('import-status');
  function useImported(result) {
    if (!result.html) { importStatus.textContent = '文件中没有可用正文。'; return; }
    if (mode === 'visual') setMode('source');
    source.value = result.html;
    const subject = form.querySelector('[name="subject"]');
    if (!subject.value && result.subject) subject.value = result.subject;
    setMode('visual');
    refreshPlainText();
    importStatus.textContent = '正文已导入，请核对排版、图片和链接，再保存模板。';
  }
  document.getElementById('import-url-button').addEventListener('click', () => {
    const url = document.getElementById('import-url').value.trim();
    if (!url || !window.confirm('用网页内容替换当前正文？')) return;
    const data = new FormData();
    data.append('source', 'url');
    data.append('url', url);
    uploadForm('templates/import', data, importStatus, useImported);
  });
  document.getElementById('import-file-button').addEventListener('click', () => {
    const file = document.getElementById('import-file').files[0];
    if (!file) { importStatus.textContent = '请先选择文件。'; return; }
    if (file.size > 5 * 1024 * 1024) { importStatus.textContent = '导入文件不能超过 5 MB。'; return; }
    if (!window.confirm('用文件内容替换当前正文？')) return;
    const data = new FormData();
    data.append('source', 'file');
    data.append('file', file);
    uploadForm('templates/import', data, importStatus, useImported);
  });
  document.getElementById('attachment-upload-button').addEventListener('click', () => {
    const file = document.getElementById('attachment-upload').files[0];
    const attachmentStatus = document.getElementById('attachment-status');
    if (!file) { attachmentStatus.textContent = '请先选择附件。'; return; }
    if (file.size > 15 * 1024 * 1024) { attachmentStatus.textContent = '单个附件不能超过 15 MB。'; return; }
    const data = new FormData();
    data.append('file', file);
    uploadForm('attachments/upload', data, attachmentStatus, result => {
      const label = document.createElement('label');
      label.className = 'attachment-choice';
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.name = 'attachment_id';
      input.value = result.id;
      input.checked = true;
      const name = document.createElement('span');
      name.textContent = result.filename + ' · ' + (result.size_bytes / 1048576).toFixed(1) + ' MB';
      label.append(input, name);
      document.getElementById('attachment-options').prepend(label);
      attachmentStatus.textContent = '附件已上传并勾选。保存模板后才会随邮件发送。';
      document.getElementById('attachment-upload').value = '';
    });
  });
  document.querySelectorAll('.attachment-delete').forEach(button => {
    button.closest('form').addEventListener('submit', event => {
      if (!window.confirm('永久删除这个未使用附件？模板历史版本引用的附件无法删除。')) event.preventDefault();
    });
  });

  editor.addEventListener('paste', event => {
    event.preventDefault();
    const text = event.clipboardData.getData('text/plain');
    if (!document.execCommand('insertText', false, text)) {
      const selection = window.getSelection();
      if (!selection || !selection.rangeCount) return;
      const range = selection.getRangeAt(0);
      range.deleteContents();
      range.insertNode(document.createTextNode(text));
      range.collapse(false);
      selection.removeAllRanges();
      selection.addRange(range);
    }
  });
  editor.addEventListener('drop', event => event.preventDefault());
  editor.addEventListener('input', refreshPlainText);
  source.addEventListener('input', refreshPlainText);
  form.addEventListener('submit', () => {
    if (mode === 'visual') source.value = cleanHtml(editor.innerHTML).html;
    refreshPlainText();
  });

  if (form.dataset.editorDefault === 'visual') setMode('visual');
  else modeButtons.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.editorMode === mode)));
  refreshPlainText();
}());
