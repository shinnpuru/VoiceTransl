import os
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

_ORIGINAL_STDOUT = sys.stdout
_ORIGINAL_STDERR = sys.stderr
import app  # noqa: E402
sys.stdout = _ORIGINAL_STDOUT
sys.stderr = _ORIGINAL_STDERR

import i18n  # noqa: E402
from PyQt5.QtWidgets import QApplication  # noqa: E402


class SubProgressElapsedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qapp = QApplication.instance() or QApplication([])
        i18n.set_language("zh")

    def test_sub_progress_bars_show_elapsed_and_total_time(self):
        clock = {"t": 1000.0}
        original_time = app.time
        app.time = lambda: clock["t"]
        board = app.TaskProgressBoard()
        try:
            board.reset(2)

            # 运行中的子进度条：每秒刷新「已用时：X」
            board.start_task("a", "a.mp4", state="prepare")
            row_a = board._rows["a"]
            self.assertEqual(row_a.duration_label.text(), "已用时：0秒")
            clock["t"] += 65
            board._refresh_elapsed()
            self.assertEqual(row_a.duration_label.text(), "已用时：1分05秒")

            # 正常完成：冻结为「总用时：X」
            board.set_state("a", "done", 100)
            self.assertEqual(row_a.duration_label.text(), "总用时：1分05秒")
            clock["t"] += 50
            board._refresh_elapsed()
            self.assertEqual(row_a.duration_label.text(), "总用时：1分05秒")

            # 第二个任务：失败/取消按「已用时：X」冻结，不再随后续时间变化
            board.start_task("b", "b.mp4", state="prepare")
            row_b = board._rows["b"]
            clock["t"] += 30
            board._refresh_elapsed()
            self.assertEqual(row_b.duration_label.text(), "已用时：30秒")
            board.set_state("b", "cancelled")
            self.assertEqual(row_b.duration_label.text(), "已用时：30秒")
            clock["t"] += 40
            board._refresh_elapsed()
            self.assertEqual(row_b.duration_label.text(), "已用时：30秒")

            # 跳过（正常收尾）按「总用时：X」
            board.reset(1)
            board.start_task("c", "c.mp4", state="prepare")
            clock["t"] += 5
            board.set_state("c", "skipped")
            self.assertEqual(board._rows["c"].duration_label.text(), "总用时：5秒")
        finally:
            board._elapsed_timer.stop()
            app.time = original_time
            board.setParent(None)
            board.deleteLater()


if __name__ == "__main__":
    unittest.main()
