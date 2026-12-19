"""Haas-ja-v1.5 GGUF 兼容层：把上游 haas-gguf 布局转换成 CrispASR parakeet 运行时能读的布局。

背景
----
Haas-ja-v1.5 官方 GGUF（third-intelligence/Haas-ja-v1.5-GGUF）是给 haas-gguf 这个独立
C++17 运行时准备的，张量沿用 NeMo 命名（``encoder.layers.N.self_attn.linear_q.weight`` 等），
超参数在 ``haas.*`` 下，且 Conformer 卷积模块的 BatchNorm 已折叠进 depthwise 卷积。

CrispASR 0.8.60 的 parakeet 运行时（``--backend haas``）只认 Haas-ja-v1.0 的布局：
``parakeet.*`` 超参数、``decoder.embed.weight`` / ``decoder.kda.*`` / ``joint.out.*`` /
``encoder.layers.N.attn.q.weight`` 等张量名，并要求每层保留 ``conv.bn.*`` 由加载时折叠。
直接喂 v1.5 会在 ``core_parakeet_gguf::has_predictor`` 处失败：

    parakeet: unsupported GGUF architecture/layout ... no supported transducer predictor ...

两层模型的权重集合与形状一一对应（24 层 FastConformer + 2 层 KDA predictor + TDT joint，
d_model=1024 / pred_hidden=640 / joint_hidden=640 / vocab=3072 / blank=3072 / durations 5 个），
所以可以在不改二进制的前提下做一次「布局翻译」：

* 张量改名 + 少量维度补/去 singleton（pointwise 卷积 (1024,2048) -> (1,1024,2048)，
  KDA q/k/v_conv1d (4,1,320) -> (4,320)），**字节顺序不变**；
* 写回 v1.0 的 ``parakeet.*`` 元数据与 ``haas.kda_*`` 键；
* 每层补 4 个恒等 BatchNorm 张量（weight=sqrt(1+1e-5)、bias=0、running_mean=0、
  running_var=1），让加载时的 BN 折叠把 depthwise 权重乘回 1；
* 丢弃 v1.5 新增、v1.0 运行时用不到的张量：``mode_tags.prednet_term``（intended 模式标签）
  与 ``speaker_modulation.proj.0.*``（focus 模式的 FiLM 投影）。不提供说话人向量时
  上游运行时同样不启用 FiLM，默认 ``verbatim`` 模式的 mode 向量为零，行为一致。

仅支持 ``general.architecture == 'haas'`` 且带 ``haas.encoder.*`` 键的上游布局；
已经是 CrispASR 布局（或 v1.0 模型）原样返回。
"""

from __future__ import annotations

import json
import os
import struct
from pathlib import Path

GGUF_MAGIC = b'GGUF'
GGUF_VERSION = 3

# ggml 张量类型
F32, F16 = 0, 1
# ggml 量化类型：(block 元素数, block 字节数)
_QUANT_BLOCKS = {
    2: (32, 18),    # Q4_0
    3: (32, 20),    # Q4_1
    6: (32, 22),    # Q5_0
    7: (32, 24),    # Q5_1
    8: (32, 34),    # Q8_0
    9: (32, 36),    # Q8_1
    10: (256, 84),  # Q2_K
    11: (256, 110), # Q3_K
    12: (256, 144), # Q4_K
    13: (256, 176), # Q5_K
    14: (256, 210), # Q6_K
}

# GGUF KV 值类型
_KV_SIZES = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
_KV_FMT = {0: 'B', 1: 'b', 2: 'H', 3: 'h', 4: 'I', 5: 'i', 6: 'f', 7: '?', 10: 'Q', 11: 'q', 12: 'd'}

_UINT32, _INT32, _BOOL, _STRING, _ARRAY = 4, 5, 7, 8, 9

# BN 折叠由 CrispASR 在加载时完成：s = bn.weight / sqrt(bn.running_var + 1e-5)
# 取 running_var=1、weight=sqrt(1+1e-5) 使 s == 1，depthwise 权重保持原值。
_BN_EPS = 1e-5
_BN_WEIGHT_F32 = struct.pack('<f', (1.0 + _BN_EPS) ** 0.5)
_BN_ONE_F32 = struct.pack('<f', 1.0)


def _align_up(value: int, alignment: int) -> int:
    return (value + alignment - 1) // alignment * alignment


