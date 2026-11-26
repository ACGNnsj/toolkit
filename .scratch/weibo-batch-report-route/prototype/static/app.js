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

function taskHtml(task) {
  const id = task.id;
  const editable = task.state === 'pending_review';
  const terminal = ['submitted', 'failed', 'unknown'].includes(task.state);
  return `<article class="task-card" data-task-id="${id}">
    <h3>任务 ${id} <span id="state-${id}" class="state">${escapeHtml(task.state)}</span></h3>
    <p class="meta">原始 URL：${escapeHtml(task.original_url)}<br>
      稳定 ID：${escapeHtml(task.stable_id || '无法识别，禁止提交')}<br>
      关联旧任务：${escapeHtml(task.previous_task_id || '无')}</p>
    <label>举报类型 <input id="report-type-${id}" value="${escapeHtml(task.report_type)}" ${editable ? '' : 'disabled'}></label>
    <label>说明 <textarea id="explanation-${id}" ${editable ? '' : 'disabled'}>${escapeHtml(task.explanation)}</textarea></label>
    <label>证据 <textarea id="evidence-${id}" ${editable ? '' : 'disabled'}>${escapeHtml(task.evidence)}</textarea></label>
    ${editable ? `<button id="save-${id}" data-action="save" data-id="${id}" type="button">保存并检查材料</button>
      <span id="material-status-${id}" role="status"></span>
      <button id="confirm-run-${id}" data-action="confirm-run" data-id="${id}" type="button">确认并执行当前一条</button>` : ''}
    ${terminal ? `<p>回执：<span id="receipt-${id}" class="receipt">${escapeHtml(task.receipt_id || task.error_code || '无')}</span></p>
      <p class="meta">证据截图：${escapeHtml(task.evidence_image || '无')}</p>
      <label>再次举报的新证据 <textarea id="new-evidence-${id}"></textarea></label>
      <label><input id="unlock-approved-${id}" type="checkbox" style="display:inline;width:auto"> 我明确批准关联旧任务并重新确认</label>
      <button data-action="unlock" data-id="${id}" type="button">人工解锁再次举报</button>` : ''}
  </article>`;
}

async function refresh() {
  current = await api('/api/state');
  $('#tasks').innerHTML = current.tasks.map(taskHtml).join('') || '<p>暂无任务</p>';
  $('#paused').textContent = current.paused ? '是' : '否';
  $('#interval').textContent = current.interval_seconds;
  $('#daily-limit').textContent = current.daily_limit;
}

async function action(callback) {
  $('#error').textContent = '';
  try { await callback(); } catch (error) { $('#error').textContent = error.message; }
  await refresh();
  if (materialSavedId !== null) {
    const status = $(`#material-status-${materialSavedId}`);
    if (status) status.textContent = '已保存';
    materialSavedId = null;
  }
}

$('#import-button').addEventListener('click', () => action(async () => {
  const result = await api('/api/import', { urls: $('#url-input').value });
  $('#import-status').textContent = `写入 ${result.tasks.length} 条（重复 URL 返回原任务）`;
}));

$('#pause-toggle').addEventListener('click', () => action(async () => {
  await api('/api/pause', { paused: !current.paused });
  $('#queue-status').textContent = '队列开关已保存';
}));

$('#tasks').addEventListener('click', (event) => {
  const button = event.target.closest('button[data-action]');
  if (!button) return;
  const id = Number(button.dataset.id);
  button.disabled = true;
  action(async () => {
    if (button.dataset.action === 'save') {
      await api('/api/material', {
        task_id: id,
        report_type: $(`#report-type-${id}`).value,
        explanation: $(`#explanation-${id}`).value,
        evidence: $(`#evidence-${id}`).value,
      });
      materialSavedId = id;
    } else if (button.dataset.action === 'confirm-run') {
      await api('/api/material', {
        task_id: id,
        report_type: $(`#report-type-${id}`).value,
        explanation: $(`#explanation-${id}`).value,
        evidence: $(`#evidence-${id}`).value,
      });
      await api('/api/confirm', { task_id: id });
      await api('/api/execute', { task_id: id });
    } else if (button.dataset.action === 'unlock') {
      await api('/api/unlock', {
        task_id: id,
        new_evidence: $(`#new-evidence-${id}`).value,
        approved: $(`#unlock-approved-${id}`).checked,
      });
    }
  }).finally(() => { button.disabled = false; });
});

refresh().catch((error) => { $('#error').textContent = error.message; });
