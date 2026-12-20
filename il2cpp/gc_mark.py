"""Distinguish the native reference store from its mark-only GC bookkeeping."""
from il2cpp.binary import PE
from il2cpp.equivalent_binary import _amd64, _writable
from il2cpp.x64 import direct_entry


def barrier_entries(il):
    """Prove (store, optional card mark) from the exported Win64 C wrapper."""
    b = il.bin
    if not isinstance(b, PE) or not b.is64 or (getattr(b, 'machine', None) != 0x8664 and not _amd64(b)):
        return None, None
    export = b.unique_export('il2cpp_gc_wbarrier_set_field')
    entry = direct_entry(b, export)
    if not entry:
        return None, None
    # (owner, slot, value) -> (slot, value). No other argument changes.
    raw = b.read(entry, 11) or b''
    if len(raw) != 11 or raw[:7] != bytes.fromhex('488bca 498bd0 e9'):
        return None, None
    store = direct_entry(b, entry + 11 + int.from_bytes(raw[7:], 'little', signed=True))
    if not store or store in il.addr_to_method or il.addr_candidates.get(store) or store in b.exports:
        return None, None
    raw = b.read(store, 8) or b''
    if raw.startswith(bytes.fromhex('488911 c3')):
        return store, None
    if len(raw) != 8 or raw[:4] != bytes.fromhex('488911 e9'):
        return None, None
    mark = direct_entry(b, store + 8 + int.from_bytes(raw[4:], 'little', signed=True))
    if not mark or mark in il.addr_to_method or il.addr_candidates.get(mark) or mark in b.exports:
        return None, None
    # Both exits, the retry and the atomic card-table operation are fixed.
    seq = b.read(mark, 66) or b''
    middle = bytes.fromhex('004c8bc1743549c1e80c488d0d')
    tail = bytes.fromhex('4181e0ffff1f00 418bc0 48c1e806 4183e03f 488d14c1 0f0d0a '
                         '488b02 488bc8 4c0fabc1 f0480fb10a 75ef c3')
    if seq[:2] != b'\x83\x3d' or seq[6:19] != middle or seq[23:] != tail:
        return None, None
    flag = mark + 7 + int.from_bytes(seq[2:6], 'little', signed=True)
    cards = mark + 23 + int.from_bytes(seq[19:23], 'little', signed=True)
    size = (1 << 21) // 8
    if (cards % 8 or not _writable(b, flag, 4) or not _writable(b, cards, size)
            or cards < flag + 4 and flag < cards + size):
        return None, None
    return store, mark


def mark_only(il, target):
    _, mark = barrier_entries(il)
    return mark is not None and direct_entry(il.bin, target) == mark
