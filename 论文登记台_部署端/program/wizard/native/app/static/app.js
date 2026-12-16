'use strict';
const $=s=>document.querySelector(s);
const statuses=['未读','在读','已读'], levels=['重要','一般','不重要'];
const schema=[
 ['short_name','论文简称 / 工程方案','text'],['direction','研究方向','direction'],['title','完整标题 / 来源','long'],
 ['module','调研模块','module'],['published','发布日期','date'],['reference','arXiv 编号 / 工程引用','text'],['url','原文链接','url'],
 ['owner','归属人','text'],['reading','阅读状态','reading'],['importance','重要性','importance'],['problem','核心问题 / 技术路线','long'],
 ['mechanism','核心机制与创新点','long'],['evidence','关键量化证据与适用边界','long'],['notes','阅读笔记','long']
];
let data={papers:[],directions:[],modules:{}}, direction='', active=null, toastTimer;
$('#create').disabled = true;
const el=(tag,text)=>{const e=document.createElement(tag);if(text!==undefined)e.textContent=text;return e;};
function choices(node,values,all){const current=node.value;node.replaceChildren();if(all)node.add(new Option(all,''));for(const v of values)node.add(new Option(v,v));if([...node.options].some(o=>o.value===current))node.value=current;}
const employeeSessionPath = '/api/employee-session';
let employeeId = '';
let employeeRevision = 0;
let resolveEmployeePrompt = null;
let employeePrompt = null;
let changingEmployee = false;
const employeeIdFormat = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
function validOwner(value) {
  return typeof value === 'string' && value.trim() !== '' &&
    [...value.trim()].length <= 80 && !/\p{C}/u.test(value);
}

function displayEmployee(value) {
  employeeId = value || '';
  const button = $('#signer-button');
  button.textContent = value ? '工号 ' + value + ' · 切换' : '工号登录';
  button.title = value ? '切换或退出当前工号' : '用工号登记和编辑论文';
}

async function syncEmployee() {
  if (window.paperdeskGate.leaving || changingEmployee) return '';
  const revision = ++employeeRevision;
  const session = await request(employeeSessionPath);
  if (revision !== employeeRevision) return employeeId;
  if (!session.employee_id || (employeeId && session.employee_id !== employeeId)) {
    window.paperdeskGate.open(session.employee_id ? 'changed' : 'expired');
    return '';
  }
  displayEmployee(session.employee_id);
  return employeeId;
}

function configureEmployeePrompt() {
  const field = $('#signer-name');
  field.value = employeeId;
  field.setCustomValidity('');
  $('#signer-heading').textContent = '切换工号';
  $('#signer-save').textContent = '切换';
  $('#employee-help').textContent = '归属人默认是当前工号，可修改。编辑时会记录当前工号。共用电脑请在离开前退出。';
  $('#signer-forget').hidden = false;
  $('#signer-error').hidden = true;
  field.focus();
  field.select();
}

function promptEmployee() {
  if (employeePrompt) return employeePrompt;
  employeePrompt = new Promise(resolve => { resolveEmployeePrompt = resolve; });
  $('#signer-dialog').showModal();
  configureEmployeePrompt();
  return employeePrompt;
}

function closeEmployeePrompt(value = '') {
  const resolve = resolveEmployeePrompt;
  employeePrompt = resolveEmployeePrompt = null;
  $('#signer-dialog').close();
  resolve?.(value);
}

async function requireEmployee() {
  await initialEmployee;
  return window.paperdeskGate.leaving ? '' : employeeId;
}

async function changeEmployee(method, data) {
  if (changingEmployee) return;
  changingEmployee = true;
  ++employeeRevision;
  $('#signer-save').disabled = $('#signer-forget').disabled = $('#signer-cancel').disabled = true;
  try {
    const session = await request(employeeSessionPath, method, data);
    if (method === 'DELETE') {
      displayEmployee('');
      window.paperdeskGate.open();
      return;
    }
    if (!session.employee_id) throw Error('登录状态未确认，请重试。');
    displayEmployee(session.employee_id);
    ++sessionSequence;
    showCategoryUser(null);
    showSessionMessage('');
    closeEmployeePrompt(employeeId);
  } catch (error) {
    $('#signer-error').textContent = error.message;
    $('#signer-error').hidden = false;
  } finally {
    changingEmployee = false;
    $('#signer-save').disabled = $('#signer-forget').disabled = $('#signer-cancel').disabled = false;
  }
}

$('#signer-button').onclick = async () => { await initialEmployee; promptEmployee(); };
$('#signer-name').oninput = event => event.target.setCustomValidity('');
$('#signer-cancel').onclick = () => closeEmployeePrompt();
$('#signer-dialog').oncancel = event => {
  event.preventDefault();
  if (!changingEmployee) closeEmployeePrompt();
};
$('#signer-forget').onclick = () => changeEmployee('DELETE', {});
$('#signer-form').onsubmit = event => {
  event.preventDefault();
  const field = $('#signer-name');
  const id = field.value.trim();
  if (!employeeIdFormat.test(id)) {
    field.setCustomValidity('工号须为 1 至 64 位，以字母或数字开头，可含点、下划线和短横线。');
    field.reportValidity();
    return;
  }
  changeEmployee('POST', {employee_id:id});
};

async function sessionFetch(path, options) {
  const result = await fetch(path, options);
  if (result.status === 401 && path !== employeeSessionPath) {
    const missingEmployee = path.startsWith('/api/papers') ||
      (await result.clone().json().catch(() => ({}))).code === 'employee_login_required';
    if (missingEmployee) window.paperdeskGate.open('expired');
  }
  return result;
}

$('#papers').addEventListener('click', async event => {
  const link = event.target.closest('a[download]');
  if (!link || event.defaultPrevented) return;
  event.preventDefault();
  try {
    const response = await sessionFetch(link.getAttribute('href'), {cache:'no-store'});
    if (!response.ok) {
      const result = await response.json().catch(() => ({}));
      throw Error(result.error || '下载失败，请重试。');
    }
    const file = await response.blob();
    if (window.paperdeskGate.leaving) return;
    const url = URL.createObjectURL(file);
    const download = el('a');
    download.href = url;
    download.download = link.download;
    document.body.append(download);
    download.click();
    download.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  } catch (error) {
    if (!window.paperdeskGate.leaving) err(error);
  }
});

