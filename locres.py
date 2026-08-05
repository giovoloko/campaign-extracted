"""
Parser for Unreal Engine's .locres localization resource format -- the
per-culture translated-text tables under
Content/Localization/<Target>/<culture>/<Target>.locres.

Only the "Optimized" versions (2 and up) are supported. That's what every
.locres file shipped with this game turned out to be (confirmed
empirically: version 3), and covers the vast majority of UE4.24+/UE5
games. The binary layout below was reverse-engineered and verified
byte-for-byte against a real Subtitles.locres from this game (namespace
names, key strings, and string lengths all lined up exactly).

File layout:
    magic (16 bytes, fixed)
    version (1 byte)
    localized string array offset (int64) -- points at a flat, de-duplicated
        table of every translated string in the file, written after the
        namespace/key table below (which references strings by index into
        this array, hence needing the offset before the table itself)
    entry_total (int32) -- total key count across all namespaces, unused here
    namespace_count (int32)
    per namespace:
        namespace_hash (uint32)
        namespace (FString)
        key_count (int32)
        per key:
            key_hash (uint32)
            key (FString)
            source_string_hash (uint32)
            string_index (int32) -- index into the string array read earlier

FString wire format: an int32 length, then that many single-byte (UTF-8)
chars including a trailing null if positive, or -length UTF-16LE code units
including a trailing null if negative.
"""
import struct

MAGIC = bytes([0x0E, 0x14, 0x74, 0x75, 0x67, 0x4A, 0x03, 0xFC,
               0x4A, 0x15, 0x90, 0x9D, 0xC3, 0x37, 0x7F, 0x1B])
MIN_SUPPORTED_VERSION = 2   # "Optimized" -- namespace/key hashes + ref-counted string array


def _read_i32(data, pos):
    return struct.unpack_from('<i', data, pos)[0], pos + 4


def _read_u32(data, pos):
    return struct.unpack_from('<I', data, pos)[0], pos + 4


def _read_i64(data, pos):
    return struct.unpack_from('<q', data, pos)[0], pos + 8


def _read_fstring(data, pos):
    length, pos = _read_i32(data, pos)
    if length == 0:
        return '', pos
    if length > 0:
        s = data[pos:pos + length - 1].decode('utf-8', errors='replace')
        pos += length
    else:
        n = -length
        s = data[pos:pos + (n - 1) * 2].decode('utf-16-le', errors='replace')
        pos += n * 2
    return s, pos


def parse(data):
    """Returns {namespace: {key: localized_text}} for every entry in the file."""
    if data[:16] != MAGIC:
        raise ValueError('not a .locres file (bad magic)')
    version = data[16]
    if version < MIN_SUPPORTED_VERSION:
        raise ValueError(f'.locres version {version} is older than supported (need >= {MIN_SUPPORTED_VERSION})')

    pos = 17
    array_offset, pos = _read_i64(data, pos)
    after_header_pos = pos

    apos = array_offset
    count, apos = _read_i32(data, apos)
    strings = []
    for _ in range(count):
        s, apos = _read_fstring(data, apos)
        _ref_count, apos = _read_i32(data, apos)
        strings.append(s)

    pos = after_header_pos
    _entry_total, pos = _read_i32(data, pos)
    ns_count, pos = _read_i32(data, pos)
    result = {}
    for _ in range(ns_count):
        _ns_hash, pos = _read_u32(data, pos)
        ns_name, pos = _read_fstring(data, pos)
        key_count, pos = _read_i32(data, pos)
        keys = {}
        for _ in range(key_count):
            _key_hash, pos = _read_u32(data, pos)
            key, pos = _read_fstring(data, pos)
            _source_hash, pos = _read_u32(data, pos)
            index, pos = _read_i32(data, pos)
            keys[key] = strings[index]
        result[ns_name] = keys
    return result


def parse_flat(data):
    """Same as parse(), but merged across all namespaces into one
    {key.lower(): text} dict -- namespaces here are just per-chapter
    groupings and the keys (line ids) are already unique game-wide."""
    flat = {}
    for keys in parse(data).values():
        for key, text in keys.items():
            flat[key.lower()] = text
    return flat
