# -*- coding: utf-8 -*-
"""回归测试：字幕解码不能再因为一个被截断的字节把整批任务打死。

背景（v1.31-fix-2）：
CrispASR 的字节级分词偶尔会在字符中间停下，生成的 .srt 最后 1~3 个字节是
不完整的 UTF-8 序列。旧实现 ``read_subtitle_text`` 在 UTF-8 失败后直接回退
GB18030，而日文省略号 U+2026（E2 80 A6）的尾字节 0x80 不是合法的 GB18030
尾字节，于是抛出未捕获异常，43 个文件的批处理中止在第 38 个。
"""
import tempfile
import unittest
from pathlib import Path

from input_utils import (
    decode_stream_line,
    decode_text,
    looks_double_encoded,
    read_subtitle_text,
    rewrite_as_utf8,
)


TRUNCATED_SRT = (
    '1\r\n00:00:02,970 --> 00:00:12,970\r\n'
    'んちゅ…こっち、えへへ…そろそろ私も入れたい。\r\n\r\n'
    '2\r\n00:00:13,690 --> 00:00:15,290\r\n'
    'びちゃびちゃビュービュー'
).encode('utf-8')


class SubtitleDecodingTests(unittest.TestCase):
    def test_truncated_tail_is_trimmed_instead_of_raising(self):
        broken = TRUNCATED_SRT + 'ー'.encode('utf-8')[:-1] + b'\r\n\r\n'
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'broken.srt'
            path.write_bytes(broken)
            text = read_subtitle_text(path)  # 不允许抛异常
        self.assertIn('んちゅ…こっち', text)
        self.assertIn('びちゃびちゃビュービュー', text)
        self.assertNotIn('\ufffd', text)
        # 只掉了半个字符，前面的正文一字不少
        self.assertNotIn('ビュービューー', text)

    def test_reports_how_many_lines_were_repaired(self):
        broken = TRUNCATED_SRT + 'ー'.encode('utf-8')[:-1]
        _text, encoding, repaired = decode_text(broken)
        self.assertEqual(encoding, 'utf-8')
        self.assertGreaterEqual(repaired, 1)

    def test_gb18030_subtitles_still_decode(self):
        legacy = '1\r\n00:00:01,000 --> 00:00:02,000\r\n你好，世界…\r\n\r\n'.encode('gb18030')
        text, encoding, _repaired = decode_text(legacy)
        self.assertEqual(encoding, 'gb18030')
        self.assertIn('你好，世界…', text)

    def test_valid_utf8_is_untouched(self):
        text, encoding, repaired = decode_text(TRUNCATED_SRT)
        self.assertEqual((encoding, repaired), ('utf-8', 0))
        self.assertEqual(text, TRUNCATED_SRT.decode('utf-8'))

    def test_double_encoded_line_is_restored(self):
        # UTF-8 的 "な" 被按 latin-1 解过一遍，再存成 UTF-8
        mojibake = 'ななな'.encode('utf-8').decode('latin-1').encode('utf-8')
        self.assertTrue(looks_double_encoded(mojibake.decode('utf-8')))
        self.assertEqual(decode_stream_line(mojibake), 'ななな')

    def test_normal_japanese_is_not_mistaken_for_mojibake(self):
        raw = 'こんにちは、いい天気ですね。'.encode('utf-8')
        self.assertFalse(looks_double_encoded(raw.decode('utf-8')))
        self.assertEqual(decode_stream_line(raw), 'こんにちは、いい天気ですね。')

    def test_stream_line_cut_mid_character_is_not_latin1(self):
        raw = 'ビュー'.encode('utf-8')[:-1]  # 少了最后一个字节
        decoded = decode_stream_line(raw)
        self.assertEqual(decoded, 'ビュ')
        self.assertNotIn('ã', decoded)

    def test_stream_line_keeps_gbk_output(self):
        self.assertEqual(decode_stream_line('中文'.encode('gbk')), '中文')

    def test_rewrite_as_utf8_repairs_file_in_place(self):
        broken = TRUNCATED_SRT + 'ー'.encode('utf-8')[:-1] + b'\r\n\r\n'
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'broken.srt'
            path.write_bytes(broken)
            self.assertTrue(rewrite_as_utf8(path))
            path.read_bytes().decode('utf-8')  # 不再抛异常
            self.assertFalse(rewrite_as_utf8(path))  # 第二次无需修改


class LocalModelPlanTests(unittest.TestCase):
    def test_catalog_entries_are_complete(self):
        import app

        for key, entry in app.MODEL_CATALOG.items():
            self.assertTrue(entry['file'].endswith('.gguf'), key)
            self.assertTrue(entry['repo'].count('/') == 1, key)
            self.assertGreater(entry['bytes'], 512 * 1024, key)
            self.assertIn(key, app.MODEL_LABELS, key)

    def test_small_cards_are_told_to_supply_models(self):
        import app

        self.assertIsNone(app.recommend_local_models(8 * 1024))
        self.assertIsNone(app.recommend_local_models(10 * 1024))
        self.assertIsNone(app.recommend_local_models(0))

    def test_mid_card_falls_back_to_iq4xs(self):
        import app

        plan = app.recommend_local_models(12 * 1024)
        self.assertEqual(plan['translation'], 'sakura-iq4xs')
        self.assertEqual(plan['asr'], 'asr-haas-f16')
        self.assertEqual(plan['aligner'], 'aligner-q4')

    def test_16gb_card_gets_the_q6k_set(self):
        import app

        plan = app.recommend_local_models(16376)
        self.assertEqual(plan['translation'], 'sakura-q6k')
        self.assertEqual(plan['asr'], 'asr-haas-f16')
        self.assertEqual(plan['aligner'], 'aligner-f16')

    def test_haas_model_has_domestic_download_url(self):
        import app

        entry = app.MODEL_CATALOG['asr-haas-f16']
        self.assertEqual(entry['file'], 'haas-ja-v1.0-f16.gguf')
        self.assertTrue(entry['download_url'].startswith('https://hf-mirror.com/'))
        self.assertTrue(entry['download_url'].endswith(entry['file']))
        self.assertGreater(app.MODEL_LABELS['asr-haas-f16'][1], 0)

    def test_plan_only_returns_downloadable_keys(self):
        import app

        for vram in (12288, 16376, 24576, 49152):
            for key in app.recommend_local_models(vram).values():
                self.assertIn(key, app.MODEL_CATALOG)