async function paperWrite(path, options) {
  const employee = await requireEmployee();
  if (!employee) throw Error('已取消，本次操作未提交。');
  const draftEmployee = document.querySelector('dialog[open][data-employee]')?.dataset.employee;
  if (draftEmployee && draftEmployee !== employee) {
    throw Error('登录工号已更改。请关闭当前编辑窗口，核对工号后重新打开。');
  }
  const headers = new Headers(options.headers);
  headers.set('X-Paperdesk-Employee', employee);
  const result = await sessionFetch(path, {...options, headers});
  if (result.status === 409) {
    await syncEmployee().catch(() => {});
    await checkCategorySession();
  }
  return result;
}
async function request(path,method='GET',data){
 const options = {method,cache:'no-store',headers:data?{'Content-Type':'application/json'}:{},body:data?JSON.stringify(data):undefined};
 const res = method !== 'GET' && path.startsWith('/api/papers') && path !== '/api/papers/duplicate-check' ? await paperWrite(path, options) : await sessionFetch(path,options);
 const json=await res.json().catch(()=>({}));
 if (!res.ok) {
   if ((res.status === 401 || res.status === 403) && ['/api/modules','/api/directions'].includes(path)) rejectCategoryAccess();
   const failure = Error(json.error || json.message || '操作失败，请刷新后重试。');
   failure.status = res.status;
   if (res.status === 409 && json.code === 'duplicate_paper') failure.duplicates = json.matches;
   throw failure;
 }
 return json;
}
function toast(s){clearTimeout(toastTimer);$('#toast').textContent=s;$('#toast').style.display='block';toastTimer=setTimeout(()=>$('#toast').style.display='none',2200);}
function err(e){delete $('#error').dataset.automatic;$('#error').hidden=false;$('#error').textContent=e.message;}
function registeredModules(parent) {
  const modules = Object.prototype.hasOwnProperty.call(data.modules, parent) ? data.modules[parent] : [];
  return Array.isArray(modules) ? modules : [];
}

function allModules(parent) {
  return parent ? registeredModules(parent) : [...new Set(data.directions.flatMap(registeredModules))];
}

function paperTopics(paper) {
  return [{direction:paper.direction, module:paper.module}, ...(paper.tags || [])];
}

function topicLabel(topic) {
  return topic.direction + '-' + topic.module;
}

function topicKey(topic) {
  return JSON.stringify([topic.direction, topic.module]);
}

function catalogTopics(parent = '') {
  const directions = parent ? [parent] : data.directions;
  return directions.flatMap(d => registeredModules(d).map(module => ({direction:d, module})));
}

function setTopicChoices(select, topics, placeholder) {
  const selected = select.value;
  select.replaceChildren(new Option(placeholder, ''), ...topics.map(t => new Option(topicLabel(t), topicKey(t))));
  select.value = topics.some(t => topicKey(t) === selected) ? selected : '';
}

function hasTopic(paper, parent, module = '') {
  return paperTopics(paper).some(t => (!parent || t.direction === parent) && (!module || t.module === module));
}

function setChoices(select, items, placeholder, selected) {
  choices(select, items, placeholder);
  select.value = items.includes(selected) ? selected : '';
}

let categoryUser = null;
let sessionSequence = 0;
let sessionMutation = false;
const categorySessionPath = '/api/category-session';

function showSessionMessage(text) {
  const message = $('#category-status');
  message.textContent = text;
  message.hidden = !text;
  $('#category-session').hidden = !categoryUser && !text;
}

function updateEntryHint() {
  const add = $('#entry-add-module');
  if (!add) return;
  add.hidden = !categoryUser;
  add.disabled = !categoryUser || !input('direction').value;
  $('#entry-category-message').textContent = categoryUser
    ? '该方向暂无子模块。'
    : '该方向暂无子模块，请选择其他方向或联系分类管理员添加。';
}

function showCategoryUser(user) {
  const before = categoryUser;
  categoryUser = typeof user === 'string' && user ? user : null;
  $('#category-session').hidden = !categoryUser && $('#category-status').hidden;
  $('#category-account').hidden = !categoryUser;
  $('#category-user').textContent = categoryUser || '';
  $('#category-tools').hidden = !categoryUser;
  if (categoryUser) {
    showSessionMessage('');
  } else {
    if ($('#delete-category').open) $('#delete-category').close();
    if ($('#named-item').open && namedAction?.kind !== 'owner') $('#named-item').close();
  }
  $('#create').title = data.directions.length ? '' : (categoryUser ? '请先新增研究方向' : '请联系分类管理员添加研究方向');
  updateEntryHint();
  return before;
}

async function checkCategorySession() {
  if (sessionMutation || !employeeId || window.paperdeskGate.leaving) return false;
  const sequence = ++sessionSequence;
  try {
    const result = await request(categorySessionPath);
    if (sequence !== sessionSequence) return false;
    const previous = showCategoryUser(result.user);
    if (previous && !categoryUser) showSessionMessage('管理会话已结束，请重新登录。');
    return !!categoryUser;
  } catch (error) {
    if (sequence === sessionSequence && (error.status === 401 || error.status === 403)) rejectCategoryAccess();
    return false;
  }
}

function rejectCategoryAccess() {
  ++sessionSequence;
  showCategoryUser(null);
  showSessionMessage('管理权限已失效，请重新登录。');
}

function catalogLinkRequested() {
  return location.hash.slice(1).split('&').includes('catalog-admin');
}

async function openCatalogFromLink() {
  if (!catalogLinkRequested() || !await requireEmployee() || !catalogLinkRequested()) return;
  await checkCategorySession();
  if (window.paperdeskGate.leaving || !catalogLinkRequested()) return;
  const remaining = location.hash.slice(1).split('&').filter(part => part && part !== 'catalog-admin');
  history.replaceState(history.state, '', location.pathname + location.search + (remaining.length ? '#' + remaining.join('&') : ''));
  if (categoryUser || $('#category-auth').open) return;
  $('#login-error').hidden = true;
  $('#category-auth').showModal();
  $('#login-username').focus();
}
window.addEventListener('hashchange', () => openCatalogFromLink().catch(err));
$('#login-cancel').onclick = $('#login-close').onclick = () => $('#category-auth').close();
$('#category-auth').onclose = () => {
  $('#login-password').value = '';
};
$('#login-form').onsubmit = async event => {
  event.preventDefault();
  if (sessionMutation) return;
  const username = $('#login-username').value.trim();
  if (!username) {
    $('#login-username').focus();
    return;
  }
  sessionMutation = true;
  ++sessionSequence;
  $('#login-submit').disabled = true;
  $('#login-error').hidden = true;
  try {
    const result = await request(categorySessionPath, 'POST', {username, password: $('#login-password').value});
    if (!result.user) throw Error('登录状态未确认，请重试。');
    $('#login-password').value = '';
    showCategoryUser(result.user);
    $('#category-auth').close();
    $('#category-logout').focus();
  } catch (error) {
    $('#login-error').textContent = error.message;
    $('#login-error').hidden = false;
    $('#login-password').select();
  } finally {
    sessionMutation = false;
    $('#login-submit').disabled = false;
  }
};
$('#category-logout').onclick = async () => {
  if (sessionMutation) return;
  sessionMutation = true;
  ++sessionSequence;
  $('#category-logout').disabled = true;
  try {
    await request(categorySessionPath, 'DELETE', {});
    showCategoryUser(null);
    showSessionMessage('');
    $('#signer-button').focus();
  } catch (error) {
    showSessionMessage('退出失败。' + error.message);
  } finally {
    sessionMutation = false;
    $('#category-logout').disabled = false;
  }
};

let refreshSequence = 0;
let foregroundLoads = 0;

