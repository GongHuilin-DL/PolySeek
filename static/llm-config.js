/* static/llm-config.js
 * LLM 配置页 + 智能搜索模型选择器。
 * 依赖 admin.html 的 /static 挂载与同源 API；所有配置落后端 MS_DATA_DIR/llm_config.json。
 */
(function () {
  'use strict';
  const API = window.API_BASE || window.location.origin;
  let providersCache = {}, cfgCache = {}, detectCache = {}, statusCache = null;
  let inited = false;

  const $ = id => document.getElementById(id);
  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  async function api(path, opts) {
    const res = await fetch(API + path, Object.assign({
      headers: { 'Content-Type': 'application/json' }
    }, opts || {}));
    const text = await res.text();
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch (e) { data = { raw: text }; }
    if (!res.ok) throw new Error('HTTP ' + res.status + ': ' + JSON.stringify(data.detail || data));
    return data;
  }
  const post = (path, body, method) => api(path, {
    method: method || 'POST', body: body === undefined ? undefined : JSON.stringify(body)
  });
  function hint(id, msg, bad) {
    const e = $(id); if (!e) return;
    e.textContent = msg || '';
    e.className = 'text-sm ' + (bad ? 'text-red-500' : 'text-slate-500 dark:text-slate-400');
  }
  function providerLabel(name, spec) {
    return name + (spec && spec.vision === false ? ' · 纯文本' : '')
      + (spec && spec.default_model ? ' · ' + spec.default_model : '');
  }
  /* 40+ 家服务按 category 分组，避免下拉框变成一长串难找的平铺列表。
     items 可带 group；无 group 的项保持原来的平铺 option 行为。 */
  function fillSelect(sel, items, keepFirst) {
    if (!sel) return;
    const first = keepFirst ? (sel.options[0] ? sel.options[0].outerHTML : '') : '';
    const cur = sel.value;
    const groups = new Map(), order = [];
    (items || []).forEach(o => {
      const g = o.group || '';
      if (!groups.has(g)) { groups.set(g, []); order.push(g); }
      groups.get(g).push(o);
    });
    const optionHtml = o => '<option value="' + esc(o.value) + '">' + esc(o.label) + '</option>';
    const body = order.map(g => {
      const opts = groups.get(g).map(optionHtml).join('');
      return g ? '<optgroup label="' + esc(g) + '">' + opts + '</optgroup>' : opts;
    }).join('');
    sel.innerHTML = first + body;
    if (cur && Array.from(sel.options).some(o => o.value === cur)) sel.value = cur;
  }
  function providerItems() {
    return Object.keys(providersCache).map(n => ({
      value: n, label: providerLabel(n, providersCache[n]),
      group: (providersCache[n] && providersCache[n].category_label) || '其它'
    }));
  }

  async function loadProviders() {
    try {
      const d = await api('/api/admin/llm/providers');
      providersCache = d.providers || {};
      statusCache = { selection: d.selection || {}, auto_takeover: !!d.auto_takeover };
      return d;
    } catch (e) { console.warn('[llm] providers:', e); return {}; }
  }

  /* ---------------- 智能搜索页：LLM 服务 / 模型选择 ---------------- */
  function fillSearchProviderSelect() {
    // 首项「默认（配置页）」保留：不指定 llm_provider 时后端沿用默认 LLM 池
    fillSelect($('search-llm-provider'), providerItems(), true);
  }
  window.onSearchLlmProviderChange = function () { window.refreshSearchLlmModels(false); };
  window.refreshSearchLlmModels = async function (showMsg) {
    const p = ($('search-llm-provider') && $('search-llm-provider').value)
      || (cfgCache.default_provider) || (statusCache && statusCache.selection && statusCache.selection.default_provider) || 'ollama';
    try {
      const r = await api('/api/admin/llm/models?provider=' + encodeURIComponent(p));
      const items = [{ value: '', label: '默认模型' }].concat((r.models || []).map(m => ({ value: m, label: m })));
      fillSelect($('search-llm-model'), items, false);
      if (cfgCache.default_model && items.some(x => x.value === cfgCache.default_model)) {
        $('search-llm-model').value = '';   // 默认走配置页，不额外覆盖
      }
      if (r.error) hint('llm-test-hint', r.error, true);
      else if (showMsg) hint('llm-test-hint', '[' + p + '] 可用模型 ' + (r.models || []).length + ' 个');
    } catch (e) {
      if (showMsg) hint('llm-test-hint', '读取模型失败: ' + e.message, true);
    }
  };

  /* ---------------- LLM 配置页 ---------------- */
  function fillConfigProviderSelects() {
    fillSelect($('llm-provider'), providerItems(), false);
    const pp = $('llm-pull-provider');
    if (pp) {
      const cur = pp.value;
      const local = Object.keys(providersCache).filter(n => n.indexOf('ollama') === 0);
      pp.innerHTML = local.map(n => '<option value="' + esc(n) + '">' + esc(n) + '</option>').join('');
      if (local.indexOf(cur) >= 0) pp.value = cur;
    }
  }

  function applyConfigToForm() {
    const p = $('llm-provider'), m = $('llm-model'), b = $('llm-base-url'), k = $('llm-api-key');
    const sel = (statusCache && statusCache.selection) || {};
    if (p) p.value = cfgCache.default_provider || sel.default_provider || 'ollama';
    if (m) m.value = cfgCache.default_model || '';
    if (b) b.value = cfgCache.default_base_url || '';
    if (k) k.value = '';  // 密码框不回显，留空即保持/走环境变量
    const px = $('llm-proxy'), np = $('llm-no-proxy');
    if (px) px.value = cfgCache.proxy || '';          // 后端已脱敏（user:***@）
    if (np) np.value = cfgCache.no_proxy || '';
    const auto = $('llm-auto-takeover'); if (auto) auto.checked = !!cfgCache.auto_takeover;
    renderCustomChips();
  }

  function renderCustomChips() {
    const box = $('llm-custom-list'); if (!box) return;
    const specs = cfgCache.provider_specs || {};
    const keys = Object.keys(specs);
    box.innerHTML = keys.length ? keys.map(n =>
      '<span class="px-2 py-1 rounded-lg border border-slate-200 dark:border-slate-600 bg-slate-50 dark:bg-slate-900">'
      + esc(n) + ' · ' + esc(specs[n].base_url || '')
      + (specs[n].proxy ? ' · <span class="text-indigo-500">代理 ' + esc(specs[n].proxy) + '</span>' : '')
      + ' <button onclick="removeLlmProvider(\'' + esc(n) + '\')" class="text-red-500 hover:underline">✕</button></span>'
    ).join('') : '<span class="text-slate-400">暂无自定义服务</span>';
  }

  function renderDetectCards() {
    const box = $('llm-detect-cards'); if (!box) return;
    box.innerHTML = ['ollama', 'llamacpp'].map(kind => {
      const d = detectCache[kind] || {};
      const title = kind === 'ollama' ? 'Ollama' : 'llama.cpp (llama-server)';
      const badge = d.service_running
        ? '<span class="text-xs px-2 py-0.5 rounded bg-green-100 text-green-700 dark:bg-green-900/40 dark:text-green-300">服务运行中</span>'
        : '<span class="text-xs px-2 py-0.5 rounded bg-amber-100 text-amber-700 dark:bg-amber-900/40 dark:text-amber-300">服务未运行</span>';
      const found = d.found
        ? '<span class="text-xs px-2 py-0.5 rounded bg-slate-100 dark:bg-slate-700">' + (d.auto_detected ? '自动探测到' : '手动配置') + '</span>'
        : '<span class="text-xs px-2 py-0.5 rounded bg-red-100 text-red-700 dark:bg-red-900/40 dark:text-red-300">未检测到安装</span>';
      const extra = kind === 'llamacpp' ? `
        <div class="mt-2"><label class="block text-xs mb-1">GGUF 模型路径 (-m)</label><input id="llm-lc-model" class="w-full rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-900 px-2 py-1.5 text-xs" value="${esc(d.model || '')}" placeholder="D:/models/qwen2.5vl-7b.gguf"></div>
        <div class="mt-2"><label class="block text-xs mb-1">mmproj 投影文件 (视觉)</label><input id="llm-lc-mmproj" class="w-full rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-900 px-2 py-1.5 text-xs" value="${esc(d.mmproj || '')}" placeholder="D:/models/mmproj.gguf"></div>` : '';
      return `<div class="p-4 rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900/40">
        <div class="flex flex-wrap items-center gap-2 mb-2"><strong>${title}</strong>${badge}${found}${d.managed ? '<span class="text-xs px-2 py-0.5 rounded bg-indigo-100 text-indigo-700 dark:bg-indigo-900/40 dark:text-indigo-300">本程序已接管</span>' : ''}</div>
        <div class="text-xs text-slate-500 dark:text-slate-400 mb-2">${esc(d.version || (d.found ? '' : '填入路径后可手动接管'))}<br>端点 ${esc(d.endpoint || '')}${d.exe ? '<br>路径 ' + esc(d.exe) : ''}</div>
        <label class="block text-xs mb-1">可执行文件${d.exe ? '（留空仍用探测值）' : ''}</label>
        <input id="llm-exe-${kind}" class="w-full rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-900 px-2 py-1.5 text-xs" value="${esc(d.configured_exe || '')}" placeholder="${esc(d.exe || 'ollama.exe / llama-server.exe 完整路径')}">
        <div class="grid grid-cols-2 gap-2 mt-2">
          <div><label class="block text-xs mb-1">端口</label><input id="llm-port-${kind}" type="number" class="w-full rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-900 px-2 py-1.5 text-xs" value="${esc(d.port || '')}"></div>
          <div><label class="block text-xs mb-1">附加启动参数</label><input id="llm-args-${kind}" class="w-full rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-900 px-2 py-1.5 text-xs" value="${esc(d.args || '')}" placeholder="可选"></div>
        </div>${extra}
        <div class="flex flex-wrap gap-2 mt-3">
          <button onclick="startLlmService('${kind}')" class="sbtn sbtn-green">▶ 启动 / 接管</button>
          <button onclick="stopLlmService('${kind}')" class="sbtn sbtn-red">■ 停止</button>
          <button onclick="refreshLlmStatus()" class="sbtn">🔄 重新探测</button>
        </div></div>`;
    }).join('');
  }

  function renderStatusBar() {
    const bar = $('llm-status-bar'); if (!bar) return;
    const st = statusCache || {};
    const sel = (st.selection || {});
    const det = st.detected || detectCache || {};
    bar.innerHTML = '当前 LLM 池: <strong>' + esc((st.backends || []).join(', ') || '未就绪') + '</strong>'
      + ' · 默认服务 <strong>' + esc(sel.default_provider || 'ollama') + '</strong>'
      + ' · 自动接管 <strong>' + (st.auto_takeover ? '开启' : '关闭') + '</strong>'
      + ' · 本地探测: Ollama ' + (det.ollama && det.ollama.found ? (det.ollama.service_running ? '已运行' : '已安装/未运行') : '未找到')
      + ' / llama.cpp ' + (det.llamacpp && det.llamacpp.found ? (det.llamacpp.service_running ? '已运行' : '已安装/未运行') : '未找到')
      + (st.proxy ? ' · 代理 <strong>' + esc(st.proxy.effective || '直连') + '</strong>'
                   + (st.proxy.no_proxy ? '（排除 ' + esc(st.proxy.no_proxy) + '）' : '') : '');
  }

  async function refreshLlmConfigData() {
    const [cfg, det, st] = await Promise.all([
      api('/api/admin/llm/config'),
      api('/api/admin/llm/detect'),
      api('/api/admin/llm/status').catch(() => ({}))
    ]);
    cfgCache = cfg || {};
    detectCache = (det && det.detected) || {};
    statusCache = Object.assign({}, st || {}, { selection: (st && st.selection) || (statusCache && statusCache.selection) });
    renderDetectCards(); renderStatusBar(); renderCustomChips();
  }

  window.initLlmConfig = async function () {
    // 与 admin.html 的「面板首次自动任务」配合的二次护栏：
    // 只在首次进入 LLM 配置页时自动初始化一次；之后切走再切回不自动做任何事。
    // 「🔄 刷新状态」走 refreshLlmStatus()，不受 inited 限制，随时可手动触发。
    // F5 / Ctrl+F5 会重新加载本脚本，inited 复位，首次自动任务照常执行。
    if (inited) return;
    try {
      await loadProviders();
      fillConfigProviderSelects();
      await refreshLlmConfigData();
      applyConfigToForm();
      await window.refreshLlmModels(false);
      inited = true;
    } catch (e) { hint('llm-test-hint', '初始化失败: ' + e.message, true); }
  };
  window.refreshLlmStatus = async function () {
    try { await loadProviders(); fillConfigProviderSelects(); await refreshLlmConfigData(); applyConfigToForm(); }
    catch (e) { hint('llm-test-hint', '刷新失败: ' + e.message, true); }
  };
  window.onLlmProviderChange = function () { window.refreshLlmModels(false); };

  window.refreshLlmModels = async function (showMsg) {
    const p = ($('llm-provider') && $('llm-provider').value) || cfgCache.default_provider || 'ollama';
    try {
      const r = await api('/api/admin/llm/models?provider=' + encodeURIComponent(p));
      const models = r.models || [];
      const dl = $('llm-model-list'); if (dl) dl.innerHTML = models.map(m => '<option value="' + esc(m) + '">').join('');
      const chips = $('llm-model-chips');
      if (chips) chips.innerHTML = models.length
        ? models.map(m => '<button onclick="document.getElementById(\'llm-model\').value=this.textContent" class="px-2 py-1 text-xs rounded-lg border border-slate-200 dark:border-slate-600 hover:border-primary">' + esc(m) + '</button>').join('')
        : '<span class="text-slate-400">服务未返回模型清单（可手输模型名）</span>';
      hint('llm-test-hint', r.error ? r.error : '[' + p + '] 可用模型 ' + models.length + ' 个', !!r.error);
    } catch (e) { if (showMsg) hint('llm-test-hint', '读取模型失败: ' + e.message, true); }
  };

  function collectLocal() {
    const out = {};
    ['ollama', 'llamacpp'].forEach(kind => {
      const sub = {
        exe: ($('llm-exe-' + kind) && $('llm-exe-' + kind).value.trim()) || '',
        port: parseInt(($('llm-port-' + kind) && $('llm-port-' + kind).value) || '') || (kind === 'ollama' ? 11434 : 8080),
        args: ($('llm-args-' + kind) && $('llm-args-' + kind).value.trim()) || ''
      };
      if (kind === 'llamacpp') {
        sub.model = ($('llm-lc-model') && $('llm-lc-model').value.trim()) || '';
        sub.mmproj = ($('llm-lc-mmproj') && $('llm-lc-mmproj').value.trim()) || '';
      }
      out[kind] = sub;
    });
    return out;
  }

  window.saveLlmConfig = async function (applyAfter) {
    const p = ($('llm-provider') && $('llm-provider').value) || '';
    const patch = {
      default_provider: p,
      default_model: ($('llm-model') && $('llm-model').value.trim()) || '',
      default_base_url: ($('llm-base-url') && $('llm-base-url').value.trim()) || '',
      // 默认服务置于首位，但保留配置里已有的其它后端作为故障转移，不被一次保存覆盖掉；
      // 智能搜索页显式选择某服务时由后端严格只用该服务（不会串到其它云端）。
      providers: p ? [p].concat((cfgCache.providers || []).filter(x => x !== p))
                   : (cfgCache.providers || []),
      auto_takeover: !!($('llm-auto-takeover') && $('llm-auto-takeover').checked),
      // 代理串含 *** 时后端按「保持原值」处理，页面可安全回传脱敏视图
      proxy: ($('llm-proxy') && $('llm-proxy').value.trim()) || '',
      no_proxy: ($('llm-no-proxy') && $('llm-no-proxy').value.trim()) || '',
      local: collectLocal()
    };
    const key = $('llm-api-key') && $('llm-api-key').value.trim();
    if (key && p) patch.api_keys = { [p]: key };   // 空则不传，保持已保存的 Key
    try {
      cfgCache = await post('/api/admin/llm/config', patch);
      if (applyAfter) {
        const r = await post('/api/admin/llm/apply', {});
        hint('llm-test-hint', '已保存并应用（' + (r.providers || []).length
            + ' 个后端，首位为默认）：' + (r.providers || []).join(', '), false);
      } else hint('llm-test-hint', '已保存（未应用到运行中的 LLM 池）', false);
      const k = $('llm-api-key'); if (k) k.value = '';
      await loadProviders(); fillConfigProviderSelects(); await refreshLlmConfigData();
      await window.refreshSearchLlmModels(false);
    } catch (e) { hint('llm-test-hint', '保存失败: ' + e.message, true); }
  };

  window.testLlmSelection = async function () {
    hint('llm-test-hint', '测试中…', false);
    try {
      const r = await post('/api/admin/llm/test', {
        provider: ($('llm-provider') && $('llm-provider').value) || null,
        model: ($('llm-model') && $('llm-model').value.trim()) || null,
        base_url: ($('llm-base-url') && $('llm-base-url').value.trim()) || null
      });
      hint('llm-test-hint', r.ok ? ('连通 ✓ ' + (r.reply || '').slice(0, 120) + ' (' + r.elapsed_ms + 'ms)')
        : ('失败: ' + r.error), !r.ok);
    } catch (e) { hint('llm-test-hint', '测试失败: ' + e.message, true); }
  };

  window.startLlmService = async function (kind) {
    try {
      // 先把页面上的路径写进配置，保证「手动填路径 → 立即接管」一次完成
      await post('/api/admin/llm/config', { local: collectLocal() });
      const r = await post('/api/admin/llm/service/start', { kind });
      hint('llm-test-hint', (r.ok ? '启动成功' : '启动失败') + ': ' + (r.detail || r.error || ''), !r.ok);
      await refreshLlmConfigData();
    } catch (e) { hint('llm-test-hint', '启动失败: ' + e.message, true); }
  };
  window.stopLlmService = async function (kind) {
    try {
      const r = await post('/api/admin/llm/service/stop', { kind });
      hint('llm-test-hint', r.detail || '已停止本程序启动的服务', false);
      await refreshLlmConfigData();
    } catch (e) { hint('llm-test-hint', '停止失败: ' + e.message, true); }
  };
  window.pullLlmModel = async function () {
    const model = ($('llm-pull-model') && $('llm-pull-model').value.trim()) || '';
    if (!model) { hint('llm-pull-hint', '请填写模型名', true); return; }
    hint('llm-pull-hint', '正在拉取（可能较久）…', false);
    try {
      const r = await post('/api/admin/llm/pull', {
        provider: ($('llm-pull-provider') && $('llm-pull-provider').value) || 'ollama-native',
        model: model
      });
      hint('llm-pull-hint', r.ok ? ('完成: ' + (r.detail || model)) : ('失败: ' + r.error), !r.ok);
      await window.refreshLlmModels(false);
      await window.refreshSearchLlmModels(false);
    } catch (e) { hint('llm-pull-hint', '拉取失败: ' + e.message, true); }
  };
  window.addLlmProvider = async function () {
    const body = {
      name: ($('llm-new-name') && $('llm-new-name').value.trim()) || '',
      base_url: ($('llm-new-url') && $('llm-new-url').value.trim()) || '',
      default_model: ($('llm-new-model') && $('llm-new-model').value.trim()) || 'local',
      kind: ($('llm-new-kind') && $('llm-new-kind').value) || 'openai',
      api_key: ($('llm-new-key') && $('llm-new-key').value.trim()) || '',
      proxy: ($('llm-new-proxy') && $('llm-new-proxy').value.trim()) || ''
    };
    if (!body.name || !body.base_url) { hint('llm-new-hint', '名称与 Base URL 必填', true); return; }
    try {
      await post('/api/admin/llm/config/provider', body);
      hint('llm-new-hint', '已注册 ' + body.name + '（保存并应用后生效）', false);
      ['llm-new-name', 'llm-new-url', 'llm-new-model', 'llm-new-key', 'llm-new-proxy'].forEach(id => { const e = $(id); if (e) e.value = ''; });
      await loadProviders(); fillConfigProviderSelects(); cfgCache = await api('/api/admin/llm/config');
      renderCustomChips(); fillSearchProviderSelect({});
    } catch (e) { hint('llm-new-hint', '注册失败: ' + e.message, true); }
  };
  window.removeLlmProvider = async function (name) {
    if (!confirm('移除自定义服务 ' + name + '？')) return;
    try {
      await api('/api/admin/llm/config/provider/' + encodeURIComponent(name), { method: 'DELETE' });
      await loadProviders(); fillConfigProviderSelects(); cfgCache = await api('/api/admin/llm/config');
      renderCustomChips(); fillSearchProviderSelect({});
    } catch (e) { hint('llm-new-hint', '移除失败: ' + e.message, true); }
  };

  /* 首屏：即使不打开配置页，智能搜索的选择器也要有内容 */
  document.addEventListener('DOMContentLoaded', async function () {
    try {
      const d = await loadProviders();
      cfgCache = await api('/api/admin/llm/config').catch(() => ({}));
      fillSearchProviderSelect(d);
      await window.refreshSearchLlmModels(false);
    } catch (e) { /* 后端未就绪时保持「默认」选项，不阻塞既有搜索 */ }
  });
})();
