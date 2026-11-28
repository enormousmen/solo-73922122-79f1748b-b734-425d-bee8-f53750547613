/* VLAN 换网演练：前端逻辑 */

const state = {
  snapshot: null,
  busy: false,
};

const els = {
  portsGrid: document.getElementById('ports-grid'),
  fdbBody: document.getElementById('fdb-body'),
  fdbCount: document.getElementById('fdb-count'),
  eventLog: document.getElementById('event-log'),
  sendForm: document.getElementById('send-form'),
  ingressSelect: document.getElementById('ingress-select'),
  ingressHint: document.getElementById('ingress-hint'),
  srcInput: document.getElementById('src-input'),
  dstInput: document.getElementById('dst-input'),
  feedback: document.getElementById('send-feedback'),
  refreshBtn: document.getElementById('refresh-btn'),
  resetBtn: document.getElementById('reset-btn'),
};

const REASON_LABELS = {
  queue_full: '出口队列已满',
  same_port: '同口过滤',
  no_other_port: '同网无其它端口',
  port_rehomed: '端口改网作废',
};

const KIND_LABELS = { known: '已知单播', flood: '泛洪' };

function esc(value) {
  return String(value).replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

async function api(path, options = {}) {
  const opts = { headers: { 'Content-Type': 'application/json' }, ...options };
  const res = await fetch(path, opts);
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(body.error || `请求失败 (${res.status})`);
  }
  return body;
}

function portByNumber(number) {
  return state.snapshot.ports.find((p) => p.number === number);
}

function renderPorts(snapshot) {
  const groups = new Map();
  for (const port of snapshot.ports) {
    if (!groups.has(port.vlan)) groups.set(port.vlan, []);
    groups.get(port.vlan).push(port);
  }
  const vlanNumbers = [...groups.keys()].sort((a, b) => a - b);

  els.portsGrid.innerHTML = vlanNumbers.map((vlan) => {
    const ports = groups.get(vlan);
    const cards = ports.map((port) => {
      const frames = port.queue.map((f) => `
        <li class="queued-frame">
          <span class="seq">#${f.seq}</span>
          <span class="macs">${esc(f.src)} → ${esc(f.dst)}</span>
          <span class="badge ${f.kind}">${KIND_LABELS[f.kind] || f.kind}</span>
        </li>`).join('');
      const vlanOptions = snapshot.configured_vlans.map((v) => `
        <option value="${v}" ${v === port.vlan ? 'selected' : ''}>VLAN ${v}</option>
      `).join('');
      return `
        <article class="port-card ${port.paused ? 'is-paused' : ''}">
          <header>
            <h3>端口 ${port.number}</h3>
            <span class="vlan-tag">VLAN ${port.vlan}</span>
            ${port.paused ? '<span class="badge paused">已暂停</span>' : ''}
          </header>
          <div class="queue-block">
            <div class="queue-title">
              待发队列 <span class="queue-count ${port.queue_len >= port.queue_limit ? 'full' : ''}">
                ${port.queue_len} / ${port.queue_limit}
              </span>
            </div>
            <ul class="queue-list">
              ${frames || '<li class="empty">空</li>'}
            </ul>
          </div>
          <div class="port-actions">
            <button class="btn small ${port.paused ? 'primary' : 'ghost'}"
                    data-action="pause" data-port="${port.number}"
                    data-paused="${port.paused ? 'false' : 'true'}">
              ${port.paused ? '放行出口' : '暂停出口'}
            </button>
            <label class="vlan-picker">
              改网
              <select data-action="vlan" data-port="${port.number}">${vlanOptions}</select>
            </label>
          </div>
        </article>`;
    }).join('');
    return `
      <div class="vlan-group">
        <h3 class="vlan-heading">VLAN ${vlan} <span class="muted">${ports.length} 个端口</span></h3>
        <div class="vlan-ports">${cards}</div>
      </div>`;
  }).join('');

  // Update the "ingress" dropdown without losing the current selection.
  const current = els.ingressSelect.value;
  els.ingressSelect.innerHTML = snapshot.ports.map((p) => `
    <option value="${p.number}">端口 ${p.number} · VLAN ${p.vlan}</option>
  `).join('');
  if (current && portByNumber(Number(current))) els.ingressSelect.value = current;
  updateIngressHint();
}

function updateIngressHint() {
  const port = portByNumber(Number(els.ingressSelect.value));
  els.ingressHint.textContent = port
    ? `入口端口 ${port.number} 当前属于 VLAN ${port.vlan}`
    : '';
}

function renderFdb(snapshot) {
  els.fdbCount.textContent = `${snapshot.fdb.length} 条记录`;
  if (!snapshot.fdb.length) {
    els.fdbBody.innerHTML = '<tr><td colspan="3" class="empty">尚未学习到 MAC</td></tr>';
  } else {
    els.fdbBody.innerHTML = snapshot.fdb.map((row) => `
      <tr><td>${row.vlan}</td><td class="mono">${esc(row.mac)}</td><td>端口 ${row.port}</td></tr>
    `).join('');
  }
}