class _Reader:
    def __init__(self, fh):
        self.fh = fh

    def read(self, n: int) -> bytes:
        data = self.fh.read(n)
        if len(data) != n:
            raise EOFError('unexpected end of GGUF file')
        return data

    def u32(self) -> int:
        return struct.unpack('<I', self.read(4))[0]

    def u64(self) -> int:
        return struct.unpack('<Q', self.read(8))[0]

    def string(self) -> str:
        raw = self.read(self.u64())
        return raw.decode('utf-8', errors='replace')


def _read_kv_value(reader: _Reader, vtype: int):
    if vtype == _STRING:
        return reader.string()
    if vtype == _ARRAY:
        elem_type = reader.u32()
        count = reader.u64()
        if elem_type == _STRING:
            return (elem_type, [reader.string() for _ in range(count)])
        if elem_type not in _KV_FMT:
            raise ValueError(f'unsupported GGUF array element type {elem_type}')
        fmt = _KV_FMT[elem_type]
        size = _KV_SIZES[elem_type]
        return (elem_type, list(struct.unpack(f'<{count}{fmt}', reader.read(size * count))))
    if vtype not in _KV_FMT:
        raise ValueError(f'unsupported GGUF value type {vtype}')
    return struct.unpack('<' + _KV_FMT[vtype], reader.read(_KV_SIZES[vtype]))[0]


def _encode_string(text: str) -> bytes:
    raw = text.encode('utf-8')
    return struct.pack('<Q', len(raw)) + raw


def _encode_kv_value(vtype: int, value) -> bytes:
    if vtype == _STRING:
        return _encode_string(value)
    if vtype == _ARRAY:
        elem_type, items = value
        out = bytearray(struct.pack('<IQ', elem_type, len(items)))
        if elem_type == _STRING:
            for item in items:
                out += _encode_string(item)
        else:
            out += struct.pack(f'<{len(items)}{_KV_FMT[elem_type]}', *items)
        return bytes(out)
    return struct.pack('<' + _KV_FMT[vtype], value)


def _parse_header(path):
    """读取 GGUF 的 KV 与张量信息表，返回 (fh, version, kvs, tensors, header_end, file_size)。"""
    fh = open(path, 'rb')
    try:
        reader = _Reader(fh)
        if reader.read(4) != GGUF_MAGIC:
            raise ValueError('not a GGUF file')
        version = reader.u32()
        if version != GGUF_VERSION:
            raise ValueError(f'unsupported GGUF version {version}')
        n_tensors = reader.u64()
        n_kv = reader.u64()
        kvs = []
        for _ in range(n_kv):
            key = reader.string()
            vtype = reader.u32()
            kvs.append((key, vtype, _read_kv_value(reader, vtype)))
        tensors = []
        for _ in range(n_tensors):
            name = reader.string()
            n_dims = reader.u32()
            dims = tuple(reader.u64() for _ in range(n_dims))
            ggml_type = reader.u32()
            offset = reader.u64()
            tensors.append({'name': name, 'dims': dims, 'type': ggml_type, 'off': offset})
        header_end = fh.tell()
        fh.seek(0, os.SEEK_END)
        file_size = fh.tell()
        return fh, version, kvs, tensors, header_end, file_size
    except Exception:
        fh.close()
        raise


def read_gguf_metadata(path) -> dict:
    """只读 KV 区，返回通用键值（不含 tokenizer 大数组）。"""
    fh, _ver, kvs, _tensors, _end, _size = _parse_header(path)
    fh.close()
    meta = {}
    for key, vtype, value in kvs:
        if key.startswith('tokenizer.'):
            continue
        meta[key] = value
    return meta


def is_upstream_haas_v15(path) -> bool:
    """判断 GGUF 是否为上游 haas-gguf 布局（v1.5 起的 NeMo 命名 + haas.* 超参数）。

    只看 KV，不读张量表：v1.5 带有 ``haas.encoder.*`` / ``haas.preprocessor.*`` 键，
    而 CrispASR 能直接读的 v1.0 布局只有 ``parakeet.*`` 与 ``haas.kda_*``。
    """
    try:
        path = Path(path)
        if not path.is_file() or path.suffix.lower() != '.gguf':
            return False
        meta = read_gguf_metadata(path)
    except (OSError, ValueError, EOFError, struct.error):
        return False
    if meta.get('general.architecture') != 'haas':
        return False
    return any(key.startswith('haas.encoder.') for key in meta)


