"""「邮件转发」改为弹窗后的结构约束（静态断言）。"""

import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "templates/partials/index/forwarding-management.html"
SCRIPT = ROOT / "static/js/index/15-forwarding.js"


class ForwardingModalLayoutTests(unittest.TestCase):
    def setUp(self):
        self.template = TEMPLATE.read_text(encoding="utf-8")
        self.script = SCRIPT.read_text(encoding="utf-8")

    def test_template_renders_modal_instead_of_full_page_workspace(self):
        self.assertIn('class="modal" id="forwardingManagementView"', self.template)
        self.assertIn('data-forwarding-workspace="true"', self.template)
        self.assertIn("forwarding-management-modal-content", self.template)
        self.assertIn("forwarding-management-view", self.template)
        # 深链与历史按钮仍依赖该 id 位于同一文档内
        self.assertIn("{% include \"partials/index/forwarding-console.html\" %}", self.template)
        # 不再是整页工作区
        self.assertNotIn("<main", self.template)
        self.assertNotIn("forwarding-workspace-open", self.template)
        self.assertNotIn("返回邮箱", self.template)

    def test_script_uses_shared_modal_helpers_and_deep_link_fallback(self):
        self.assertIn("showModal('forwardingManagementView');", self.script)
        self.assertIn("hideModal('forwardingManagementView');", self.script)
        self.assertIn("window.__forwardingDeepLinkClosed = true;", self.script)
        self.assertIn("window.setTimeout(openForwardingFromDeepLink, 800);", self.script)
        self.assertNotIn("classList.add('forwarding-workspace-open')", self.script)
        self.assertNotIn("classList.remove('forwarding-workspace-open')", self.script)


if __name__ == "__main__":
    unittest.main()