function backgroundUpdatePaused() {
  return document.hidden || changingEmployee || document.querySelector(
    'dialog[open], .attachment-link-form:not([hidden]), .attachment-delete-prompt, ' +
    '.attachment-panel[aria-busy="true"], input[data-choosing-file], #papers .state:disabled'
  ) || (CSS.supports('selector(select:open)') && document.querySelector('select:open'));
}

function listFocusKey(node) {
  if (node.parentElement === $('#directions')) return JSON.stringify(['direction', node.dataset.direction]);
  const row = node.closest('#papers tr');
  if (!row) return '';
  const detail = node.closest('.attachment-row')?.dataset.attachmentId;
  const action = node.tagName === 'A' ? node.getAttribute('href') :
    node.matches('button:not(.paper):not(.owner-name)') ? node.textContent : '';
  return JSON.stringify([row.id || row.dataset.id, node.closest('td').cellIndex, detail, node.tagName, action]);
}

async function reload({background = false} = {}) {
  if (!employeeId || window.paperdeskGate.leaving || (background && (foregroundLoads || backgroundUpdatePaused()))) return;
  const sequence = ++refreshSequence;
  const employee = employeeId;
  if (!background) foregroundLoads++;
  let snapshot;
  try {
    snapshot = await request('/api/papers');
  } finally {
    if (!background) foregroundLoads--;
  }
  if (sequence !== refreshSequence || employee !== employeeId || window.paperdeskGate.leaving) return;
  if (background && backgroundUpdatePaused()) return;
  const error = $('#error');
  if (!background || error.dataset.automatic) {
    error.hidden = true;
    delete error.dataset.automatic;
  }
  if (background && JSON.stringify(data) === JSON.stringify(snapshot)) return;
  const focus = background && document.activeElement;
  const focusKey = focus && listFocusKey(focus);
  const focusedPaper = focus && focus.closest('#papers tr')?.dataset.id;
  data = snapshot;
  if (!data.directions.includes(direction)) direction = '';
  const hasDirections = data.directions.length > 0;
  $('#create').disabled = !hasDirections;
  $('#create').title = hasDirections ? '' : (categoryUser ? '请先新增研究方向' : '请联系分类管理员添加研究方向');
  $('#add-module').disabled = !hasDirections;
  $('#delete-direction').disabled = !hasDirections;
  $('#delete-module').disabled = !allModules('').length;
  nav();
  updateTableFilters();
  if ($('#editor').open) updateEditorCategories(input('direction').value, input('module').value);
  if ($('#delete-category').open) updateDeleteChoices($('#delete-parent').value, $('#delete-child').value);
  render({background});
  if (focusKey && !focus.isConnected) {
    const controls = document.querySelectorAll('#directions button, #papers button, #papers select, #papers a');
    const target = [...controls].find(node => listFocusKey(node) === focusKey);
    (target || document.getElementById('paper-toggle-' + focusedPaper) || $('#search')).focus({preventScroll:true});
  }
}
function nav(){const n=$('#directions');n.replaceChildren();for(const d of ['',...data.directions]){
 const b=el('button'),t=el('span',d||'全部论文'),count=d?data.papers.filter(p=>hasTopic(p,d)).length:data.papers.length;b.dataset.direction=d;b.append(t,el('small',String(count)));b.classList.toggle('active',d===direction);b.onclick=()=>{direction=d;$('#module').value='';updateTableFilters();nav();render();};n.append(b);
}}
async function quick(p,k,select){select.disabled=true;try{await request('/api/papers/'+p.id,'PUT',{...p,[k]:select.value});await reload();toast('已保存');}catch(e){await reload().catch(()=>{});err(e);}finally{select.disabled=false;}}
function paintState(select, key) {
  const attribute = key === 'reading' ? 'reading' : 'priority';
  select.dataset[attribute] = select.value;
  for (const option of select.options) option.dataset[attribute] = option.value;
}

function selectState(paper, key, options) {
  const cell = el('td');
  const select = el('select');
  select.className = 'state';
  select.setAttribute('aria-label', (paper.short_name || paper.title) + '的' + (key === 'reading' ? '阅读状态' : '重要性'));
  choices(select, options);
  select.value = paper[key];
  paintState(select, key);
  select.onchange = () => {
    paintState(select, key);
    quick(paper, key, select);
  };
  cell.append(select);
  return cell;
}

let pageNumber = 1;
let pageSize = Number($('#page-size').value);
let newestFirst = true;
const expandedIds = new Set();
let visiblePapers = [];
let previousFilters = '';

function publicationYear(value) {
  return /^(\d{4})(?=$|[-/.年])/.exec(String(value || '').trim())?.[1] || '';
}

function paperOwners(paper) {
  return (paper.owner || '').split('、').map(name => name.trim()).filter(Boolean);
}

function ownerNames(papers) {
  return [...new Set(papers.flatMap(paperOwners))].sort((a, b) => a.localeCompare(b, 'zh-CN'));
}

function updateTableFilters() {
  const papers = direction ? data.papers.filter(paper => hasTopic(paper, direction)) : data.papers;
  const years = [...new Set(papers.map(paper => publicationYear(paper.published)).filter(Boolean))].sort().reverse();
  setChoices($('#module'), allModules(direction), '全部模块', $('#module').value);
  choices($('#year-filter'), years, '全部年份');
  choices($('#owner-filter'), ownerNames(papers), '全部归属人');
  setTopicChoices($('#tag-filter'), catalogTopics(direction), '全部标签');
}

function publicationTime(value) {
  const parts = /^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$/.exec(String(value || '').trim());
  if (!parts) return null;
  const [, year, month, day] = parts.map(Number);
  const time = Date.UTC(year, month - 1, day);
  const date = new Date(time);
  return date.getUTCMonth() === month - 1 && date.getUTCDate() === day ? time : null;
}

function comparePublication(a, b) {
  const left = publicationTime(a.published);
  const right = publicationTime(b.published);
  if (left === right) return b.id - a.id;
  if (left === null) return 1;
  if (right === null) return -1;
  return newestFirst ? right - left : left - right;
}

function originalUrl(paper) {
  return [paper.url, paper.reference].find(value => validOriginalUrl(value || '')) || '';
}

function externalLink(url, label) {
  const link = el('a', label);
  link.href = url;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  link.title = url;
  return link;
}

