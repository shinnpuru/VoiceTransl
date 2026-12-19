import json
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path

_ORIGINAL_STDOUT = sys.stdout
_ORIGINAL_STDERR = sys.stderr
from app import _build_crispasr_command  # noqa: E402
sys.stdout = _ORIGINAL_STDOUT
sys.stderr = _ORIGINAL_STDERR

from haas_compat import (  # noqa: E402
    convert_upstream_haas_to_crispasr,
    ensure_crispasr_compatible_model,
    is_upstream_haas_v15,
    read_gguf_metadata,
)

ROOT = Path(__file__).resolve().parents[1]
PARAM = "$crispasr_executable --backend $backend --model $model_file --aligner-model $aligner_file --output-srt --output-file $output_file --file $input_file"


def _s(text):
    raw = text.encode("utf-8")
    return struct.pack("<Q", len(raw)) + raw


def _kv_str(key, value):
    return _s(key) + struct.pack("<I", 8) + _s(value)


def _kv_u32(key, value):
    return _s(key) + struct.pack("<II", 4, value)


def _kv_bool(key, value):
    return _s(key) + struct.pack("<I?", 7, bool(value))


def _kv_arr_i32(key, values):
    return (
        _s(key)
        + struct.pack("<IIQ", 9, 5, len(values))
        + struct.pack(f"<{len(values)}i", *values)
    )


def _kv_arr_str(key, values):
    out = _s(key) + struct.pack("<IIQ", 9, 8, len(values))
    for value in values:
        out += _s(value)
    return out


# 极小号的「上游 haas-gguf v1.5 布局」样例模型：d_model=4, 1 层, pred_hidden=4
_TINY_TENSORS = [
    ("preprocessor.featurizer.window", (16,), 0),
    ("preprocessor.featurizer.fb", (1, 4), 0),
    ("encoder.pre_encode.conv.0.weight", (3, 1, 1, 2), 1),
    ("encoder.pre_encode.conv.0.bias", (2,), 0),
    ("encoder.pre_encode.out.weight", (4, 4), 1),
    ("encoder.pre_encode.out.bias", (4,), 0),
    ("encoder.layers.0.norm_feed_forward1.weight", (4,), 0),
    ("encoder.layers.0.norm_feed_forward1.bias", (4,), 0),
    ("encoder.layers.0.feed_forward1.linear1.weight", (4, 8), 1),
    ("encoder.layers.0.feed_forward1.linear2.weight", (8, 4), 1),
    ("encoder.layers.0.norm_conv.weight", (4,), 0),
    ("encoder.layers.0.norm_conv.bias", (4,), 0),
    ("encoder.layers.0.conv.pointwise_conv1.weight", (4, 8), 1),
    ("encoder.layers.0.conv.pointwise_conv2.weight", (4, 4), 1),
    ("encoder.layers.0.conv.depthwise_conv.weight", (3, 1, 4), 0),
    ("encoder.layers.0.conv.depthwise_conv.bias", (4,), 0),
    ("encoder.layers.0.norm_self_att.weight", (4,), 0),
    ("encoder.layers.0.norm_self_att.bias", (4,), 0),
    ("encoder.layers.0.self_attn.pos_bias_u", (2, 2), 0),
    ("encoder.layers.0.self_attn.pos_bias_v", (2, 2), 0),
    ("encoder.layers.0.self_attn.linear_q.weight", (4, 4), 1),
    ("encoder.layers.0.self_attn.linear_k.weight", (4, 4), 1),
    ("encoder.layers.0.self_attn.linear_v.weight", (4, 4), 1),
    ("encoder.layers.0.self_attn.linear_out.weight", (4, 4), 1),
    ("encoder.layers.0.self_attn.linear_pos.weight", (4, 4), 1),
    ("encoder.layers.0.norm_feed_forward2.weight", (4,), 0),
    ("encoder.layers.0.norm_feed_forward2.bias", (4,), 0),
    ("encoder.layers.0.feed_forward2.linear1.weight", (4, 8), 1),
    ("encoder.layers.0.feed_forward2.linear2.weight", (8, 4), 1),
    ("encoder.layers.0.norm_out.weight", (4,), 0),
    ("encoder.layers.0.norm_out.bias", (4,), 0),
    ("decoder.prediction.embed.weight", (4, 9), 1),
    ("decoder.prediction.dec_rnn.norms.0.weight", (4,), 0),
    ("decoder.prediction.dec_rnn.norms.0.bias", (4,), 0),
    ("decoder.prediction.dec_rnn.final_norm.weight", (4,), 0),
    ("decoder.prediction.dec_rnn.final_norm.bias", (4,), 0),
    ("decoder.prediction.dec_rnn.layers.0.A_log", (2,), 0),
    ("decoder.prediction.dec_rnn.layers.0.dt_bias", (4,), 0),
    ("decoder.prediction.dec_rnn.layers.0.q_proj.weight", (4, 4), 1),
    ("decoder.prediction.dec_rnn.layers.0.k_proj.weight", (4, 4), 1),
    ("decoder.prediction.dec_rnn.layers.0.v_proj.weight", (4, 4), 1),
    ("decoder.prediction.dec_rnn.layers.0.o_proj.weight", (4, 4), 1),
    ("decoder.prediction.dec_rnn.layers.0.q_conv1d.weight", (3, 1, 4), 1),
    ("decoder.prediction.dec_rnn.layers.0.k_conv1d.weight", (3, 1, 4), 1),
    ("decoder.prediction.dec_rnn.layers.0.v_conv1d.weight", (3, 1, 4), 1),
    ("decoder.prediction.dec_rnn.layers.0.f_proj.0.weight", (4, 2), 1),
    ("decoder.prediction.dec_rnn.layers.0.f_proj.1.weight", (2, 4), 1),
    ("decoder.prediction.dec_rnn.layers.0.b_proj.weight", (4, 2), 1),
    ("decoder.prediction.dec_rnn.layers.0.g_proj.0.weight", (4, 2), 1),
    ("decoder.prediction.dec_rnn.layers.0.g_proj.1.weight", (2, 4), 1),
    ("decoder.prediction.dec_rnn.layers.0.g_proj.1.bias", (2,), 0),
    ("decoder.prediction.dec_rnn.layers.0.o_norm.weight", (2,), 0),
    ("joint.enc.weight", (4, 4), 1),
    ("joint.enc.bias", (4,), 0),
    ("joint.pred.weight", (4, 4), 1),
    ("joint.pred.bias", (4,), 0),
    ("joint.joint_net.2.weight", (4, 14), 1),
    ("joint.joint_net.2.bias", (14,), 0),
    ("mode_tags.prednet_term", (4, 1), 0),
    ("speaker_modulation.proj.0.weight", (2, 8), 0),
    ("speaker_modulation.proj.0.bias", (8,), 0),
]


