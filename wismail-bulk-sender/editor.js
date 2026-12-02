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
  const allowed = new Set(['p', 'br', 'div', 'span', 'strong', 'b', 'em', 'i', 'u',
    'h1', 'h2', 'h3', 'blockquote', 'ul', 'ol', 'li', 'a', 'hr', 'img']);
  const discarded = new Set(['script', 'style', 'iframe', 'object', 'embed', 'svg',
    'math', 'form', 'input', 'button', 'video', 'audio', 'link', 'meta']);
  let mode = 'source';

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
      const block = ['p', 'div', 'h1', 'h2', 'h3', 'blockquote', 'ul', 'ol', 'li'].includes(tag);
      if (block) parts.push('\n');
      if (tag === 'li') parts.push('- ');
      Array.from(node.childNodes).forEach(visit);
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
      Array.from(node.attributes).forEach(attribute => {
        const name = attribute.name.toLowerCase();
        if ((tag === 'a' && name === 'href') ||
            (tag === 'img' && ['src', 'alt', 'width'].includes(name))) return;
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
