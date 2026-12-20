import struct
from types import SimpleNamespace as NS

import pytest

from il2cpp import Binary, Decompiler, Emitter, Lifter, Section
from il2cpp.cli import _load_runtime, find_game_files, main
from il2cpp.demo import write_demo
from il2cpp.prelude import IncompleteLift
from synth_x64 import Asm


def decoder(code):
    base = 0x1000
    image = NS(read=lambda va, size: code[va - base:va - base + size])
    il = NS(next_method_start=lambda va: base + len(code))
    return Decompiler(NS(bin=image, il=il, rt_init_meta=None)), NS(addr=base)


@pytest.mark.parametrize('size', [20001, 65534, 65536, 70000])
def test_decode_reaches_last_assignment_in_fallthrough(size):
    code = b'\x90' * size + bytes.fromhex('b82a000000c3')
    dec, method = decoder(code)
    seq, _ = dec._decode(method)
    assert seq[-2].immediate32 == 42 and seq[-1].next_ip == method.addr + len(code)


def test_unreachable_suffix_does_not_trigger_truncation():
    dec, method = decoder(b'\xc3' + b'\x90' * 70000)
    seq, _ = dec._decode(method)
    assert len(seq) == 1


def test_direct_decode_uses_only_the_current_methods_exception_entries():
    dec, first = decoder(bytes.fromhex('c3 c3 c3'))
    dec.L.il.eh_regions = lambda va: {'pads': [0x1001]} if va == first.addr else None
    assert [i.ip for i in dec._decode(first)[0]] == [0x1000, 0x1001]
    assert [i.ip for i in dec._decode(NS(addr=0x1002))[0]] == [0x1002]


def test_branch_over_inline_bytes_decodes_at_the_actual_destination():
    dec, method = decoder(bytes.fromhex('eb01 b8 b82a000000 c3'))
    seq, _ = dec._decode(method)
    assert [i.ip for i in seq] == [0x1000, 0x1003, 0x1008]
    assert seq[1].immediate32 == 42


@pytest.mark.parametrize('code', ['7501 b801000000 c3', '7580 c3'])
def test_overlapping_or_external_conditional_branch_is_not_discarded(code):
    dec, method = decoder(bytes.fromhex(code))
    with pytest.raises(IncompleteLift):
        dec._decode(method)


@pytest.mark.parametrize('change', ['', 'interior', 'no unwind', 'chain', 'stack argument', 'partial'])
def test_unregistered_conditional_tail_needs_a_complete_independent_function(change):
    from test_runtime_helpers import ENTRY, HELPER, sample
    target = HELPER + int(change == 'interior')
    code = b'\x85\xc9\x0f\x84' + struct.pack('<i', target - ENTRY - 8) + bytes.fromhex('8bc1 c3')
    helper = bytes.fromhex('4883ec28 488b442450 4883c428 c3' if change == 'stack argument'
                           else '4883ec28 8bc1 4883c428 c3')
    il = sample(code, helper=helper)
    if change != 'no unwind':
        unwind = 0x1a00
        raw = bytearray(il.bin.d)
        raw[unwind-ENTRY:unwind-ENTRY+8] = bytes.fromhex('2104010004420000' if change == 'chain'
                                                       else '0104010004420000')
        il.bin.d = bytes(raw)
        size = len(helper) - int(change == 'partial')
        il._eh4_begins = [HELPER]
        il._eh4_entries = [(HELPER, HELPER+size, unwind)]
        il._starts, il.func_ranges = [HELPER], [(HELPER, HELPER+size)]
    dec = Decompiler(Lifter(il))
    if change:
        with pytest.raises(IncompleteLift, match='outside method'):
            dec._decode(il.meta.methods[0])
    else:
        seq, skip = dec._decode(il.meta.methods[0])
        assert len(seq) == 4 and seq[1].near_branch_target == HELPER


def switch_image(code, table, available=None):
    image = Binary(code + table)
    length = len(table) if available is None else available
    image.sections = [Section('code', 0x1000, len(code), 0, len(code), 0x20000000),
                      Section('data', 0x2000, length, len(code), length, 0x40000000)]
    il = NS(next_method_start=lambda va: 0x1000 + len(code), decode_slot=lambda _: None)
    return Decompiler(NS(bin=image, il=il, rt_init_meta=None))