def _tensor_bytes(name, dims, ggml_type):
    count = 1
    for d in dims:
        count *= d
    size = count * (4 if ggml_type == 0 else 2)
    seed = (sum(name.encode()) * 131) & 0xFF
    return bytes((seed + i * 7) & 0xFF for i in range(size))


def _write_tiny_upstream_gguf(path):
    """按上游 haas-gguf v1.5 布局写一个极小 GGUF，返回 {name: 原始字节}。"""
    alignment = 32
    kvs = [
        _kv_str("general.architecture", "haas"),
        _kv_str("general.name", "haas-ja-v1.5-tiny"),
        _kv_str("haas.weight_type", "f16"),
        _kv_u32("haas.sample_rate", 16000),
        _kv_u32("haas.vocab_size", 8),
        _kv_u32("haas.blank_id", 8),
        _kv_u32("haas.preprocessor.n_mels", 4),
        _kv_u32("haas.preprocessor.n_fft", 32),
        _kv_u32("haas.preprocessor.win_length", 400),
        _kv_u32("haas.preprocessor.hop_length", 160),
        _kv_u32("haas.encoder.d_model", 4),
        _kv_u32("haas.encoder.n_layers", 1),
        _kv_u32("haas.encoder.n_heads", 2),
        _kv_u32("haas.encoder.ff_expansion_factor", 2),
        _kv_u32("haas.encoder.subsampling_factor", 8),
        _kv_u32("haas.encoder.subsampling_conv_channels", 2),
        _kv_u32("haas.encoder.conv_kernel_size", 3),
        _kv_bool("haas.encoder.xscaling", True),
        _kv_u32("haas.prednet.pred_hidden", 4),
        _kv_u32("haas.prednet.pred_rnn_layers", 1),
        _kv_u32("haas.prednet.kda_num_heads", 2),
        _kv_u32("haas.prednet.kda_head_dim", 2),
        _kv_u32("haas.prednet.kda_conv_size", 3),
        _kv_bool("haas.prednet.kda_final_norm", True),
        _kv_u32("haas.joint.joint_hidden", 4),
        _kv_arr_i32("haas.decoding.durations", [0, 1, 2, 3, 4]),
        _kv_arr_str("tokenizer.ggml.tokens", ["<unk>"] * 9),
        _kv_str("haas.tokenizer.model_type", "bpe"),
    ]
    blobs = {}
    offset = 0
    infos = []
    for name, dims, ggml_type in _TINY_TENSORS:
        data = _tensor_bytes(name, dims, ggml_type)
        blobs[name] = data
        offset = (offset + alignment - 1) // alignment * alignment
        infos.append((name, dims, ggml_type, offset))
        offset += len(data)

    header = bytearray(b"GGUF" + struct.pack("<IQQ", 3, len(infos), len(kvs)))
    header += b"".join(kvs)
    for name, dims, ggml_type, off in infos:
        header += _s(name) + struct.pack("<I", len(dims))
        header += struct.pack(f"<{len(dims)}Q", *dims)
        header += struct.pack("<IQ", ggml_type, off)
    header += b"\x00" * ((alignment - len(header) % alignment) % alignment)

    body = bytearray()
    for name, dims, ggml_type, off in infos:
        if len(body) < off:
            body += b"\x00" * (off - len(body))
        body += blobs[name]
    Path(path).write_bytes(bytes(header) + bytes(body))

    raw = Path(path).read_bytes()
    header_end = len(header)
    parsed = {}
    for name, dims, ggml_type, off in infos:
        parsed[name] = raw[header_end + off: header_end + off + len(blobs[name])]
    return parsed