function paperRow(paper) {
  const row = el('tr');
  row.className = 'paper-row';
  row.dataset.id = paper.id;
  const title = el('td');
  title.className = 'paper-cell';
  const name = paper.short_name || paper.title;
  const toggle = el('button', name);
  toggle.type = 'button';
  toggle.id = 'paper-toggle-' + paper.id;
  toggle.className = 'paper';
  toggle.setAttribute('aria-expanded', String(expandedIds.has(paper.id)));
  if (expandedIds.has(paper.id)) toggle.setAttribute('aria-controls', 'paper-detail-' + paper.id);
  toggle.onclick = () => {
    setDetailsExpanded(paper, !expandedIds.has(paper.id));
    updatePageDetailsButton();
  };
  title.append(toggle);
  if (paper.short_name && paper.title && paper.short_name !== paper.title) {
    const subtitle = el('span', paper.title);
    subtitle.className = 'subtitle';
    subtitle.title = paper.title;
    title.append(subtitle);
  }
  const url = originalUrl(paper);
  if (url) {
    const isProject = /^(?:www\.)?(?:github\.com|gitlab\.com|gitee\.com)$/i.test(new URL(url).hostname);
    const link = externalLink(url, isProject ? '工程链接 ↗' : '原文链接 ↗');
    link.className = 'source-link';
    link.setAttribute('aria-label', name + (isProject ? '的工程链接' : '的原文链接'));
    title.append(link);
  }
  if (paper.tags?.length) {
    const labels = el('div');
    labels.className = 'paper-topics';
    for (const topic of paperTopics(paper)) {
      if (!topic.module) continue;
      const label = el('span', topicLabel(topic));
      label.className = 'topic-label';
      labels.append(label);
    }
    title.append(labels);
  }
  const modules = [...new Set(paperTopics(paper)
    .filter(topic => !direction || topic.direction === direction)
    .map(topic => topic.module).filter(Boolean))];
  const moduleCell = el('td', modules.join('、') || '—');
  moduleCell.className = 'paper-modules';
  const date = el('td', paper.published || '—');
  date.className = 'date';
  row.append(title, moduleCell, date, selectState(paper,'reading',statuses), selectState(paper,'importance',levels), ownerCell(paper));
  const labels = ['论文','模块','发布日期','阅读状态','重要性','归属人'];
  [...row.cells].forEach((cell, i) => { cell.dataset.label = labels[i]; });
  return row;
}

function paperDetails(paper) {
  const row = el('tr');
  row.className = 'detail-row';
  row.id = 'paper-detail-' + paper.id;
  row.dataset.id = paper.id;
  const cell = el('td');
  cell.colSpan = 6;
  const section = el('section');
  section.className = 'paper-detail';
  const head = el('div');
  head.className = 'detail-heading';
  const title = el('h3',paper.title || paper.short_name);
  title.id = 'detail-title-' + paper.id;
  section.setAttribute('aria-labelledby',title.id);
  const edit = el('button', '编辑论文');
  edit.className = 'edit-paper';
  edit.type = 'button';
  edit.onclick = () => openEditor(paper);
  head.append(title,edit);
  section.append(head);
  const details = el('dl');
  details.className = 'detail-fields';
  const fields = [
    ['short_name','论文简称'],['direction','调研方向'],['module','调研模块'],['topics','专题标签'],
    ['published','发布日期'],['owner','归属人'],['last_editor','最近编辑人'],['reading','阅读状态'],['importance','重要性'],
    ['reference','arXiv 编号 / 工程引用'],['url','原文链接'],
    ['problem','核心问题 / 技术路线'],['mechanism','核心机制与创新点'],
    ['evidence','关键量化证据与适用边界'],['notes','阅读笔记']
  ];
  for (const [key, label] of fields) {
    const value = key === 'topics'
      ? paperTopics(paper).filter(topic => topic.module).map(topicLabel).join('、')
      : paper[key];
    if (!value || (key === 'short_name' && value === title.textContent)) continue;
    const group = el('div');
    if (['topics','reference','url','problem','mechanism','evidence','notes'].includes(key)) group.className = 'detail-wide';
    const description = el('dd');
    if ((key === 'url' || key === 'reference') && validOriginalUrl(value)) description.append(externalLink(value,value));
    else description.textContent = value;
    group.append(el('dt',label),description);
    details.append(group);
  }
  section.append(details);
  const attachments = el('div');
  attachments.className = 'paper-attachments';
  section.append(attachments);
  cell.append(section);
  row.append(cell);
  if (window.paperAttachments) window.paperAttachments.render(paper,attachments,reload,paperWrite);
  else attachments.textContent = '成果附件加载失败，请刷新页面。';
  return row;
}

function setDetailsExpanded(paper, open) {
  if (expandedIds.has(paper.id) === open) return;
  const toggle = document.getElementById('paper-toggle-' + paper.id);
  const detailId = 'paper-detail-' + paper.id;
  if (open) {
    toggle.closest('tr').after(paperDetails(paper));
    expandedIds.add(paper.id);
    toggle.setAttribute('aria-controls', detailId);
  } else {
    document.getElementById(detailId)?.remove();
    expandedIds.delete(paper.id);
    toggle.removeAttribute('aria-controls');
  }
  toggle.setAttribute('aria-expanded', String(open));
}

function updatePageDetailsButton() {
  const toggle = $('#toggle-page-details');
  toggle.disabled = visiblePapers.length === 0;
  toggle.textContent = visiblePapers.length && visiblePapers.every(paper => expandedIds.has(paper.id)) ? '收起本页' : '展开本页';
}

function updatePagination(matches, first, totalPages) {
  $('#foot').textContent = matches ? ('第 ' + (first + 1) + '–' + Math.min(first + pageSize,matches) + ' 条，共 ' + matches + ' 条') : '共 0 条记录';
  const select = $('#page-number');
  if (select.options.length !== totalPages) {
    const pages = document.createDocumentFragment();
    for (let n = 1; n <= totalPages; n++) pages.append(new Option(String(n),String(n)));
    select.replaceChildren(pages);
  }
  select.value = String(pageNumber);
  select.disabled = totalPages <= 1;
  $('#page-count').textContent = '/ ' + totalPages + ' 页';
  $('#page-prev').disabled = pageNumber <= 1;
  $('#page-next').disabled = pageNumber >= totalPages;
}

function render({background = false} = {}) {
  const query = $('#search').value.trim().toLowerCase();
  const module = $('#module').value;
  const reading = $('#reading').value;
  const importance = $('#importance').value;
  const year = $('#year-filter').value;
  const owner = $('#owner-filter').value;
  const tag = $('#tag-filter').value;
  const filters = JSON.stringify([direction,query,module,reading,importance,year,owner,tag]);
  if (filters !== previousFilters) {
    previousFilters = filters;
    pageNumber = 1;
    expandedIds.clear();
  }
  const docs = data.papers.filter(paper => !direction || hasTopic(paper, direction));
  const rows = docs.filter(paper =>
    ((!module && !tag) || paperTopics(paper).some(topic =>
      (!direction || topic.direction === direction) &&
      (!module || topic.module === module) &&
      (!tag || topicKey(topic) === tag)
    )) &&
    (!reading || paper.reading === reading) &&
    (!importance || paper.importance === importance) &&
    (!year || publicationYear(paper.published) === year) &&
    (!owner || paperOwners(paper).includes(owner)) &&
    (!query || schema.some(([key]) => String(paper[key] || '').toLowerCase().includes(query)) ||
      paperTopics(paper).some(topic => topic.module && topicLabel(topic).toLowerCase().includes(query)))
  ).sort(comparePublication);
  const totalPages = Math.max(1, Math.ceil(rows.length / pageSize));
  pageNumber = Math.max(1, Math.min(pageNumber, totalPages));
  const first = (pageNumber - 1) * pageSize;
  const visible = rows.slice(first,first + pageSize);
  visiblePapers = visible;
  const retainedIds = new Set((background ? data.papers : visible).map(paper => paper.id));
  for (const id of expandedIds) if (!retainedIds.has(id)) expandedIds.delete(id);
  updatePageDetailsButton();
  $('#heading').textContent = direction ? direction + '方向' : '全部论文';
  $('#summary').textContent = docs.length + ' 条记录　·　' + docs.filter(paper => paper.reading === '已读').length + ' 条已读';
  $('#empty').hidden = rows.length > 0;
  $('#sort-date').closest('th').setAttribute('aria-sort',newestFirst ? 'descending' : 'ascending');
  $('#sort-mark').textContent = newestFirst ? '↓' : '↑';
  const sortLabel = newestFirst ? '发布日期从新到旧，点击切换为从旧到新' : '发布日期从旧到新，点击切换为从新到旧';
  $('#sort-date').title = sortLabel;
  $('#sort-date').setAttribute('aria-label',sortLabel);
  updatePagination(rows.length,first,totalPages);
  const fragment = document.createDocumentFragment();
  for (const paper of visible) {
    fragment.append(paperRow(paper));
    if (expandedIds.has(paper.id)) fragment.append(paperDetails(paper));
  }
  $('#papers').replaceChildren(fragment);
}

