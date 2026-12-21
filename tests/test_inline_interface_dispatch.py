"""Prune an inline interface scan only when both arms resolve the same entry."""
import pytest

pytest.importorskip('iced_x86')

from synth_x64 import Asm
from il2cpp import Decompiler
from il2cpp.dec.ifaceprune import iface_fast_path_prune

HELPER = 0x3000
NAMES = {HELPER: 'il2cpp_interface_get_method'}


def _blocks(*, store=False, clobber=False, read_count=False):
    # The fast path searches the interface table; a miss calls the resolver.
    a = Asm(0x1000).raw('4c8b13 31c9 450fb78a2e010000 488b1500100000 66413bc9')
    a.items.append(('rel32', (bytes.fromhex('0f83'), 'miss')))  # jae
    a.raw('4d8b82b0000000').label('loop').raw('0fb7c1 4803c0')
    a.raw('498914c0' if store else '493914c0').je('hit')
    a.raw('66ffc3' if clobber else '66ffc1').raw('66413bc9')
    a.items.append(('rel32', (bytes.fromhex('0f82'), 'loop')))  # jb
    a.label('miss').raw('4d8bc1' if read_count else '4533c0').raw('488bcb').call(HELPER)
    a.label('join').raw('488b5008 488bcb ff10').ret()
    a.label('hit').raw('496344c008 48c1e004 480538010000 4903c2').jmp('join')
    insns = a.insns()
    dec = Decompiler.__new__(Decompiler)
    dec.eh = None
    dec.entry_ip, dec.last_ip = insns[0].ip, insns[-1].next_ip
    blocks, _ = dec._make_blocks(insns, set())
    return blocks


def test_entry_test_forced_onto_resolve_arm():
    blocks = _blocks()
    entry, table, loop, step, miss, join, hit = blocks
    count, compare = entry.insns[2], entry.insns[-2]
    skip = set()
    assert iface_fast_path_prune(blocks, NAMES, skip=skip) == 1
    assert entry.term == ('jmp', miss.bid)
    assert entry.succs == [miss.bid]
    for block in (table, loop, step, hit):
        assert block.term == ('abort',) and not block.succs
    assert join.preds == [miss.bid]
    assert miss.preds == [entry.bid]
    assert skip == {count.ip, compare.ip}


def test_other_helper_declines():
    blocks = _blocks()
    assert iface_fast_path_prune(blocks, {}) == 0
    assert blocks[0].term[0] == 'jcc'


def test_store_in_scan_declines():
    # `cmp [r8+rax*8],rdx` -> `mov [r8+rax*8],rdx`: the scan is no longer pure
    blocks = _blocks(store=True)
    assert iface_fast_path_prune(blocks, NAMES) == 0
    assert blocks[0].term[0] == 'jcc'


def test_live_callee_saved_write_declines():
    # `inc cx` -> `inc bx`: the scan writes RBX, which the join reads
    # (`mov rcx,rbx`) -- the two arms no longer agree on it
    blocks = _blocks(clobber=True)
    assert iface_fast_path_prune(blocks, NAMES) == 0
    assert blocks[0].term[0] == 'jcc'


def test_count_read_on_miss_arm_keeps_test():
    # `xor r8d,r8d` -> `mov r8,r9`: the miss arm reads the count register,
    # so its load must still lift (the prune itself stays sound)
    blocks = _blocks(read_count=True)
    skip = set()
    assert iface_fast_path_prune(blocks, NAMES, skip=skip) == 1
    assert skip == set()
