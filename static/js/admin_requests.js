(() => {
    'use strict';
    const byId = id => document.getElementById(id);
    const panel = byId('requestPanel');
    const shop = panel.dataset.shop;
    const notice = byId('requestNotice');
    const retry = byId('requestRetry');
    const queue = byId('requestQueue');
    const tabs = byId('statusFilterTabs');
    const search = byId('requestSearchInput');
    const pageSize = 20;
    let currentPage = 1;
    let currentStatus = 'all';
    let listRequest;
    let saving = false;
    let queuePage = 1;
    let queueRequest;

    async function requestData(url, controller, options = {}) {
        const timeout = setTimeout(() => controller.abort(), 15000);
        try {
            const response = await fetch(url, {cache: 'no-store', ...options, signal: controller.signal});
            const json = await response.json();
            if (!response.ok || !json.success) {
                const error = new Error(json.message || '服务暂不可用');
                error.server = true;
                throw error;
            }
            return json;
        } finally { clearTimeout(timeout); }
    }

    function params() {
        const query = new URLSearchParams();
        if (shop) query.set('shop', shop);
        return query;
    }

    async function loadQueue(page = 1) {
        queueRequest?.abort();
        const controller = queueRequest = new AbortController();
        const list = byId('queueList');
        const status = byId('queueStatus');
        status.textContent = '正在加载店铺…';
        list.replaceChildren();
        byId('queueBack').hidden = byId('queueNext').hidden = true;
        try {
            const {data} = await requestData('/admin/api/distribution/request-shops?page=' + page, controller);
            if (controller !== queueRequest) return;
            if (page > 1 && !data.items.length) return loadQueue(1);
            queuePage = page;
            for (const item of data.items) {
                const row = document.createElement('li');
                const link = document.createElement('a');
                link.href = '/admin/requests?' + new URLSearchParams({shop: item.shop, status: 'pending'});
                link.className = 'block py-3 text-blue-600 hover:text-blue-700';
                link.textContent = item.slug + ' · ' + item.pending + ' 条待处理 · 最早 ' + item.oldest + ' UTC';
                row.append(link);
                list.append(row);
            }
            status.textContent = data.items.length ? '' : '所有店铺均无待处理求片';
            byId('queueBack').hidden = page <= 1;
            byId('queueNext').hidden = !data.has_more;
        } catch (error) {
            if (controller !== queueRequest) return;
            status.textContent = error.server ? error.message : '店铺列表暂时不可用，请刷新店铺';
        }
    }

    async function loadRequests(page = 1, outcome = '') {
        if (saving) return;
        listRequest?.abort();
        const controller = listRequest = new AbortController();
        currentPage = page;
        const query = params();
        query.set('page', page);
        query.set('page_size', pageSize);
        query.set('status', currentStatus);
        query.set('search', search.value);
        retry.hidden = true;
        notice.textContent = outcome + '正在加载…';
        panel.setAttribute('aria-busy', 'true');
        byId('requestTableBody').replaceChildren();
        byId('paginationControls').replaceChildren();
        byId('paginationInfo').textContent = '';
        try {
            const {data} = await requestData('/admin/api/requests?' + query, controller);
            if (controller !== listRequest) return;
            currentPage = data.page;
            renderCounts(data.counts, data.total);
            renderTable(data.items);
            renderPagination(data.total, data.page);
            notice.textContent = outcome;
        } catch (error) {
            if (controller !== listRequest) return;
            notice.textContent = outcome + (error.server ? error.message : '列表暂时无法加载，请重试。');
            retry.hidden = false;
        } finally {
            if (controller === listRequest) panel.removeAttribute('aria-busy');
        }
    }

    function renderCounts(counts, total) {
        if (!counts) return;
        document.getElementById('kpiPendingCount').textContent = counts.pending || 0;
        document.getElementById('kpiTotalCount').textContent = counts.total || total || 0;
        document.getElementById('tabCountAll').textContent = counts.total || total || 0;
        document.getElementById('tabCountPending').textContent = counts.pending || 0;
        document.getElementById('tabCountCompleted').textContent = counts.completed || 0;
        document.getElementById('tabCountIgnored').textContent = counts.ignored || 0;
    }

    function renderTable(items) {
        const tbody = document.getElementById('requestTableBody');
        if (!items || items.length === 0) {
            tbody.innerHTML = `<tr><td colspan="7" class="py-12 text-center text-slate-400">暂无相关求片需求记录</td></tr>`;
            return;
        }

        tbody.innerHTML = items.map(item => {
            if (!/^[0-9]{1,19}$/.test(item.id_text) || !['pending', 'completed', 'ignored'].includes(item.status)) {
                throw new Error('求片记录格式异常');
            }
            let statusBadge = '<span class="px-2 py-0.5 rounded-full text-[11px] font-semibold bg-amber-50 text-amber-700 border border-amber-200">待处理</span>';
            if (item.status === 'completed') {
                statusBadge = '<span class="px-2 py-0.5 rounded-full text-[11px] font-semibold bg-emerald-50 text-emerald-700 border border-emerald-200">已满足</span>';
            } else if (item.status === 'ignored') {
                statusBadge = '<span class="px-2 py-0.5 rounded-full text-[11px] font-semibold bg-slate-100 text-slate-600 border border-slate-200">已忽略</span>';
            }

            const safeName = escapeHtml(item.resource_name);
            const safeContact = escapeHtml(item.contact || '-');
            const safeNote = escapeHtml(item.note || '-');
            const searchUrl = `/?keyword=${encodeURIComponent(item.resource_name)}`;

            return `
                <tr data-id="${item.id_text}" data-status="${item.status}" class="hover:bg-slate-50/80 transition-colors">
                    <td class="py-3 px-4 font-mono text-slate-400">#${item.id_text}</td>
                    <td class="py-3 px-4 font-bold text-slate-900 break-all">
                        <div class="flex items-center gap-1.5">
                            <span>${safeName}</span>
                            <a href="${searchUrl}" target="_blank" rel="noopener noreferrer" class="text-blue-500 hover:text-blue-700 text-xs ml-1" title="在聚合搜索中检索该资源">
                                <i class="fas fa-arrow-up-right-from-square"></i>
                            </a>
                        </div>
                    </td>
                    <td class="py-3 px-4 font-mono text-slate-700">${safeContact}</td>
                    <td class="py-3 px-4 text-slate-600 max-w-xs break-all">${safeNote}</td>
                    <td class="py-3 px-4">${statusBadge}</td>
                    <td class="py-3 px-4 font-mono text-slate-400 text-[11px]">${escapeHtml(item.created_at || '-')}</td>
                    <td class="py-3 px-4 text-right whitespace-nowrap">
                        <div class="inline-flex items-center gap-1">
                            ${item.status !== 'completed' ? `
                                <button type="button" data-action="completed" class="px-2 py-1 rounded bg-emerald-50 hover:bg-emerald-100 text-emerald-700 text-[11px] font-semibold transition" title="标记为已满足">
                                    <i class="fas fa-check"></i> 满足
                                </button>
                            ` : ''}
                            ${item.status !== 'ignored' ? `
                                <button type="button" data-action="ignored" class="px-2 py-1 rounded bg-slate-100 hover:bg-slate-200 text-slate-600 text-[11px] transition" title="标记为已忽略">
                                    忽略
                                </button>
                            ` : ''}
                            ${item.status !== 'pending' ? `
                                <button type="button" data-action="pending" class="px-2 py-1 rounded bg-slate-100 text-slate-600 text-[11px] transition" title="恢复待处理">恢复待处理</button>
                            ` : ''}
                            <button type="button" data-action="delete" class="p-1 rounded text-rose-500 hover:bg-rose-50 transition" title="删除记录">
                                <i class="fas fa-trash-can"></i>
                            </button>
                        </div>
                    </td>
                </tr>
            `;
        }).join('');
    }

    function renderPagination(total, page) {
        document.getElementById('paginationInfo').textContent = `共 ${total} 条求片记录 · 第 ${page} 页`;
        const totalPages = Math.ceil(total / pageSize) || 1;
        const container = document.getElementById('paginationControls');
        if (totalPages <= 1) {
            container.innerHTML = '';
            return;
        }

        let html = '';
        if (page > 1) {
            html += `<button type="button" data-page="${page - 1}" class="px-2.5 py-1 rounded-lg border border-slate-200 bg-white hover:bg-slate-50 transition cursor-pointer">上一页</button>`;
        }
        html += `<span class="px-2 font-mono">${page} / ${totalPages}</span>`;
        if (page < totalPages) {
            html += `<button type="button" data-page="${page + 1}" class="px-2.5 py-1 rounded-lg border border-slate-200 bg-white hover:bg-slate-50 transition cursor-pointer">下一页</button>`;
        }
        container.innerHTML = html;
    }

    function escapeHtml(str) {
        if (!str) return '';
        return String(str)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#039;');
    }

    async function changeRequest(row, action) {
        if (saving || !row) return;
        const deleting = action === 'delete';
        if (deleting && !confirm('确定要删除此求片需求吗？')) return;
        saving = true;
        notice.textContent = '正在保存…';
        const controls = panel.querySelectorAll('input, button');
        controls.forEach(node => { node.disabled = true; });
        const {id, status} = row.dataset;
        const query = params();
        const url = '/admin/api/requests/' + id;
        if (deleting) query.set('expected_status', status);
        let outcome;
        try {
            const response = await requestData(url + (deleting ? '' : '/status') + '?' + query,
                new AbortController(), deleting ? {method: 'DELETE'} : {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({status: action, expected_status: status})
                });
            outcome = response.message + '。';
        } catch (error) {
            outcome = error.server ? error.message + '。' : '操作结果未确认，请核对列表后再处理。';
        } finally {
            controls.forEach(node => { node.disabled = false; });
            saving = false;
        }
        if (queue?.open) void loadQueue(queuePage);
        await loadRequests(currentPage, outcome);
    }

    function selectStatus(status) {
        if (saving) return;
        currentStatus = status;
        tabs.querySelectorAll('[data-status]').forEach(button => {
            const selected = status === button.dataset.status;
            for (const cls of ['bg-slate-900', 'text-white', 'active']) button.classList.toggle(cls, selected);
            for (const cls of ['text-slate-600', 'hover:bg-slate-100']) button.classList.toggle(cls, !selected);
            button.setAttribute('aria-pressed', String(selected));
        });
        const url = new URL(location.href);
        url.searchParams.set('status', status);
        history.replaceState(history.state, '', url);
        void loadRequests(1);
    }

    tabs.addEventListener('click', event => {
        const button = event.target.closest('[data-status]');
        if (button) selectStatus(button.dataset.status);
    });
    byId('requestTableBody').addEventListener('click', event => {
        const button = event.target.closest('button[data-action]');
        if (button) void changeRequest(button.closest('tr'), button.dataset.action);
    });
    byId('paginationControls').addEventListener('click', event => {
        const button = event.target.closest('[data-page]');
        if (button) void loadRequests(Number(button.dataset.page));
    });
    byId('requestReload').addEventListener('click', () => loadRequests(1));
    retry.addEventListener('click', () => loadRequests(currentPage));
    search.addEventListener('keydown', event => {
        if (event.key === 'Enter' && !event.isComposing) void loadRequests(1);
    });
    queue?.addEventListener('toggle', () => { if (queue.open) void loadQueue(); });
    byId('queueRefresh')?.addEventListener('click', () => loadQueue());
    byId('queueBack')?.addEventListener('click', () => loadQueue(queuePage - 1));
    byId('queueNext')?.addEventListener('click', () => loadQueue(queuePage + 1));
    const initial = new URLSearchParams(location.search).get('status');
    selectStatus(['completed', 'pending', 'ignored'].includes(initial) ? initial : 'all');
})();
