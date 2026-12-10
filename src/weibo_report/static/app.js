const $ = (selector) => document.querySelector(selector);
let current = { tasks: [], paused: false };
let materialSavedId = null;

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, (char) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  })[char]);
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.detail || response.statusText);
  return data;
}

const STATE_LABEL = { dismissed: '不举报' };

function needsManualView(task) {
  // OCR evidence the machine could not certify: the operator looks at the
  // picture before this is confirmed, and a batch never takes it along.
  return (task.proposal_notes || '').includes('待看图');
}

function acceptAttr() {
  // Follow the server's gate instead of a second hardcoded list, so a webp
  // picked in real mode cannot read as ready and fail at the upload.
  const suffixes = current.image_suffixes && current.image_suffixes.length
    ? current.image_suffixes
    : ['.png', '.jpg', '.jpeg'];
  const types = suffixes.map((suffix) => 'image/' + suffix.replace('.', '').replace('jpg', 'jpeg'));
  return ' accept="' + [...new Set(types)].join(',') + '"';
}

function taskHtml(task) {
  const id = task.id;
  const editable = task.state === 'pending_review';
  const terminal = TERMINAL_STATES.includes(task.state);
  const canUnlock = terminal && (task.state !== 'unknown' || task.unknown_reviewed_at);
  const confidence = task.proposal_confidence || '';
  const source = task.source_text
    ? '<details class="source"><summary>原文' + (confidence ? '（拟定把握：' + escapeHtml(confidence) + '）' : '') + '</summary>' +
      '<p class="source-text">' + escapeHtml(task.source_text) + '</p>' +
      (task.proposal_notes ? '<p class="meta">拟定说明：' + escapeHtml(task.proposal_notes) + '</p>' : '') +
      (task.repost_of ? '<p class="meta">转发自：' + escapeHtml(task.repost_of) + '</p>' : '') +
      '</details>'
    : '';
  return '<article class="task-card" data-task-id="' + id + '" data-previous-task-id="' + (task.previous_task_id || '') + '">' +
    '<h3>任务 ' + id + ' <span id="state-' + id + '" class="state">' + escapeHtml(STATE_LABEL[task.state] || task.state) + '</span></h3>' +
    '<p class="meta">原始 URL：' + escapeHtml(task.original_url) + '<br>' +
      '稳定 ID：' + escapeHtml(task.stable_id || '无法识别，禁止提交') + '<br>' +
      '发布时间：' + escapeHtml(task.published_at || '未知') + '<br>' +
      '来源账号：' + escapeHtml(task.source_uid || '手工导入') + '<br>' +
      '关联旧任务：' + escapeHtml(task.previous_task_id || '无') + '</p>' +
    source +
    '<label>举报类型 <input id="report-type-' + id + '" value="' + escapeHtml(task.report_type) + '" ' + (editable ? '' : 'disabled') + '></label>' +
    '<label>说明 <textarea id="explanation-' + id + '" ' + (editable ? '' : 'disabled') + '>' + escapeHtml(task.explanation) + '</textarea></label>' +
    '<label>证据 <textarea id="evidence-' + id + '" ' + (editable ? '' : 'disabled') + '>' + escapeHtml(task.evidence) + '</textarea></label>' +
    (needsManualView(task) ? '<p class="meta"><a id="collected-image-' + id + '" href="/api/collected-image/' + id + '" target="_blank" rel="noopener">看取证图核对</a></p>' : '') +
    (editable ?
      '<label>上传证据图片 <input type="file" id="evidence-file-' + id + '"' + acceptAttr() + '></label>' +
      '<button id="save-' + id + '" data-action="save" data-id="' + id + '" type="button">保存并检查材料</button>' +
      '<span id="material-status-' + id + '" role="status"></span>' +
      '<button id="confirm-' + id + '" data-action="confirm" data-id="' + id + '" type="button">仅确认当前材料</button>' +
      '<button id="confirm-run-' + id + '" data-action="confirm-run" data-id="' + id + '" type="button">确认并执行当前一条</button>' +
      '<label>不举报理由 <textarea id="dismiss-reason-' + id + '"></textarea></label>' +
      '<button id="dismiss-' + id + '" data-action="dismiss" data-id="' + id + '" type="button">标记为不举报</button>' : '') +
    (task.state === 'dismissed' ?
      '<p class="meta">不举报理由：' + escapeHtml(task.dismiss_reason || '未记录') + '</p>' +
      '<label>恢复理由 <textarea id="reopen-reason-' + id + '"></textarea></label>' +
      '<button id="reopen-dismissed-' + id + '" data-action="reopen-dismissed" data-id="' + id + '" type="button">恢复为待审</button>' : '') +
    (TERMINAL_STATES.includes(task.state) ?
      (task.archived_at ?
        '<p class="meta" id="archived-at-' + id + '">已归档：' + escapeHtml(task.archived_at) + '</p>' +
        '<label>取消归档理由 <textarea id="archive-reason-' + id + '"></textarea></label>' +
        '<button id="unarchive-' + id + '" data-action="unarchive" data-id="' + id + '" type="button">取消归档，恢复显示</button>' :
        '<label>归档理由 <textarea id="archive-reason-' + id + '"></textarea></label>' +
        '<button id="archive-' + id + '" data-action="archive" data-id="' + id + '" type="button">归档折叠（不删行）</button>') : '') +
    (task.state === 'confirmed' ?
      '<button id="execute-' + id + '" data-action="execute" data-id="' + id + '" type="button">执行当前一条</button>' : '') +
    (terminal ?
      '<p>回执：<span id="receipt-' + id + '" class="receipt">' + escapeHtml(task.receipt_id || task.error_code || '无') + '</span></p>' +
      (task.evidence_image ? '<a class="evidence-link" id="evidence-link-' + id + '" href="/api/evidence/' + id + '" target="_blank" rel="noopener">查看证据截图</a>' : '<p class="warning">证据截图缺失</p>') : '') +
    (task.state === 'failed' ?
      '<button id="reopen-' + id + '" data-action="reopen" data-id="' + id + '" type="button">退回待审重试</button>' : '') +
    (task.state === 'unknown' ? (task.unknown_reviewed_at ?
      '<p id="unknown-reviewed-' + id + '">已人工核对</p>' :
      '<label>unknown 人工核对记录 <textarea id="unknown-note-' + id + '"></textarea></label>' +
      '<button id="review-unknown-' + id + '" data-action="review-unknown" data-id="' + id + '" type="button">保存人工核对</button>') : '') +
    (canUnlock ?
      '<fieldset><legend>再次举报：必须提供新证据并重新确认</legend>' +
      '<label>举报类型 <input id="unlock-type-' + id + '" value="' + escapeHtml(task.report_type) + '"></label>' +
      '<label>说明 <textarea id="unlock-explanation-' + id + '">' + escapeHtml(task.explanation) + '</textarea></label>' +
      '<label>新证据 <textarea id="unlock-evidence-' + id + '"></textarea></label>' +
      '<label>解锁理由 <textarea id="unlock-reason-' + id + '"></textarea></label>' +
      '<label><input id="unlock-approved-' + id + '" type="checkbox"> 我明确批准关联旧任务并重新确认</label>' +
      '<button id="unlock-' + id + '" data-action="unlock" data-id="' + id + '" type="button">人工解锁再次举报</button></fieldset>' : '') +
    '</article>';
}

