'use strict';

window.paperAttachments = (() => {
  const maxFileSize = 20 * 1024 * 1024;
  const acceptedFiles = '.pdf,.doc,.docx,.xls,.xlsx,.ppt,.pptx,.txt,.md,.csv,.json,.png,.jpg,.jpeg,.webp,.zip,.7z';

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function button(label, listener, className) {
    const node = element('button', className, label);
    node.type = 'button';
    node.addEventListener('click', listener);
    return node;
  }

  function webUrl(value) {
    try {
      const parsed = new URL(value);
      return ['http:', 'https:'].includes(parsed.protocol) ? parsed : null;
    } catch {
      return null;
    }
  }

  function sizeText(bytes) {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return Math.ceil(bytes / 1024) + ' KB';
    return (bytes / 1024 / 1024).toFixed(1) + ' MB';
  }

  function render(paper, container, onChange, paperWrite) {
    const endpoint = '/api/papers/' + encodeURIComponent(paper.id) + '/attachments';
    const section = element('section', 'attachment-panel');
    section.setAttribute('aria-label', '成果附件');
    const heading = element('div', 'attachment-heading');
    heading.append(element('h4', '', '成果附件'));
    const actions = element('div', 'attachment-actions');
    const form = element('form', 'attachment-link-form');
    const nameInput = element('input');
    nameInput.name = 'name';
    nameInput.type = 'text';
    const urlInput = element('input');
    urlInput.name = 'url';
    urlInput.type = 'url';
    urlInput.placeholder = 'https://…';
    urlInput.required = true;
    const urlLabel = element('label', '', '成果链接');
    const nameLabel = element('label', '', '链接名称（选填）');
    urlLabel.append(urlInput);
    nameLabel.append(nameInput);
    const toggle = button('添加链接', () => {
      form.hidden = !form.hidden;
      toggle.setAttribute('aria-expanded', String(!form.hidden));
      if (form.hidden) toggle.focus();
      else urlInput.focus();
    });
    toggle.setAttribute('aria-expanded', 'false');
    form.hidden = true;
    const cancel = button('取消', () => {
      form.hidden = true;
      toggle.setAttribute('aria-expanded', 'false');
      feedback.textContent = '';
      toggle.focus();
    });
    const submit = element('button', 'primary', '保存链接');
    submit.type = 'submit';
    const formActions = element('div', 'attachment-actions');
    formActions.append(submit, cancel);
    form.append(urlLabel, nameLabel, formActions);
    const fileInput = element('input');
    fileInput.type = 'file';
    fileInput.accept = acceptedFiles;
    fileInput.hidden = true;
    const upload = button('上传文件', () => {
      fileInput.dataset.choosingFile = 'true';
      fileInput.click();
    });
    fileInput.addEventListener('cancel', () => { delete fileInput.dataset.choosingFile; });
    upload.title = '单个文件最大 20 MB';
    actions.append(toggle, upload, fileInput);
    heading.append(actions);
    const feedback = element('div', 'attachment-feedback');
    feedback.setAttribute('role', 'status');
    const list = element('ul', 'attachment-list');
    const empty = element('p', 'attachment-empty', '暂无附件');
    section.append(heading, form, feedback, list, empty);
    container.replaceChildren(section);

    let items = Array.isArray(paper.attachments) ? [...paper.attachments] : [];
    let busy = false;

    function message(text, error = false) {
      feedback.textContent = text;
      feedback.classList.toggle('attachment-error', error);
    }

    async function mutate(address, options, pending, success) {
      if (busy) return;
      busy = true;
      section.setAttribute('aria-busy', 'true');
      const controls = section.querySelectorAll('button, input');
      for (const control of controls) control.disabled = true;
      message(pending);
      try {
        const response = await paperWrite(address, options);
        const payload = await response.json();
        if (!response.ok) throw Error(payload.error || '保存失败，请重试。');
        success(payload);
        paper.attachments = [...items];
        drawItems();
      } catch (error) {
        if (error instanceof TypeError || error instanceof SyntaxError) {
          message('未能确认操作结果，请刷新查看附件列表后再试。', true);
        } else {
          message(error.message || '操作失败，请重试。', true);
        }
        return;
      } finally {
        for (const control of controls) control.disabled = false;
        section.removeAttribute('aria-busy');
        busy = false;
      }
      message('已保存');
      if (onChange) {
        try {
          await onChange();
        } catch {
          message('附件已保存。刷新页面即可查看最新列表。');
        }
      }
    }

    form.addEventListener('submit', event => {
      event.preventDefault();
      const url = urlInput.value.trim();
      const parsed = webUrl(url);
      if (!parsed || !/^https?:\/\//i.test(url)) {
        message('请输入完整的 HTTP 或 HTTPS 链接。', true);
        urlInput.focus();
        return;
      }
      mutate(endpoint, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({name: nameInput.value.trim() || parsed.hostname, url})
      }, '正在保存链接…', item => {
        items.push(item);
        form.reset();
        form.hidden = true;
        toggle.setAttribute('aria-expanded', 'false');
      });
    });

    fileInput.addEventListener('change', () => {
      delete fileInput.dataset.choosingFile;
      const file = fileInput.files[0];
      fileInput.value = '';
      if (!file) return;
      if (file.size > maxFileSize) {
        message('单个文件最大 20 MB。较大的文件可以添加为 OneBox 链接。', true);
        return;
      }
      mutate(endpoint, {
        method: 'POST',
        headers: {'Content-Type': 'application/octet-stream', 'X-Filename': encodeURIComponent(file.name)},
        body: file
      }, '正在上传 ' + file.name + '…', item => { items.push(item); });
    });

    function drawItems() {
      empty.hidden = items.length > 0;
      list.replaceChildren();
      for (const item of items) {
        const row = element('li', 'attachment-row');
        row.dataset.attachmentId = item.id;
        const isFile = item.kind === 'file';
        const label = item.name || item.filename || item.url;
        const address = endpoint + '/' + encodeURIComponent(item.id);
        const parsed = !isFile && webUrl(item.url);
        const title = element(isFile || parsed ? 'a' : 'span', 'attachment-title', label);
        if (isFile) {
          title.href = address + '/download';
          title.download = item.filename || label;
          title.setAttribute('aria-label', '下载 ' + label);
        } else if (parsed) {
          title.href = parsed.href;
          title.target = '_blank';
          title.rel = 'noopener noreferrer';
          title.title = item.url;
        }
        const meta = isFile ? '文件 · ' + sizeText(item.size) : '链接' + (parsed ? ' · ' + parsed.host : '');
        const info = element('div', 'attachment-info');
        info.append(title, element('small', '', meta));
        const rowActions = element('div', 'attachment-actions');
        const remove = button('删除', () => {
          const prompt = element('span', 'attachment-delete-prompt', isFile ? '删除此文件？' : '移除此链接？');
          const keep = button('取消', () => {
            rowActions.replaceChildren(remove);
            remove.focus();
          });
          const confirm = button('确认删除', () => mutate(address, {method: 'DELETE'}, '正在删除…', () => {
            items = items.filter(current => current.id !== item.id);
          }), 'danger');
          rowActions.replaceChildren(prompt, keep, confirm);
          keep.focus();
        }, 'attachment-remove');
        remove.setAttribute('aria-label', '删除 ' + label);
        rowActions.append(remove);
        row.append(info, rowActions);
        list.append(row);
      }
    }
    drawItems();
  }

  return {render};
})();