@pytest.mark.parametrize('guard,disp', [('83f903 7318', 0), ('83f902 7718', 16)])
def test_dispatch_respects_unsigned_branch_and_qword_displacement(guard, disp):
    # The fourth address belongs to another switch in the same method.
    a = Asm(0x1000).raw(guard).lea_rax(0x2000)
    seq = a.raw('488b44c8%02x ffe0' % disp).insns()
    table = bytes(disp) + struct.pack('<4Q', 0x1013, 0x1015, 0x1017, 0x1019)
    dec = switch_image(a.assemble(), table)
    assert dec._jump_table(seq, len(seq) - 1, 0x1000, 0x1020) == (
        [0x1013, 0x1015, 0x1017], 'RCX', seq[-2].ip)


def test_jump_table_cannot_use_a_partial_entry_or_shift_the_case_numbers():
    a = Asm(0x1000).raw('83f903 7718').lea_rax(0x2000).raw('488b04c8 ffe0')
    seq = a.insns()
    for last, available in [(0x1019, 31), (0x3000, 32)]:
        table = struct.pack('<4Q', 0x1013, 0x1015, 0x1017, last)
        dec = switch_image(a.assemble(), table, available)
        assert dec._jump_table(seq, len(seq) - 1, 0x1000, 0x1020)[0] is None


@pytest.mark.parametrize('prefix,between,post', [
    ('', '', ''),                           # no bound; adjacent tables can share the same address range
    ('83f903 7218', '', ''),                # lower bound, wrong direction
    ('83f903 7718', '31c0', ''),            # overwrote base after LEA
    ('83f903 7718', '91', ''),              # xchg eax,ecx clobbers both
    ('83f903 7718', 'ffC1', ''),            # unchecked index increment
    ('83f903 7718', '488bca', ''),          # switched on an unrelated value
    ('83f903 8bca 7718', '', ''),           # clobbered between compare and branch
    ('83f903 7707', '', ''),                # guard branches into the load
    ('83f903 7718', '', '4887c1'),          # implicit write to jump register
    ('83f903 7718', '', '4883c001'),        # changes the loaded destination
    ('83f903 7718', '', '75fe'),            # not a single dispatch block
    ('83f903 7718', '0fbec9', ''),          # narrowing copy does not preserve arbitrary indices
    ('80f903 7718', '', ''),                # only CL checked, not RCX
])
def test_switch_needs_a_live_base_and_a_matching_guard(prefix, between, post):
    a = Asm(0x1000).raw(prefix).lea_rax(0x2000).raw(between).raw('488b04c8').raw(post).raw('ffe0')
    table = struct.pack('<4Q', 0x1020, 0x1021, 0x1022, 0x1023)
    dec = switch_image(a.assemble(), table)
    assert dec._jump_table(a.insns(), len(a.insns()) - 1, 0x1000, 0x1040)[0] is None


@pytest.mark.parametrize('compare,second', [
    ('83f802', '8d4191'), ('83f902', '8d4191'), ('83f802', '8d4192'), ('83f802', '8d4291'),
    ('83f802', 'ffc18d4191'), ('83f802', '8d449191'),
])
def test_recomputed_switch_index_must_equal_the_value_checked_before_the_guard(compare, second):
    a = Asm(0x1000).raw('8d4191' + compare + '7728').raw(second + '4863c8').lea_rax(0x2000).raw('ff24c8')
    targets = [0x1031, 0x1032, 0x1033]
    dec = switch_image(a.assemble(), struct.pack('<3Q', *targets))
    seq = a.insns()
    expected = targets if compare == '83f802' and second == '8d4191' else None
    assert dec._jump_table(seq, len(seq) - 1, 0x1000, 0x1040)[0] == expected


@pytest.mark.parametrize('prefix,valid', [
    ('83f802 7740 4898 488bc8', True),                # CDQE after the EAX bound
    ('83fa02 7740 4898 488bc8', False),               # EDX checked
    ('83f802 7740 ffc0 4898 488bc8', False),          # EAX changed
    ('837c244802 8bf8 7740 48634c2448', True),        # same stack dword
    ('837c244802 8bf8 7740 48634c244c', False),       # a different home
    ('837c244802 7740 890424 48634c2448', False),     # possible memory change
    ('837c244802 7740 50 48634c2448', False),         # RSP changed
    ('8d46ff 48897c2460 83f802 7740 8d46ff 4863c8', True),
    ('8d46ff 89fe 83f802 7740 8d46ff 4863c8', False), # seed input changed
    ('8d46ff 8bc7 83f802 7740 8d46ff 4863c8', False), # checked result changed
    ('0fb7c7 ffc8 83f802 7740 0fb7c7 488d5604 ffc8 4863c8', True),
    ('0fb7c7 ffc8 83f802 7740 0fb7c7 488d4604 ffc8 4863c8', False),
    ('0fb7c7 ffc8 83f802 7740 0fb7c7 488d5604 ffc0 4863c8', False),
    ('0fb7c7 83e803 83f802 7740 0fb7c7 83e803 4863c8', True),
    ('0fb7c7 83e803 83f802 7740 0fb7c7 83e802 4863c8', False),
    ('0fb7c7 83e803 83f802 7740 0fb7c6 83e803 4863c8', False),
])
def test_switch_guard_checks_the_exact_reloaded_or_recomputed_index(prefix, valid):
    a = Asm(0x1000).raw(prefix).lea_rax(0x2000).raw('ff24c8')
    targets = [0x1061, 0x1062, 0x1063]
    dec = switch_image(a.assemble(), struct.pack('<3Q', *targets))
    seq = a.insns()
    assert dec._jump_table(seq, len(seq)-1, 0x1000, 0x1070)[0] == (targets if valid else None)