class ProgressStateTests(unittest.TestCase):
    def test_every_state_has_a_colour_and_a_label(self):
        import app

        for state in app.TASK_STATE_COLORS:
            self.assertTrue(app.TASK_STATE_COLORS[state].startswith('#'))
            text = app._task_state_text(state)
            self.assertTrue(text)
            self.assertFalse(text.startswith('task_state_'), msg=f'{state} 缺少 i18n 文案')

    def test_progress_events_survive_drain_all(self):
        """stop() 里的 drain_all() 会把日志队列清空，但不能连进度事件一起吞掉。

        否则点了取消，界面还停在「翻译中」，进度条和标题都不动。
        """
        import json
        import os
        import tempfile

        import app

        with tempfile.TemporaryDirectory() as temp:
            queue = app.UIMessageQueue(os.path.join(temp, 'log.log'))
            queue.put('detail', 'some noisy log line')
            queue.put_progress(ev='cancelled')
            queue.drain_all(timeout=0.3)  # 模拟 stop() 清空日志队列
            events = [payload.get('ev') for payload in queue.drain_progress()]
        self.assertIn('cancelled', events)

    def test_elapsed_formatting(self):
        import app

        self.assertEqual(app._format_elapsed(0), '0秒')
        self.assertEqual(app._format_elapsed(38), '38秒')
        self.assertEqual(app._format_elapsed(134), '2分14秒')
        self.assertEqual(app._format_elapsed(3725), '1小时02分')

    def test_batch_elapsed_labels_exist_in_all_languages(self):
        import i18n

        for lang in ('zh', 'en', 'ja'):
            table = i18n.TRANSLATIONS[lang]
            for key in ('progress_elapsed', 'progress_total_elapsed'):
                self.assertIn(key, table, msg=f'{lang} missing {key}')
                self.assertIn('{time}', table[key], msg=f'{lang} {key} needs time placeholder')
        self.assertEqual(
            i18n.TRANSLATIONS['zh']['progress_elapsed'].format(time='1分05秒'),
            '已用时：1分05秒',
        )
        self.assertEqual(
            i18n.TRANSLATIONS['zh']['progress_total_elapsed'].format(time='1分05秒'),
            '总用时：1分05秒',
        )

    def test_final_states_are_marked_complete(self):
        import app

        self.assertEqual(set(app.FINAL_TASK_STATES), {'done', 'failed', 'skipped', 'cancelled'})

    def test_stage_ranges_are_monotonic_and_cover_the_bar(self):
        import app

        # 阶段不能重叠、不能留空，否则任务进度会回退或跳过一段
        ordered = ('prepare', 'extract', 'asr', 'queued', 'loading', 'translate', 'synth')
        previous_high = None
        for stage in ordered:
            low, high = app.TASK_STAGE_RANGES[stage]
            self.assertLessEqual(low, high, msg=stage)
            if previous_high is not None:
                self.assertGreaterEqual(low, previous_high, msg=f'{stage} 与上一阶段重叠')
            previous_high = high
        self.assertEqual(app._stage_percent('asr', 0), app.TASK_STAGE_RANGES['asr'][0])
        self.assertEqual(app._stage_percent('translate', 1), 95.0)
        self.assertEqual(app._stage_percent('synth', 1), 100.0)

    def test_asr_progress_line_is_parsed(self):
        import app

        match = app._ASR_PROGRESS_RE.search('crispasr: progress =  42% (10/24 slices)')
        self.assertIsNotNone(match)
        self.assertEqual(int(match.group(1)), 42)
        self.assertIsNone(app._ASR_PROGRESS_RE.search('crispasr: transcribed 1478.9s audio'))

    def test_stream_reader_consumes_progress_lines(self):
        import io
        from types import SimpleNamespace

        import app

        payload = (
            b'crispasr: progress =  42% (10/24 slices)\n'
            b'crispasr: transcribed 1478.9s audio\n'
        )
        proc = SimpleNamespace(stdout=io.BytesIO(payload))
        seen = []

        class Queue:
            def put(self, target, text):
                seen.append((target, text))

        consumed = []
        app._stream_proc_to_queue(
            proc, Queue(), 'crispasr',
            lambda line: consumed.append(line) or bool(app._ASR_PROGRESS_RE.search(line)),
        )
        # 进度行被吃掉（不刷日志），普通行照常入队
        self.assertEqual(len(consumed), 2)
        self.assertEqual([text for _t, text in seen], ['[crispasr] crispasr: transcribed 1478.9s audio'])


if __name__ == '__main__':
    unittest.main()