const TERMINAL_STATES = ['submitted', 'failed', 'unknown', 'dismissed'];

function visibleTasks() {
  const state = $('#state-filter').value;
  const emptyTypeOnly = $('#empty-type-only').checked;
  const hideTerminal = $('#hide-terminal').checked;
  const targetSel = document.querySelector('#target-filter');
  const target = targetSel ? targetSel.value : '';
  const archiveSel = document.querySelector('#archive-filter');
  const archive = archiveSel ? archiveSel.value : 'active';
  return current.tasks.filter((task) => {
    if (archive === 'active' && task.archived_at) return false;
    if (archive === 'archived' && !task.archived_at) return false;
    if (target && String(task.target_id) !== target) return false;
    // An explicit state pick wins over folding: asking for "不举报" while
    // terminal rows are folded must still show them.
    if (state) {
      if (task.state !== state) return false;
    } else if (hideTerminal && TERMINAL_STATES.includes(task.state)) {
      // Folding is what keeps a 79-row queue readable.
      return false;
    }
    if (emptyTypeOnly && task.report_type) return false;
    return true;
  });
}

function renderTargetOptions() {
  const sel = document.querySelector('#target-filter');
  if (!sel) return;
  const keep = sel.value;
  const targets = (current && current.targets) || [];
  const labelOf = (t) => {
    const name = t.uid ? t.uid : '未登记';
    const shown = (t.label || '').trim() ? t.label + '（' + name + '）' : name;
    return shown + ' · ' + (t.task_count || 0) + ' 条';
  };
  sel.innerHTML = '<option value="">全部目标</option>' + targets.map((t) =>
    '<option value="' + escapeHtml(String(t.id)) + '">' + escapeHtml(labelOf(t)) + '</option>').join('');
  if (keep && targets.some((t) => String(t.id) === keep)) sel.value = keep;
}

