"""Open generic declarations can have several separately registered native bodies."""
from struct import pack, pack_into
from types import SimpleNamespace as NS

import pytest

from il2cpp import Emitter, FieldDef, MethodDef
from il2cpp.runtime.meta import CodeGenModule
from synth_x64 import Asm
from test_runtime_helpers import ENTRY, HELPER, OTHER, SLOT, sample


def generic_forwarder(root, tail, change='', *, stack=False):
    """The single registered body is Select<object>(ref object)."""
    from il2cpp import Decompiler, Lifter, demo
    from il2cpp.cli import _load_runtime, find_game_files
    from il2cpp.x64 import KLASS_STATIC_FIELDS
    demo.write_demo(root)
    meta, original = _load_runtime(*find_game_files(root), False)
    name = 'Demo.ScoreRules.Select'
    gname = lambda si: name + ('<object>' if si == 0 else '<string>')
    code = Asm(ENTRY)
    if stack:
        if not tail:
            code.raw('4883ec38')
        off = 40 if tail else 32
        if change == 'wrong lane':
            off += 8
        code.mov_rax_rip(SLOT+8)
        code.raw('894424' if change == 'partial' else '48894424').data(bytes((off,)))
        if change == 'overwrite':
            code.raw('c64424').data(bytes((off+6, 0)))
        if change == 'earlier call':
            code.call(OTHER)
        code.raw('b901000000 ba02000000 41b803000000 41b904000000')
        if change == 'conflicting slots':
            code.items.append(('rip', (bytes.fromhex('4c8b05'), SLOT + 16, b'')))
    else:
        code.items.append(('rip', (bytes.fromhex('488b0d'), SLOT, b'')))
        reg = '4c8b05' if change == 'wrong lane' else '488b15'
        code.items.append(('rip', (bytes.fromhex(reg), SLOT + 8, b'')))
        code.raw('488b89').data(pack('<I', KLASS_STATIC_FIELDS))
        if change == 'conflicting slots':
            code.items.append(('rip', (bytes.fromhex('4c8b05'), SLOT + 16, b'')))
    if tail:
        code.jmp(HELPER)
    else:
        code.call(HELPER).raw('4883c438 c3' if stack else 'c3')
    il = sample(code.assemble())
    il.meta, il.types, il.field_offsets = meta, original.types, original.field_offsets
    caller, callee = meta.methods[0], meta.methods[3]
    caller.addr, caller.return_type = ENTRY, len(il.types)
    callee.addr, callee.name, callee.generic_container = 0, 'Select', 0
    callee.return_type = len(il.types) + 1
    meta.method_params(callee)[0].type = len(il.types) + 2
    if stack:
        from il2cpp import ParamDef
        callee.param_count, callee.parameter_start = 4, len(meta.params)
        meta.params.extend(ParamDef('n' + str(i), 0, demo.INT) for i in range(4))
        if tail:
            caller.param_count, caller.parameter_start = 5, len(meta.params)
            meta.params.extend(ParamDef('p' + str(i), 0, demo.INT) for i in range(5))
    string, obj = (0, 14 << 16), (0, 28 << 16)
    il.types += [string, (0, 30 << 16), (0, (30 << 16) | (1 << 29))]
    meta.generic_containers = [(callee.index, 1, 1, 0)]
    meta.generic_parameters = [(0, 'T', 0, 0, 0, 0)]
    il.method_specs = [(callee.index, -1, n) for n in (0, 1)]
    il._method_spec_type_args = lambda n: {0: (obj,), 1: (string,)}.get(n)
    il.generic_method_name = gname
    il.generic_method_table_list = [(0, 0, -1, -1)]
    if change == 'other entry':
        il.generic_method_table_list.append((1, 1, -1, -1))
    if change == 'ambiguous entry':
        il.generic_method_table_list += [(1, 1, -1, -1), (1, 0, -1, -1)]
    il.generic_method_pointers_count, il.generic_method_pointers = 2, SLOT + 48
    data = bytearray(il.bin.d)
    pack_into('<QQ', data, il.bin.va2off(SLOT + 48), HELPER, OTHER)
    il.bin.d = bytes(data)
    il.addr_candidates = {HELPER: [('generic', 0)]}
    il.addr_to_method = {HELPER: ('generic', 0)}
    if change == 'earlier call':
        il.addr_to_method[OTHER] = 'method', 6
        il.addr_candidates[OTHER] = [('method', 6)]
    il.decode_slot = {
        SLOT: dict(kind=1, idx=0, type=il.types[0], td=0, text='typeof(Demo.ScoreRules)'),
        SLOT + 8: dict(kind=6, idx=1, text=gname(1)),
        SLOT + 16: dict(kind=6, idx=0, text=gname(0)),
    }.get
    il.static_off_path = lambda *args: ('Current', obj if change == 'other field' else string)
    il.static_off_names = lambda td: {0: ('Current', None)}
    return '\n'.join(Decompiler(Lifter(il)).lift_method(caller, meta.typedefs[0]))


