/**
 * 仪表盘模块
 *
 * 数据来自 GET /api/dashboard/stats，展示已授权账号占比、上传邮箱进度、
 * Token 刷新概况与分组账号分布。默认折叠，由顶部操作栏的「仪表盘」按钮展开。
 */
(function () {
    'use strict';

    const DASHBOARD_CACHE_MS = 30 * 1000;

    const dashboardState = {
        visible: false,
        loading: false,
        loadedAt: 0,
        stats: null,
    };

    function dashboardNumber(value) {
        const num = Number(value);
        if (!Number.isFinite(num)) {
            return '0';
        }
        return num.toLocaleString('zh-CN');
    }

    function dashboardPercent(value) {
        const num = Number(value);
        if (!Number.isFinite(num) || num <= 0) {
            return '0%';
        }
        return `${num.toFixed(num % 1 === 0 ? 0 : 1)}%`;
    }

    function dashboardKpiCard(options) {
        const percent = Number(options.percent);
        const bar = Number.isFinite(percent) && options.showBar
            ? `<div class="dashboard-kpi__bar"><span style="width:${Math.max(0, Math.min(100, percent))}%"></span></div>`
            : '';
        return `
            <div class="dashboard-kpi">
                <div class="dashboard-kpi__label">${escapeHtml(options.label)}</div>
                <div class="dashboard-kpi__value">${escapeHtml(options.value)}</div>
                ${options.sub ? `<div class="dashboard-kpi__sub">${escapeHtml(options.sub)}</div>` : ''}
                ${bar}
            </div>`;
    }

    function renderDashboardKpis(stats) {
        const container = document.getElementById('dashboardKpis');
        if (!container) {
            return;
        }

        const upload = stats.upload || {};
        const accounts = stats.accounts || {};
        const refresh = stats.refresh || {};

        const cards = [
            dashboardKpiCard({
                label: '账号总数',
                value: dashboardNumber(accounts.total),
                sub: `分组 ${dashboardNumber(accounts.groups)} 个 · 启用 ${dashboardNumber(accounts.active)}`,
            }),
            dashboardKpiCard({
                label: '已授权占比',
                value: dashboardPercent(accounts.authorized_percent),
                sub: `已授权 ${dashboardNumber(accounts.authorized)} / 未授权 ${dashboardNumber(accounts.unauthorized)}`,
                percent: accounts.authorized_percent,
                showBar: true,
            }),
            dashboardKpiCard({
                label: '待授权账号',
                value: dashboardNumber(accounts.unauthorized),
                sub: `刷新失败或未刷新 · 停用 ${dashboardNumber(accounts.inactive)} 个`,
            }),
            dashboardKpiCard({
                label: '上传邮箱进度',
                value: dashboardPercent(upload.authorized_percent),
                sub: `已授权 ${dashboardNumber(upload.authorized)} / 共 ${dashboardNumber(upload.total)}`,
                percent: upload.authorized_percent,
                showBar: true,
            }),
            dashboardKpiCard({
                label: '今日新增上传',
                value: dashboardNumber(upload.added_today),
                sub: `今日授权 ${dashboardNumber(upload.authorized_today)} 个`,
            }),
            dashboardKpiCard({
                label: '即将到期 Token',
                value: dashboardNumber(refresh.expiring_soon),
                sub: `${refresh.mode_label || '未设置'} · 窗口 ${dashboardNumber(refresh.expires_within_days)} 天`,
            }),
        ];

        container.innerHTML = cards.join('');
    }

    function renderDashboardTopGroups(stats) {
        const container = document.getElementById('dashboardTopGroups');
        if (!container) {
            return;
        }

        const groups = Array.isArray(stats.top_groups) ? stats.top_groups : [];
        if (!groups.length) {
            container.innerHTML = '<div class="dashboard-empty">暂无分组账号数据</div>';
            return;
        }

        const max = groups.reduce((acc, item) => Math.max(acc, Number(item.account_count) || 0), 0) || 1;
        container.innerHTML = groups.map((item) => {
            const count = Number(item.account_count) || 0;
            const width = Math.max(2, Math.round((count / max) * 100));
            return `
                <div class="dashboard-row">
                    <span class="dashboard-row__name" title="${escapeHtml(item.name || '')}">${escapeHtml(item.name || '未命名分组')}</span>
                    <span class="dashboard-row__bar"><span style="width:${width}%"></span></span>
                    <span class="dashboard-row__value">${dashboardNumber(count)}</span>
                </div>`;
        }).join('');
    }

    function renderDashboardRefresh(stats) {
        const container = document.getElementById('dashboardRefreshInfo');
        if (!container) {
            return;
        }

        const refresh = stats.refresh || {};
        const rows = [
            ['刷新模式', refresh.mode_label || '未设置'],
            ['旧版周期刷新', refresh.legacy_enabled ? '已启用' : '未启用'],
            ['到期窗口', `${dashboardNumber(refresh.expires_within_days)} 天`],
            ['已过期 / 窗口内', dashboardNumber(refresh.expiring_soon)],
            ['过期时间未知', dashboardNumber(refresh.unknown_expiry)],
        ];

        container.innerHTML = rows.map(([label, value]) => `
            <div class="dashboard-row">
                <span class="dashboard-row__name">${escapeHtml(label)}</span>
                <span class="dashboard-row__value">${escapeHtml(String(value))}</span>
            </div>`).join('');
    }

    function renderDashboardStats(stats) {
        renderDashboardKpis(stats);
        renderDashboardTopGroups(stats);
        renderDashboardRefresh(stats);

        const updatedEl = document.getElementById('dashboardUpdatedAt');
        if (updatedEl) {
            updatedEl.textContent = stats.generated_at ? `更新于 ${stats.generated_at}` : '';
        }
    }

    function setDashboardStatus({ loading = false, error = '' } = {}) {
        const loadingEl = document.getElementById('dashboardLoading');
        const errorEl = document.getElementById('dashboardError');
        if (loadingEl) {
            loadingEl.hidden = !loading;
            loadingEl.textContent = loading ? '正在加载仪表盘数据…' : '';
        }
        if (errorEl) {
            errorEl.hidden = !error;
            errorEl.textContent = error;
        }
    }

    async function loadDashboardStats(options = {}) {
        const force = options.force === true;
        const panel = document.getElementById('dashboardPanel');
        if (!panel) {
            return;
        }

        const now = Date.now();
        if (!force && dashboardState.stats && now - dashboardState.loadedAt < DASHBOARD_CACHE_MS) {
            renderDashboardStats(dashboardState.stats);
            return;
        }
        if (dashboardState.loading) {
            return;
        }

        dashboardState.loading = true;
        setDashboardStatus({ loading: true });
        try {
            const response = await fetch('/api/dashboard/stats');
            const payload = await response.json().catch(() => null);
            if (!response.ok || !payload || payload.success !== true) {
                throw new Error((payload && payload.error) || `HTTP ${response.status}`);
            }
            dashboardState.stats = payload.stats || {};
            dashboardState.loadedAt = Date.now();
            renderDashboardStats(dashboardState.stats);
            setDashboardStatus({});
        } catch (error) {
            setDashboardStatus({ error: `仪表盘数据加载失败：${error && error.message ? error.message : error}` });
        } finally {
            dashboardState.loading = false;
        }
    }

    /**
     * 仪表盘面板是导航栏下方的浮层：位置跟随固定定位的 .navbar，
     * 避免被导航栏遮住（反馈：outlook 邮箱那一行挡住了仪表盘那一行）。
     */
    function positionDashboardPanel() {
        const panel = document.getElementById('dashboardPanel');
        if (!panel) {
            return;
        }

        const navbar = document.querySelector('.navbar');
        const rect = navbar ? navbar.getBoundingClientRect() : null;
        const top = rect && rect.height > 0 ? Math.round(rect.bottom) : 56;
        const left = rect ? Math.round(rect.left) : 0;
        const right = rect ? Math.round(Math.max(0, window.innerWidth - rect.right)) : 0;

        panel.style.top = `${top}px`;
        panel.style.left = `${left}px`;
        panel.style.right = `${right}px`;
        panel.style.maxHeight = `${Math.max(160, window.innerHeight - top - 8)}px`;
    }

    function toggleDashboardPanel(force) {
        const panel = document.getElementById('dashboardPanel');
        if (!panel) {
            return;
        }

        const nextVisible = typeof force === 'boolean' ? force : panel.hidden;
        panel.hidden = !nextVisible;
        dashboardState.visible = nextVisible;

        const toggleBtn = document.getElementById('dashboardToggleBtn');
        if (toggleBtn) {
            toggleBtn.setAttribute('aria-pressed', nextVisible ? 'true' : 'false');
        }

        if (nextVisible) {
            positionDashboardPanel();
            loadDashboardStats();
        }
    }

    window.addEventListener('resize', () => {
        if (dashboardState.visible) {
            positionDashboardPanel();
        }
    });

    window.toggleDashboardPanel = toggleDashboardPanel;
    window.loadDashboardStats = loadDashboardStats;
    window.positionDashboardPanel = positionDashboardPanel;
})();
