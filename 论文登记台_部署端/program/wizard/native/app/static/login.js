'use strict';

(() => {
  if (document.currentScript.hasAttribute('data-workspace')) {
    let leaving = false;
    function openLogin(reason = '') {
      if (leaving) return;
      leaving = true;
      if (document.body) {
        document.body.hidden = true;
        for (const dialog of document.querySelectorAll('dialog[open]')) dialog.close();
      }
      const parts = location.hash.slice(1).split('&').filter(Boolean);
      if (reason) parts.unshift('reauth=' + encodeURIComponent(reason));
      const fragment = parts.length ? '#' + parts.join('&') : '';
      location.replace('/login.html' + location.search + fragment);
    }
    const checkLaunch = () => {
      if (location.hash.slice(1).split('&').some(part => part.startsWith('employee='))) openLogin();
    };
    window.paperdeskGate = {open: openLogin, get leaving() { return leaving; }};
    checkLaunch();
    window.addEventListener('hashchange', checkLaunch);
    window.addEventListener('pagehide', () => { document.body.hidden = true; });
    window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });
    document.addEventListener('error', event => {
      if (event.target.id === 'app-script') openLogin('unavailable');
    }, true);
    return;
  }

  const form = document.querySelector('#signer-form');
  const field = document.querySelector('#signer-name');
  const help = document.querySelector('#employee-help');
  const message = document.querySelector('#signer-error');
  const submit = document.querySelector('#signer-save');
  const employeeFormat = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
  const defaultHelp = help.textContent;
  const pendingKey = 'paperdeskPendingEmployee';

  let hintRevision = 0;
  function readHint() {
    ++hintRevision;
    const parts = location.hash.slice(1).split('&');
    const employeeParts = parts.filter(part => part.startsWith('employee='));
    const reasons = parts.filter(part => part.startsWith('reauth='));
    const state = {...history.state};
    if (employeeParts.length) {
      const name = new URLSearchParams(employeeParts[0]).get('employee');
      state[pendingKey] = employeeParts.length === 1 && employeeFormat.test(name) ? name : '';
    }
    if (reasons.length) state.paperdeskLoginReason = new URLSearchParams(reasons[0]).get('reauth');
    if (employeeParts.length || reasons.length) {
      const rest = parts.filter(part => !part.startsWith('employee=') && !part.startsWith('reauth=')).join('&');
      history.replaceState(state, '', location.pathname + location.search + (rest ? '#' + rest : ''));
    }
    field.value = typeof state[pendingKey] === 'string' && employeeFormat.test(state[pendingKey]) ? state[pendingKey] : '';
    help.textContent = field.value ? '已填入 Windows 用户名。请核对或修改工号，按回车登录。' : defaultHelp;
    const reasonsText = {
      expired: '工号登录已过期，请重新登录。',
      changed: '当前工号已更改，请重新确认工号。',
      unavailable: '暂时无法确认登录状态，请重新登录。'
    };
    message.textContent = reasonsText[state.paperdeskLoginReason] || '';
    message.hidden = !message.textContent;
    field.setCustomValidity('');
    field.focus();
    field.select();
  }

  field.oninput = () => field.setCustomValidity('');
  form.onsubmit = async event => {
    event.preventDefault();
    if (submit.disabled) return;
    const id = field.value.trim();
    if (!employeeFormat.test(id)) {
      field.setCustomValidity('工号须为 1 至 64 位，以字母或数字开头，可含点、下划线和短横线。');
      field.reportValidity();
      return;
    }
    const revision = hintRevision;
    field.readOnly = true;
    submit.disabled = true;
    message.hidden = true;
    try {
      const response = await fetch('/api/employee-session', {
        method: 'POST', cache: 'no-store', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({employee_id: id})
      });
      const result = await response.json();
      if (!response.ok || result.employee_id !== id.toLowerCase()) {
        throw Error(result.error || '登录状态未确认，请重试。');
      }
      if (revision !== hintRevision) {
        field.readOnly = false;
        submit.disabled = false;
        return;
      }
      const state = {...history.state};
      delete state[pendingKey];
      delete state.paperdeskLoginReason;
      history.replaceState(state, '', '/' + location.search + location.hash);
      location.reload();
    } catch (error) {
      message.textContent = error instanceof TypeError || error instanceof SyntaxError
        ? '暂时无法连接登记台，请重试。' : error.message;
      message.hidden = false;
      field.readOnly = false;
      submit.disabled = false;
      field.focus();
    }
  };
  readHint();
  window.addEventListener('hashchange', readHint);
})();
