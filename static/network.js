'use strict';

async function accountNetworkDialog(ids, reload, account = null) {
  try {
    const [p, g] = await Promise.all([api('/api/proxies'), api('/api/account-groups')]);
    modal(`<h3>配置 ${ids.length} 个账号</h3>
      <p class="hint">修改代理后会释放旧连接，账号须重新检测才能调用。分组仅用于管理，不提供租户隔离。</p>
      <label class="f">网络出口</label><select id="net-proxy"><option value="keep">保持原配置</option><option value="direct">取消独立绑定，跟随全局出口（${p.default_route?.proxy_id ? '代理' : '直连'}）</option>${p.items.filter(x => x.enabled).map(x => `<option value="${esc(x.id)}">${esc(x.name)} · ${esc(x.server)}</option>`).join('')}</select>
      <label class="f"><input type="checkbox" id="replace-groups" /> 替换分组（不勾选则保持原配置）</label>
      <div>${g.items.map(x => `<label class="f"><input type="checkbox" data-group="${esc(x.id)}" ${(account?.groups || []).some(a => a.id === x.id) ? 'checked' : ''} /> ${esc(x.name)}</label>`).join('') || '<p class="hint">请先在账号分组页面新增分组。</p>'}</div>
      <label class="f"><input type="checkbox" id="replace-tags" /> 替换标签（逗号分隔，留空清除）</label><input type="text" id="net-tags" value="${esc((account?.tags || []).join(', '))}" />
      <div class="foot"><button class="btn" id="cancel">取消</button><button class="btn primary" id="submit">保存</button></div>`, m => {
      $('#cancel', m).onclick = () => m.remove();
      $('#submit', m).onclick = async () => {
        const body = { ids }, value = $('#net-proxy', m).value;
        if (value !== 'keep') body.proxy_id = value === 'direct' ? null : value;
        if ($('#replace-groups', m).checked) body.group_ids = [...m.querySelectorAll('[data-group]:checked')].map(x => x.dataset.group);
        if ($('#replace-tags', m).checked) body.tags = $('#net-tags', m).value.split(/[,，]/).map(x => x.trim()).filter(Boolean);
        $('#submit', m).disabled = true;
        try { await api('/api/accounts/network', { method: 'POST', body }); toast(value === 'keep' ? '配置已保存' : '已保存，请重新检测账号授权'); m.remove(); reload(); }
        catch (e) { toast(e.message, true); }
        finally { $('#submit', m).disabled = false; }
      };
    });
  } catch (e) { toast(e.message, true); }
}