def _read_gguf_tensors(path):
    """独立的最小 GGUF 解析：返回 ({name: (dims, type, bytes)}, {key: (type, value)})。"""
    raw = Path(path).read_bytes()
    pos = 4

    def u32():
        nonlocal pos
        val = struct.unpack_from("<I", raw, pos)[0]
        pos += 4
        return val

    def u64():
        nonlocal pos
        val = struct.unpack_from("<Q", raw, pos)[0]
        pos += 8
        return val

    def string():
        nonlocal pos
        n = u64()
        val = raw[pos:pos + n].decode("utf-8")
        pos += n
        return val

    def value(vtype):
        nonlocal pos
        if vtype == 8:
            return string()
        if vtype == 9:
            et = u32()
            n = u64()
            if et == 8:
                return [string() for _ in range(n)]
            sizes = {4: 4, 5: 4, 6: 4}
            vals = list(struct.unpack_from(f"<{n}{'i' if et == 5 else 'I'}", raw, pos))
            pos += sizes[et] * n
            return vals
        sizes = {4: 4, 5: 4, 6: 4, 7: 1}
        fmt = {4: "I", 5: "i", 6: "f", 7: "?"}[vtype]
        val = struct.unpack_from("<" + fmt, raw, pos)[0]
        pos += sizes[vtype]
        return val

    version = u32()
    n_tensors, n_kv = u64(), u64()
    kvs = {}
    for _ in range(n_kv):
        key = string()
        vtype = u32()
        kvs[key] = (vtype, value(vtype))
    infos = []
    for _ in range(n_tensors):
        name = string()
        nd = u32()
        dims = tuple(struct.unpack_from(f"<{nd}Q", raw, pos))
        pos += 8 * nd
        ggml_type = u32()
        off = u64()
        infos.append((name, dims, ggml_type, off))
    data_start = (pos + 31) // 32 * 32
    tensors = {}
    for name, dims, ggml_type, off in infos:
        count = 1
        for d in dims:
            count *= d
        size = count * (4 if ggml_type == 0 else 2)
        tensors[name] = (dims, ggml_type, raw[data_start + off: data_start + off + size])
    return tensors, kvs, version


