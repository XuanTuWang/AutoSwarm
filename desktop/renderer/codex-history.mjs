import { locale, t } from './i18n.mjs';

function receiptText(value) {
  if (value.error_code === 'native_session_busy') return t('原窗口仍占用这个会话，这条消息尚未发送。');
  if (value.error_code === 'native_session_mismatch') return t('原生客户端返回了另一个会话，这条消息尚未发送。');
  if (value.error_code === 'native_delivery_uncertain') return t('送达状态不明，请先在原会话查看消息，再决定是否重发。');
  if (value.message_id) {
    const state = value.state || value.delivery?.state;
    if (state === 'attempted') return t('已尝试投递，原生客户端尚未确认。');
    if (state === 'queued') return t('已在本地排队，等待投递。');
    if (state === 'submitted') return t('原生客户端已接受消息。');
    if (state === 'delivered') return t('消息已有送达回执。');
    if (state === 'needs_attention') return t('消息需要处理。');
  } else if (value.call_id) {
    if (value.outcome === 'completed') return t('续接调用已完成。');
    if (value.outcome === 'cancelled' || value.state === 'interrupted') return t('续接调用已中断。');
    if (value.outcome === 'failed') return t('续接调用失败。');
    if (['running', 'started'].includes(value.state)) return t('已启动后台续接，等待结果。');
  }
  return t('尚无确认回执。');
}

function updatedTime(value) {
  if (value == null || value === '') return '';
  const date = new Date(typeof value === 'number' ? value * 1000 : value);
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleString(locale());
}

export function openCodexHistory(dialog, desk) {
  dialog.innerHTML = `<div class="dialog-heading"><h2 id="codex-history-title">${t('查找 Codex 历史会话')}</h2>
    <button type="button" class="icon-button" aria-label="${t('关闭')}" data-dismiss>×</button></div>
    <div class="history-body"><form class="history-query">
      <div class="history-project"><button type="button" class="secondary" data-project>${t('选择项目目录')}</button><span class="path" data-path></span></div>
      <label for="codex-title">${t('会话标题')}</label>
      <div class="history-line"><input id="codex-title" type="search" autocomplete="off" required><button type="submit" class="secondary">${t('查找')}</button></div>
    </form><fieldset class="history-matches" hidden><legend>${t('选择会话')}</legend><div data-rows></div></fieldset>
    <button type="button" class="small-button" data-more hidden>${t('加载更多')}</button>
    <form class="history-message" hidden><label for="codex-message">${t('续接消息')}</label>
      <textarea id="codex-message" rows="3" maxlength="200000" required></textarea>
      <button class="primary">${t('发到所选会话')}</button></form>
    <p role="status" aria-live="polite" data-status></p>
    <div class="history-receipt" hidden><code></code><button type="button" class="small-button" data-refresh>${t('查看最新状态')}</button></div></div>`;
  const get = selector => dialog.querySelector(selector);
  const query = get('.history-query'), project = get('[data-project]'), title = get('#codex-title'), pathLabel = get('[data-path]');
  const matches = get('.history-matches'), rows = get('[data-rows]'), more = get('[data-more]');
  const message = get('.history-message'), draft = get('#codex-message'), status = get('[data-status]');
  const receipt = get('.history-receipt'), refresh = get('[data-refresh]'), close = get('[data-dismiss]');
  let cwd = '', cursor = null, pending = false, receiptId = '', sentText = '', sending = false;
  const shown = new Set();
  function selected() { return rows.querySelector('input:checked')?.value; }
  function controls() {
    project.disabled = title.disabled = more.disabled = refresh.disabled = matches.disabled = pending;
    query.querySelector('[type=submit]').disabled = pending || !cwd || !title.value.trim();
    draft.disabled = pending;
    message.querySelector('button').disabled = pending || !selected() || !draft.value.trim();
    close.disabled = sending;
  }
  function clearReceipt() { receiptId = ''; sentText = ''; receipt.hidden = true; status.textContent = ''; }
  function clearResults() {
    rows.replaceChildren(); shown.clear(); cursor = null;
    matches.hidden = more.hidden = message.hidden = true;
    draft.value = ''; clearReceipt(); controls();
  }
  function showReceipt(value) {
    status.textContent = receiptText(value);
    receiptId = value.message_id || value.call_id || '';
    receipt.hidden = !receiptId;
    receipt.querySelector('code').textContent = receiptId;
    if (!draft.value && ['native_session_busy', 'native_session_mismatch'].includes(value.error_code)) draft.value = sentText;
  }
  async function run(action, label) {
    if (pending) return;
    pending = true; controls(); status.textContent = label;
    try { await action(); }
    catch (error) { status.textContent = error.message; }
    finally { pending = sending = false; controls(); }
  }
  function addRow(thread) {
    if (shown.has(thread.id)) return;
    shown.add(thread.id);
    const label = document.createElement('label'), radio = document.createElement('input');
    radio.type = 'radio'; radio.name = 'codex-thread'; radio.value = thread.id;
    const body = document.createElement('span'), name = document.createElement('strong'), meta = document.createElement('small');
    name.textContent = thread.title || t('无标题');
    meta.textContent = [updatedTime(thread.updated_at), thread.id].filter(Boolean).join(' · ');
    body.append(name, meta); label.append(radio, body); rows.append(label);
  }
  function search(append) {
    if (!append) clearResults();
    return run(async () => {
      const result = await desk.findCodexThreads(cwd, title.value.trim(), append ? cursor : null);
      for (const thread of result.threads) addRow(thread);
      cursor = result.next_cursor;
      more.hidden = !cursor; matches.hidden = !shown.size;
      status.textContent = shown.size ? '' : t('没有匹配的会话');
    }, t('正在查找…'));
  }
  project.onclick = () => run(async () => {
    const path = await desk.chooseCodexProject();
    if (path) { cwd = path; pathLabel.textContent = path; clearResults(); }
  }, '');
  title.oninput = clearResults;
  query.onsubmit = event => { event.preventDefault(); if (!pending && cwd && title.value.trim()) search(false); };
  more.onclick = () => search(true);
  matches.onchange = () => { draft.value = ''; clearReceipt(); message.hidden = false; controls(); draft.focus(); };
  draft.oninput = controls;
  message.onsubmit = event => {
    event.preventDefault();
    if (pending || !selected() || !draft.value.trim()) return;
    clearReceipt();
    sending = true;
    sentText = draft.value;
    run(async () => {
      const result = await desk.continueCodexThread(cwd, selected(), sentText);
      if (result.message_id || result.call_id) draft.value = '';
      showReceipt(result);
    }, t('正在请求续接…'));
  };
  refresh.onclick = () => run(async () => showReceipt(await desk.codexReceipt(receiptId)), t('正在读取回执…'));
  close.onclick = () => dialog.close();
  dialog.oncancel = event => { if (sending) event.preventDefault(); };
  controls(); dialog.showModal();
}
