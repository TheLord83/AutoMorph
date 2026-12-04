#!/usr/bin/env python3
"""Rewrites android:versionName inside a compiled AndroidManifest.xml (AXML).

Morphe and ReVanced keep the original versionName, so an Obtainium install that
compares version strings sees no update when only the patch set changed. This
rewrites the string pool of the binary manifest in place, which is enough
because nothing outside the pool stores byte offsets into it.

Usage:
    python3 version_stamp.py <apk> <new_version_name> [--dry-run]
"""
from __future__ import annotations

import struct
import sys
import zipfile
from pathlib import Path

RES_STRING_POOL_TYPE = 0x0001
SORTED_FLAG = 1 << 0
UTF8_FLAG = 1 << 8
UTF16_FLAG = 1 << 7


def _decode_length_utf8(data: bytes, pos: int) -> tuple[int, int]:
    """Returns (utf16_length, byte_length) and the new position."""
    u16_len = data[pos]
    pos += 1
    if u16_len & 0x80:
        u16_len = ((u16_len & 0x7F) << 8) | data[pos]
        pos += 1
    byte_len = data[pos]
    pos += 1
    if byte_len & 0x80:
        byte_len = ((byte_len & 0x7F) << 8) | data[pos]
        pos += 1
    return u16_len, byte_len


def _encode_length_utf8(value: int) -> bytes:
    if value > 0x7F:
        return bytes([0x80 | (value >> 8), value & 0xFF])
    return bytes([value])


def parse_pool(data: bytes) -> tuple[int, int, int, list[str], int]:
    """Returns (chunk_offset, flags, string_count, strings, chunk_size)."""
    chunk_type, header_size, chunk_size = struct.unpack_from("<HHI", data, 8)
    if chunk_type != RES_STRING_POOL_TYPE:
        raise ValueError(f"first chunk is not a string pool (type {chunk_type})")
    string_count, style_count, flags, strings_start, styles_start = struct.unpack_from(
        "<IIIII", data, 16
    )
    offsets = struct.unpack_from(f"<{string_count}I", data, 8 + 28) if string_count else ()
    base = 8 + strings_start
    strings = []
    for off in offsets:
        p = base + off
        if flags & UTF8_FLAG:
            _, byte_len = _decode_length_utf8(data, p)
            p2 = p + (1 if data[p] < 0x80 else 2)
            p2 += 1 if data[p2] < 0x80 else 2
            strings.append(data[p2 : p2 + byte_len].decode("utf-8", "replace"))
        else:
            u16_len = struct.unpack_from("<H", data, p)[0]
            p2 = p + 2
            if u16_len & 0x8000:
                u16_len = ((u16_len & 0x7FFF) << 16) | struct.unpack_from("<H", data, p2)[0]
                p2 += 2
            strings.append(data[p2 : p2 + u16_len * 2].decode("utf-16-le", "replace"))
    return 8, flags, string_count, strings, chunk_size


def build_pool(flags: int, strings: list[str], style_count: int) -> bytes:
    encoded = []
    for value in strings:
        if flags & UTF8_FLAG:
            raw = value.encode("utf-8")
            encoded.append(_encode_length_utf8(len(value)) + _encode_length_utf8(len(raw)) + raw + b"\x00")
        else:
            raw = value.encode("utf-16-le")
            u16_len = len(raw) // 2
            if u16_len > 0x7FFF:
                head = struct.pack("<HH", 0x8000 | (u16_len >> 16), u16_len & 0xFFFF)
            else:
                head = struct.pack("<H", u16_len)
            encoded.append(head + raw + b"\x00\x00")

    header_size = 28
    offsets = []
    position = 0
    for item in encoded:
        offsets.append(position)
        position += len(item)

    strings_data = b"".join(encoded)
    styles = b"\x00\x00\x00\x00" * style_count
    body = struct.pack(f"<{len(offsets)}I", *offsets) + styles + strings_data
    if len(body) % 4:
        body += b"\x00" * (4 - len(body) % 4)

    strings_start = header_size + 4 * len(offsets) + 4 * style_count
    styles_start = 0
    chunk_size = header_size + len(body)
    header = struct.pack(
        "<HHIIIIII",
        RES_STRING_POOL_TYPE,
        header_size,
        chunk_size,
        len(offsets),
        style_count,
        flags,
        strings_start,
        styles_start,
    )
    return header + body