class HaasCompatConversionTest(unittest.TestCase):
    def test_convert_tiny_upstream_layout(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            src = Path(temp_dir) / "haas-ja-v1.5-f16.gguf"
            dst = Path(temp_dir) / "out.crispasr.gguf"
            _write_tiny_upstream_gguf(src)
            self.assertTrue(is_upstream_haas_v15(src))

            convert_upstream_haas_to_crispasr(src, dst)
            self.assertTrue(dst.is_file())
            self.assertFalse(is_upstream_haas_v15(dst))

            meta = read_gguf_metadata(dst)
            self.assertEqual(meta["general.architecture"], "haas")
            self.assertEqual(meta["parakeet.d_model"], 4)
            self.assertEqual(meta["parakeet.n_layers"], 1)
            self.assertEqual(meta["parakeet.n_heads"], 2)
            self.assertEqual(meta["parakeet.head_dim"], 2)
            self.assertEqual(meta["parakeet.ff_dim"], 8)
            self.assertEqual(meta["parakeet.conv_kernel"], 3)
            self.assertTrue(meta["parakeet.xscaling"])
            self.assertEqual(meta["parakeet.vocab_size"], 8)
            self.assertEqual(meta["parakeet.blank_id"], 8)
            self.assertEqual(meta["parakeet.n_tdt_durations"], 5)
            self.assertEqual(meta["parakeet.tdt_durations"][1], [0, 1, 2, 3, 4])
            self.assertEqual(meta["parakeet.frame_dur_cs"], 8)  # 160*8/16000 = 80ms = 8cs
            self.assertEqual(meta["haas.kda_num_heads"], 2)
            self.assertEqual(meta["haas.kda_head_dim"], 2)
            self.assertEqual(meta["haas.kda_conv_size"], 3)
            self.assertTrue(meta["haas.kda_final_norm"])
            self.assertNotIn("haas.encoder.d_model", meta)
            self.assertNotIn("haas.tokenizer.model_type", meta)
            self.assertNotIn("haas.preprocessor.n_mels", meta)

            src_tensors, _kvs, _ver = _read_gguf_tensors(src)
            tensors, _kvs2, version = _read_gguf_tensors(dst)
            self.assertEqual(version, 3)
            # header 里必须有真正的 decoder.embed.weight 供 parakeet 识别
            self.assertIn("decoder.embed.weight", tensors)
            # 丢弃上游专属张量
            for dropped in ("mode_tags.prednet_term", "speaker_modulation.proj.0.weight",
                            "speaker_modulation.proj.0.bias", "joint.joint_net.2.weight"):
                self.assertNotIn(dropped, tensors)

            # 改名 + 形状规则
            self.assertEqual(tensors["preprocessor.window"][0], (16,))
            self.assertEqual(tensors["encoder.pre.conv.0.weight"][0], (3, 1, 1, 2))
            self.assertEqual(tensors["encoder.layers.0.norm_ff1.weight"][0], (4,))
            self.assertEqual(tensors["encoder.layers.0.ff1.linear1.weight"][0], (4, 8))
            self.assertEqual(tensors["encoder.layers.0.norm_attn.weight"][0], (4,))
            self.assertEqual(tensors["encoder.layers.0.attn.pos_bias_u"][0], (2, 2))
            self.assertEqual(tensors["encoder.layers.0.conv.pw1.weight"][0], (1, 4, 8))
            self.assertEqual(tensors["encoder.layers.0.conv.pw2.weight"][0], (1, 4, 4))
            self.assertEqual(tensors["encoder.layers.0.conv.dw.weight"][0], (3, 1, 4))
            self.assertEqual(tensors["encoder.layers.0.conv.dw.bias"][0], (4,))
            self.assertEqual(tensors["decoder.kda.norm.0.weight"][0], (4,))
            self.assertEqual(tensors["decoder.kda.final_norm.weight"][0], (4,))
            self.assertEqual(tensors["decoder.kda.0.a_log"][0], (2,))
            self.assertEqual(tensors["decoder.kda.0.q_conv.weight"][0], (3, 4))
            self.assertEqual(tensors["decoder.kda.0.v_conv.weight"][0], (3, 4))
            self.assertEqual(tensors["decoder.kda.0.g_proj.1.bias"][0], (2,))
            self.assertEqual(tensors["joint.out.weight"][0], (4, 14))
            self.assertEqual(tensors["joint.out.bias"][0], (14,))

            # 张量字节内容不变（改名/补 singleton 都不动字节顺序）
            pairs = [
                ("decoder.prediction.embed.weight", "decoder.embed.weight"),
                ("encoder.layers.0.conv.pointwise_conv1.weight",
                 "encoder.layers.0.conv.pw1.weight"),
                ("encoder.layers.0.conv.depthwise_conv.weight",
                 "encoder.layers.0.conv.dw.weight"),
                ("decoder.prediction.dec_rnn.layers.0.q_conv1d.weight",
                 "decoder.kda.0.q_conv.weight"),
                ("joint.joint_net.2.weight", "joint.out.weight"),
            ]
            for old, new in pairs:
                self.assertEqual(tensors[new][2], src_tensors[old][2], new)

            # 恒等 BN：weight=sqrt(1+1e-5)，var=1，bias/mean=0
            bn_w = struct.unpack("<4f", tensors["encoder.layers.0.conv.bn.weight"][2])
            bn_b = tensors["encoder.layers.0.conv.bn.bias"][2]
            bn_m = tensors["encoder.layers.0.conv.bn.running_mean"][2]
            bn_v = struct.unpack("<4f", tensors["encoder.layers.0.conv.bn.running_var"][2])
            self.assertAlmostEqual(bn_w[0], (1.0 + 1e-5) ** 0.5, places=6)
            self.assertEqual(bn_b, b"\x00" * 16)
            self.assertEqual(bn_m, b"\x00" * 16)
            self.assertEqual(bn_v, (1.0,) * 4)

    def test_ensure_converts_once_and_reuses_cache(self):
        old_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as temp_dir:
            try:
                os.chdir(temp_dir)
                src = Path(temp_dir) / "haas-ja-v1.5-f16.gguf"
                _write_tiny_upstream_gguf(src)
                first = ensure_crispasr_compatible_model(src)
                self.assertEqual(first.parent, (Path(temp_dir) / "project" / "cache" / "crispasr_models").resolve())
                self.assertEqual(first.name, "haas-ja-v1.5-f16.crispasr.gguf")
                self.assertTrue(first.is_file())
                mtime = first.stat().st_mtime_ns
                second = ensure_crispasr_compatible_model(src)
                self.assertEqual(second, first)
                self.assertEqual(second.stat().st_mtime_ns, mtime)

                # CrispASR 布局/非 haas 文件原样返回
                v10 = Path(temp_dir) / "haas-ja-v1.0-f16.gguf"
                v10.write_bytes(first.read_bytes())
                self.assertEqual(ensure_crispasr_compatible_model(v10), v10)
                self.assertFalse(is_upstream_haas_v15(v10))
                missing = Path(temp_dir) / "missing.gguf"
                self.assertEqual(ensure_crispasr_compatible_model(missing), missing)
            finally:
                os.chdir(old_cwd)

    def test_build_command_uses_converted_v15_model(self):
        old_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as temp_dir:
            try:
                os.chdir(temp_dir)
                fake_dir = Path(temp_dir) / "crispasr"
                fake_dir.mkdir()
                (fake_dir / ("crispasr.exe" if os.name == "nt" else "crispasr")).write_bytes(b"stub")
                aligner = fake_dir / "qwen3-forced-aligner-0.6b-f16.gguf"
                aligner.write_bytes(b"stub")
                _write_tiny_upstream_gguf(fake_dir / "haas-ja-v1.5-f16.gguf")
                command = _build_crispasr_command(
                    Path(temp_dir) / "input.wav",
                    Path(temp_dir) / "transcript",
                    "haas-ja-v1.5-f16.gguf",
                    "ja",
                    PARAM,
                    aligner_file="qwen3-forced-aligner-0.6b-f16.gguf",
                )
                self.assertEqual(command[command.index("--backend") + 1], "haas")
                model_arg = command[command.index("--model") + 1]
                self.assertTrue(model_arg.endswith("haas-ja-v1.5-f16.crispasr.gguf"), model_arg)
                self.assertTrue(Path(model_arg).is_file())
            finally:
                os.chdir(old_cwd)


if __name__ == "__main__":
    unittest.main()
