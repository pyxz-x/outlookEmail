"""顶部操作栏与仪表盘模块（前端标记）测试。"""
import pathlib
import re
import unittest


ROOT_DIR = pathlib.Path(__file__).resolve().parents[1]


class TopActionBarLayoutTests(unittest.TestCase):
    """账号面板的四个按钮移动到顶部操作栏，并加入仪表盘/自动刷新等入口。"""

    def _read(self, *parts):
        return pathlib.Path(ROOT_DIR, *parts).read_text(encoding='utf-8')

    def test_layout_has_top_action_bar_with_modules(self):
        layout = self._read('templates', 'partials', 'index', 'layout.html')

        self.assertIn('class="top-action-bar" id="topActionBar"', layout)
        self.assertIn('id="dashboardToggleBtn"', layout)
        self.assertIn('onclick="toggleDashboardPanel()"', layout)
        self.assertIn('id="topAutoRefreshBtn"', layout)
        self.assertIn('onclick="showRefreshStrategyManagement()"', layout)
        self.assertIn('id="topShareManagementBtn"', layout)
        self.assertIn('id="topForwardingManagementBtn"', layout)
        self.assertIn('id="desktopProjectManagementBtn"', layout)
        self.assertIn('{% include "partials/index/dashboard.html" %}', layout)
        # 导航栏的「更多功能」下拉已移除（入口已并入顶部操作栏）
        self.assertNotIn('navbarMoreFunctionsDropdown', layout)
        self.assertNotIn('更多功能', layout)

    def test_account_actions_moved_out_of_panel_header(self):
        layout = self._read('templates', 'partials', 'index', 'layout.html')

        header_start = layout.index('<div class="account-panel-header">')
        header_block = layout[header_start:header_start + layout[header_start:].index('\n            <div class="account-toolbar">')]
        self.assertNotIn('account-panel-header-actions', header_block)

        # 四个按钮仍在模板中，只是搬到了顶部操作栏里
        bar_start = layout.index('id="topActionBar"')
        bar_block = layout[bar_start:]
        self.assertIn('account-panel-header-actions', bar_block)
        for marker in ('id="refreshAccountListBtn"', 'showGetRefreshTokenModal()',
                       'showAddAccountModal()', 'id="accountMoreBtn"'):
            self.assertIn(marker, bar_block)

    def test_dynamic_header_still_targets_actions_container(self):
        groups_js = self._read('static', 'js', 'index', '02-groups.js')
        self.assertIn("document.querySelector('.account-panel-header-actions')", groups_js)


class DashboardModuleTests(unittest.TestCase):
    """仪表盘模块标记、脚本与样式接线。"""

    def _read(self, *parts):
        return pathlib.Path(ROOT_DIR, *parts).read_text(encoding='utf-8')

    def test_dashboard_partial_markup(self):
        template = self._read('templates', 'partials', 'index', 'dashboard.html')
        for element_id in ('dashboardPanel', 'dashboardUpdatedAt', 'dashboardRefreshBtn',
                           'dashboardError', 'dashboardLoading', 'dashboardKpis',
                           'dashboardTopGroups', 'dashboardRefreshInfo'):
            self.assertIn(f'id="{element_id}"', template)
        self.assertIn('hidden', template)

    def test_dashboard_script_is_wired(self):
        index_html = self._read('templates', 'index.html')
        self.assertIn('js/index/17-dashboard.js', index_html)

        script = self._read('static', 'js', 'index', '17-dashboard.js')
        self.assertIn("fetch('/api/dashboard/stats')", script)
        self.assertIn('function toggleDashboardPanel', script)
        self.assertIn('async function loadDashboardStats', script)
        self.assertIn('window.toggleDashboardPanel = toggleDashboardPanel;', script)
        self.assertIn('window.loadDashboardStats = loadDashboardStats;', script)
        # 展开时才加载数据，并带默认缓存窗口
        self.assertIn('const DASHBOARD_CACHE_MS = 30 * 1000;', script)

    def test_dashboard_styles_are_imported(self):
        bundle = self._read('static', 'index.css')
        self.assertIn('css/index/09-dashboard.css', bundle)

        css = self._read('static', 'css', 'index', '09-dashboard.css')
        for selector in ('.top-action-bar', '.top-action-btn[aria-pressed="true"]',
                         '.dashboard-panel', '.dashboard-kpi', '.dashboard-card'):
            self.assertIn(selector, css)

    def test_dashboard_kpi_fields_match_api(self):
        script = self._read('static', 'js', 'index', '17-dashboard.js')
        for field in ('authorized_percent', 'authorized', 'unauthorized',
                      'added_today', 'authorized_today', 'expiring_soon',
                      'top_groups', 'expires_within_days', 'mode_label',
                      'generated_at'):
            self.assertIn(field, script)

    def test_dashboard_javascript_has_no_duplicate_globals(self):
        script = self._read('static', 'js', 'index', '17-dashboard.js')
        self.assertEqual(len(re.findall(r'\bfunction toggleDashboardPanel\b', script)), 1)
        self.assertEqual(len(re.findall(r'\bfunction loadDashboardStats\b', script)), 1)

    def test_top_action_bar_lives_inside_navbar(self):
        """顶部操作栏必须内嵌在导航栏里（与「Outlook 邮箱」同一行），
        否则会被 position: fixed 的 .navbar 遮住。"""
        layout = self._read('templates', 'partials', 'index', 'layout.html')

        nav_actions_start = layout.index('<div class="navbar-actions">')
        nav_end = layout.index('</nav>')
        self.assertIn('id="topActionBar"', layout[nav_actions_start:nav_end])
        # 不能再残留一条放在 </nav> 之后的独立操作栏
        self.assertNotIn('</nav>\n\n    <div class="top-action-bar"', layout)

    def test_dashboard_panel_is_pinned_below_navbar(self):
        """仪表盘面板改为导航栏下方的浮层，位置由 JS 跟随导航栏底边计算。"""
        css = self._read('static', 'css', 'index', '09-dashboard.css')
        panel_start = css.index('.dashboard-panel {')
        panel_css = css[panel_start:panel_start + css[panel_start:].index('}')]
        self.assertIn('position: fixed;', panel_css)
        self.assertIn('top: var(--dashboard-panel-top, 56px);', panel_css)
        self.assertIn('z-index: 90;', panel_css)

        script = self._read('static', 'js', 'index', '17-dashboard.js')
        self.assertIn('function positionDashboardPanel', script)
        self.assertIn('panel.style.top = `${top}px`;', script)
        self.assertIn('window.positionDashboardPanel = positionDashboardPanel;', script)


if __name__ == '__main__':
    unittest.main()