function renderLog(snapshot) {
  const items = [];
  for (const e of snapshot.events) {
    items.push({
      seq: e.seq,
      order: 0,
      html: `<li class="log-item transmit">
        <span class="seq">#${e.seq}</span>
        <span class="badge ${e.kind}">${KIND_LABELS[e.kind] || e.kind}</span>
        <span class="log-main">
          <strong>出帧 → 端口 ${e.egress}</strong>
          <span class="muted">VLAN ${e.vlan} · ${esc(e.src)} → ${esc(e.dst)} · 入口 ${e.ingress}</span>
        </span>
      </li>`,
    });
  }
  for (const d of snapshot.drops) {
    items.push({
      seq: d.seq,
      order: 1,
      html: `<li class="log-item drop">
        <span class="seq">#${d.seq}</span>
        <span class="badge drop-badge">丢弃</span>
        <span class="log-main">
          <strong>${esc(REASON_LABELS[d.reason] || d.reason)}</strong>
          <span class="muted">VLAN ${d.vlan} · ${esc(d.src)} → ${esc(d.dst)} · 入口 ${d.ingress} · ${esc(d.detail)}</span>
        </span>
      </li>`,
    });
  }
  items.sort((a, b) => b.seq - a.seq || b.order - a.order);
  els.eventLog.innerHTML = items.length
    ? items.slice(0, 200).map((i) => i.html).join('')
    : '<li class="empty">还没有日志</li>';
}

function render(snapshot) {
  state.snapshot = snapshot;
  renderPorts(snapshot);
  renderFdb(snapshot);
  renderLog(snapshot);
}

function flash(message, kind = 'info') {
  els.feedback.className = `feedback ${kind}`;
  els.feedback.textContent = message;
}

function describeResult(result) {
  if (!result) return '';
  const parts = [];
  if (result.transmits && result.transmits.length) {
    parts.push(`出帧：${result.transmits.map((t) => `端口 ${t.egress}`).join('、')}`);
  }
  if (result.drops && result.drops.length) {
    parts.push(`丢弃：${result.drops.map((d) => `${REASON_LABELS[d.reason] || d.reason}`).join('、')}`);
  }
  if (!parts.length) parts.push('无出帧');
  return `帧 #${result.seq} · VLAN ${result.vlan} · ${parts.join('；')}`;
}

async function runAction(fn) {
  if (state.busy) return;
  state.busy = true;
  try {
    const snapshot = await fn();
    render(snapshot);
  } catch (err) {
    flash(err.message, 'error');
  } finally {
    state.busy = false;
  }
}

els.sendForm.addEventListener('submit', (ev) => {
  ev.preventDefault();
  const ingress = Number(els.ingressSelect.value);
  const port = portByNumber(ingress);
  runAction(async () => {
    const snapshot = await api('/api/frames', {
      method: 'POST',
      body: JSON.stringify({
        ingress,
        src: els.srcInput.value,
        dst: els.dstInput.value,
        // Assert the VLAN we rendered. If the port was re-homed in another
        // tab while this form was open, the server rejects the stale send.
        vlan: port ? port.vlan : undefined,
      }),
    });
    const r = snapshot.result;
    const hasDrop = r.drops.length > 0;
    const hasTx = r.transmits.length > 0;
    flash(describeResult(r), hasDrop && !hasTx ? 'error' : (hasDrop ? 'warn' : 'ok'));
    return snapshot;
  });
});

els.portsGrid.addEventListener('click', (ev) => {
  const btn = ev.target.closest('button[data-action="pause"]');
  if (!btn) return;
  const port = Number(btn.dataset.port);
  const paused = btn.dataset.paused === 'true';
  runAction(async () => {
    const snapshot = await api(`/api/ports/${port}/pause`, {
      method: 'POST',
      body: JSON.stringify({ paused }),
    });
    const released = snapshot.result.released.length;
    flash(
      paused
        ? `端口 ${port} 已暂停，后续帧进入队列`
        : `端口 ${port} 已放行，释放 ${released} 帧`,
      'ok',
    );
    return snapshot;
  });
});

els.portsGrid.addEventListener('change', (ev) => {
  const select = ev.target.closest('select[data-action="vlan"]');
  if (!select) return;
  const port = Number(select.dataset.port);
  const vlan = Number(select.value);
  runAction(async () => {
    const snapshot = await api(`/api/ports/${port}/vlan`, {
      method: 'POST',
      body: JSON.stringify({ vlan }),
    });
    const r = snapshot.result;
    if (!r.changed) {
      flash(`端口 ${port} 已在 VLAN ${vlan}`, 'info');
    } else {
      flash(
        `端口 ${port}：VLAN ${r.old_vlan} → ${r.new_vlan}；`
        + `废弃 ${r.invalidated_fdb} 条学习记录、${r.discarded_pending} 帧待发帧`,
        'warn',
      );
    }
    return snapshot;
  });
});

els.ingressSelect.addEventListener('change', updateIngressHint);

document.querySelectorAll('.chip').forEach((chip) => {
  chip.addEventListener('click', () => {
    els.srcInput.value = chip.dataset.src;
    els.dstInput.value = chip.dataset.dst;
  });
});

els.refreshBtn.addEventListener('click', () => {
  runAction(() => api('/api/state'));
});

els.resetBtn.addEventListener('click', () => {
  if (!confirm('重置会清空学习表、队列和日志，端口恢复初始 VLAN。继续？')) return;
  runAction(async () => {
    const snapshot = await api('/api/reset', { method: 'POST', body: '{}' });
    flash('演练已重置', 'ok');
    return snapshot;
  });
});

runAction(() => api('/api/state'));