$('#toggle-page-details').onclick = () => {
  const open = visiblePapers.some(paper => !expandedIds.has(paper.id));
  for (const paper of visiblePapers) setDetailsExpanded(paper, open);
  updatePageDetailsButton();
};
$('#sort-date').onclick = () => {
  newestFirst = !newestFirst;
  pageNumber = 1;
  expandedIds.clear();
  render();
};
$('#page-prev').onclick = () => { pageNumber--; render(); };
$('#page-next').onclick = () => { pageNumber++; render(); };
$('#page-number').onchange = event => { pageNumber = Number(event.target.value); render(); };
$('#page-size').onchange = event => { pageSize = Number(event.target.value); pageNumber = 1; render(); };
function input(k){return document.getElementById('field-'+k);}
let namedAction = null;

async function openNamed(kind, paper = null) {
  if (kind !== 'owner' && (!categoryUser || !await checkCategorySession())) return;
  if (kind === 'owner') {
    const employee = await requireEmployee();
    if (!employee) return;
    $('#named-item').dataset.employee = employee;
  } else {
    delete $('#named-item').dataset.employee;
  }
  const labels = {
    direction: ['新增方向', '方向名称'],
    module: ['新增子模块', '子模块名称'],
    owner: ['编辑归属人', '归属人姓名或工号']
  };
  namedAction = {kind, paper};
  $('#named-caption').textContent = labels[kind][0];
  $('#named-label').textContent = labels[kind][1];
  $('#named-error').hidden = true;
  $('#parent-field').hidden = kind !== 'module';
  $('#named-parent').required = kind === 'module';
  $('#named-parent').disabled = kind !== 'module';
  const input = $('#named-value');
  input.required = true;
  input.value = paper?.owner || '';
  input.placeholder = kind === 'owner' ? '多人可用顿号分隔' : '';
  input.removeAttribute('list');
  if (kind === 'module') {
    const selected = $('#editor').open ? document.getElementById('field-direction').value : direction;
    setChoices($('#named-parent'), data.directions, '请选择方向', selected);
  }
  if (kind === 'owner') {
    const names = ownerNames(data.papers);
    $('#owner-options').replaceChildren(...names.map(name => new Option(name, name)));
    input.setAttribute('list', 'owner-options');
  }
  $('#named-item').showModal();
  input.focus();
}

function ownerCell(paper) {
  const cell = el('td');
  const button = el('button', paper.owner || '未指定');
  button.type = 'button';
  button.className = paper.owner ? 'owner-name' : 'owner-name unassigned';
  button.setAttribute('aria-label', (paper.short_name || paper.title) + '的归属人：' + (paper.owner || '未指定'));
  button.onclick = () => openNamed('owner', paper);
  cell.append(button);
  return cell;
}

$('#add-direction').onclick = () => openNamed('direction');
$('#add-module').onclick = () => openNamed('module');
$('#named-cancel').onclick = $('#named-close').onclick = () => $('#named-item').close();
$('#named-form').onsubmit = async event => {
  event.preventDefault();
  const {kind, paper} = namedAction;
  if (kind !== 'owner' && !categoryUser) return;
  const name = $('#named-value').value.trim();
  const parent = $('#named-parent').value;
  const message = $('#named-error');
  if (kind === 'module' && !data.directions.includes(parent)) {
    message.textContent = '请选择已有研究方向。';
    message.hidden = false;
    return;
  }
  if (!name || (kind === 'owner' && !validOwner(name))) {
    message.textContent = kind === 'owner' ? '请填写 1 至 80 个字符的归属人姓名或工号。' : '请输入名称。';
    message.hidden = false;
    return;
  }
  $('#named-save').disabled = true;
  try {
    if (kind === 'owner') {
      await request('/api/papers/' + paper.id, 'PUT', {...paper, new_owner: name});
    } else {
      const isModule = kind === 'module';
      await request(isModule ? '/api/modules' : '/api/directions', 'POST', isModule ? {direction: parent, name} : {name});
      if (!$('#editor').open) direction = isModule ? parent : name;
    }
  } catch (error) {
    message.textContent = error.message;
    message.hidden = false;
    return;
  } finally {
    $('#named-save').disabled = false;
  }
  $('#named-item').close();
  try {
    await reload();
    if (kind === 'module' && $('#editor').open) {
      updateEditorCategories(parent, name);
    } else if (kind !== 'owner') {
      $('#module').value = kind === 'module' ? name : '';
      render();
    }
    toast('已保存');
  } catch (error) {
    err(error);
  }
};

function editorField([key, label, type], value, creating) {
  const createLabels = {title:'论文名称',url:'原文链接',direction:'调研方向',module:'调研模块',owner:'归属人'};
  const wrapper = el('label', creating ? createLabels[key] : label);
  const isSelect = ['direction','module','reading','importance'].includes(type);
  const multiline = !creating && type === 'long';
  const node = el(isSelect ? 'select' : multiline ? 'textarea' : 'input');
  node.id = 'field-' + key;
  node.name = key;
  node.required = creating || key === 'owner';
  if (key === 'owner') node.placeholder = '姓名或工号，多人用顿号分隔';
  if (multiline || (creating && ['title','url'].includes(key))) wrapper.className = 'wide';
  if (type === 'reading' || type === 'importance') {
    choices(node, type === 'reading' ? statuses : levels);
    node.value = value ?? '';
    paintState(node,type);
    node.onchange = () => paintState(node,type);
  } else if (!isSelect) {
    if (!multiline) {
      if (key === 'url') {
        node.type = creating ? 'url' : 'text';
        node.inputMode = 'url';
      } else if (type === 'date' && (!value || /^\d{4}-\d{2}-\d{2}$/.test(value))) {
        node.type = 'date';
      } else {
        node.type = 'text';
      }
    }
    node.value = value ?? '';
    if (creating && key === 'url') node.placeholder = 'https://…';
  }
  wrapper.append(node);
  return wrapper;
}

