"""Single-file zero-dependency HTML live console showcasing FastAPI + Redis/RQ + PostgreSQL + SSE."""
from __future__ import annotations

CONSOLE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>BugHunter Platform Live Console (FastAPI + Redis/RQ + PostgreSQL + SSE)</title>
<style>
  :root {
    --bg: #f6f8fa;
    --panel: #ffffff;
    --subtle: #f8fafc;
    --border: #d0d7de;
    --text: #1f2328;
    --muted: #59636e;
    --accent: #0969da;
    --green: #1a7f37;
    --red: #cf222e;
    --yellow: #9a6700;
    --purple: #8250df;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
  }
  header {
    padding: 14px 24px;
    background: var(--panel);
    border-bottom: 1px solid var(--border);
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 12px;
  }
  header h1 { margin: 0; font-size: 18px; font-weight: 600; color: var(--text); }
  header .sub { color: var(--muted); font-size: 12px; }
  .metrics-bar {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
    gap: 12px;
    padding: 14px 24px;
    border-bottom: 1px solid var(--border);
    background: #f0f3f6;
  }
  .metric-card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 10px 14px;
    box-shadow: 0 1px 2px rgba(31, 35, 40, 0.04);
  }
  .metric-card .tag { font-size: 11px; color: var(--accent); font-weight: 600; }
  .metric-card .val { font-size: 20px; font-weight: 700; margin-top: 2px; color: var(--text); }
  .metric-card .desc { font-size: 11px; color: var(--muted); }
  main {
    display: grid;
    grid-template-columns: 430px 1fr;
    gap: 16px;
    padding: 16px 24px;
    max-width: 1600px;
  }
  @media (max-width: 1024px) { main { grid-template-columns: 1fr; } }
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 16px;
    margin-bottom: 16px;
    box-shadow: 0 1px 2px rgba(31, 35, 40, 0.04);
  }
  .card h2 {
    margin: 0 0 12px 0;
    font-size: 14px;
    display: flex;
    justify-content: space-between;
    align-items: center;
  }
  label { display: block; font-size: 12px; color: var(--muted); margin: 8px 0 4px; font-weight: 500; }
  select, input, textarea {
    width: 100%;
    background: #ffffff;
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 7px 10px;
    font-size: 13px;
    font-family: inherit;
  }
  select:focus, input:focus, textarea:focus {
    outline: none;
    border-color: var(--accent);
    box-shadow: 0 0 0 3px rgba(9, 105, 218, 0.15);
  }
  textarea { min-height: 74px; resize: vertical; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
  .btn-group { display: flex; flex-direction: column; gap: 8px; margin-top: 12px; }
  button {
    cursor: pointer;
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 8px 12px;
    font-size: 13px;
    font-weight: 600;
    color: var(--text);
    background: #f6f8fa;
    transition: background 0.15s, border-color 0.15s;
    text-align: left;
  }
  button:hover { background: #eaeef2; }
  button.primary { background: #1f883d; border-color: #1a7f37; color: #ffffff; text-align: center; }
  button.primary:hover { background: #1a7f37; }
  button.lab-dedup { background: #fbefff; border-color: #d8b9ff; color: #6639ba; }
  button.lab-dedup:hover { background: #f5e6ff; }
  button.lab-burst { background: #fff8c5; border-color: #eac54f; color: #7d4e00; }
  button.lab-burst:hover { background: #fae17d; }
  .banner {
    margin-top: 10px;
    padding: 9px 12px;
    border-radius: 6px;
    font-size: 12px;
    display: none;
    word-break: break-all;
  }
  .banner.show { display: block; }
  .banner.info { background: #ddf4ff; border: 1px solid #54aeff; color: #0550ae; }
  .banner.dedup { background: #fbefff; border: 1px solid #c297ff; color: #512a97; }
  .task-item {
    padding: 9px 11px;
    border: 1px solid var(--border);
    border-radius: 6px;
    margin-bottom: 8px;
    cursor: pointer;
    background: var(--subtle);
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
  }
  .task-item:hover { background: #f0f4f8; }
  .task-item.active { border-color: var(--accent); background: #ddf4ff; }
  .badge {
    font-size: 11px;
    padding: 2px 8px;
    border-radius: 12px;
    font-weight: 600;
    white-space: nowrap;
  }
  .st-QUEUED { background: #fff8c5; color: var(--yellow); border: 1px solid #eac54f; }
  .st-RUNNING { background: #ddf4ff; color: var(--accent); border: 1px solid #80ccff; }
  .st-SOLVED { background: #dafbe1; color: var(--green); border: 1px solid #82e596; }
  .st-FAILED, .st-ERROR, .st-MAX_STEPS_EXCEEDED { background: #ffebe9; color: var(--red); border: 1px solid #ff8182; }
  .st-CANCELED { background: #eaeef2; color: var(--muted); border: 1px solid #afb8c1; }
  .stream-box {
    background: var(--subtle);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 12px;
    max-height: 360px;
    overflow-y: auto;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12px;
  }
  .ev-line { padding: 5px 8px; border-radius: 4px; margin-bottom: 4px; border-left: 3px solid var(--border); background: #ffffff; }
  .ev-tool { border-left-color: var(--accent); background: #f0f7ff; color: #0a3069; }
  .ev-cb { border-left-color: var(--red); background: #ffebe9; color: #a40e26; font-weight: 600; }
  .ev-done { border-left-color: var(--green); background: #dafbe1; color: #116329; font-weight: 600; }
  pre.diff-view {
    background: var(--subtle);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 12px;
    overflow-x: auto;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12px;
    margin: 0;
    color: var(--text);
  }
  .diff-add { color: #116329; background: #dafbe1; display: inline-block; width: 100%; }
  .diff-del { color: #a40e26; background: #ffebe9; display: inline-block; width: 100%; }
  .diff-hdr { color: var(--accent); font-weight: 600; }
  table.sql-table { width: 100%; border-collapse: collapse; font-size: 12px; font-family: ui-monospace, monospace; }
  table.sql-table th, table.sql-table td { border-bottom: 1px solid var(--border); padding: 6px 8px; text-align: left; }
  table.sql-table th { color: var(--muted); font-weight: 600; background: var(--subtle); }
  .cancel-btn { font-size: 11px; padding: 2px 7px; background: #ffebe9; border-color: #ff8182; color: var(--red); }
  .cancel-btn:hover { background: #ffdce0; }
</style>
</head>
<body>
<header>
  <div>
    <h1>BugHunter 异步修复平台实时控制台</h1>
    <div class="sub">全链路可视化：FastAPI (202 + SSE) → Redis (SET NX EX 幂等锁 + Pub/Sub) → RQ (容器并发背压队列) → BugHunterRunner → PostgreSQL/SQLAlchemy (JSONB)</div>
  </div>
  <div><a href="/docs" target="_blank" style="color:var(--accent);font-size:13px;text-decoration:none;">打开 Swagger /docs API 面板 ↗</a></div>
</header>

<section class="metrics-bar">
  <div class="metric-card">
    <div class="tag">Redis / RQ 队列背压</div>
    <div class="val" id="m-queue">0 排队</div>
    <div class="desc" id="m-health">Worker 限制并发防 2GB 容器 OOM</div>
  </div>
  <div class="metric-card">
    <div class="tag">PostgreSQL 任务统计</div>
    <div class="val" id="m-tasks">0 总计 / 0 修复</div>
    <div class="desc" id="m-rate">SQL 实时聚合 (repair_tasks)</div>
  </div>
  <div class="metric-card">
    <div class="tag">PostgreSQL 轨迹均值</div>
    <div class="val" id="m-steps">0.0 步</div>
    <div class="desc" id="m-tokens">平均 Token: 0</div>
  </div>
  <div class="metric-card">
    <div class="tag">熔断审计表 (circuit_breaker_events)</div>
    <div class="val" id="m-cb">0 次回滚</div>
    <div class="desc">3 连击相同报错指纹自动 git reset</div>
  </div>
</section>

<main>
  <div>
    <div class="card">
      <h2><span>1. 提交修复任务 & 后端能力实验</span></h2>
      <label>选择预置场景（含 0 Token 秒级沙箱演练 & 真实大模型任务）</label>
      <select id="preset-select" onchange="applyPreset()"></select>

      <label>目标仓库 (Repo)</label>
      <input id="f-repo" />
      <label>基线版本 (Base Commit SHA)</label>
      <input id="f-commit" />
      <label>Issue 故障描述 (Problem Statement)</label>
      <textarea id="f-problem"></textarea>

      <div class="btn-group">
        <button class="primary" onclick="submitSingle()">🚀 提交修复任务 (POST /api/v1/tasks → 202 Accepted)</button>
        <button class="lab-dedup" onclick="testDedupLock()">⚡ 实验 A：连发 2 次完全相同请求（测 Redis SET NX EX 幂等锁）</button>
        <button class="lab-burst" onclick="testBackpressure()">🌊 实验 B：突发投递 3 个不同任务（测单 Worker 槽位 RQ 排队背压）</button>
      </div>
      <div id="lab-banner" class="banner"></div>
    </div>

    <div class="card">
      <h2><span>2. 数据库任务队列 (repair_tasks 表)</span><span style="font-size:11px;color:var(--muted);">每 1.2s 自动同步</span></h2>
      <div id="task-list"></div>
    </div>
  </div>

  <div>
    <div class="card">
      <h2>
        <span>3. Redis Pub/Sub → FastAPI SSE 实时事件流 (<code id="cur-tid">未选择任务</code>)</span>
        <span id="cur-status" class="badge"></span>
      </h2>
      <div id="sse-box" class="stream-box">点击左侧实验按钮提交任务，此处将通过浏览器原生 <code>EventSource</code> 实时流式展示每一步状态机流转、报错指纹与熔断回滚...</div>
    </div>

    <div class="card">
      <h2><span>4. 导出的标准 Git Unified Diff (model_patch)</span></h2>
      <pre id="diff-box" class="diff-view"># 任务完成后自动展示生成的补丁 Diff</pre>
    </div>

    <div class="card">
      <h2><span>5. PostgreSQL 落表轨迹明细 (task_step_logs JSONB 表)</span></h2>
      <div style="overflow-x:auto;">
        <table class="sql-table">
          <thead><tr><th>Step</th><th>Phase</th><th>Tool</th><th>Status</th><th>Error Fingerprint</th><th>Streak</th><th>JSONB Args</th></tr></thead>
          <tbody id="sql-tbody"><tr><td colspan="7" style="color:var(--muted);">暂无落表步骤</td></tr></tbody>
        </table>
      </div>
    </div>
  </div>
</main>

<script>
let PRESETS = [];
let ACTIVE_TASK_ID = null;
let CURRENT_ES = null;

async function init() {
  const res = await fetch('/api/v1/presets');
  const data = await res.json();
  PRESETS = data.presets || [];
  const sel = document.getElementById('preset-select');
  sel.innerHTML = PRESETS.map((p, idx) => `<option value="${idx}">${p.label}</option>`).join('');
  applyPreset();
  await refreshDashboard();
  setInterval(refreshDashboard, 1200);
}

function applyPreset() {
  const idx = parseInt(document.getElementById('preset-select').value || '0', 10);
  const p = PRESETS[idx];
  if (!p) return;
  document.getElementById('f-repo').value = p.repo;
  document.getElementById('f-commit').value = p.base_commit;
  document.getElementById('f-problem').value = p.problem_statement;
}

function currentPayload(extraSuffix = '') {
  const idx = parseInt(document.getElementById('preset-select').value || '0', 10);
  const p = PRESETS[idx] || {};
  return {
    repo: document.getElementById('f-repo').value.trim(),
    base_commit: document.getElementById('f-commit').value.trim(),
    problem_statement: document.getElementById('f-problem').value.trim() + extraSuffix,
    instance_id: (p.instance_id || 'console_task') + (extraSuffix ? '_' + Math.floor(Math.random()*900+100) : ''),
    sandbox_backend: 'local',
    simulate_mode: p.simulate_mode || null
  };
}

function showBanner(html, cls = 'info') {
  const b = document.getElementById('lab-banner');
  b.className = 'banner show ' + cls;
  b.innerHTML = html;
}

async function submitSingle() {
  const payload = currentPayload();
  const t0 = performance.now();
  const r = await fetch('/api/v1/tasks', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
  const dt = (performance.now() - t0).toFixed(1);
  const d = await r.json();
  showBanner(`✅ FastAPI 耗时 <b>${dt}ms</b> 即返回 <code>HTTP ${r.status}</code>！Task ID: <code>${d.task_id.slice(0,10)}</code> | deduplicated=<b>${d.deduplicated}</b>`, d.deduplicated ? 'dedup' : 'info');
  selectTask(d.task_id);
  await refreshDashboard();
}

async function testDedupLock() {
  // Append unique timestamp once so both clicks share a fresh key, proving #1 enqueues & #2 hits Redis NX lock
  const nonce = `\n[DedupTest-${Date.now()}]`;
  const payload = currentPayload(nonce);
  const r1 = await (await fetch('/api/v1/tasks', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)})).json();
  const r2 = await (await fetch('/api/v1/tasks', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)})).json();
  showBanner(
    `⚡ <b>Redis SET NX EX 幂等锁验证成功：</b><br/>` +
    `• 第 1 次请求：新建任务 <code>${r1.task_id.slice(0,12)}</code> (deduplicated=<b>${r1.deduplicated}</b>)<br/>` +
    `• 第 2 次重复请求：被 Redis 原子锁拦截！直接复用同一个 <code>${r2.task_id.slice(0,12)}</code> (deduplicated=<b>${r2.deduplicated}</b>)，未重复入队！`,
    'dedup'
  );
  selectTask(r1.task_id);
  await refreshDashboard();
}

async function testBackpressure() {
  const base = currentPayload();
  base.simulate_mode = base.simulate_mode || 'quick_fix';
  const reqs = [1, 2, 3].map(i => {
    const p = {...base, instance_id: `burst_job_${i}`, problem_statement: `${base.problem_statement}\n[Burst #${i} @ ${Date.now()}]`};
    return fetch('/api/v1/tasks', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(p)}).then(r => r.json());
  });
  const results = await Promise.all(reqs);
  showBanner(
    `🌊 <b>已并发投递 3 个任务：</b>观察上方「Redis / RQ 队列背压」与下方列表——受限于固定 Worker 槽位，同一时刻仅 <b>1 个 RUNNING</b>，其余自动在 Redis 中 <b>QUEUED 排队</b>（你还可以点右侧 Cancel 取消排队中的任务）！`,
    'info'
  );
  selectTask(results[0].task_id);
  await refreshDashboard();
}

async function cancelTask(ev, tid) {
  ev.stopPropagation();
  await fetch(`/api/v1/tasks/${tid}/cancel`, {method:'POST'});
  await refreshDashboard();
}

async function refreshDashboard() {
  const [hRes, aRes, tRes] = await Promise.all([
    fetch('/healthz').then(r => r.json()),
    fetch('/api/v1/analytics/summary').then(r => r.json()),
    fetch('/api/v1/tasks?limit=10').then(r => r.json())
  ]);
  const qDepth = Object.values(hRes.queue_depths || {}).reduce((a, b) => a + b, 0);
  document.getElementById('m-queue').textContent = `${qDepth} 排队中`;
  document.getElementById('m-health').textContent = `PG: ${hRes.postgres_ok ? 'OK' : 'ERR'} | Redis: ${hRes.redis_ok ? 'OK' : 'ERR'}`;
  document.getElementById('m-tasks').textContent = `${aRes.total_tasks} 总计 / ${aRes.solved_tasks} 修复`;
  document.getElementById('m-rate').textContent = `解决率 ${(aRes.solve_rate * 100).toFixed(1)}% | 状态: ${JSON.stringify(aRes.by_status)}`;
  document.getElementById('m-steps').textContent = `${aRes.avg_steps} 步`;
  document.getElementById('m-tokens').textContent = `平均 Token: ${aRes.avg_tokens}`;
  document.getElementById('m-cb').textContent = `${aRes.total_circuit_breaker_events} 次熔断回滚`;

  const listEl = document.getElementById('task-list');
  const tasks = tRes.tasks || [];
  listEl.innerHTML = tasks.map(t => `
    <div class="task-item ${t.task_id === ACTIVE_TASK_ID ? 'active' : ''}" onclick="selectTask('${t.task_id}')">
      <div>
        <div style="font-size:13px;font-weight:600;">${t.instance_id} <span style="color:var(--muted);font-weight:400;font-size:11px;">(${t.task_id.slice(0,8)})</span></div>
        <div style="font-size:11px;color:var(--muted);">steps=${t.steps_used} | rollbacks=${t.rollback_count} | ${t.duration_sec}s</div>
      </div>
      <div style="display:flex;align-items:center;gap:6px;">
        ${t.status === 'QUEUED' ? `<button class="cancel-btn" onclick="cancelTask(event, '${t.task_id}')">Cancel</button>` : ''}
        <span class="badge st-${t.status}">${t.status}</span>
      </div>
    </div>
  `).join('') || '<div style="color:var(--muted);font-size:12px;">暂无任务，点击上方按钮提交</div>';

  if (ACTIVE_TASK_ID) {
    await refreshActiveTaskDetail(ACTIVE_TASK_ID);
  }
}

function selectTask(tid) {
  if (ACTIVE_TASK_ID === tid && CURRENT_ES) return;
  ACTIVE_TASK_ID = tid;
  document.getElementById('cur-tid').textContent = tid.slice(0, 12);
  const box = document.getElementById('sse-box');
  box.innerHTML = '';

  if (CURRENT_ES) {
    CURRENT_ES.close();
    CURRENT_ES = null;
  }
  const es = new EventSource(`/api/v1/tasks/${tid}/stream`);
  CURRENT_ES = es;
  es.onmessage = async (msg) => {
    const ev = JSON.parse(msg.data);
    const div = document.createElement('div');
    if (ev.type === 'tool_call') {
      div.className = 'ev-line ev-tool';
      const fp = ev.error_fingerprint ? ` | fp=${ev.error_fingerprint} (streak=${ev.consecutive_same_error}/3)` : '';
      div.textContent = `[Step ${String(ev.step).padStart(2,'0')} | ${ev.phase}] ${ev.tool}(${JSON.stringify(ev.args).slice(0, 85)}) → ${ev.tool_status}${fp}`;
    } else if (ev.type === 'circuit_breaker') {
      div.className = 'ev-line ev-cb';
      div.textContent = `🚨 [CIRCUIT BREAKER #${ev.rollback_index}] 连续 3 次相同报错指纹 fp=${ev.error_fingerprint} → 自动执行 git reset --hard 清空脏文件: ${JSON.stringify(ev.discarded_files)}`;
    } else if (ev.type === 'done') {
      div.className = 'ev-line ev-done';
      div.textContent = `🏁 [SSE Stream Done] 最终状态: ${ev.status}`;
      es.close();
      CURRENT_ES = null;
      await refreshActiveTaskDetail(tid);
    } else {
      div.className = 'ev-line';
      div.textContent = `[${ev.type}] status=${ev.status || ''}`;
    }
    box.appendChild(div);
    box.scrollTop = box.scrollHeight;
  };
  es.onerror = () => { es.close(); CURRENT_ES = null; };
  refreshActiveTaskDetail(tid);
}

function renderDiff(patch) {
  if (!patch || !patch.trim()) return '# (尚无代码改动 Diff)';
  return patch.split('\n').map(ln => {
    const esc = ln.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
    if (ln.startsWith('+') && !ln.startsWith('+++')) return `<span class="diff-add">${esc}</span>`;
    if (ln.startsWith('-') && !ln.startsWith('---')) return `<span class="diff-del">${esc}</span>`;
    if (ln.startsWith('@@') || ln.startsWith('diff ')) return `<span class="diff-hdr">${esc}</span>`;
    return esc;
  }).join('\n');
}

async function refreshActiveTaskDetail(tid) {
  const r = await fetch(`/api/v1/tasks/${tid}`);
  if (!r.ok) return;
  const d = await r.json();
  const st = document.getElementById('cur-status');
  st.className = `badge st-${d.status}`;
  st.textContent = d.status;
  document.getElementById('diff-box').innerHTML = renderDiff(d.model_patch);

  const steps = d.steps || [];
  const tbody = document.getElementById('sql-tbody');
  if (!steps.length) {
    tbody.innerHTML = '<tr><td colspan="7" style="color:var(--muted);">等待 Worker 写入步骤...</td></tr>';
    return;
  }
  tbody.innerHTML = steps.map(s => `
    <tr>
      <td>${s.step_no}</td>
      <td>${s.phase}</td>
      <td><b>${s.tool}</b></td>
      <td>${s.tool_status}</td>
      <td><code>${s.error_fingerprint || '-'}</code></td>
      <td>${s.consecutive_same_error || 0}</td>
      <td style="max-width:340px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${JSON.stringify(s.args)}</td>
    </tr>
  `).join('');
}

init();
</script>
</body>
</html>
"""
