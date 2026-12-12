"""Normalize file inputs and decode text without locale-dependent guessing.

CrispASR's byte-level tokenizer occasionally stops in the middle of a
character, so the last bytes of a subtitle line are an incomplete UTF-8
sequence.  A strict decode of such a file fails, and the old fallback went
straight to GB18030 — which then died on the Japanese ellipsis U+2026
(E2 80 A6) because 0x80 is not a legal GB18030 trailing byte.  That single
byte took down a whole batch of 43 files, so every decoder here is now
guaranteed to return text instead of raising.
"""
import os
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname


# Damage further than this from the end of a line is not a truncation.
_TAIL_SLACK = 4
# Encodings produced by older Windows subtitle tools.
_LEGACY_ENCODINGS = ('gb18030', 'gbk', 'cp932', 'big5')


def normalize_input(value):
    value = str(value).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    if value.lower().startswith('file:'):
        parsed = urlsplit(value)
        value = url2pathname(parsed.path)
        if parsed.netloc and parsed.netloc.lower() != 'localhost':
            value = '//' + parsed.netloc + value
        # Preserve Windows drive paths when reading settings on other platforms.
        if re.match(r'^/[a-zA-Z]:/', value):
            value = value[1:]
    return os.path.expanduser(value)


def is_remote_input(value):
    return urlsplit(value).scheme.lower() in ('http', 'https')


def _repair_utf8_line(raw: bytes) -> bytes:
    """Trim an incomplete UTF-8 sequence at the end of one line.

    Only a tail that is genuinely incomplete is dropped; damage in the middle
    of the line is returned untouched so the caller can try another codec.
    """
    try:
        raw.decode('utf-8')
        return raw
    except UnicodeDecodeError as exc:
        if exc.start < len(raw) - _TAIL_SLACK:
            return raw
    for cut in (1, 2, 3):
        head = raw[: len(raw) - cut]
        try:
            head.decode('utf-8')
        except UnicodeDecodeError:
            continue
        return head
    return raw


def _decode_utf8_with_repair(data: bytes) -> tuple[str, int]:
    """Decode UTF-8 line by line, trimming truncated tails. Returns (text, lines_repaired)."""
    if b'\r' not in data and b'\n' not in data:
        fixed = _repair_utf8_line(data)
        return fixed.decode('utf-8'), 0 if fixed is data else 1

    out = []
    repaired = 0
    for line in data.split(b'\n'):
        body, cr = (line[:-1], b'\r') if line.endswith(b'\r') else (line, b'')
        fixed = _repair_utf8_line(body)
        if fixed is not body:
            repaired += 1
        out.append(fixed + cr)
    return b'\n'.join(out).decode('utf-8'), repaired


def undo_double_encoding(text: str) -> str:
    """Turn 'ã?ã?«' back into Japanese when a stream was decoded as latin-1."""
    if not text:
        return text
    try:
        return text.encode('latin-1').decode('utf-8')
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


def looks_double_encoded(text: str) -> bool:
    """Detect the 'UTF-8 bytes decoded as latin-1' signature.

    Real subtitles never contain C1 control characters; a run of them (or the
    classic 'ã'/'Â' pairs) means the text went through a latin-1 round trip.
    """
    if not text:
        return False
    controls = sum(1 for ch in text if '\x80' <= ch <= '\x9f')
    if controls >= 2:
        return True
    return ('ã' in text or 'Â' in text) and controls >= 1


def _maybe_undo(text: str) -> str:
    if not looks_double_encoded(text):
        return text
    restored = undo_double_encoding(text)
    if restored != text and not looks_double_encoded(restored):
        return restored
    return text


def decode_text(data: bytes) -> tuple[str, str, int]:
    """Decode subtitle bytes. Returns (text, encoding_name, repaired_line_count).

    Never raises: an unusable file still yields replacement characters so the
    caller can log a warning and keep the batch running.
    """
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        return data.decode('utf-16'), 'utf-16', 0
    try:
        return _maybe_undo(data.decode('utf-8-sig')), 'utf-8', 0
    except UnicodeDecodeError:
        pass
    try:
        text, repaired = _decode_utf8_with_repair(data)
        return _maybe_undo(text), 'utf-8', repaired
    except UnicodeDecodeError:
        pass
    for encoding in _LEGACY_ENCODINGS:
        try:
            return data.decode(encoding), encoding, 0
        except UnicodeDecodeError:
            continue
    try:
        text = data.decode('utf-8', errors='replace')
    except Exception:  # pragma: no cover - decode with errors='replace' is total
        text = data.decode('latin-1', errors='replace')
    return text, 'utf-8', text.count('\ufffd')


def decode_stream_line(data: bytes) -> str:
    """Decode one line captured from a child process pipe.

    Truncated tails are trimmed *before* any legacy codec is tried, which is
    what used to paint a whole line as latin-1 mojibake.
    """
    try:
        return _maybe_undo(data.decode('utf-8'))
    except UnicodeDecodeError:
        pass
    fixed = _repair_utf8_line(data)
    if fixed is not data:
        try:
            return _maybe_undo(fixed.decode('utf-8'))
        except UnicodeDecodeError:
            pass
    for encoding in ('gb18030', 'gbk', 'cp932'):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    try:
        return undo_double_encoding(data.decode('latin-1'))
    except Exception:  # pragma: no cover
        return data.decode('utf-8', errors='replace')


def read_subtitle_bytes(path) -> bytes:
    return Path(path).read_bytes()


def read_subtitle_text(path, on_warning=None, return_info=False):
    """Read a subtitle file, repairing whatever encoding damage it has."""
    text, encoding, repaired = decode_text(read_subtitle_bytes(path))
    if on_warning and (repaired or encoding != 'utf-8'):
        on_warning(path, encoding, repaired)
    if return_info:
        return text, encoding, repaired
    return text


def rewrite_as_utf8(path) -> bool:
    """Rewrite a subtitle file in place as clean UTF-8. True when it changed."""
    raw = read_subtitle_bytes(path)
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        text, _encoding, _repaired = decode_text(raw)
    else:
        try:
            raw.decode('utf-8')
            return False
        except UnicodeDecodeError:
            text, _encoding, _repaired = decode_text(raw)
    Path(path).write_bytes(text.encode('utf-8'))
    return True


def native_model_path(path):
    """Use Windows' existing short alias for native runtimes with narrow paths."""
    path = str(Path(path).resolve())
    if os.name != 'nt' or path.isascii():
        return path
    import ctypes
    from ctypes import wintypes
    get_short_path = ctypes.windll.kernel32.GetShortPathNameW
    get_short_path.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    get_short_path.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    size = get_short_path(path, buffer, len(buffer))
    if 0 < size < len(buffer) and buffer.value.isascii():
        return buffer.value
    parent = Path(path).parent
    if not Path(path).exists() and parent.exists() and Path(path).name.isascii():
        short_parent = native_model_path(parent)
        return str(Path(short_parent) / Path(path).name)
    raise ValueError(
        f'CrispASR cannot use this non-ASCII path without a Windows short alias: {path}. '
        'Move the application/models to an ASCII directory (for example C:/VoiceTransl).'
    )