def test_indirect_memory_dispatch_reaches_all_arms():
    # cmp ecx,2; ja default; lea rax,[rip+table]; jmp [rax+rcx*8]
    a = Asm(0x1000).raw('83f902 770a').lea_rax(0x2000).raw('ff24c8 c3 c3 c3 c3')
    table = struct.pack('<3Q', 0x1010, 0x1011, 0x1012)
    dec = switch_image(a.assemble(), table)
    seq, _ = dec._decode(NS(addr=0x1000))
    assert [ins.ip for ins in seq[-4:]] == [0x100f, 0x1010, 0x1011, 0x1012]
    assert dec._scan_jump_table_leaders() == {0x1010, 0x1011, 0x1012}


@pytest.mark.parametrize('second', [0x2000, 0x2004])
def test_reloaded_table_base_must_be_the_same_address(second):
    # The load overwrites the table register, then a second LEA restores the base.
    a = Asm(0x1000).raw('83f902 7740').lea_rax(0x2000).raw('48630488')
    a.items.append(('rip', (bytes.fromhex('488d15'), second, b'')))
    seq = a.raw('4801d0 ffe0').insns()
    offsets = [-0xfa0, -0xf9e, -0xf9c]
    dec = switch_image(a.assemble(), struct.pack('<3i', *offsets))
    targets = dec._jump_table(seq, len(seq)-1, 0x1000, 0x1080)[0]
    assert targets == ([0x2000 + n for n in offsets] if second == 0x2000 else None)


@pytest.mark.parametrize('change', ['', 'conflict', 'overwrite', 'missing', 'handler'])
def test_saved_table_base_requires_every_incoming_path(change):
    a = Asm(0x1000).raw('85d2').jne('other')
    if change != 'missing':
        a.items.append(('rip', (bytes.fromhex('488d35'), 0x2000, b'')))
    a.jmp('merge').label('other')
    a.items.append(('rip', (bytes.fromhex('488d35'), 0x2008 if change == 'conflict' else 0x2000, b'')))
    if change == 'overwrite':
        a.raw('31f6')
    seq = a.label('merge').call(0x3000).raw('83f902 7740 4863048e 4801f0 ffe0').insns()
    dec = switch_image(a.assemble(), struct.pack('<3i', -0xfa0, -0xf9e, -0xf9c))
    if change == 'handler':
        dec.eh = {'pads': [a.addr_of('merge')]}
    targets = dec._jump_table(seq, len(seq)-1, 0x1000, 0x1080)[0]
    assert targets == (None if change else [0x1060, 0x1062, 0x1064])


def test_newly_traced_case_cannot_jump_past_its_own_bounds_check():
    a = Asm(0x1000).raw('83f902 770a').label('skip').lea_rax(0x2000).raw('ff24c8 c3')
    a.jmp('skip').raw('c3c3')
    dec = switch_image(a.assemble(), struct.pack('<3Q', 0x1010, 0x1015, 0x1016))
    with pytest.raises(IncompleteLift, match='switch'):
        dec._decode(NS(addr=0x1000))


def test_known_switch_retains_memory_operands_but_another_indirect_jump_does_not():
    seq = Asm(0x1000).raw('ffe0 ffe1').insns()
    assert not Decompiler._memory_rhs_needs_loop_guard(seq, {seq[0].ip, seq[1].ip})
    assert Decompiler._memory_rhs_needs_loop_guard(seq, {seq[0].ip})


def test_switch_dispatch_cannot_skip_a_corrupt_case_as_an_indirect_call():
    a = Asm(0x1000).raw('83f902 770d').lea_rax(0x2000).raw('488b04c8 ffe0 c3 c3 c3')
    table = struct.pack('<3Q', 0x1012, 0x1013, 0x3000)
    dec = switch_image(a.assemble(), table)
    with pytest.raises(IncompleteLift):
        dec._decode(NS(addr=0x1000))