def _tensor_nbytes(ggml_type: int, dims) -> int:
    n = 1
    for d in dims:
        n *= d
    if ggml_type == F32:
        return n * 4
    if ggml_type == F16:
        return n * 2
    if ggml_type in _QUANT_BLOCKS:
        block, block_bytes = _QUANT_BLOCKS[ggml_type]
        if n % block:
            raise ValueError(f'quantized tensor size {n} is not a multiple of block {block}')
        return (n // block) * block_bytes
    raise ValueError(f'unsupported ggml tensor type {ggml_type}')


def _map_tensor(name: str, dims, pre_encode_names: set):
    """v1.5 张量名/维度 -> CrispASR v1.0 布局；返回 (new_name, new_dims) 或 (None, None) 表示丢弃。"""
    if name in ('mode_tags.prednet_term',
                'speaker_modulation.proj.0.weight',
                'speaker_modulation.proj.0.bias'):
        return None, None
    if name == 'preprocessor.featurizer.window':
        return 'preprocessor.window', dims
    if name == 'preprocessor.featurizer.fb':
        return 'preprocessor.fb', dims
    if name.startswith('encoder.pre_encode.'):
        return 'encoder.pre.' + name[len('encoder.pre_encode.'):], dims
    if name.startswith('encoder.layers.'):
        parts = name.split('.', 3)
        if len(parts) != 4:
            raise ValueError(f'unrecognized encoder tensor: {name}')
        index, rest = parts[2], parts[3]
        simple = {
            'norm_feed_forward1.weight': 'norm_ff1.weight',
            'norm_feed_forward1.bias': 'norm_ff1.bias',
            'feed_forward1.linear1.weight': 'ff1.linear1.weight',
            'feed_forward1.linear2.weight': 'ff1.linear2.weight',
            'norm_feed_forward2.weight': 'norm_ff2.weight',
            'norm_feed_forward2.bias': 'norm_ff2.bias',
            'feed_forward2.linear1.weight': 'ff2.linear1.weight',
            'feed_forward2.linear2.weight': 'ff2.linear2.weight',
            'norm_conv.weight': 'norm_conv.weight',
            'norm_conv.bias': 'norm_conv.bias',
            'norm_self_att.weight': 'norm_attn.weight',
            'norm_self_att.bias': 'norm_attn.bias',
            'self_attn.linear_q.weight': 'attn.q.weight',
            'self_attn.linear_k.weight': 'attn.k.weight',
            'self_attn.linear_v.weight': 'attn.v.weight',
            'self_attn.linear_out.weight': 'attn.out.weight',
            'self_attn.linear_pos.weight': 'attn.pos.weight',
            'self_attn.pos_bias_u': 'attn.pos_bias_u',
            'self_attn.pos_bias_v': 'attn.pos_bias_v',
            'norm_out.weight': 'norm_out.weight',
            'norm_out.bias': 'norm_out.bias',
            'conv.depthwise_conv.weight': 'conv.dw.weight',
            'conv.depthwise_conv.bias': 'conv.dw.bias',
        }
        if rest in simple:
            return f'encoder.layers.{index}.' + simple[rest], dims
        if rest == 'conv.pointwise_conv1.weight':
            # 2-D 矩阵 (out, in) -> (1, out, in)，gguf 维度序为 [in, out] -> [1, in, out]
            return f'encoder.layers.{index}.conv.pw1.weight', (1,) + dims
        if rest == 'conv.pointwise_conv2.weight':
            return f'encoder.layers.{index}.conv.pw2.weight', (1,) + dims
        raise ValueError(f'unrecognized encoder tensor: {name}')
    if name == 'decoder.prediction.embed.weight':
        return 'decoder.embed.weight', dims
    if name.startswith('decoder.prediction.dec_rnn.'):
        rest = name[len('decoder.prediction.dec_rnn.'):]
        if rest.startswith('norms.'):
            parts = rest.split('.')
            return f'decoder.kda.norm.{parts[1]}.{parts[2]}', dims
        if rest.startswith('final_norm.'):
            return 'decoder.kda.final_norm.' + rest[len('final_norm.'):], dims
        if rest.startswith('layers.'):
            parts = rest.split('.', 2)
            index, sub = parts[1], parts[2]
            kda_map = {
                'A_log': ('a_log', False),
                'dt_bias': ('dt_bias', False),
                'q_proj.weight': ('q_proj.weight', False),
                'k_proj.weight': ('k_proj.weight', False),
                'v_proj.weight': ('v_proj.weight', False),
                'o_proj.weight': ('o_proj.weight', False),
                'q_conv1d.weight': ('q_conv.weight', True),
                'k_conv1d.weight': ('k_conv.weight', True),
                'v_conv1d.weight': ('v_conv.weight', True),
                'f_proj.0.weight': ('f_proj.0.weight', False),
                'f_proj.1.weight': ('f_proj.1.weight', False),
                'b_proj.weight': ('b_proj.weight', False),
                'g_proj.0.weight': ('g_proj.0.weight', False),
                'g_proj.1.weight': ('g_proj.1.weight', False),
                'g_proj.1.bias': ('g_proj.1.bias', False),
                'o_norm.weight': ('o_norm.weight', False),
            }
            if sub not in kda_map:
                raise ValueError(f'unrecognized KDA tensor: {name}')
            new_sub, drop_singleton = kda_map[sub]
            new_dims = dims
            if drop_singleton:
                # (k, 1, channels) -> (k, channels)
                if len(dims) != 3 or dims[1] != 1:
                    raise ValueError(f'unexpected depthwise conv shape for {name}: {dims}')
                new_dims = (dims[0], dims[2])
            return f'decoder.kda.{index}.' + new_sub, new_dims
        raise ValueError(f'unrecognized prediction tensor: {name}')
    if name.startswith('joint.'):
        if name.startswith('joint.joint_net.2.'):
            return 'joint.out.' + name[len('joint.joint_net.2.'):], dims
        if name.startswith(('joint.enc.', 'joint.pred.')):
            return name, dims
        raise ValueError(f'unrecognized joint tensor: {name}')
    raise ValueError(f'unrecognized tensor in upstream Haas GGUF: {name}')


def _build_metadata(kvs, meta: dict):
    """保留 general.* / tokenizer.*，丢弃 haas.* 等上游专属键，补 v1.0 的 parakeet.* 与 haas.kda_*。"""
    d_model = int(meta['haas.encoder.d_model'])
    n_layers = int(meta['haas.encoder.n_layers'])
    n_heads = int(meta['haas.encoder.n_heads'])
    head_dim = d_model // n_heads
    ff_dim = int(meta['haas.encoder.ff_expansion_factor']) * d_model
    sub_factor = int(meta['haas.encoder.subsampling_factor'])
    sub_channels = int(meta['haas.encoder.subsampling_conv_channels'])
    conv_kernel = int(meta['haas.encoder.conv_kernel_size'])
    xscaling = bool(meta.get('haas.encoder.xscaling', True))
    sample_rate = int(meta.get('haas.sample_rate', 16000))
    n_mels = int(meta.get('haas.preprocessor.n_mels', 128))
    n_fft = int(meta.get('haas.preprocessor.n_fft', 512))
    win_length = int(meta.get('haas.preprocessor.win_length', 400))
    hop_length = int(meta.get('haas.preprocessor.hop_length', 160))
    pred_hidden = int(meta.get('haas.prednet.pred_hidden', 640))
    pred_layers = int(meta.get('haas.prednet.pred_rnn_layers', 2))
    joint_hidden = int(meta.get('haas.joint.joint_hidden', 640))
    vocab_size = int(meta.get('haas.vocab_size', 3072))
    blank_id = int(meta.get('haas.blank_id', vocab_size))
    durations = meta.get('haas.decoding.durations')
    if isinstance(durations, tuple) and len(durations) == 2 and isinstance(durations[1], list):
        durations = durations[1]
    if not durations:
        durations = [0, 1, 2, 3, 4]
    frame_dur_cs = int(round(hop_length * sub_factor * 100 / sample_rate))
    kda_heads = int(meta.get('haas.prednet.kda_num_heads', 5))
    kda_head_dim = int(meta.get('haas.prednet.kda_head_dim', 64))
    kda_conv = int(meta.get('haas.prednet.kda_conv_size', 4))
    kda_final_norm = bool(meta.get('haas.prednet.kda_final_norm', True))

    new_kvs = []
    for key, vtype, value in kvs:
        if key.startswith('general.') or key.startswith('tokenizer.'):
            new_kvs.append((key, vtype, value))
    encoded = {
        'parakeet.language': (_STRING, 'ja'),
        'parakeet.sample_rate': (_UINT32, sample_rate),
        'parakeet.n_mels': (_UINT32, n_mels),
        'parakeet.n_fft': (_UINT32, n_fft),
        'parakeet.win_length': (_UINT32, win_length),
        'parakeet.hop_length': (_UINT32, hop_length),
        'parakeet.d_model': (_UINT32, d_model),
        'parakeet.n_layers': (_UINT32, n_layers),
        'parakeet.n_heads': (_UINT32, n_heads),
        'parakeet.head_dim': (_UINT32, head_dim),
        'parakeet.ff_dim': (_UINT32, ff_dim),
        'parakeet.subsampling_factor': (_UINT32, sub_factor),
        'parakeet.subsampling_channels': (_UINT32, sub_channels),
        'parakeet.conv_kernel': (_UINT32, conv_kernel),
        'parakeet.xscaling': (_BOOL, xscaling),
        'parakeet.pred_hidden': (_UINT32, pred_hidden),
        'parakeet.pred_layers': (_UINT32, pred_layers),
        'parakeet.joint_hidden': (_UINT32, joint_hidden),
        'parakeet.vocab_size': (_UINT32, vocab_size),
        'parakeet.blank_id': (_UINT32, blank_id),
        'parakeet.n_tdt_durations': (_UINT32, len(durations)),
        'parakeet.tdt_durations': (_ARRAY, (_INT32, [int(d) for d in durations])),
        'parakeet.frame_dur_cs': (_UINT32, frame_dur_cs),
        'haas.kda_num_heads': (_UINT32, kda_heads),
        'haas.kda_head_dim': (_UINT32, kda_head_dim),
        'haas.kda_conv_size': (_UINT32, kda_conv),
        'haas.kda_final_norm': (_BOOL, kda_final_norm),
    }
    for key, (vtype, value) in encoded.items():
        new_kvs.append((key, vtype, value))
    return new_kvs, d_model, n_layers


def convert_upstream_haas_to_crispasr(src, dst, log=None):
    """把上游 v1.5 GGUF 转成 CrispASR 0.8.60 可加载的等价文件。

    先生成 ``<dst>.part`` 再原子替换；返回 dst。不支持的文件或未知张量会抛 ValueError。
    """
    src = Path(src)
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + '.part')

    fh, version, kvs, tensors, header_end, file_size = _parse_header(src)
    try:
        meta = {key: value for key, _vtype, value in kvs if not key.startswith('tokenizer.')}
        if meta.get('general.architecture') != 'haas' or 'haas.encoder.d_model' not in meta:
            raise ValueError(f'{src} is not an upstream Haas (haas-gguf) GGUF')
        if any(t['name'] == 'decoder.embed.weight' for t in tensors):
            raise ValueError(f'{src} is already in CrispASR layout')

        alignment = int(meta.get('general.alignment', 32) or 32)
        new_kvs, d_model, n_layers = _build_metadata(kvs, meta)

        mapped = []
        for t in tensors:
            new_name, new_dims = _map_tensor(t['name'], t['dims'], set())
            if new_name is None:
                continue
            mapped.append({
                'name': new_name, 'dims': new_dims, 'type': t['type'], 'src_off': t['off'],
                'size': _tensor_nbytes(t['type'], t['dims']),
            })

        # 补恒等 BN（CrispASR 加载时会读 conv.bn.* 并折叠进 dw 权重）
        bn_tensors = []
        zero_row = b'\x00' * (d_model * 4)
        one_row = _BN_ONE_F32 * d_model
        weight_row = _BN_WEIGHT_F32 * d_model
        bn_specs = (
            ('conv.bn.weight', weight_row),
            ('conv.bn.bias', zero_row),
            ('conv.bn.running_mean', zero_row),
            ('conv.bn.running_var', one_row),
        )
        for index in range(n_layers):
            for suffix, payload in bn_specs:
                bn_tensors.append({
                    'name': f'encoder.layers.{index}.{suffix}',
                    'dims': (d_model,), 'type': F32, 'src_off': None,
                    'size': len(payload), 'payload': payload,
                })

        all_tensors = mapped + bn_tensors
        # GGUF 读取器要求张量在数据区里按头信息顺序紧密排列（offset 必须等于期望值）
        cursor = 0
        for t in all_tensors:
            cursor = _align_up(cursor, alignment)
            t['off'] = cursor
            cursor += t['size']

        out = open(tmp, 'wb')
        try:
            out.write(GGUF_MAGIC)
            out.write(struct.pack('<I', version))
            out.write(struct.pack('<QQ', len(all_tensors), len(new_kvs)))
            for key, vtype, value in new_kvs:
                out.write(_encode_string(key))
                out.write(struct.pack('<I', vtype))
                out.write(_encode_kv_value(vtype, value))
            for t in all_tensors:
                out.write(_encode_string(t['name']))
                out.write(struct.pack('<I', len(t['dims'])))
                out.write(struct.pack(f'<{len(t["dims"])}Q', *t['dims']))
                out.write(struct.pack('<I', t['type']))
                out.write(struct.pack('<Q', t['off']))
            pad = _align_up(out.tell(), alignment) - out.tell()
            out.write(b'\x00' * pad)
            data_start = out.tell()

            orig_data_start = _align_up(header_end, alignment)
            if orig_data_start + max((t['src_off'] + t['size']) for t in mapped if t['src_off'] is not None) > file_size:
                raise ValueError(f'{src} is truncated')
            position = 0
            for t in all_tensors:
                gap = t['off'] - position
                if gap:
                    if gap > alignment:
                        raise ValueError('internal layout error: unexpected gap')
                    out.write(b'\x00' * gap)
                    position += gap
                if t['src_off'] is None:
                    out.write(t['payload'])
                else:
                    fh.seek(orig_data_start + t['src_off'])
                    remaining = t['size']
                    while remaining > 0:
                        chunk = fh.read(min(1 << 24, remaining))
                        if not chunk:
                            raise EOFError(f'truncated tensor data in {src}')
                        out.write(chunk)
                        remaining -= len(chunk)
                position += t['size']
        finally:
            out.close()
        os.replace(tmp, dst)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    finally:
        fh.close()

    if log:
        log(f'已将 Haas-ja-v1.5 GGUF 转换为 CrispASR 兼容布局：{dst}')
    return dst


