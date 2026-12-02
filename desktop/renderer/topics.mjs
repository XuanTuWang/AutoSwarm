import { t } from './i18n.mjs';
import { providers, labels } from './model.mjs';

export function nativeAddress(session) {
  if (session.external) return session.binding?.session_id;
  const call = session.latest;
  return call?.result?.native_session_id || call?.handle?.native_session_id || call?.task?.native_session_id;
}

export function matchingSession(sessions, workspace, binding) {
  const matches = sessions.filter(s => s.provider === binding.provider && nativeAddress(s) === binding.thread_id &&
    (s.external ? s.binding?.workspace : s.latest?.task.workspace) === workspace);
  return matches.length === 1 ? matches[0] : null;
}

const routeLabels = {
  ...labels, pending: '等待中', queued: '排队中', submitted: '已投递', delivered: '已投递',
  received: '已接收', not_sent: '未发送', expired: '已过期', attempted: '已尝试投递', denied: '已拒绝', unknown: '状态未知'
};

export function topicPage(topic, sessions, { escape, logo }) {
  const bindings = topic.bindings.map(b => {
    const match = matchingSession(sessions, topic.workspace, b);
    const open = match ? `<button class="text-button" data-session="${escape(match.id)}">${t('查看会话')}</button>` : '';
    return `<article class="trace-call"><div class="trace-head">${logo(b.provider)}<strong>${escape(providers[b.provider] || b.provider)}</strong><span class="trace-name">${escape(b.title)}</span>${open}</div><code>${escape(b.thread_id)}</code></article>`;
  }).join('');
  const routes = [...topic.routes].reverse().map(r => {
    const name = key => escape(providers[key] || key);
    const state = escape(t(routeLabels[r.state] || r.state));
    const reply = r.reply ? `<div class="topic-reply">${escape(r.reply)}</div>` : '';
    return `<article class="trace-call"><div class="trace-head"><strong>${name(r.source_provider)} → ${name(r.provider)}</strong><span class="trace-meta">${state}</span></div><code>${escape(r.request_id)}</code>${r.error_code ? `<small>${escape(r.error_code)}</small>` : ''}${reply}</article>`;
  }).join('');
  return `<div class="conversation-scroll"><div class="reading-column trace-view topic-view"><h2>${t('已关联的对话')}</h2>${bindings}<h2>${t('派发记录')}</h2>${routes || `<p class="trace-empty">${t('这个话题还没有派发记录。')}</p>`}</div></div>`;
}