def test_signed_relative_table_and_sparse_byte_map_are_both_bounded():
    # movzx ecx,[rax+rcx+16]; movsxd rdx,[rax+rcx*4]; add rdx,rax; jmp rdx
    a = Asm(0x1000).raw('83f904 7718').lea_rax(0x2000).raw('0fb64c0810 48631488 4803d0 ffe2')
    seq = a.insns()
    table = struct.pack('<4i5B', -0xfe0, -0xfde, -0xfdc, 0, 2, 1, 1, 0, 1)
    dec = switch_image(a.assemble(), table)
    assert dec._jump_table(seq, len(seq) - 1, 0x1000, 0x1040) == (
        [0x1024, 0x1022, 0x1022, 0x1020, 0x1022], 'RCX', seq[-4].ip)
    truncated = switch_image(a.assemble(), table, len(table) - 1)
    assert truncated._jump_table(seq, len(seq) - 1, 0x1000, 0x1040)[0] is None


def test_all_guarded_cases_are_traced_beyond_the_first_decode_window():
    a = Asm(0x1000).raw('81f900020000 770d').lea_rax(0x2000).raw('488b04c8 ffe0')
    code = a.ret().data(b'\x90' * 96).raw('c3c3c3').assemble()
    table = struct.pack('<513Q', *([0x1076, 0x1077] * 256), 0x1078)
    dec = switch_image(code, table)
    dec.DECODE_WINDOW = 32
    seq, skip = dec._decode(NS(addr=0x1000))
    assert [i.ip for i in seq[-3:]] == [0x1076, 0x1077, 0x1078]
    dec.entry_ip, dec.last_ip = seq[0].ip, seq[-1].next_ip
    leaders = dec._scan_jump_table_leaders()
    blocks, _ = dec._make_blocks(seq, skip, leaders)
    switch, = [b for b in blocks if b.term[0] == 'switch']
    assert len(switch.switch_targets) == 513
    assert len(switch.succs) == 3


def test_exception_handler_outside_first_window_is_traced():
    dec, method = decoder(b'\xc3' + b'\x90' * 66000 + bytes.fromhex('b82a000000c3'))
    dec.L.il.eh_regions = lambda va: {'pads': [va + 66001]}
    seq, _ = dec._decode(method)
    assert len(seq) == 3 and seq[-2].immediate32 == 42


def test_eh_helper_discovery_scans_the_unique_body_once():
    dec, method = decoder(b'\xc3\x90\xc3')
    dec.L.il.meta = NS(methods=[method] * 3)
    dec.L.il.eh_regions = lambda _: {'pads': [method.addr + 1]}
    visits = []
    dec._seh_helpers = lambda blocks, bmap: visits.append(bmap)
    dec._ensure_eh_helper_set()
    assert visits == [{0x1000: 0, 0x1001: 1}]


def test_infinite_arm_has_no_postdominator_in_the_returning_arm():
    from test_loop_headers import _block
    blocks = [_block(0, term=('jcc', 1, 2), succs=(1, 2)),
              _block(1, term=('jmp', 1), succs=(1,), preds=(0, 1)),
              _block(2, term=('ret',), preds=(0,))]
    dec = Decompiler(None)
    pdom = dec._postdominators(blocks, dec._rpo(blocks), {0, 1, 2})
    assert pdom == {0: 1, 1: 2, 2: 4}
    assert dec._ipdom(0, pdom) == -1


def test_empty_switch_arm_keeps_its_actual_dispatch_destination():
    from test_loop_headers import _block
    blocks = [_block(0, term=('switch',), succs=(1, 2)),
              _block(1, term=('jmp', 2), succs=(2,), preds=(0,)),
              _block(2, term=('ret',), preds=(0, 1))]
    b = blocks[0]
    b.switch_targets = [0x1010, 0x1020, 0x1010]
    dec = Decompiler(None)
    dec._forward_empty(blocks)
    assert [blocks[i].insns[0].ip for i in b.succs] == list(dict.fromkeys(b.switch_targets))


@pytest.mark.parametrize('change', ['ok', 'other', 'store', 'reversed', 'compare', 'not-rcx',
                                    'name only', 'managed', 'methodspec', 'returns class'])