function renderLoginSessions() {
  const sel = document.querySelector('#login-session-select');
  if (!sel) return;
  const sessions = (current && current.login_sessions) || [];
  const active = (current && current.active_login_session) || {};
  const keep = sel.value || (active.id ? String(active.id) : '');
  const labelOf = (s) => {
    const name = (s.label || '').trim() || s.key;
    return (s.id === active.id ? '当前：' : '') + name + '（' + s.key + '）';
  };
  sel.innerHTML = sessions.map((s) =>
    '<option value="' + escapeHtml(String(s.id)) + '">' + escapeHtml(labelOf(s)) + '</option>').join('') ||
    '<option value="">默认登录态</option>';
  if (keep && sessions.some((s) => String(s.id) === keep)) sel.value = keep;
  else if (active.id) sel.value = String(active.id);
  const real = current.mode === 'real';
  sel.disabled = !real;
  const btn = document.querySelector('#login-session-switch-button');
  if (btn) btn.disabled = !real || !sessions.length;
}
async function refresh() {
  current = await api('/api/state');
  renderTargetOptions();
  renderLoginSessions();
  const shown = visibleTasks();
  $('#tasks').innerHTML = shown.map(taskHtml).join('') ||
    '<p>暂无任务' + (current.tasks.length ? '（已按筛选隐藏 ' + current.tasks.length + ' 条）' : '') + '</p>';
  $('#paused').textContent = current.paused ? '是' : '否';
  $('#interval').textContent = current.interval_seconds;
  $('#daily-limit').textContent = current.daily_limit;
  $('#mode').textContent = current.mode === 'real' ? '真实站点' : '本地 fixture';
}

async function action(callback) {
  $('#error').textContent = '';
  try { await callback(); } catch (error) { $('#error').textContent = error.message; }
  await refresh();
  if (materialSavedId !== null) {
    const status = $('#material-status-' + materialSavedId);
    if (status) status.textContent = '已保存';
    materialSavedId = null;
  }
}

function saveMaterial(id) {
  return api('/api/material', {
    task_id: id,
    report_type: $('#report-type-' + id).value,
    explanation: $('#explanation-' + id).value,
    evidence: $('#evidence-' + id).value,
  });
}

async function confirmMaterial(id) {
  const saved = await saveMaterial(id);
  return api('/api/confirm', { task_id: id, expected_material_hash: saved.material_hash });
}

$('#import-button').addEventListener('click', () => action(async () => {
  const result = await api('/api/import', { urls: $('#url-input').value });
  $('#import-status').textContent = '写入 ' + result.tasks.length + ' 条（重复 URL 返回原任务）';
}));

$('#collect-button').addEventListener('click', () => action(async () => {
  const button = $('#collect-button');
  button.disabled = true;
  $('#collect-status').textContent = '抓取中，请等待…';
  try {
    const result = await api('/api/collect', {
      account: $('#account-input').value.trim(),
      days: Number($('#days-input').value) || 90,
      default_type: $('#default-type-input').value.trim(),
    });
    const proposed = result.tasks.filter((task) => task.report_type).length;
    const note = result.coverage_note ? '；' + result.coverage_note : '';
    // Say which drafter actually ran: a silent fallback is how a keyword hit
    // gets mistaken for a model judgement.
    const drafter = result.drafter || {};
    const engine = drafter.engine === 'llm'
      ? '；拟定引擎 ' + drafter.model + '（模型拟定 ' + drafter.drafted + ' 条，判定无可投诉 '
        + drafter.declined + ' 条，回退关键词 ' + drafter.fallback + ' 条，缓存命中 ' + (drafter.cache_hits || 0) + ' 条）'
      : '；拟定引擎 关键词规则';
    $('#collect-status').textContent =
      '抓取 ' + result.tasks.length + ' 条，已拟定 ' + proposed + ' 条，待人工确认' + engine + note;
  } finally {
    button.disabled = false;
  }
}));