let draftTopics = [];

function createTopicEditor() {
  const group = el('fieldset');
  group.className = 'wide editor-topics';
  const list = el('div');
  list.id = 'chosen-topics';
  list.className = 'paper-topics';
  const choice = el('select');
  choice.id = 'choose-topic';
  choice.setAttribute('aria-label', '添加专题标签');
  choice.onchange = () => {
    if (!choice.value) return;
    const [direction, module] = JSON.parse(choice.value);
    draftTopics.push({direction, module});
    refreshTopicEditor();
  };
  group.append(el('legend', '其他专题标签'), list, choice);
  return group;
}

function refreshTopicEditor() {
  const choice = $('#choose-topic');
  if (!choice) return;
  const primary = topicKey({direction:input('direction').value, module:input('module').value});
  const chosen = new Set(draftTopics.map(topicKey));
  chosen.add(primary);
  setTopicChoices(choice, catalogTopics().filter(t => !chosen.has(topicKey(t))), '添加研究方向-子模块');
  choice.disabled = choice.options.length <= 1;
  const list = $('#chosen-topics');
  list.replaceChildren();
  for (const [index, topic] of draftTopics.entries()) {
    if (topicKey(topic) === primary) continue;
    const remove = el('button', topicLabel(topic) + ' ×');
    remove.type = 'button';
    remove.className = 'topic-label';
    remove.setAttribute('aria-label', '移除标签 ' + topicLabel(topic));
    remove.onclick = () => {
      draftTopics.splice(index, 1);
      refreshTopicEditor();
      choice.focus({preventScroll:true});
    };
    list.append(remove);
  }
}

function updateEditorCategories(parent, module) {
  const previousDirection = input('direction').value;
  const previousModule = input('module').value;
  setChoices(input('direction'), data.directions, '请选择方向', parent);
  const selected = input('direction').value;
  const modules = registeredModules(selected);
  const placeholder = !selected ? '请先选择方向' : modules.length ? '请选择子模块' : '该方向暂无子模块';
  setChoices(input('module'), modules, placeholder, module);
  input('module').disabled = !selected || !modules.length;
  refreshTopicEditor();
  const hint = $('#entry-category-help');
  if (hint) {
    hint.hidden = !selected || modules.length > 0;
    updateEntryHint();
  }
  $('#submit').disabled = !active && (!data.directions.length || (!!selected && !modules.length));
  if ($('#editor').open && (selected !== previousDirection || input('module').value !== previousModule)) {
    scheduleDuplicateCheck();
  }
}