def test_class_initialization_guards_preserve_unknown_effects(change):
    a = Asm(0x1000).mov_rax_rip(0x3000)
    a.raw('83b8e4000000' + ('01' if change == 'compare' else '00'))
    (a.je if change == 'reversed' else a.jne)('end')
    a.raw('4889c2' if change == 'not-rcx' else '4889c1')
    a.call(0x3010 if change == 'other' else 0x3020)
    if change == 'store':
        a.mov_rip_rax(0x3040)
    seq = a.label('end').ret().insns()
    il = NS(decode_slot=lambda _: {'kind': 1},
            addr_to_method={0x3020: ('method', 0)} if change == 'managed' else {},
            addr_candidates={0x3020: [('generic', 1)]} if change == 'methodspec' else {})
    lift = NS(il=il, rt_init_meta=None,
              rt_names={} if change == 'name only' else {0x3020: 'il2cpp_runtime_class_init'},
              rt_class_result={0x3020} if change == 'returns class' else set(),
              _call_name=lambda va: 'il2cpp_runtime_class_init' if va == 0x3020 else 'sub_3010')
    # The helper can run a user-defined static constructor on the cold path.
    expected = {i.ip for i in seq[1:3]} if change == 'ok' else set()
    assert Decompiler(lift)._guards(seq) == expected


@pytest.mark.parametrize('change', ['ok', 'wrong-test', 'other', 'store', 'reversed', 'methodinfo',
                                    'wrong signature', 'missing signature', 'wrong register', 'registered'])
def test_icall_guard_skips_only_the_resolver_fill(change):
    a = Asm(0x1000)
    if change == 'wrong register':
        a.items.append(('rip', (bytes.fromhex('488b15'), 0x3000, b'')))
        a.raw('4885d2')
    else:
        a.mov_rax_rip(0x3000).raw('4885c8' if change == 'wrong-test' else '4885c0')
    (a.je if change == 'reversed' else a.jne)('end')
    a.lea_rcx(0x3030).call(0x3010 if change == 'other' else 0x3020)
    if change == 'store':
        a.mov_rip_rax(0x3040)
    seq = a.mov_rip_rax(0x3000).label('end').ret().insns()
    il = NS(decode_slot=lambda _: {'kind': 3, 'icall': change != 'methodinfo'},
            icall_cells={} if change == 'missing signature' else {0x3000:'A::Write()'},
            addr_candidates={0x3020:[('method', 1)]} if change == 'registered' else {},
            bin=NS(cstr=lambda p,n: 'A::Read()' if change == 'wrong signature' else 'A::Write()'),
            rt_icall_resolve=0x3020)
    expected = {i.ip for i in seq[1:-1]} if change == 'ok' else set()
    assert Decompiler(NS(il=il, rt_init_meta=None))._guards(seq) == expected


@pytest.mark.parametrize('code', [b'', b'\xb8\xff', b'\x90' * 64, b'\x90' * 63 + b'\x75\xff'])
def test_unfinished_decode_is_not_a_successful_lift(code):
    dec, method = decoder(code)
    dec.DECODE_WINDOW = dec.DECODE_WINDOW_MAX = 64
    with pytest.raises(IncompleteLift):
        dec._decode(method)


def test_long_block_sequence_keeps_the_last_store_and_return(tmp_path):
    write_demo(tmp_path)
    meta, il = _load_runtime(*find_game_files(tmp_path), False)
    method, td = meta.methods[5], meta.typedefs[1]
    # Every jmp +0 starts a new reachable block.
    code = bytes.fromhex('eb00') * 405 + bytes.fromhex('895110c3')
    il.bin.read = lambda va, n: code[va - method.addr:va - method.addr + n]
    il.next_method_start = lambda va: method.addr + len(code)
    il.eh_regions = lambda va: None
    lines = Decompiler(Lifter(il)).lift_method(method, td)
    assert 'this.score = points;' in '\n'.join(lines)


def test_incomplete_body_is_not_retried_as_a_partial_linear_body(tmp_path):
    write_demo(tmp_path)
    meta, il = _load_runtime(*find_game_files(tmp_path), False)
    em = Emitter(il, str(tmp_path))
    il.bin.read = lambda va, n: b'\xb8'
    lines = em._lift_body(meta.methods[0], meta.typedefs[0])
    assert (em.failed, em.lifted, em.fallbacks) == (1, 0, 0)
    assert 'throw new' in lines[-1]


def test_asm_lists_reachable_instructions_in_structured_bodies(tmp_path):
    assert main(['app', '--demo', '--strict', '--asm', '-o', str(tmp_path)]) == 0
    code = next(tmp_path.rglob('ScoreRules.cs')).read_text(encoding='utf-8')
    assert '// 0x180001010: mov eax,ecx' in code
    assert 'return score + bonus;' in code