def read_manifest(apk: Path) -> bytes:
    with zipfile.ZipFile(apk) as zf:
        return zf.read("AndroidManifest.xml")


def rewrite_manifest(manifest: bytes, old: str, new: str) -> bytes:
    chunk_offset, flags, string_count, strings, chunk_size = parse_pool(manifest)
    if old not in strings:
        raise ValueError(f"versionName '{old}' not found in the manifest string pool")
    replaced = list(strings)
    index = replaced.index(old)
    replaced[index] = new
    pool = build_pool(flags, replaced, _style_count(manifest))
    file_type, file_header_size, file_size = struct.unpack_from("<HHI", manifest, 0)
    rest = manifest[chunk_offset + chunk_size :]
    new_size = file_header_size + len(pool) + len(rest)
    return struct.pack("<HHI", file_type, file_header_size, new_size) + pool + rest


def _style_count(manifest: bytes) -> int:
    return struct.unpack_from("<I", manifest, 8 + 12)[0]


def _alignment_for(name: str) -> int:
    """Required data alignment for an uncompressed entry, 0 if none is needed."""
    if name.endswith(".so"):
        return 16384  # Android 15+ devices may use 16 KB pages
    if name.endswith(".arsc"):
        return 4096
    return 4


def _padding_field(offset: int, name_len: int, align: int) -> bytes:
    """Builds an extra field that pushes the entry data onto an align boundary."""
    base = offset + 30 + name_len
    pad = (align - ((base + 4) % align)) % align
    return struct.pack("<HH", 0xD935, pad) + b"\x00" * pad


def rewrite_apk(apk: Path, new_version: str, old_version: str | None = None) -> str:
    """Rewrites versionName inside the APK and returns the previous value.

    Rebuilding the zip drops the alignment of the uncompressed entries, and an
    APK whose native libraries are not page aligned is rejected by Android with
    INSTALL_FAILED_INVALID_APK. Every stored entry is therefore padded back onto
    its boundary while writing.
    """
    with zipfile.ZipFile(apk) as zf:
        manifest = zf.read("AndroidManifest.xml")
        entries = [(info, zf.read(info.filename)) for info in zf.infolist()]

    if old_version:
        old = old_version
    else:
        candidate = None
        for value in parse_pool(manifest)[3]:
            if value and value[0].isdigit() and value.count(".") >= 1 and len(value) < 40:
                if candidate is None or len(value) > len(candidate):
                    candidate = value
        if not candidate:
            raise ValueError("could not guess the current versionName")
        old = candidate

    updated = rewrite_manifest(manifest, old, new_version)
    if updated == manifest:
        raise ValueError(f"versionName {old!r} not found in the manifest string pool")

    tmp = apk.with_suffix(".stamped.apk")
    with zipfile.ZipFile(tmp, "w") as out:
        for info, payload in entries:
            data = updated if info.filename == "AndroidManifest.xml" else payload
            if info.compress_type == 0:
                align = _alignment_for(info.filename)
                name_len = len(info.filename.encode("utf-8"))
                position = out.fp.tell() if out.fp is not None else 0
                info.extra = _padding_field(position, name_len, align)
            else:
                info.extra = b""
            out.writestr(info, data)
    tmp.replace(apk)
    return old


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        raise SystemExit(2)
    target = Path(sys.argv[1])
    version = sys.argv[2]
    previous = rewrite_apk(target, version)
    print(f"{target.name}: {previous} -> {version}")