$('#confirm-all-button').addEventListener('click', () => action(async () => {
  const pending = current.tasks.filter((task) => task.state === 'pending_review');
  // A default fallback reason never matched the post, so it must be read
  // one by one; the batch only takes the proposals that did match.
  const reviewFirst = pending.filter((task) => task.proposal_confidence === 'default');
  const manualView = pending.filter(needsManualView);
  const batch = pending.filter((task) => task.proposal_confidence !== 'default' && !needsManualView(task));
  if (!batch.length) {
    $('#queue-status').textContent = reviewFirst.length
      ? '剩下 ' + reviewFirst.length + ' 条是默认兜底建议，需逐条核对后确认'
      : manualView.length
        ? '剩下 ' + manualView.length + ' 条待看图，需打开取证图核对后再逐条确认'
        : '没有待确认任务';
    return;
  }
  const result = await api('/api/confirm-batch', {
    task_ids: batch.map((task) => task.id),
  });
  $('#queue-status').textContent =
    '已确认 ' + result.confirmed.length + ' 条，跳过 ' + result.skipped.length + ' 条' +
    (reviewFirst.length ? '；另有 ' + reviewFirst.length + ' 条默认兜底建议需逐条核对' : '') +
    (manualView.length ? '；另有 ' + manualView.length + ' 条待看图需看图核对' : '');
}));

$('#redraft-button').addEventListener('click', () => action(async () => {
  // Only the posts no rule matched: those are the ones a model can add
  // anything to, and the ones a human has not looked at yet.
  let targets = current.tasks.filter((task) => task.state === 'pending_review'
    && (!task.report_type || task.proposal_confidence === 'default'));
  // A throttled call that fell back to keywords and then matched nothing is
  // worth one more try; the ones the model already judged 'nothing to report'
  // are not -- re-running them just burns quota.
  if ($('#redraft-fallback-only').checked) {
    targets = targets.filter((task) => (task.proposal_notes || '').includes('已回退关键词'));
  }
  if (!targets.length) {
    $('#redraft-status').textContent = '没有需要重拟的待审条目';
    return;
  }
  if (!confirm('用模型逐条重新拟定 ' + targets.length + ' 条？期间会连续调用模型，请勿关闭页面。')) return;
  const button = $('#redraft-button');
  button.disabled = true;
  $('#redraft-status').textContent = '模型重拟中，共 ' + targets.length + ' 条…';
  try {
    const result = await api('/api/redraft', { task_ids: targets.map((task) => task.id) });
    const drafter = result.drafter || {};
    const engine = drafter.engine === 'llm'
      ? '（' + drafter.model + '：拟定 ' + drafter.drafted + ' 条，判定无可投诉 ' + drafter.declined
        + ' 条，回退关键词 ' + drafter.fallback + ' 条，重试 ' + (drafter.retried || 0) + ' 次，缓存命中 ' + (drafter.cache_hits || 0) + ' 条）'
      : '（关键词规则，未配置模型）';
    $('#redraft-status').textContent =
      '重拟 ' + result.redrafted.length + ' 条，跳过 ' + result.skipped.length + ' 条' + engine;
  } finally {
    button.disabled = false;
  }
}));

$('#run-button').addEventListener('click', () => action(async () => {
  const button = $('#run-button');
  button.disabled = true;
  $('#queue-status').textContent = '逐条提交中…';
  try {
    const result = await api('/api/run', { limit: 50 });
    const done = result.tasks.filter((task) => task.state === 'submitted').length;
    $('#queue-status').textContent = '本轮提交 ' + done + ' 条 / 共尝试 ' + result.tasks.length + ' 条';
  } finally {
    button.disabled = false;
  }
}));

for (const selector of ['#state-filter', '#empty-type-only', '#hide-terminal', '#target-filter', '#archive-filter']) {
  $(selector).addEventListener('change', () => { refresh().catch((error) => { $('#error').textContent = error.message; }); });
}

$('#dismiss-batch-button').addEventListener('click', () => action(async () => {
  const targets = visibleTasks().filter((task) => task.state === 'pending_review');
  const note = $('#dismiss-batch-reason').value.trim();
  if (!targets.length) {
    $('#filter-status').textContent = '当前筛选里没有待审任务';
    return;
  }
  if (!note) {
    $('#filter-status').textContent = '批量不举报必须填写理由';
    return;
  }
  if (!confirm('把当前筛选里的 ' + targets.length + ' 条标记为不举报？理由：' + note)) return;
  const result = await api('/api/dismiss-batch', { task_ids: targets.map((task) => task.id), note });
  $('#filter-status').textContent =
    '已标记 ' + result.dismissed.length + ' 条，跳过 ' + result.skipped.length + ' 条';
}));