async function pageProxies() {
  const main = $('#main');
  main.innerHTML = head('proxies', '<button class="btn" id="proxy-refresh">刷新</button><button class="btn primary" id="proxy-add">新增代理</button>') + `<div class="card" style="margin-bottom:14px">
    <div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap">
      <label for="default-route"><b>全局出口</b></label>
      <select id="default-route" style="width:auto;max-width:100%;min-width:0" disabled></select>
      <button class="btn primary" id="route-save" disabled>保存出口</button>
      <span id="route-count" class="hint"></span>
    </div>
    <p class="hint">独立代理优先，未绑定的账号跟随全局出口。代理故障时暂停使用，不自动直连。变更后需重新检测受影响的账号。</p>
  </div><div class="card"><p class="hint">支持固定 HTTP、HTTPS、SOCKS5 代理。密码加密保存。网络检测仅检查官网和实时服务的网络连通性，账号授权请在号池单独检测。</p><div class="tablewrap"><table><thead><tr><th>名称</th><th>地址 / 用户名</th><th>状态</th><th>延迟</th><th>关联账号</th><th>代理 ID</th><th>操作</th></tr></thead><tbody id="proxy-rows"></tbody></table></div></div>`;
  let items = [];
  async function load() {
    try {
      const result = await api('/api/proxies');
      if (!$('#proxy-rows')) return;
      items = result.items;
      const route = result.default_route;
      const selected = route?.proxy_id || '';
      const select = $('#default-route'), save = $('#route-save');
      const choices = items.filter(p => p.id === selected || (p.enabled && p.health !== 'failed'));
      select.innerHTML = '<option value="">直连（不使用全局代理）</option>' +
        choices.map(p => `<option value="${esc(p.id)}">${esc(p.name)} · ${esc(p.server)}${!p.enabled ? '（已停用）' : p.health === 'failed' ? '（异常）' : ''}</option>`).join('');
      if (selected && !choices.some(p => p.id === selected)) select.add(new Option('配置缺失，已暂停', selected));
      select.value = selected;
      select.disabled = !route;
      $('#route-count').textContent = route ? `${route.inheriting} 个账号跟随全局出口` : '当前后端尚未支持全局出口';
      save.disabled = true;
      select.onchange = () => { save.disabled = select.value === selected; };
      save.onclick = async () => {
        const pid = select.value || null;
        if (!await ask(`确认将全局出口切换为「${select.selectedOptions[0].text}」？${route.inheriting} 个跟随账号需要重新检测。独立绑定不受影响。`)) return;
        save.disabled = select.disabled = true;
        try {
          const r = await api('/api/proxies/default', { method: 'PUT', body: {proxy_id: pid} });
          toast(r.affected ? `已切换，请在号池重新检测 ${r.affected} 个账号` : '全局出口已保存');
          await load();
        } catch (e) { toast(e.message, true); save.disabled = select.disabled = false; }
      };
      $('#proxy-rows').innerHTML = items.map(p => `<tr><td>${esc(p.name)}${p.id === selected ? ' <span class="chip c-ok">全局</span>' : ''}</td><td>${esc(p.server)}<div class="hint">${esc(p.username || '无认证用户')}${p.has_password ? ' · 已保存密码' : ''}</div></td><td title="${esc(p.last_error)}">${p.enabled ? ({ healthy: '网络可达', failed: '异常', unknown: p.last_error ? '未确认' : '未检测' }[p.health] || '未检测') : '已停用'}${p.last_error ? `<div class="hint">${esc(p.last_error)}</div>` : ''}</td><td>${p.latency_ms == null ? '—' : p.latency_ms + ' ms'}</td><td>${p.account_count}</td><td class="mono">${esc(p.id)}</td><td><button class="btn" data-id="${esc(p.id)}" data-action="edit">编辑</button> <button class="btn" data-id="${esc(p.id)}" data-action="check" ${p.enabled ? '' : 'disabled'}>检测</button> <button class="btn danger" data-id="${esc(p.id)}" data-action="delete">删除</button></td></tr>`).join('') || '<tr><td colspan="7">尚无代理，请点击「新增代理」添加固定出口。</td></tr>';
      $('#proxy-rows').querySelectorAll('[data-action]').forEach(b => b.onclick = async () => {
        const p = items.find(x => x.id === b.dataset.id);
        if (b.dataset.action === 'edit') return edit(p);
        if (b.dataset.action === 'delete' && !await ask(`删除代理「${p.name}」？绑定账号时无法删除。`)) return;
        b.disabled = true;
        try {
          const r = await api('/api/proxies/' + p.id + (b.dataset.action === 'check' ? '/check' : ''), { method: b.dataset.action === 'check' ? 'POST' : 'DELETE' });
          toast(r.ok ? (r.message || '已删除') : r.error, !r.ok); await load();
        } catch (e) { toast(e.message, true); b.disabled = false; }
      });
    } catch (e) { toast(e.message, true); }
  }
  function edit(p = null) {
    modal(`<h3>${p ? '编辑' : '新增'}代理</h3><p class="hint">地址使用固定出口，例如 https://proxy.example:443 或 socks5://proxy.example:1080。修改后关联账号需重新验证。</p>
      <label class="f">名称</label><input type="text" id="proxy-name" maxlength="120" value="${esc(p?.name)}" />
      <label class="f">地址（不含用户名和密码）</label><input type="text" id="proxy-server" value="${esc(p?.server)}" placeholder="http://proxy.example:8080" />
      <label class="f">用户名</label><input type="text" id="proxy-user" autocomplete="off" value="${esc(p?.username)}" />
      <label class="f">密码${p ? '（留空保持原密码）' : ''}</label><input type="password" id="proxy-password" autocomplete="new-password" />
      ${p ? '<label class="f"><input type="checkbox" id="proxy-clear" /> 清除已保存密码</label>' : ''}
      <label class="f"><input type="checkbox" id="proxy-enabled" ${!p || p.enabled ? 'checked' : ''} /> 启用</label>
      <div class="foot"><button class="btn" id="cancel">取消</button><button class="btn primary" id="submit">保存</button></div>`, m => {
      $('#cancel', m).onclick = () => m.remove();
      $('#submit', m).onclick = async () => {
        const body = { name: $('#proxy-name', m).value.trim(), server: $('#proxy-server', m).value.trim(), username: $('#proxy-user', m).value, enabled: $('#proxy-enabled', m).checked };
        const pwd = $('#proxy-password', m).value;
        if (!p || pwd || $('#proxy-clear', m)?.checked) body.password = $('#proxy-clear', m)?.checked ? '' : pwd;
        $('#submit', m).disabled = true;
        try { await api('/api/proxies' + (p ? '/' + p.id : ''), { method: p ? 'PATCH' : 'POST', body }); m.remove(); await load(); }
        catch (e) { toast(e.message, true); }
        finally { $('#submit', m).disabled = false; }
      };
    });
  }
  $('#proxy-add').onclick = () => edit(); $('#proxy-refresh').onclick = load;
  await load();
}