@pytest.mark.parametrize('tail', [False, True])
@pytest.mark.parametrize('change', ['', 'wrong lane', 'partial', 'overwrite', 'earlier call',
                                    'conflicting slots', 'other entry', 'ambiguous entry'])
def test_stack_methodref_needs_the_exact_slot_and_all_eight_bytes(tmp_path, tail, change):
    body = generic_forwarder(tmp_path, tail, change, stack=True)
    if change:
        assert 'Select<string>(' not in body, body
    else:
        assert body.count('Select<string>(1, 2, 3, 4)') == 1, body
        assert 'Select<object>' not in body and '= Demo.ScoreRules.Select<string>;' not in body, body


@pytest.mark.parametrize('tail', [False, True])
@pytest.mark.parametrize('change', ['', 'wrong lane', 'other entry', 'ambiguous entry', 'conflicting slots', 'other field'])
def test_reference_generic_needs_matching_code_slot_and_storage(tmp_path, tail, change):
    body = generic_forwarder(tmp_path, tail, change)
    if not change:
        assert body.count('Demo.ScoreRules.Select<string>(ref Demo.ScoreRules.Current)') == 1, body
        assert 'Select<object>' not in body
    elif change == 'other field':
        assert 'ref Demo.ScoreRules.Current' not in body
    else:
        assert 'Select<string>(' not in body


