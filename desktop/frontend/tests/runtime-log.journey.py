"""Exercise the runtime log page against mixed-version and damaged IPC records."""
import functools
import http.server
import os
from pathlib import Path
import sys
import threading

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[3]
BRIDGE = r"""
window.calls = [];
window.__TAURI__ = {core: {invoke: async (command, args) => {
  calls.push(command);
  if (command === "runtime_log_viewer_bootstrap") return { snapshot: {
    runId: "test", latestSequence: 8, records: [
      {sequence: 1, message: "启动成功", timestamp: "2026-12-02 10:30:15",
       details: [{label: "操作编号", value: ""}], future: 123},
      "raw stderr: 文件丢失", null,
      {sequence: 8, message: "插件失败", severity: "error", scopes: ["plugins"],
       pluginId: "voice", pluginName: "语音", details: [{label: "请求编号", value: "req / 42"}]}
    ]}};
  if (command === "runtime_log_viewer_snapshot") return {runId:"test", latestSequence:8, records:[]};
}}};
"""


class Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


def run():
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(ROOT))) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel=os.environ.get("SAKURA_BROWSER_CHANNEL") or
                                                     ("msedge" if sys.platform == "win32" else None))
                page = browser.new_page(viewport={"width": 680, "height": 460})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.add_init_script(BRIDGE)
                page.goto(f"http://127.0.0.1:{server.server_port}/desktop/frontend/runtime-log/index.html")
                cards = page.locator(".log-record")
                expect(cards).to_have_count(3)
                expect(cards.first).to_contain_text("启动成功")
                expect(cards.first).to_contain_text("2026-12-02 10:30:15")
                expect(cards.first.locator("details")).to_have_count(0)
                expect(cards.nth(1)).to_contain_text("raw stderr: 文件丢失")
                page.get_by_role("tab", name="插件").click()
                page.get_by_label("只看问题").check()
                search = page.get_by_role("searchbox")
                search.fill("req / 42")
                expect(cards).to_have_count(1)
                expect(cards.first).to_contain_text("插件失败")
                search.fill("不存在")
                expect(cards).to_have_count(0)
                page.get_by_role("button", name="刷新").click()
                expect(search).to_have_value("不存在")
                page.get_by_role("button", name="打开日志目录").click()
                assert page.evaluate("calls.includes('open_runtime_log_directory')")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert not errors, errors
                browser.close()
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    run()
