import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

_ORIGINAL_STDOUT = sys.stdout
_ORIGINAL_STDERR = sys.stderr
import app  # noqa: E402
sys.stdout = _ORIGINAL_STDOUT
sys.stderr = _ORIGINAL_STDERR

import i18n  # noqa: E402


class SingleInstanceTest(unittest.TestCase):
    def test_multi_instance_disabled_by_default(self):
        old_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as temp_dir:
            try:
                os.chdir(temp_dir)
                self.assertFalse(app._multi_instance_allowed())

                Path("gui_settings.yaml").write_text(
                    "allow_multi_instance: false\n", encoding="utf-8")
                self.assertFalse(app._multi_instance_allowed())

                # 只认真正的布尔 true，避免字符串 "false" 之类被误判成真
                Path("gui_settings.yaml").write_text(
                    "allow_multi_instance: 'true'\n", encoding="utf-8")
                self.assertFalse(app._multi_instance_allowed())

                Path("gui_settings.yaml").write_text(
                    "allow_multi_instance: true\n", encoding="utf-8")
                self.assertTrue(app._multi_instance_allowed())

                Path("gui_settings.yaml").write_text(
                    "ui_language: ja\n", encoding="utf-8")
                self.assertEqual(app._read_gui_setting("ui_language"), "ja")
                self.assertIsNone(app._read_gui_setting("missing"))
            finally:
                os.chdir(old_cwd)

    def test_mutex_name_is_per_directory(self):
        name_a = app._single_instance_mutex_name(r"C:\vt\a")
        name_b = app._single_instance_mutex_name(r"C:\vt\b")
        self.assertEqual(name_a, app._single_instance_mutex_name(r"C:\vt\a"))
        self.assertNotEqual(name_a, name_b)
        self.assertTrue(name_a.startswith("Local\\VoiceTransl_SingleInstance_"))

    @unittest.skipUnless(os.name == "nt", "Windows named mutex only")
    def test_second_instance_is_blocked_until_handle_released(self):
        name = f"Local\\VoiceTransl_Test_{uuid.uuid4().hex}"
        first = app._try_acquire_single_instance(name)
        self.assertNotIn(first, (None, True))
        try:
            self.assertIsNone(app._try_acquire_single_instance(name))
        finally:
            app._close_single_instance_handle(first)
        again = app._try_acquire_single_instance(name)
        self.assertNotIn(again, (None, True))
        app._close_single_instance_handle(again)

    def test_multi_instance_i18n_keys_exist_in_all_languages(self):
        keys = (
            "io_allow_multi_instance_checkbox",
            "io_allow_multi_instance_tip",
            "single_instance_title",
            "single_instance_message",
        )
        for lang in ("zh", "en", "ja"):
            table = i18n.TRANSLATIONS[lang]
            for key in keys:
                self.assertIn(key, table, msg=f"{lang} missing {key}")
                self.assertTrue(table[key].strip(), msg=f"{lang} empty {key}")


if __name__ == "__main__":
    unittest.main()