@pytest.mark.parametrize('change', [
    '', 'wrong field', 'constant', 'unrelated call', 'argument', 'unused input',
    'other base', 'overlap', 'static', 'overload', 'stale save', 'missing write', 'extra write',
])
def test_factory_matches_all_native_constructor_writes(change):
    from iced_x86 import Decoder
    from il2cpp import Block, Lifter
    from il2cpp.iterator_ctor import fold_inlined_constructors
    new = ENTRY+0x700
    ctor = (Asm(HELPER).raw('48895c2408 4889742410 57 4883ec20 8bda 418bf0 33d2 488bf9')
            .call(OTHER if change != 'other base' else new)
            .raw('895f10' if change != 'unused input' else '897710')
            .raw('488b5c2430 897714 89771c 488b742438 c6471801 4883c420 5f c3').assemble())
    code = Asm(ENTRY).mov_rax_rip(SLOT)
    factory = (code.call(new).raw('33d2 488bc8 488bd8').call(OTHER)
               .raw('897310 488bc3 488b742438 897b14').raw('c6431801' if change != 'constant' else 'c6431800'))
    if change == 'unrelated call':
        factory.call(OTHER)
    if change != 'missing write':
        factory.raw('897b10' if change == 'wrong field' else '897b1c')
    if change == 'extra write':
        factory.raw('897b1c')
    body = bytearray(factory.raw('488b5c2430 4883c420 5f c3').assemble())
    body[2] = 0x0d  # mov rcx,[slot]
    il = sample(bytes(body), helper=ctor)
    meta = il.meta
    owner = meta.typedefs[0]
    owner.index, owner.field_start, owner.field_count = 0, 0, 4
    obj = NS(index=1, name='Object', namespace='System')
    meta.typedefs.append(obj)
    meta.fields = [FieldDef(n, ty, 0x04000001+i) for i,(n,ty) in enumerate(
        [('A', 2), ('B', 2), ('Active', 3), ('C', 2)])]
    meta.type_fields = lambda td: range(4)
    meta.methods = [MethodDef(i, '.ctor', i, 1, 0, -1, i+1, 6, 0, 0, count, addr=va)
                    for i, (count, va) in enumerate([(2, HELPER), (0, OTHER)])]
    meta.method_params = lambda m: [NS(type=2)] * m.param_count
    meta.type_methods = lambda td: [td.index] * (2 if change == 'overload' and not td.index else 1)
    il.base_chain_tds = lambda i: (0, 1)
    il.typedef_full = lambda i: ('Sample.Thing', 'System.Object')[i]
    il.type_name = lambda ty: 'Sample.Thing'
    il.types += [(0, 1 << 16), (0, (8 << 16) | (0x10 if change == 'static' else 6)), (0, (2 << 16) | 6)]
    il.field_offsets = [[16, 20, 24, 20 if change == 'overlap' else 28]]
    il.instance_field_chain = lambda i: {pos: (f.name, f.type) for pos,f in zip(il.field_offsets[0], meta.fields)}
    il.function_extent = lambda a: (a, a + len(ctor))
    il.addr_candidates = {HELPER: [('method', 0)], OTHER: [('method', 1)]}
    il.decode_slot = lambda slot: dict(kind=1, td=0, type=il.types[0]) if slot == SLOT else None
    lift = Lifter.__new__(Lifter)
    lift.il, lift.rt_names = il, {new: 'il2cpp_object_new'}
    b = Block(0, list(Decoder(64, body, ip=ENTRY)))
    b.ret, b.term = 't1', ('ret',)
    b.stmts = ['var t1 = new Sample.Thing();', 't1.A = x;', 't1.B = y;',
               't1.Active = false;' if change == 'constant' else 't1.Active = true;',
               't1.C = x;' if change == 'argument' else 't1.C = y;']
    if change == 'stale save':
        b.insns[4] = Decoder(64, bytes.fromhex('488bd9'), ip=b.insns[4].ip).decode()
    before = list(b.stmts)
    fold_inlined_constructors(lift, owner, [b], set())
    if change:
        assert b.ret == 't1' and b.stmts == before
    else:
        assert b.ret == 'new Sample.Thing(x, y)' and not b.stmts