async function pageGroups() {
  $('#main').innerHTML = head('groups', '<button class="btn primary" id="group-add">新增分组</button>') + '<div class="card"><p class="hint">分组用于整理授权账号。在账号管理中批量绑定分组；不构成租户或 API Key 权限边界。</p><div class="tablewrap"><table><thead><tr><th>名称</th><th>备注</th><th>账号数</th><th>操作</th></tr></thead><tbody id="group-rows"></tbody></table></div></div>';
  async function load() {
    try {
      const items = (await api('/api/account-groups')).items;
      if (!$('#group-rows')) return;
      $('#group-rows').innerHTML = items.map(g => `<tr><td>${esc(g.name)}</td><td>${esc(g.note)}</td><td>${g.account_count}</td><td><button class="btn" data-edit="${esc(g.id)}">编辑</button> <button class="btn danger" data-delete="${esc(g.id)}">删除</button></td></tr>`).join('') || '<tr><td colspan="4">暂无分组</td></tr>';
      $('#group-rows').querySelectorAll('[data-edit]').forEach(b => b.onclick = () => edit(items.find(g => g.id === b.dataset.edit)));
      $('#group-rows').querySelectorAll('[data-delete]').forEach(b => b.onclick = async () => {
        if (!await ask('删除此分组？账号保留，分组关联将移除。')) return;
        try { await api('/api/account-groups/' + b.dataset.delete, { method: 'DELETE' }); await load(); }
        catch (e) { toast(e.message, true); }
      });
    } catch (e) { toast(e.message, true); }
  }
  function edit(g = null) {
    modal(`<h3>${g ? '编辑' : '新增'}分组</h3><label class="f">名称</label><input type="text" id="group-name" maxlength="100" value="${esc(g?.name)}" /><label class="f">备注</label><textarea id="group-note" maxlength="2000">${esc(g?.note)}</textarea><div class="foot"><button class="btn" id="cancel">取消</button><button class="btn primary" id="submit">保存</button></div>`, m => {
      $('#cancel', m).onclick = () => m.remove();
      $('#submit', m).onclick = async () => {
        $('#submit', m).disabled = true;
        try { await api('/api/account-groups' + (g ? '/' + g.id : ''), { method: g ? 'PATCH' : 'POST', body: { name: $('#group-name', m).value.trim(), note: $('#group-note', m).value } }); m.remove(); await load(); }
        catch (e) { toast(e.message, true); }
        finally { $('#submit', m).disabled = false; }
      };
    });
  }
  $('#group-add').onclick = () => edit(); await load();
}