// The two requests use the same File. No draft file is kept on the server.
function setupPaperImport() {
  const dialog = $('#import-dialog');
  const fileInput = $('#import-file');
  const pick = $('#import-pick');
  const submit = $('#import-submit');
  const cancel = $('#import-cancel');
  const status = $('#import-status');
  const error = $('#import-error');
  const results = $('#import-results');
  const rows = $('#import-rows');
  const issues = $('#import-issues');
  const hint = $('#import-name').textContent;
  let file, preview;

  function reset() {
    file = preview = null;
    fileInput.value = '';
    $('#import-name').textContent = hint;
    pick.textContent = '选择 Excel 文件';
    submit.textContent = '确认导入';
    submit.disabled = true;
    status.textContent = '';
    results.hidden = error.hidden = $('#import-filter').hidden = true;
    issues.checked = false;
    rows.replaceChildren();
  }

  function showRows() {
    const fragment = document.createDocumentFragment();
    for (const row of preview.rows) {
      if (issues.checked && row.status === 'ready') continue;
      const tr = el('tr');
      tr.dataset.status = row.status;
      const title = el('td', row.title || '未填写名称');
      title.append(el('small', row.url));
      const message = {ready:'', invalid:'错误　', duplicate:'重复　'}[row.status] + row.message;
      tr.append(el('td', row.row), title, el('td', [row.direction, row.module].filter(Boolean).join(' / ')),
                el('td', row.owner), el('td', message));
      fragment.append(tr);
    }
    rows.replaceChildren(fragment);
    results.scrollTop = 0;
  }

  async function upload(commit) {
    pick.disabled = cancel.disabled = submit.disabled = true;
    status.textContent = commit ? '正在导入…' : '正在检查表格…';
    error.hidden = true;
    try {
      const headers = {'Content-Type':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'};
      if (commit) headers['X-Paperdesk-Preview'] = preview.preview;
      const response = await paperWrite(commit ? '/api/papers/import' : '/api/papers/import-preview',
                                        {method:'POST', headers, body:file});
      const result = await response.json();
      if (!response.ok) throw Error(result.error || '导入失败，请重新选择文件。');
      if (commit) {
        dialog.close();
        toast('已导入 ' + result.imported + ' 篇，跳过 ' + result.skipped + ' 行');
        await reload().catch(err);
        return;
      }
      preview = result;
      const duplicates = result.rows.filter(r => r.status === 'duplicate').length;
      const invalid = result.rows.length - result.ready - duplicates;
      status.textContent = '可导入 ' + result.ready + ' 篇，重复 ' + duplicates + ' 行，错误 ' + invalid + ' 行';
      $('#import-filter').hidden = !result.ready || result.ready === result.rows.length;
      submit.textContent = result.ready ? '确认导入 ' + result.ready + ' 篇' : '无可导入论文';
      showRows();
      results.hidden = false;
    } catch (e) {
      preview = null;
      status.textContent = '';
      error.hidden = false;
      error.textContent = e instanceof TypeError || e instanceof SyntaxError
        ? (commit ? '未收到导入结果，请刷新列表核对后再试。' : '检查失败，请确认连接后重新选择文件。')
        : e.message;
      results.hidden = $('#import-filter').hidden = true;
      submit.textContent = '确认导入';
    } finally {
      pick.disabled = cancel.disabled = false;
      submit.disabled = !preview?.ready;
    }
  }

  $('#import-open').onclick = async () => {
    const employee = await requireEmployee();
    if (!employee) return;
    reset();
    dialog.dataset.employee = employee;
    dialog.showModal();
  };
  pick.onclick = () => fileInput.click();
  fileInput.onchange = () => {
    const selected = fileInput.files[0];
    if (!selected) return;
    reset();
    file = selected;
    $('#import-name').textContent = file.name;
    pick.textContent = '重新选择文件';
    if (!/\.xlsx$/i.test(file.name) || file.size > 5 * 1024 * 1024) {
      error.hidden = false;
      error.textContent = '请选择不超过 5 MB 的 .xlsx 文件。';
      return;
    }
    upload(false);
  };
  issues.onchange = showRows;
  dialog.oncancel = event => { if (cancel.disabled) event.preventDefault(); };
  dialog.onclose = reset;
  cancel.onclick = () => dialog.close();
  submit.onclick = () => upload(true);
}
setupPaperImport();

async function openEditor(paper) {
  const employee = await requireEmployee();
  if (!employee) return;
  active = paper;
  draftTopics = [...(paper?.tags || [])];
  const creating = !paper;
  const dialog = $('#editor');
  dialog.dataset.employee = employee;
  const fields = $('#fields');
  fields.replaceChildren();
  dialog.classList.toggle('quick-entry', creating);
  $('#form-error').hidden = true;
  $('#caption').textContent = creating ? '登记论文' : '编辑论文';
  $('#remove').hidden = creating;
  const source = $('#source');
  source.hidden = true;
  source.removeAttribute('href');
  if (paper && validOriginalUrl(paper.url || '')) {
    source.href = paper.url;
    source.hidden = false;
  }
  if (creating) {
    const specs = Object.fromEntries(schema.map(field => [field[0], field]));
    for (const key of ['title','url','direction','module','owner']) fields.append(editorField(specs[key], key === 'owner' ? employee : '', true));
    const hint = el('div');
    hint.id = 'entry-category-help';
    const hintText = el('span');
    hintText.id = 'entry-category-message';
    hint.append(hintText);
    const add = el('button','新增子模块');
    add.id = 'entry-add-module';
    add.type = 'button';
    add.onclick = () => openNamed('module');
    hint.append(add);
    fields.append(hint);
  } else {
    for (const spec of schema) {
      const key = spec[0];
      fields.append(editorField(spec, key === 'owner' ? (paper.owner || employee) : paper[key], false));
    }
  }
  fields.append(createTopicEditor());
  const currentModule = $('#module').value;
  const parents = currentModule ? data.directions.filter(d => registeredModules(d).includes(currentModule)) : [];
  const contextualDirection = direction || (parents.length === 1 ? parents[0] : '');
  updateEditorCategories(paper ? paper.direction : contextualDirection, paper ? paper.module : currentModule);
  input('direction').onchange = () => updateEditorCategories(input('direction').value,'');
  stopDuplicateCheck();
  const notice = el('div');
  notice.id = 'duplicate-hint';
  notice.className = 'duplicate-notice';
  notice.setAttribute('role','status');
  notice.hidden = true;
  input('url').closest('label').after(notice);
  input('url').addEventListener('input', scheduleDuplicateCheck);
  input('module').addEventListener('change', () => { refreshTopicEditor(); scheduleDuplicateCheck(); });
  dialog.showModal();
  input(creating ? 'title' : 'short_name').focus();
}

const duplicateLabels = {doi:'同一 DOI', arxiv:'同一 arXiv 论文'};
let duplicateTimer;
let duplicateRevision = 0;

function duplicateRecord(paper, reasons = []) {
  const item = el('li');
  const link = el('a', paper.title || '查看论文');
  link.href = '?paper=' + encodeURIComponent(paper.id);
  link.target = '_blank';
  link.rel = 'noopener';
  link.title = '在新标签页查看已登记记录';
  const details = [...reasons.map(reason => duplicateLabels[reason]).filter(Boolean)];
  const category = [paper.direction, paper.module].filter(Boolean).join(' / ');
  if (category) details.push(category);
  if (paper.owner) details.push('归属人 ' + paper.owner);
  details.push('记录 #' + paper.id);
  item.append(link, el('small', details.join(' · ')));
  return item;
}

function displayDuplicateMatches(matches, rejected = false) {
  const notice = $('#duplicate-hint');
  notice.replaceChildren();
  notice.hidden = !matches.length;
  if (notice.hidden) return;
  notice.append(el('strong', rejected ? '此模块已登记该原文链接，本次未保存。' : '此模块已登记该原文链接，可查看已有记录。'));
  const records = el('ul');
  for (const paper of matches) records.append(duplicateRecord(paper, paper.reasons));
  notice.append(records);
}

function stopDuplicateCheck() {
  clearTimeout(duplicateTimer);
  duplicateRevision++;
}

function scheduleDuplicateCheck() {
  stopDuplicateCheck();
  const revision = duplicateRevision;
  displayDuplicateMatches([]);
  const payload = {direction:input('direction').value, module:input('module').value, url:input('url').value.trim()};
  if (!payload.direction || !payload.module || !validOriginalUrl(payload.url)) return;
  if (active && payload.direction === active.direction && payload.module === active.module && payload.url === active.url) return;
  if (active) payload.exclude_id = active.id;
  duplicateTimer = setTimeout(async () => {
    try {
      const result = await request('/api/papers/duplicate-check','POST',payload);
      if (revision === duplicateRevision && $('#editor').open) displayDuplicateMatches(result.matches);
    } catch {
      // Save performs the authoritative check even if this preview is unavailable.
    }
  }, 350);
}

$('#editor').addEventListener('close', stopDuplicateCheck);

function revealPaperFromLink() {
  const id = new URLSearchParams(location.search).get('paper');
  if (id === null) return;
  const index = [...data.papers].sort(comparePublication).findIndex(paper => String(paper.id) === id);
  if (index === -1) { err(Error('这条论文记录已删除或不存在。')); return; }
  direction = '';
  for (const id of ['search','reading','importance','module','year-filter','owner-filter','tag-filter']) $('#' + id).value = '';
  updateTableFilters();
  paintState($('#reading'),'reading');
  paintState($('#importance'),'importance');
  nav();
  render();
  pageNumber = Math.floor(index / pageSize) + 1;
  expandedIds.add(Number(id));
  render();
  const title = document.getElementById('paper-toggle-' + id);
  if (title) {
    title.focus({preventScroll:true});
    title.scrollIntoView({block:'center'});
  }
}

function validOriginalUrl(value) {
  if (!/^https?:\/\//i.test(value)) return false;
  try { return !!new URL(value).hostname; } catch { return false; }
}

function formError(error) {
  $('#form-error').textContent = error.message;
  $('#form-error').hidden = false;
}

$('#form').onsubmit = async event => {
  event.preventDefault();
  const creating = !active;
  const values = Object.fromEntries(new FormData(event.currentTarget));
  const title = (values.title || '').trim();
  const url = (values.url || '').trim();
  const parent = values.direction || '';
  const module = values.module || '';
  if (!title && (creating || !(values.short_name || '').trim())) {
    formError(Error('请填写论文名称。'));
    input('title').focus();
    return;
  }
  if ((creating || (url && url !== active.url)) && !validOriginalUrl(url)) {
    formError(Error('请输入以 http:// 或 https:// 开头的完整原文链接。'));
    input('url').focus();
    return;
  }
  const categoryEdited = creating || parent !== active.direction || module !== active.module;
  if (categoryEdited && (!data.directions.includes(parent) || !registeredModules(parent).includes(module))) {
    formError(Error('请选择已有研究方向和该方向下的子模块。'));
    return;
  }
  const owner = values.owner.trim();
  const ownerEdited = creating || owner !== active.owner;
  if (ownerEdited && !validOwner(owner)) {
    formError(Error('请填写 1 至 80 个字符的归属人姓名或工号。'));
    input('owner').focus();
    return;
  }
  const payload = {...(active || {reading:'未读', importance:'一般'}), ...values, title, url, direction:parent, module, tags:draftTopics};
  if (ownerEdited) payload.new_owner = owner;
  const submittedRevision = duplicateRevision;
  $('#submit').disabled = true;
  try {
    await request(creating ? '/api/papers' : '/api/papers/'+active.id, creating ? 'POST' : 'PUT', payload);
  } catch (error) {
    if (error.duplicates?.length) {
      if (submittedRevision !== duplicateRevision || !$('#editor').open) return;
      stopDuplicateCheck();
      $('#form-error').hidden = true;
      displayDuplicateMatches(error.duplicates, true);
      return;
    }
    await reload().catch(() => {});
    formError(error);
    return;
  } finally {
    if ($('#editor').open) updateEditorCategories(input('direction').value,input('module').value);
  }
  $('#editor').close();
  try {
    await reload();
    toast('已保存');
  } catch (error) { err(error); }
};
let deleteKind = 'direction';
let deletePending = false;

function updateDeleteChoices(parent, module) {
  const deletingModule = deleteKind === 'module';
  const options = deletingModule ? data.directions.filter(d => registeredModules(d).length > 0) : data.directions;
  setChoices($('#delete-parent'), options, '请选择方向', parent);
  const selected = $('#delete-parent').value;
  const modules = registeredModules(selected);
  setChoices($('#delete-child'), modules, selected ? '请选择子模块' : '请先选择方向', module);
  $('#delete-module-field').hidden = !deletingModule;
  $('#delete-child').required = deletingModule;
  $('#delete-child').disabled = !deletingModule || !selected;
  const child = $('#delete-child').value;
  const target = deletingModule ? child : selected;
  const used = target ? data.papers.filter(p => hasTopic(p, selected, deletingModule ? child : '')).length : 0;
  const message = $('#category-explanation');
  message.textContent = '';
  if (used) {
    message.textContent = '还有 ' + used + ' 条论文使用这个' + (deletingModule ? '子模块' : '方向') + '，请先调整这些论文的分类或专题标签。';
  } else if (target && deletingModule) {
    message.textContent = '将删除“' + selected + '”下的空子模块“' + child + '”。';
  } else if (target) {
    message.textContent = '将删除方向“' + selected + '”' + (modules.length ? '及其 ' + modules.length + ' 个空子模块。' : '。');
  }
  $('#category-confirm').disabled = !target || used > 0 || deletePending;
}

async function openCategoryDelete(kind) {
  if (!categoryUser || !await checkCategorySession()) return;
  deleteKind = kind;
  $('#category-caption').textContent = kind === 'module' ? '删除子模块' : '删除方向';
  $('#category-error').hidden = true;
  const module = $('#module').value;
  const parents = module ? data.directions.filter(d => registeredModules(d).includes(module)) : [];
  updateDeleteChoices(direction || (parents.length === 1 ? parents[0] : ''), module);
  $('#delete-category').showModal();
  $('#delete-parent').focus();
}

$('#delete-direction').onclick = () => openCategoryDelete('direction');
$('#delete-module').onclick = () => openCategoryDelete('module');
$('#category-cancel').onclick = $('#category-close').onclick = () => $('#delete-category').close();
$('#delete-parent').onchange = () => {
  $('#category-error').hidden = true;
  updateDeleteChoices($('#delete-parent').value, '');
};
$('#delete-child').onchange = () => {
  $('#category-error').hidden = true;
  updateDeleteChoices($('#delete-parent').value, $('#delete-child').value);
};
$('#category-form').onsubmit = async event => {
  event.preventDefault();
  if (!categoryUser || $('#category-confirm').disabled || deletePending) return;
  const parent = $('#delete-parent').value;
  const module = $('#delete-child').value;
  const isModule = deleteKind === 'module';
  deletePending = true;
  $('#category-confirm').disabled = true;
  try {
    await request(isModule ? '/api/modules' : '/api/directions', 'DELETE', isModule ? {direction:parent,name:module} : {name:parent});
  } catch (error) {
    await reload().catch(() => {});
    $('#category-error').textContent = error.message;
    $('#category-error').hidden = false;
    return;
  } finally {
    deletePending = false;
    updateDeleteChoices($('#delete-parent').value, $('#delete-child').value);
  }
  $('#delete-category').close();
  try {
    await reload();
    toast(isModule ? '子模块已删除' : '方向已删除');
  } catch (error) { err(error); }
};

$('#remove').onclick=()=>{if(active){$('#deletetitle').textContent=active.short_name||active.title;$('#confirmation').showModal();}};
$('#confirmdelete').onclick=async()=>{if(!active)return;$('#confirmdelete').disabled=true;try{await request('/api/papers/'+active.id,'DELETE',{version:active.version});$('#confirmation').close();$('#editor').close();await reload();toast('记录已删除');}catch(ex){$('#confirmation').close();formError(ex);}finally{$('#confirmdelete').disabled=false;}};
$('#keep').onclick=()=>$('#confirmation').close();$('#cancel').onclick=$('#close').onclick=()=>$('#editor').close();$('#create').onclick=()=>openEditor(null);$('#search').oninput=render;
choices($('#reading'),statuses,'全部状态');choices($('#importance'),levels,'全部级别');paintState($('#importance'), 'importance'); paintState($('#reading'), 'reading');
for (const id of ['reading', 'importance', 'module', 'year-filter', 'owner-filter', 'tag-filter']) {
  $('#'+id).onchange = () => { if (id === 'reading' || id === 'importance') paintState($('#'+id), id); render(); };
}
let automaticRefreshRunning = false;
async function refreshWorkspace() {
  if (automaticRefreshRunning || document.hidden || !employeeId || window.paperdeskGate.leaving) return;
  automaticRefreshRunning = true;
  try {
    if (!await syncEmployee() || document.hidden || window.paperdeskGate.leaving) return;
    await Promise.all([checkCategorySession(), reload({background:true})]);
  } catch (error) {
    if (!window.paperdeskGate.leaving && ($('#error').hidden || $('#error').dataset.automatic)) {
      err(error instanceof TypeError ? Error('暂时无法连接登记台，恢复连接后将自动更新。') : error);
      $('#error').dataset.automatic = 'true';
    }
  } finally {
    automaticRefreshRunning = false;
  }
}
document.addEventListener('visibilitychange', refreshWorkspace);
window.setInterval(refreshWorkspace, 60000);

async function initializeWorkspace() {
  if (window.paperdeskGate.leaving) return;
  try {
    if (!await syncEmployee() || window.paperdeskGate.leaving) return;
  } catch {
    window.paperdeskGate.open('unavailable');
    return;
  }
  document.body.hidden = false;
  if (!catalogLinkRequested()) checkCategorySession();
  reload().then(() => { if (!window.paperdeskGate.leaving) revealPaperFromLink(); }).catch(err);
}
const initialEmployee = initializeWorkspace();
initialEmployee.then(openCatalogFromLink).catch(err);