def members(*, ctor=False, change=''):
    if ctor:
        first = Asm(ENTRY).raw('33d2').jmp(HELPER).assemble()
        second = Asm(OTHER).raw('33d2').jmp(HELPER if change != 'base' else ENTRY).assemble()
    else:
        first = bytes.fromhex('8b4110c3')
        second = bytes.fromhex('488b4110c3')
        if change == 'offset':
            second = bytes.fromhex('488b4118c3')
        if change == 'width':
            second = first
    il = sample(first, other=second)
    b, meta = il.bin, il.meta
    td = meta.typedefs[0]
    td.index, td.name, td.generic_container = 0, 'Box`1', 0
    td.field_count, td.field_start, td.token = 1, 0, 0x02000001
    root = NS(index=1, namespace='System', name='Object', declaring=-1, generic_container=-1)
    meta.typedefs.append(root)
    m = MethodDef(0, '.ctor' if ctor else 'Read', 0, 1 if ctor else 2, 0, -1,
                  0x06000001, 6, 0, 0, 0, image=0)
    meta.methods = [m, MethodDef(1, '.ctor', 1, 1, -1, -1, 0x06000002, 6, 0, 0, 0, addr=HELPER)]
    meta.type_methods = lambda td: [td.index]
    meta.generic_parameters = [(0, 'T', 0, 0, 0, 0)]
    meta.generic_containers = [(0, 1, 0, 0)]
    meta.fields = [FieldDef('Storage', 3, 0x04000001)]
    meta.type_fields = lambda td: [0] if td.index == 0 else []
    il.types += [(0, 1 << 16), (0, 0x13 << 16), (0, (0x13 << 16) | 6)]
    il.method_specs = [(0, 0, -1), (0, 1, -1)]
    il.base_chain_tds = lambda n: (0, 1)
    il.generic_method_table_list = [(0, 0, 0, 0), (1, 1, 0, 0)]
    if change == 'missing':
        il.generic_method_table_list.clear()
    if change == 'conflict':
        il.generic_method_table_list.append((1, 0, 0, 0))
    il._method_spec_type_args = lambda n: ((0, (8 if n == 0 else 10) << 16),)
    il.generic_method_pointers_count, il.generic_method_pointers = 2, SLOT + 8
    raw = bytearray(b.d)
    pack_into('<QQ', raw, b.va2off(SLOT + 8), ENTRY, OTHER)
    b.d = bytes(raw)
    il.addr_candidates = {ENTRY: [('generic', 0)], HELPER: [('method', 1)], OTHER: [('generic', 1)]}
    if change == 'wrong owner':
        il.addr_candidates[OTHER] = [('method', 0)]
    if change == 'byref':
        il.types[2] = (0, (0x13 << 16) | (1 << 29))
    if change == 'static':
        il.types[3] = (0, (0x13 << 16) | 0x16)
    if change == 'other type':
        il.types[3] = (1, (0x13 << 16) | 6)
    if change == 'parameter':
        m.param_count = 1
    if change == 'unsupported version':
        meta.version = 24
    return il, td, m


@pytest.mark.parametrize('ctor', [False, True])
def test_agreeing_specializations_recover_one_open_member(tmp_path, ctor):
    il, td, m = members(ctor=ctor)
    emitter = Emitter(il, str(tmp_path), collect_bodies=True)
    body = emitter._lift_body(m, td)
    assert body == ([] if ctor else ['return this.Storage;'])
    assert not emitter.bodies and not m.addr and emitter.lifted == 1
    assert 'NotImplementedException' in Emitter(il, str(tmp_path), max_methods=0)._lift_body(m, td)[0]
    assert 'NotImplementedException' in Emitter(il, str(tmp_path), with_bodies=False)._lift_body(m, td)[0]


@pytest.mark.parametrize('change', ['offset', 'width', 'missing', 'conflict', 'base', 'wrong owner',
                                    'static', 'byref', 'other type', 'parameter', 'unsupported version'])
def test_unproved_open_member_remains_unavailable(tmp_path, change):
    il, td, m = members(ctor=change == 'base', change=change)
    emitter = Emitter(il, str(tmp_path))
    assert 'NotImplementedException' in emitter._lift_body(m, td)[0]
    assert emitter.lifted == 0


@pytest.mark.parametrize('change', ['', 'range', 'token', 'kind', 'entry', 'truncated', 'duplicate'])
def test_class_context_requires_one_complete_range(change):
    il, td, m = members()
    b = il.bin
    raw = bytearray(b.d)
    ranges, entries, data = SLOT + 48, SLOT + 80, SLOT + 120
    row = pack('<III', td.token + (change == 'token'), int(change == 'range'), 2)
    raw[b.va2off(ranges):b.va2off(ranges)+24] = row * 2
    pack_into('<I4xQI4xQ', raw, b.va2off(entries), 2, data, 3 if change == 'kind' else 2, data+4)
    pack_into('<II', raw, b.va2off(data), 0, 55 if change == 'entry' else 2)
    b.d = bytes(raw)
    name = il.meta.images[0].name
    mod = CodeGenModule(name, 0, 0, 0, 0, 0, ranges, entries, 2 if change == 'duplicate' else 1, 2)
    if change == 'truncated':
        mod.rgctxs = SLOT + 252
    il.modules = {name: mod}
    assert il.class_context(m.image, td.token) == (None if change else (il.types[0], il.types[2]))
