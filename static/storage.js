/* OSS configuration is deliberately separate from legacy R2 configuration CRUD. */
async function storageInit(host) {
  if (!host) return;
  const escape = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  try {
    const state = await api('/api/storage');
    const current = state.configs.find(c => c.active) || state.configs[0] || {};
    const field = (id, label, value = '', type = 'text', hint = '') => `<label class="f">${label}<input id="oss-${id}" type="${type}" value="${escape(value)}" autocomplete="${type === 'password' ? 'new-password' : 'off'}">${hint ? `<small>${hint}</small>` : ''}</label>`;
    host.innerHTML = `<div class="card"><h2>阿里云 OSS · 公开直链</h2>
      <p class="hint">${state.enabled ? '已启用：新生成图片、视频会上传 OSS。' : '未启用：生成文件仍保存在本网关。'} 文件自生成完成、开始转存起保留 12 小时，后台约每分钟清理；删除失败重试，停机后重启补清理。公开直链在 OSS 实际删除后失效。</p>
      <p class="hint">使用独立、公共读的 Bucket，关闭版本控制、合规保留策略和 CDN 缓存。不要设置公共读写。密钥加密保存，不会回显；已有本地历史文件不自动删除。</p>
      <form id="oss-form"><div class="form-grid">
        ${field('endpoint', '区域 Endpoint', current.endpoint || 'https://oss-cn-hangzhou.aliyuncs.com')}
        ${field('bucket', 'Bucket 名称', current.bucket)}
        ${field('prefix', '对象前缀', current.prefix || 'muse-generated')}
        ${field('public_base', '公开域名（选填）', current.public_base, 'text', 'HTTPS 根域名；留空使用 OSS 外网域名。自定义域名必须绑定当前 Bucket。')}
        ${field('access_key', 'AccessKey ID', '', 'password', current.access_key_set ? '已保存；编辑时留空沿用。' : '使用具备所需权限的 RAM 用户密钥。')}
        ${field('secret_key', 'AccessKey Secret', '', 'password', current.secret_key_set ? '已保存；编辑时留空沿用。' : '')}
      </div><div class="tools"><button class="btn primary" type="submit">保存新配置</button><button class="btn" type="button" id="oss-refresh">刷新状态</button><button class="btn" type="button" id="oss-cleanup">清理已到期文件</button><button class="btn" type="button" id="oss-disable">停用新上传</button></div></form>
      <p class="hint" id="oss-message">保存不会自动启用。启用时会实际测试上传、匿名访问和删除，全部成功后切换。</p>
      <h3>配置版本</h3><p class="hint">更改 Bucket、域名或密钥会保存新版本；旧版本用于清理它上传的文件。请保留旧密钥权限直至清理完成。</p>
      <div class="tablewrap"><table><thead><tr><th>Bucket / Endpoint</th><th>状态</th><th>最近检测</th><th>操作</th></tr></thead><tbody>${state.configs.map(c => `<tr><td>${escape(c.bucket)}<br><small>${escape(c.endpoint)}</small></td><td>${c.active ? '使用中' : '未启用'}${current.id === c.id ? ' · 表单当前版本' : ''}</td><td>${c.checked_at ? new Date(c.checked_at * 1000).toLocaleString() : '未通过检测'}</td><td><button class="btn" data-check="${escape(c.id)}">检测</button> <button class="btn" data-activate="${escape(c.id)}">检测并启用</button></td></tr>`).join('') || '<tr><td colspan="4">尚未配置</td></tr>'}</tbody></table></div>
      <h3>本网关受管文件</h3><p class="hint">仅统计本网关记录，非整个 Bucket 用量。待清理 ${state.pending_cleanup} 个 · 清理进程${state.cleanup_running ? '运行中' : '未运行'}。</p>
      <div class="chips">${state.stats.map(s => `<span>${escape(({ready:'已上传',uploading:'上传中',upload_failed:'上传失败',deleting:'清理中／重试',deleted:'已清理'})[s.state] || s.state)}：${s.count} 个 / ${(s.bytes / 1048576).toFixed(2)} MiB</span>`).join('') || '暂无受管文件'}</div>
      ${state.errors.length ? `<h3>待处理错误</h3>${state.errors.map(e => `<p class="hint">${escape(e.filename)} · ${escape(e.last_error)} · 清理尝试 ${e.cleanup_attempts} 次</p>`).join('')}` : ''}
    </div>`;
    const action = async (url, body) => {
      host.querySelectorAll('button').forEach(b => b.disabled = true);
      host.querySelector('#oss-message').textContent = '正在执行，请等待；网络检测可能需要数十秒。';
      try {
        const result = await api(url, {method:'POST', ...(body ? {body} : {})});
        toast(result.message || (url.endsWith('/cleanup') ? `清理成功 ${result.deleted} 个，失败 ${result.failed} 个` : '操作完成'));
        await storageInit(host);
      } catch (e) {
        host.querySelector('#oss-message').textContent = e.message;
        host.querySelectorAll('button').forEach(b => b.disabled = false);
        toast(e.message, true);
      }
    };
    host.querySelector('#oss-form').onsubmit = event => {
      event.preventDefault();
      const body = Object.fromEntries(['endpoint','bucket','prefix','public_base','access_key','secret_key'].map(k => [k, host.querySelector('#oss-' + k).value.trim()]));
      if (current.id) body.source_id = current.id;
      action('/api/storage/configs', body);
    };
    host.querySelector('#oss-refresh').onclick = () => storageInit(host);
    host.querySelector('#oss-cleanup').onclick = () => action('/api/storage/cleanup');
    host.querySelector('#oss-disable').onclick = () => action('/api/storage/disable');
    host.querySelectorAll('[data-check]').forEach(b => b.onclick = () => action(`/api/storage/configs/${encodeURIComponent(b.dataset.check)}/check`));
    host.querySelectorAll('[data-activate]').forEach(b => b.onclick = () => action(`/api/storage/configs/${encodeURIComponent(b.dataset.activate)}/activate`));
  } catch (e) { host.textContent = '存储状态读取失败：' + e.message; }
}