$('#archive-batch-button').addEventListener('click', () => action(async () => {
  const targets = visibleTasks().filter((task) => TERMINAL_STATES.includes(task.state) && !task.archived_at);
  const note = $('#archive-batch-reason').value.trim();
  if (!targets.length) {
    $('#filter-status').textContent = '当前筛选里没有可归档的终态任务';
    return;
  }
  if (!note) {
    $('#filter-status').textContent = '批量归档必须填写理由';
    return;
  }
  if (!confirm('把当前筛选里的 ' + targets.length + ' 条终态任务归档折叠？理由：' + note)) return;
  const result = await api('/api/archive-batch', { task_ids: targets.map((task) => task.id), note });
  $('#filter-status').textContent =
    '已归档 ' + result.archived.length + ' 条，跳过 ' + result.skipped.length + ' 条';
}));

$('#login-session-switch-button').addEventListener('click', () => action(async () => {
  const target = document.querySelector('#login-session-select').value;
  const note = $('#login-session-note').value.trim();
  if (!target) {
    $('#login-status').textContent = '请先选择登录态';
    return;
  }
  if (!note) {
    $('#login-status').textContent = '切换登录态必须填写理由';
    return;
  }
  if (!confirm('切换到所选登录态？正在抓取或已确认任务会被拒绝。')) return;
  await api('/api/login-session-switch', { login_session_id: Number(target), note });
  $('#login-status').textContent = '已切换登录态，下次抓取用新登录态';
}));

$('#pause-toggle').addEventListener('click', () => action(async () => {
  await api('/api/pause', { paused: !current.paused });
  $('#queue-status').textContent = '队列开关已保存';
}));

$('#tasks').addEventListener('change', (event) => {
  const input = event.target.closest('input[type="file"][id^="evidence-file-"]');
  if (!input || !input.files.length) return;
  const id = input.id.replace('evidence-file-', '');
  const file = input.files[0];
  action(async () => {
    const response = await fetch('/api/evidence-file?name=' + encodeURIComponent(file.name), {
      method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: await file.arrayBuffer(),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || response.statusText);
    $('#evidence-' + id).value = data.evidence;
    await saveMaterial(Number(id));
    materialSavedId = Number(id);
  });
});

$('#tasks').addEventListener('click', (event) => {
  const button = event.target.closest('button[data-action]');
  if (!button) return;
  const id = Number(button.dataset.id);
  button.disabled = true;
  action(async () => {
    if (button.dataset.action === 'save') {
      await saveMaterial(id);
      materialSavedId = id;
    } else if (button.dataset.action === 'confirm') {
      await confirmMaterial(id);
    } else if (button.dataset.action === 'confirm-run') {
      await confirmMaterial(id);
      await api('/api/execute', { task_id: id });
    } else if (button.dataset.action === 'execute') {
      await api('/api/execute', { task_id: id });
    } else if (button.dataset.action === 'reopen') {
      await api('/api/reopen', { task_id: id });
    } else if (button.dataset.action === 'dismiss') {
      await api('/api/dismiss', { task_id: id, note: $('#dismiss-reason-' + id).value });
    } else if (button.dataset.action === 'reopen-dismissed') {
      await api('/api/reopen-dismissed', { task_id: id, note: $('#reopen-reason-' + id).value });
    } else if (button.dataset.action === 'review-unknown') {
      await api('/api/unknown/review', {
        task_id: id,
        note: $('#unknown-note-' + id).value,
      });
    } else if (button.dataset.action === 'archive') {
      await api('/api/archive', { task_id: id, note: $('#archive-reason-' + id).value });
    } else if (button.dataset.action === 'unarchive') {
      await api('/api/unarchive', { task_id: id, note: $('#archive-reason-' + id).value });
    } else if (button.dataset.action === 'unlock') {
      await api('/api/unlock', {
        task_id: id,
        report_type: $('#unlock-type-' + id).value,
        explanation: $('#unlock-explanation-' + id).value,
        evidence: $('#unlock-evidence-' + id).value,
        reason: $('#unlock-reason-' + id).value,
        approved: $('#unlock-approved-' + id).checked,
      });
    }
  }).finally(() => { button.disabled = false; });
});

refresh().catch((error) => { $('#error').textContent = error.message; });