def compat_cache_dir() -> Path:
    return Path('project') / 'cache' / 'crispasr_models'


def _meta_sidecar(dst: Path) -> Path:
    return dst.with_name(dst.name + '.meta.json')


def ensure_crispasr_compatible_model(model_path, cache_dir=None, log=None) -> Path:
    """返回 CrispASR 能直接加载的模型路径；上游 v1.5 模型按需转换并缓存在 ``cache_dir``。

    非 GGUF、文件不存在、已经是 CrispASR/v1.0 布局的情况原样返回。
    """
    try:
        model_path = Path(model_path)
    except TypeError:
        return model_path
    if model_path.suffix.lower() != '.gguf':
        return model_path
    try:
        resolved = model_path.resolve()
        if not resolved.is_file():
            return model_path
        stat = resolved.stat()
    except OSError:
        return model_path

    cache_root = Path(cache_dir).resolve() if cache_dir else compat_cache_dir().resolve()
    dst = cache_root / (resolved.stem + '.crispasr.gguf')
    sidecar = _meta_sidecar(dst)
    try:
        cached_meta = json.loads(sidecar.read_text(encoding='utf-8'))
        if (dst.is_file()
                and cached_meta.get('source') == str(resolved)
                and cached_meta.get('source_size') == stat.st_size
                and cached_meta.get('source_mtime_ns') == stat.st_mtime_ns):
            return dst
    except (OSError, ValueError, TypeError):
        pass

    if not is_upstream_haas_v15(resolved):
        return model_path

    cache_root.mkdir(parents=True, exist_ok=True)
    if log:
        log(f'检测到上游 Haas-ja-v1.5 GGUF，正在生成 CrispASR 兼容版本（约需十几秒）：{resolved.name}')
    convert_upstream_haas_to_crispasr(resolved, dst, log=log)
    try:
        sidecar.write_text(json.dumps({
            'source': str(resolved),
            'source_size': stat.st_size,
            'source_mtime_ns': stat.st_mtime_ns,
            'target_size': dst.stat().st_size,
        }, ensure_ascii=False), encoding='utf-8')
    except OSError:
        pass
    return dst


def _main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description='Convert upstream Haas-ja-v1.5 GGUF to CrispASR layout')
    parser.add_argument('input')
    parser.add_argument('output', nargs='?')
    parser.add_argument('--cache-dir')
    args = parser.parse_args(argv)
    if args.output:
        convert_upstream_haas_to_crispasr(args.input, args.output, log=print)
    else:
        print(ensure_crispasr_compatible_model(args.input, cache_dir=args.cache_dir, log=print))


if __name__ == '__main__':
    _main()
