"""Runtime identities and effects must be proved for this binary."""
import struct
from types import SimpleNamespace as NS

import pytest

from il2cpp import Binary, Decompiler, Expr, Il2Cpp, Lifter, PE, Section
from synth_x64 import Asm


ENTRY, HELPER, OTHER, EXPORT = 0x1000, 0x2000, 0x2100, 0x2200
SLOT, FLAG = 0x3000, 0x3200


def sample(body, *, helper=b'\xc3', other=b'\xc3', exports=None, export=b'\xc3', count=1):
    b = PE.__new__(PE)
    code = bytearray(b'\xcc' * 0x1300)
    for ip, chunk in ((ENTRY, body), (HELPER, helper), (OTHER, other), (EXPORT, export)):
        code[ip-ENTRY:ip-ENTRY+len(chunk)] = chunk
    Binary.__init__(b, bytes(code) + struct.pack('<Q', 0x20000001) + bytes(248))
    b.machine = 0x8664
    b.sections = [Section('.text', ENTRY, len(code), 0, len(code), 0x60000020),
                  Section('.data', SLOT, 1024, len(code), 256, 0xc0000040)]
    b.exports = exports or {}
    meta = NS(version=31, images=[NS(type_start=0, type_count=1, name='Assembly-CSharp.dll')],
              typedefs=[NS(index=0, name='Thing', namespace='Sample', declaring=-1, byval=0,
                           generic_container=-1, is_valuetype=False, flags=0)],
              methods=[NS(addr=ENTRY)] * count, type_methods=lambda td: range(count))
    il = Il2Cpp(meta, b)
    il.addr_to_method, il.addr_candidates = {}, {}
    il.method_starts = [ENTRY, ENTRY + len(body)]
    il.types = [(0, 0x12 << 16)]
    il.load_function_bounds()
    return il


def guard(a, init, label='end', slot=SLOT):
    return a.cmp_b(FLAG).jne(label).lea_rcx(slot).call(init).st_b(FLAG).label(label)


@pytest.mark.parametrize('reason', ['ok', 'no guard', 'stale rcx', 'wrong slot', 'conflict',
                                    'managed', 'export', 'unreachable', 'truncated', 'side entry',
                                    'read only', 'nonzero flag', 'overlap', 'managed core', 'cycle'])
def test_metadata_identity_needs_a_unique_guarded_slot_initializer(reason):
    a = Asm(ENTRY)
    if reason == 'no guard':
        a.lea_rcx(SLOT).call(HELPER)
    elif reason == 'stale rcx':
        a.cmp_b(FLAG).jne('end').lea_rcx(SLOT).raw('31c9').call(HELPER).st_b(FLAG).label('end')
    elif reason == 'side entry':
        a.je('call').cmp_b(FLAG).jne('end').lea_rcx(SLOT).label('call').call(HELPER).st_b(FLAG).label('end')
    elif reason in ('overlap', 'nonzero flag'):
        flag = SLOT + (1 if reason == 'overlap' else 8)
        a.cmp_b(flag).jne('end').lea_rcx(SLOT).call(HELPER).st_b(flag).label('end')
    else:
        if reason == 'unreachable':
            a.jmp('end')
        guard(a, HELPER, slot=SLOT+8 if reason == 'wrong slot' else SLOT)
        if reason == 'conflict':
            guard(a, OTHER, 'other')
    body = a.ret().assemble()
    helper = Asm(HELPER).jmp(OTHER if reason == 'managed core' else HELPER)
    il = sample(body, helper=helper.assemble() if reason in ('managed core', 'cycle') else b'\xc3')
    if reason == 'managed':
        il.addr_to_method[HELPER] = ('method', 0)
    if reason == 'managed core':
        il.addr_candidates[OTHER] = [('method', 0)]
    if reason == 'export':
        il.bin.exports[HELPER] = 'other_export'
    if reason == 'read only':
        il.bin.sections[1].chars = 0x40000040
    if reason == 'nonzero flag':
        put_strings(il, {8: 'X'})
    if reason == 'truncated':
        il.method_starts[1] -= 2
    lift = Lifter(il)
    assert lift.rt_init_meta == (HELPER if reason == 'ok' else None)


def test_an_arbitrary_call_inside_the_initializer_does_not_become_an_initializer():
    helper = Asm(HELPER).call(OTHER).raw('4883c001').ret().assemble()
    lift = Lifter(sample(guard(Asm(ENTRY), HELPER).ret().assemble(), helper=helper))
    assert lift.rt_init_meta == HELPER
    assert OTHER not in lift.rt_names


@pytest.mark.parametrize('change', ['', 'restore', 'argument', 'name', 'mask', 'root', 'export'])
def test_sqrt_register_save_requires_matching_input_domain_and_result(change):
    # Save XMM0 into XMM2, restore its low double into XMM0, classify the
    # bits in RDX. The error arm names the operation; the fast arm computes it.
    code = (Asm(HELPER).raw('4883ec58 0f28d0 48b9000000000000f07f 0f57c0')
            .raw('f20f10c1' if change == 'restore' else 'f20f10c2')
            .raw('66480f7ec2 488bc2 4823c1 483bc1').jne('fast')
            .label('error').lea_rcx(SLOT+8).raw('ba05000000 0f57c0 f20f11442438 49b8000000000000f8ff')
            .raw('f20f114c2430' if change == 'argument' else 'f20f11542430')
            .call(OTHER).raw('4883c458 c3').label('fast')
            .raw('48b8ffffffffffffff7f 4885d0 0f95c1 480fbae23f 0f92c0 84c8').jne('error')
            .raw('f20f51c1' if change == 'root' else 'f20f51c0').raw('4883c458 c3').assemble())
    if change == 'mask':
        code = code.replace(b'\xf0\x7f', b'\xe0\x7f')
    il = sample(Asm(ENTRY).jmp(HELPER).assemble(), helper=code)
    put_strings(il, {8: 'abs' if change == 'name' else 'sqrt'})
    if change == 'export':
        il.bin.exports[HELPER] = 'another_function'
    il.function_extent = lambda va: (va, va + (len(code) if va == HELPER else 5))
    lift = Lifter(il)
    assert lift._is_scalar_sqrt_helper(HELPER) == (not change)


@pytest.mark.parametrize('operation', ['f0830c2400', 'f0830c2401', 'f0834c240800', ''])
def test_only_full_fenced_initializer_proves_the_value_helper(operation):
    helper = Asm(HELPER).sub_rsp(40).call(OTHER).raw(operation + '4883c428').ret()
    lift = Lifter(sample(guard(Asm(ENTRY), HELPER).ret().assemble(), helper=helper.assemble()))
    assert lift.rt_init_meta == HELPER
    assert (OTHER in lift.rt_names) == (operation == 'f0830c2400')


def test_a_second_guard_cannot_hide_an_unrelated_store_or_a_bad_slot():
    a = guard(Asm(ENTRY), HELPER)
    a.cmp_b(FLAG).jne('err').lea_rcx(SLOT+8).call(HELPER).st_b(FLAG).label('err').ret()
    lift = Lifter(sample(a.assemble()))
    from il2cpp.initguard import runtime_guards
    assert lift.rt_init_meta == HELPER
    assert runtime_guards(lift, a.insns()) == {i.ip for i in a.insns()[:5]}


def initialized_array(te, raw, length, change=''):
    from il2cpp import Block, MethodDef
    from il2cpp.cfg import _Sink
    from test_stack_args import make_call_lifter
    il = sample(Asm(ENTRY).call(HELPER).ret().assemble())
    meta = il.meta
    meta.images[0].name = 'mscorlib.dll' if change != 'image' else 'Other.dll'
    meta.typedefs = [NS(name='RuntimeHelpers', namespace='System.Runtime.CompilerServices',
                        declaring=-1, field_count=0, generic_container=-1),
                     NS(name='Array', namespace='System', declaring=-1),
                     NS(name='RuntimeFieldHandle', namespace='System', declaring=-1),
                     NS(name='Data', namespace='', declaring=-1, is_valuetype=True)]
    init = MethodDef(0, 'InitializeArray', 0, 0, 0, -1, 1, 0x10, 0, 0, 2, image=0, addr=HELPER)
    meta.methods = [init]
    meta.method_params = lambda _: [NS(type=1), NS(type=2 if change != 'signature' else 1)]
    meta.fields = [NS(type=3, name='Storage')]
    meta.field_default_values = {0: (4 if change != 'default type' else 1, 0)}
    meta.tsize = lambda _: len(raw) if change != 'short' else len(raw) - 1
    meta.d, meta.dv_off = raw, 0
    il.types = [(0, 1 << 16), (1, 0x12 << 16), (2, 0x11 << 16),
                (3, (0x11 << 16) | (0x110 if change != 'rva' else 0x10)), (3, 0x11 << 16)]
    il.type_sizes = [None, None, None, len(raw)]
    il.addr_candidates[HELPER] = [('method', 0)]
    il.addr_to_method[HELPER] = ('method', 0)
    lift, call = make_call_lifter([], {})
    lift.il, lift.meta, lift.bin = il, meta, il.bin
    lift.out = _Sink(Block(0, [call]))
    elem = (0, te << 16)
    il.type_from_ptr = lambda _: elem
    arr = lift._array_allocation(f'new {il.type_name(elem)}[{length}]', (SLOT, 0x1d << 16), ENTRY, None)
    if change == 'shared':
        il.addr_candidates[HELPER].append(('method', 0))
    if change == 'intervening':
        lift.emit(ENTRY, 'Use(t0);', None)
    if change == 'not fresh':
        arr._newarr = False
    field = lift._usage_value(dict(kind=4, field=0, text='Data.Storage'))
    lift.regs = {'RCX': arr, 'RDX': field if change != 'provenance' else Expr(field.text)}
    return lift, call


@pytest.mark.parametrize('te,raw,length,text', [
    (8, struct.pack('<3i', 1, -42, 32768), 3, '1, -42, 32768'),
    (5, b'\xff\x00\x03', 3, '255, 0, 3'),
    (6, struct.pack('<hh', -32768, 17), 2, '-32768, 17'),
    (2, b'\0\1', 2, 'false, true'),
    (3, b'\x00\x00\x27\x00', 2, r"'\u0000', '\u0027'"),
    (12, struct.pack('<ff', 0.25, -0.0), 2, '0.25f, -0.0f'),
])
def test_fresh_array_initialization_uses_fixed_width_field_data(te, raw, length, text):
    lift, call = initialized_array(te, raw, length)
    lift._call(call, None)
    assert len(lift.out.block.stmts) == 1
    assert lift.out.block.stmts[0].endswith(' { ' + text + ' };')
    assert lift.regs['RCX']._unk


@pytest.mark.parametrize('change', ['short', 'rva', 'default type', 'intervening', 'not fresh',
                                    'shared', 'signature', 'image', 'provenance', 'length'])
def test_array_initialization_declines_missing_proof(change):
    lift, call = initialized_array(8, bytes(8), 1 if change == 'length' else 2, change)
    assert not lift._inline_array_data(call.near_branch_target)
    assert lift.out.block.stmts[0].endswith('];')


@pytest.mark.parametrize('change', ['', 'other field', 'other parent', 'wrong base', 'wrong class',
                                    'side effect', 'other constructor', 'wrong type', 'other receiver',
                                    'not allocated', 'no return', 'exception pad'])
def test_inlined_constructor_matches_the_declared_body_and_exact_store(change):
    from il2cpp import Block, MethodDef
    from il2cpp.iterator_ctor import fold_inlined_constructors
    # The compiler has inlined Child(int) but left its empty base call in place.
    constructor = (Asm(OTHER).raw('48895c2408 57 4883ec20 8bfa 488bd9 33d2')
                   .call(HELPER if change != 'other parent' else EXPORT)
                   .raw('897b10 488b5c2430 4883c420 5f c3').assemble())
    factory = (Asm(ENTRY).raw('488b0d').data(struct.pack('<i', SLOT - ENTRY - 7)).call(EXPORT)
               .raw('33d2 488bc8 488bd8').call(HELPER if change != 'wrong base' else OTHER)
               .raw('488bc3').raw('897b14' if change == 'other field' else
                                 '897910' if change == 'other receiver' else '897b10').ret())
    il = sample(factory.assemble(), other=constructor)
    il.function_extent = lambda a: (a, a + len(constructor))
    il.types += [(0, 1 << 16), (0, (9 if change == 'wrong type' else 8) << 16)]
    il.meta.typedefs[0].index = 0
    il.meta.typedefs[0].field_count = 1
    il.meta.typedefs.append(NS(index=1, name='Object', namespace='System', declaring=-1, is_valuetype=False))
    il.meta.fields = [NS(name='Count', type=2)]
    il.meta.type_fields = lambda _: [0]
    il.field_offsets = [[16]]
    il.instance_field_chain = lambda _: {16: ('Count', 2)}
    il.base_chain_tds = lambda _: (0, 1)
    il.meta.methods = [
        MethodDef(0, '.ctor', 0, 1, 0, -1, 1, 6, 0, 0, 1, addr=OTHER),
        MethodDef(1, '.ctor', 1, 1, 1, -1, 2, 6, 0, 0, 0, addr=HELPER),
    ]
    il.meta.type_methods = lambda td: [td.index] if change != 'other constructor' else [0, 1]
    il.meta.method_params = lambda _: [NS(type=2)]
    il.addr_candidates.update({OTHER: [('method', 0)], HELPER: [('method', 1)]})
    il.rt_names = {EXPORT: 'il2cpp_object_new'} if change != 'not allocated' else {}
    lift = NS(il=il, rt_names=il.rt_names)
    b = Block(0, factory.insns())
    b.term, b.ret = ('ret',), 't1' if change == 'no return' else 't0'
    b.stmts = ['var t0 = new Sample.Thing();', 't0.Count = n;']
    if change == 'wrong class':
        b.stmts[0] = 'var t0 = new Sample.Other();'
    if change == 'side effect':
        b.stmts.insert(1, 'Observe(t0);')
    before = b.stmts[:], b.ret
    fold_inlined_constructors(lift, il.meta.typedefs[0], [b], {0} if change == 'exception pad' else set())
    assert (b.stmts, b.ret) == (before if change else ([], 'new Sample.Thing(n)'))


@pytest.mark.parametrize('address', [True, False])
def test_a_frequent_callee_is_not_proof_of_an_allocator_or_barrier(address):
    body = Asm(ENTRY)
    for _ in range(12):
        if address:
            body.lea_rcx_rsp(32)
        else:
            body.items.append(('rip', (bytes.fromhex('488b0d'), SLOT, b'')))
        body.call(HELPER)
    lift = Lifter(sample(body.ret().assemble()))
    assert not lift.rt_wbarrier and not lift.rt_arrnew and lift.rt_alloc is None
    assert HELPER not in lift.rt_names


def test_shared_bodies_are_sampled_only_once():
    il = sample(guard(Asm(ENTRY), HELPER).ret().assemble(), count=20)
    reads, read = [], il.bin.read
    il.bin.read = lambda addr, n: (reads.append(addr), read(addr, n))[1]
    assert Lifter(il).rt_init_meta == HELPER
    assert reads.count(ENTRY) == 1


@pytest.mark.parametrize('reason', ['ok', 'reversed', 'byte', 'nonzero', 'no return', 'indexed', 'managed'])
def test_class_init_twin_needs_a_zero_dword_check_and_a_return(reason):
    a = Asm(HELPER)
    a.raw({'nonzero': '83b9e400000001', 'byte': '80b9e400000000',
           'indexed': '83bc11e400000000'}.get(reason, '83b9e400000000'))
    (a.jne if reason == 'reversed' else a.je)(EXPORT)
    if reason != 'no return':
        a.ret()
    il = sample(Asm(ENTRY).call(HELPER).ret().assemble(), helper=a.assemble(),
                exports={EXPORT: 'il2cpp_runtime_class_init'})
    if reason == 'managed':
        il.addr_candidates[HELPER] = [('method', 0)]
    lift = Lifter(il)
    assert lift._is_class_init_twin(HELPER) == (reason == 'ok')
    assert (lift.rt_names.get(HELPER) == 'il2cpp_runtime_class_init') == (reason == 'ok')


@pytest.mark.parametrize('offset', [0xe0, 0xe4])
def test_class_guard_and_member_name_share_the_native_layout(offset):
    other = 0xe0 if offset == 0xe4 else 0xe4
    helper = Asm(HELPER).raw(f'83b9{offset:02x}00000000').je(EXPORT).ret()
    a = Asm(ENTRY).mov_rax_rip(SLOT).raw(f'83b8{offset:02x}00000000').jne('end')
    a.raw('4889c1').call(EXPORT).mov_rax_rip(SLOT).label('end').ret()
    il = sample(a.assemble(), helper=helper.assemble(), exports={EXPORT: 'il2cpp_runtime_class_init'})
    lift = Lifter(il)
    assert il.cctor_offset == offset
    assert lift._is_class_init_twin(HELPER)
    assert lift._klass_member(offset) == 'initialized'
    assert lift._klass_member(other) != 'initialized'
    from il2cpp.initguard import runtime_guards
    assert runtime_guards(lift, a.insns()) == {i.ip for i in a.insns()[1:3]}
    il.cctor_offset = other
    assert not runtime_guards(lift, a.insns())


@pytest.mark.parametrize('change', ['', 'other cell', 'overwritten', 'side entry', 'extra store', 'unknown'])
def test_class_initializer_can_restore_a_second_proven_klass(change):
    from il2cpp.initguard import runtime_guards
    a = Asm(ENTRY)
    def previous(slot):
        a.items.append(('rip', (bytes.fromhex('488b0d'), slot, b'')))
    first = SLOT + 8
    if change == 'side entry':
        a.je('middle')
    previous(first)
    a.label('middle').raw('31c9' if change == 'overwritten' else '488b81b8000000 8b18')
    a.mov_rax_rip(SLOT).label('compare').raw('83b8e400000000').label('skip').jne('end')
    a.raw('4889c1').call(EXPORT)
    if change == 'extra store':
        a.raw('894310')
    previous(first + (8 if change == 'other cell' else 0))
    a.mov_rax_rip(SLOT).label('end').ret()
    il = sample(a.assemble(), exports={EXPORT: 'il2cpp_runtime_class_init'})
    data = bytearray(il.bin.d)
    if change != 'unknown':
        for va in (first, first+8):
            struct.pack_into('<Q', data, il.bin.va2off(va), 0x20000001)
    il.bin.d = bytes(data)
    skip = runtime_guards(Lifter(il), a.insns())
    assert skip == (set() if change else {a.addr_of('compare'), a.addr_of('skip')})


def test_guard_preserves_the_constructor_and_its_first_use_position(tmp_path):
    from il2cpp import demo
    from il2cpp.cli import _load_runtime, find_game_files
    from test_computed_values import execute
    a = Asm(ENTRY).mov_rax_rip(SLOT).raw('83b8e400000000').jne('end')
    a.raw('4889c1').call(EXPORT).mov_rax_rip(SLOT).label('end').raw('b82a000000').ret()
    helper = Asm(HELPER).raw('83b9e400000000').je(EXPORT).ret()
    il = sample(a.assemble(), helper=helper.assemble(), exports={EXPORT: 'il2cpp_runtime_class_init'})
    demo.write_demo(tmp_path)
    meta, runtime = _load_runtime(*find_game_files(tmp_path), False)
    il.meta, il.types, il.field_offsets = meta, runtime.types, runtime.field_offsets
    method = meta.methods[0]
    method.addr = ENTRY
    body = '\n'.join(Decompiler(Lifter(il)).lift_method(method, meta.typedefs[0]))
    assert body.count('RunClassConstructor(typeof(Demo.ScoreRules).TypeHandle)') == 1, body
    assert 'initialized' not in body
    execute(tmp_path, '''namespace Demo {
        static class ScoreRules { static ScoreRules(){Program.calls++;} }
    }
    class Program {
        public static int calls;
        static int Trigger(){''' + body + '''}
        static void Main(){
            if(calls!=0 || Trigger()!=42 || calls!=1 || Trigger()!=42 || calls!=1)throw new Exception();
        }
    }''')


@pytest.mark.parametrize('shape,expected', [('same block', 1), ('dominated', 1), ('conditional', 2),
                                             ('other type', 2), ('loop with bypass', 2)])
def test_repeated_class_init_needs_a_completed_dominating_call(tmp_path, shape, expected):
    from il2cpp import demo
    from il2cpp.cli import _load_runtime, find_game_files
    a = Asm(ENTRY).raw('8bd9')
    def init(slot):
        a.items.append(('rip', (bytes.fromhex('488b0d'), slot, b'')))
        a.call(EXPORT)
    if shape in ('conditional', 'loop with bypass'):
        a.raw('85db').je('join')
    a.label('first')
    init(SLOT)
    if shape == 'dominated':
        a.raw('85db').je('exit')
    if shape == 'loop with bypass':
        a.raw('ffcb').jne('first')
    a.label('join')
    init(SLOT + 8 if shape == 'other type' else SLOT)
    a.label('exit').raw('8bc3').ret()
    il = sample(a.assemble(), exports={EXPORT: 'il2cpp_runtime_class_init'})
    data = bytearray(il.bin.d)
    struct.pack_into('<Q', data, il.bin.va2off(SLOT+8), 0x20000003)
    il.bin.d = bytes(data)
    demo.write_demo(tmp_path)
    meta, runtime = _load_runtime(*find_game_files(tmp_path), False)
    il.meta, il.types, il.field_offsets = meta, runtime.types, runtime.field_offsets
    method = meta.methods[3]
    method.addr = ENTRY
    d = Decompiler(Lifter(il))
    for _ in range(2):
        body = '\n'.join(d.lift_method(method, meta.typedefs[0]))
        assert body.count('RunClassConstructor') == expected, body
        assert ('Demo.ScoreBoard' in body) == (shape == 'other type')


@pytest.mark.parametrize('changed', [False, True])
def test_loop_latch_keeps_only_a_unanimous_class_identity(tmp_path, changed):
    from il2cpp import demo
    from il2cpp.cli import _load_runtime, find_game_files
    from test_computed_values import execute
    a = Asm(ENTRY).raw('8bd9').mov_rax_rip(SLOT).label('again')
    a.raw('83b8e400000000').jne('ready')
    a.raw('4889c1').call(EXPORT).mov_rax_rip(SLOT + (8 if changed else 0))
    a.label('ready').raw('ffcb').jne('again')
    a.raw('4889c1').call(EXPORT).raw('b82a000000').ret()
    il = sample(a.assemble(), exports={EXPORT: 'il2cpp_runtime_class_init'})
    data = bytearray(il.bin.d)
    struct.pack_into('<Q', data, il.bin.va2off(SLOT+8), 0x20000003)
    il.bin.d = bytes(data)
    demo.write_demo(tmp_path)
    meta, template = _load_runtime(*find_game_files(tmp_path), False)
    il.meta, il.types, il.field_offsets = meta, template.types, template.field_offsets
    method = meta.methods[3]
    method.addr = ENTRY
    d = Decompiler(Lifter(il))
    first = d.lift_method(method, meta.typedefs[0])
    assert first == d.lift_method(method, meta.typedefs[0])
    body = '\n'.join(first)
    if changed:
        assert 'Demo.ScoreBoard' in body and 'Demo.ScoreRules' in body, body
        return
    assert '.initialized' not in body and 'il2cpp_runtime_class_init' not in body, body
    assert body.count('RunClassConstructor(typeof(Demo.ScoreRules).TypeHandle)') == 1, body
    execute(tmp_path, '''namespace Demo {
        static class ScoreRules { static ScoreRules(){Program.calls++;} }
    }
    class Program {
        public static int calls;
        static int Run(int packed){''' + body + '''}
        static void Main(){
            if(calls!=0||Run(4)!=42||calls!=1||Run(3)!=42||calls!=1)throw new Exception();
        }
    }''')


def test_type_handle_and_class_are_distinct_metadata_slots():
    from il2cpp.initguard import runtime_guards
    a = Asm(ENTRY).mov_rax_rip(SLOT).raw('83b8e400000000').jne('end')
    a.raw('4889c1').call(EXPORT).label('end').ret()
    helper = Asm(HELPER).raw('83b9e400000000').je(EXPORT).ret()
    il = sample(a.assemble(), helper=helper.assemble(), exports={EXPORT: 'il2cpp_runtime_class_init'})
    offset = il.bin.va2off(SLOT)
    il.bin.d = il.bin.d[:offset] + struct.pack('<Q', 0x40000001) + il.bin.d[offset+8:]
    lift = Lifter(il)
    handle = lift._usage_value(il.decode_slot(SLOT))
    assert handle.kind != 'klass' and handle.text == 'typeof(Sample.Thing).TypeHandle'
    assert not runtime_guards(lift, a.insns())
    assert 'typeHierarchy' not in lift._field_expr(handle, 0xc8, 8).text


@pytest.mark.parametrize('change', ['', 'other owner', 'other row', 'byref', 'out of range'])
def test_primitive_class_slot_can_name_its_own_static_data(change):
    il = sample(b'\xc3')
    td = il.meta.typedefs[0]
    td.name, td.namespace, td.byval = 'String', 'App' if change == 'other owner' else 'System', int(change == 'other row')
    il.types = [(int(change == 'out of range'), (14 << 16) | ((1 << 29) if change == 'byref' else 0))]
    slot = il.decode_slot(SLOT)
    assert slot['td'] == (None if change else 0)
    if not change:
        il.static_off_path = lambda owner, off, ty: ('Empty', il.types[0]) if (owner, off) == (0, 0) else None
        lift = Lifter(il)
        klass = lift._usage_value(slot)
        field = lift._field_expr(lift._field_expr(klass, 0xb8, 8), 0, 8)
        assert (field.text, field.ty, field.kind) == ('string.Empty', il.types[0], 'str')


def test_metadata_address_is_one_dereference_away_from_the_class():
    from test_recovery_followup import execute, lifter
    il = sample(b'\xc3')
    lift = lifter(il=il)
    lift.meta = il.meta
    # lea rcx,[slot]; mov rdx,[rcx]; mov r8,[rdx+0xc8]
    a = Asm(ENTRY).lea_rcx(SLOT).raw('488b11 4c8b82c8000000')
    execute(lift, a.assemble().hex())
    address = lift.regs['RCX']
    assert address.kind == 'usage' and address._usage_slot == SLOT
    assert 'typeHierarchy' not in lift._field_expr(address, 0xc8, 8).text
    assert lift.regs['RDX'].kind == 'klass' and lift.regs['RDX'].text == 'typeof(Sample.Thing)'
    assert lift.regs['R8'].text == 'typeof(Sample.Thing).typeHierarchy'


def test_class_initializer_snapshots_prior_static_field_reads():
    helper = Asm(HELPER).raw('83b9e400000000').je(EXPORT).ret()
    il = sample(Asm(ENTRY).call(HELPER).ret().assemble(), helper=helper.assemble(),
                exports={EXPORT: 'il2cpp_runtime_class_init'})
    value = Expr('typeof(Other).Counter', (0, 8 << 16), 'int')
    lift = helper_call(il, {'RCX': Expr('typeof(Sample.Thing)', il.types[0], 'klass'), 'RBX': value})
    assert [s for _, s, _ in lift.out] == [
        'var t0 = typeof(Other).Counter;',
        'System.Runtime.CompilerServices.RuntimeHelpers.RunClassConstructor(typeof(Sample.Thing).TypeHandle);',
    ]
    assert lift.regs['RBX'].text == 't0'


def test_tail_class_initializer_runs_at_the_original_site():
    from test_stack_args import make_call_lifter
    a = Asm(ENTRY).jmp(HELPER)
    helper = Asm(HELPER).raw('83b9e400000000').je(EXPORT).ret()
    il = sample(a.assemble(), helper=helper.assemble(), exports={EXPORT: 'il2cpp_runtime_class_init'})
    lift, _ = make_call_lifter([], {'RCX': Expr('typeof(Sample.Thing)', il.types[0], 'klass')})
    lift.__init__(il)
    lift._current_method = NS(return_type=1)
    il.types.append((0, 1 << 16))
    lift._direct_tail(a.insns()[0], a.insns(), None)
    assert [s for _, s, _ in lift.out] == [
        'System.Runtime.CompilerServices.RuntimeHelpers.RunClassConstructor(typeof(Sample.Thing).TypeHandle); return;']


def test_contradictory_class_init_offsets_do_not_prove_either_layout():
    a = Asm(HELPER).raw('83b9e000000000').je(EXPORT).ret()
    b = Asm(OTHER).raw('83b9e400000000').je(EXPORT).ret()
    il = sample(b'\xc3', helper=a.assemble(), other=b.assemble(), exports={EXPORT: 'il2cpp_runtime_class_init'})
    lift = Lifter(il)
    assert il.cctor_offset is None
    assert not lift._is_class_init_twin(HELPER) and not lift._is_class_init_twin(OTHER)


def test_unrelated_returning_callee_does_not_become_a_throw():
    wrapper = Asm(HELPER).sub_rsp(40).call(OTHER).raw('4883c428').ret()
    callee = Asm(OTHER).lea_rcx(SLOT + 8).ret()
    il = sample(Asm(ENTRY).call(HELPER).ret().assemble(), helper=wrapper.assemble(), other=callee.assemble())
    start = il.bin.va2off(SLOT + 8)
    il.bin.d = il.bin.d[:start] + b'NullReferenceException\0' + il.bin.d[start + 23:]
    assert HELPER not in Lifter(il).rt_names


def test_jump_thunk_cycle_does_not_resolve_to_an_arbitrary_address():
    a = Asm(HELPER).jmp(OTHER)
    b = Asm(OTHER).jmp(OTHER)
    lift = Lifter(sample(b'\xc3', helper=a.assemble(), other=b.assemble()))
    assert lift._thunk_final(HELPER) is None


def helper_call(il, args):
    from test_stack_args import make_call_lifter
    lifter, ins = make_call_lifter([], args, returns=(0, 0x01 << 16))
    lifter.__init__(il)
    lifter.flags = (Expr('a'), Expr('b'))
    lifter.regs['XMM5'] = Expr('stale')
    lifter.regs['R10'] = Expr('stale')
    lifter._insn(ins, [ins], 0, None, ins.next_ip)
    assert lifter.flags is None and 'XMM5' not in lifter.regs and lifter.regs['R10']._unk
    return lifter


@pytest.mark.parametrize('reason', ['ok', 'other core', 'different ABI', 'managed', 'wrong export'])
def test_object_new_core_is_recovered_from_its_c_api_wrapper(reason):
    helper = Asm(HELPER).jmp(OTHER).assemble()
    wrapper = Asm(EXPORT).sub_rsp(40).call(OTHER + (reason == 'other core')).raw('eb0233c04883c428c3')
    if reason == 'different ABI':
        wrapper = Asm(EXPORT).raw('4883c101').call(OTHER).raw('eb0233c04883c428c3')
    il = sample(Asm(ENTRY).call(HELPER).ret().assemble(), helper=helper, export=wrapper.assemble(),
                exports={EXPORT: 'other' if reason == 'wrong export' else 'il2cpp_object_new'})
    if reason == 'managed':
        il.addr_candidates[OTHER] = [('method', 0)]
    lift = Lifter(il)
    assert (lift.rt_alloc == HELPER) == (reason == 'ok')
    if reason == 'ok':
        args = {'RCX': Expr('typeof(Sample.Thing)', il.types[0], 'klass')}
        out = helper_call(il, args)
        assert out.regs['RAX']._alloc == 'new Sample.Thing()'
        assert out.regs['RAX'].ty == il.types[0]


def array_runtime(*, multi=False, wrapper=None, export_name=None):
    export_name = export_name or ('il2cpp_array_new_full' if multi else 'il2cpp_array_new_specific')
    wrapper = wrapper or ('4533c0' if multi else '8bd2')
    helper = Asm(HELPER).raw(wrapper).jmp(OTHER)
    il = sample(Asm(ENTRY).call(HELPER).ret().assemble(), helper=helper.assemble(),
                export=Asm(EXPORT).jmp(OTHER).assemble(), exports={EXPORT: export_name})
    integer, vector, matrix = (0, 8 << 16), (1, 0x1d << 16), (2, 0x14 << 16)
    il.type_from_ptr = {1: integer, 2: vector, 3: matrix}.get
    il._array_element_rank = {2: (integer, 2), 3: (vector, 3)}.get
    return il


@pytest.mark.parametrize('data,expect', [(1, 'new int[n]'), (2, 'new int[n][]'), (3, 'new int[n][,]')])
def test_vector_uses_one_length_even_for_jagged_arrays(data, expect):
    il = array_runtime()
    ty = data, 0x1d << 16
    name = il.type_name(ty)
    assert name == expect[4:].replace('[n]', '[]')
    lift = helper_call(il, {'RCX': Expr('typeof(%s)' % name, ty, 'klass'), 'RDX': 'n', 'R8': 'extra'})
    assert lift.rt_arrnew == {HELPER}
    assert [line for _, line, _ in lift.out] == [f'var t0 = {expect};']
    assert lift.regs['RAX'].ty == ty and lift.regs['RAX']._newarr


@pytest.mark.parametrize('change', ['missing', 'unknown', 'matrix', 'wrong export', 'wrong register',
                                    'not klass', 'open type', 'nested argument'])
def test_incomplete_vector_allocation_never_invents_a_length_or_wrong_type(change):
    il = array_runtime(wrapper='8bc9' if change == 'wrong register' else None,
                       export_name='il2cpp_array_new' if change == 'wrong export' else None)
    ty = (2, 0x14 << 16) if change == 'matrix' else (1, 0x1d << 16)
    args = {'RCX': Expr('typeof(%s)' % il.type_name(ty), ty, 'klass'), 'RDX': Expr('n', None, 'int')}
    if change == 'missing':
        del args['RDX']
    if change == 'unknown':
        args['RDX']._unk = True
    if change == 'not klass':
        args['RCX'].kind = 'usage'
    if change == 'open type':
        args['RCX'].ty = (999, 0x1d << 16)
    if change == 'nested argument':
        args['RCX'] = Expr('Other(typeof(int[]))')
    lift = helper_call(il, args)
    assert 'new ' not in '\n'.join(line for _, line, _ in lift.out)
    assert not lift.regs['RAX']._newarr


@pytest.mark.parametrize('data,expected', [(2, 'new int[x, y]'), (3, 'new int[x, y, z][]')])
def test_multidimensional_helper_reads_the_registered_rank_from_its_lengths_buffer(data, expected):
    il = array_runtime(multi=True)
    ty = data, 0x14 << 16
    assert il.type_name(ty) == ('int[,]' if data == 2 else 'int[,,][]')
    pointer = Expr('&s_20', None, 'ptr')
    pointer._stack_offset = -32
    args = {'RCX': Expr('typeof(%s)' % il.type_name(ty), ty, 'klass'), 'RDX': pointer}
    for i, name in enumerate('xyz'[:data]):
        args[f'!mem:{8*i-32}:8'] = Expr(name, (0, 0xa << 16), 'int')
    result = helper_call(il, args)
    assert [line for _, line, _ in result.out] == [f'var t0 = {expected};']
    del args['!mem:-24:8']
    assert not helper_call(il, args).regs['RAX']._newarr


def test_class_init_void_entry_does_not_manufacture_a_klass_result():
    helper = Asm(HELPER).raw('83b9e400000000').je(EXPORT).ret()
    il = sample(Asm(ENTRY).call(HELPER).ret().assemble(), helper=helper.assemble(),
                exports={EXPORT: 'il2cpp_runtime_class_init'})
    lift = helper_call(il, {'RCX': Expr('typeof(Sample.Thing)', il.types[0], 'klass')})
    assert lift.regs['RAX']._unk
    assert len(lift.out) == 1 and 'typeof(Sample.Thing)' in lift.out[0][1]
    assert ' = ' not in lift.out[0][1]


def test_ordinary_class_init_named_method_keeps_all_arguments():
    from test_stack_args import make_call_lifter
    i32 = (0, 8 << 16)
    lift, ins = make_call_lifter([i32, i32], {'RCX': 'x', 'RDX': 'y'}, returns=i32, name='RunClassInit')
    lift._insn(ins, [ins], 0, None, ins.next_ip)
    assert 'RunClassInit(x, y)' in lift.out[0][1]


def test_resolved_icall_invalidates_all_volatile_registers():
    il = sample(Asm(ENTRY).call(HELPER).ret().assemble())
    il.rt_icall_resolve = HELPER
    il._icall_annotation = lambda s: {'text': 'Sample.Thing.Add', 'method': 0}
    lift = helper_call(il, {'RCX': Expr('&"Sample.Thing::Add()"', None, 'ptr')})
    assert lift.regs['RAX'].kind == 'fptr' and lift.regs['RAX']._mi == 0


def test_valid_jagged_ranks_survive_final_rendering():
    lines = ['return new int[n][];', 'return new int[n][,];', 'return new int[x, y][];']
    assert Decompiler(None)._fresh_array_brackets(lines) == lines
    assert Decompiler(None)._fresh_array_brackets(['return new int[n][][i];']) == ['return (new int[n][])[i];']


@pytest.mark.parametrize('op', ['f0830c2400', 'f0830c2401'])
def test_value_initializer_propagates_only_real_usage_slot_values(op):
    helper = Asm(HELPER).sub_rsp(40).call(OTHER).raw(op + '4883c428').ret()
    init = guard(Asm(ENTRY), HELPER).ret().assemble()
    il = sample(init, helper=helper.assemble())
    from test_stack_args import make_call_lifter
    lift, _ = make_call_lifter([], {})
    lift.__init__(il)
    code = Asm(ENTRY).lea_rcx(SLOT).call(OTHER).insns()
    for k, ins in enumerate(code):
        lift._insn(ins, code, k, None, code[-1].next_ip)
    assert (lift.regs['RAX'].kind == 'klass') == (op == 'f0830c2400')


def test_unproven_metadata_pointer_is_never_promoted_to_a_klass():
    helper = Asm(HELPER).sub_rsp(40).call(OTHER).raw('f0830c24004883c428').ret()
    il = sample(guard(Asm(ENTRY), HELPER).ret().assemble(), helper=helper.assemble())
    from test_stack_args import make_call_lifter
    lift, _ = make_call_lifter([], {'RCX': Expr('address', None, 'ptr')})
    lift.__init__(il)
    call = Asm(ENTRY).call(OTHER).insns()[0]
    lift._insn(call, [call], 0, None, call.next_ip)
    assert lift.regs['RAX'].text != 'address'
    assert len(lift.out) == 1 and 'address' in lift.out[0][1]


def barrier_runtime(change=''):
    flag, cards = FLAG, FLAG + 8
    mark = (b'\x83\x3d' + struct.pack('<i', flag - HELPER - 7)
            + bytes.fromhex('004c8bc1743549c1e80c488d0d')
            + struct.pack('<i', (flag if change == 'overlap' else cards) - HELPER - 23)
            + bytes.fromhex('4181e0ffff1f00 418bc0 48c1e806 4183e03f 488d14c1 '
                            '0f0d0a 488b02 488bc8 4c0fabc1 f0480fb10a 75ef c3'))
    if change == 'wrong mark':
        mark = mark[:-2] + b'\xaa\xc3'
    export = Asm(EXPORT).raw('488bca498bd0' if change != 'wrong args' else '488bca498bd1').jmp(OTHER)
    store = Asm(OTHER).raw('488911' if change != 'wrong store' else '488901').jmp(HELPER)
    il = sample(Asm(ENTRY).call(HELPER).call(OTHER).ret().assemble(), helper=mark, other=store.assemble(),
                export=export.assemble(), exports={EXPORT: 'il2cpp_gc_wbarrier_set_field'})
    il.bin.sections[1].size = cards - SLOT + (1 << 18)
    if change == 'managed':
        il.addr_candidates[HELPER] = [('method', 0)]
    return il


@pytest.mark.parametrize('change', ['', 'overlap', 'wrong args', 'wrong store', 'wrong mark', 'managed'])
def test_only_proven_mark_leaves_skip_the_store(change):
    il = barrier_runtime(change)
    lift = Lifter(il)
    if change:
        assert HELPER not in lift.rt_wbarrier
    else:
        assert lift.rt_wbarrier == {HELPER, OTHER}
        args = {'RCX': Expr('&this.name', None, 'ptr'), 'RDX': 'stale'}
        lift = helper_call(il, args)
        assert not lift.out and lift.regs['RAX']._unk
        lift.regs.update(RCX=Expr('&this.name', None, 'ptr'), RDX=Expr('nextValue'))
        call = Asm(ENTRY).call(OTHER).insns()[0]
        lift.out.append((0, 'this.name = oldValue;', None))
        lift._insn(call, [call], 0, None, call.next_ip)
        assert [text for _, text, _ in lift.out] == ['this.name = oldValue;', 'this.name = nextValue;']


def test_two_native_stores_to_the_same_address_are_not_one_gc_mark():
    from test_native_values import lifter, execute
    lift = lifter()
    lift.regs.update(RBX=Expr('this', None, 'obj'), RDX=Expr('value'))
    execute(lift, '4889532048895320')
    assert len(lift.out) == 2 and lift.out[0][1] == lift.out[1][1]


@pytest.mark.parametrize('change', [
    '', 'clear', 'object', 'metadata', 'core', 'registered', 'returning', 'api', 'partial',
])
def test_throw_wrapper_must_prove_both_clears_and_the_exported_raise_target(change):
    from il2cpp.prelude import IncompleteLift
    clear = ENTRY + 0x700
    body = Asm(ENTRY).call(HELPER).raw('488b5c2420').assemble()  # no fallthrough past the restore
    wrapper = (Asm(HELPER).raw('48895c2408 57 4883ec20 488bf9 488bda 4883c138').call(clear)
               .raw('488d4f40').call(clear)
               .raw('488bd1' if change == 'metadata' else '488bd3')
               .raw('488bcb' if change == 'object' else '488bcf')
               .call(OTHER if change != 'core' else clear).raw('c3' if change == 'returning' else 'cc'))
    api = Asm(EXPORT).sub_rsp(40).raw('33d2').call(OTHER if change != 'api' else clear).raw('cc')
    il = sample(body, helper=wrapper.assemble(), other=b'\xcc', export=api.assemble(),
                exports={EXPORT: 'il2cpp_raise_exception'})
    data = bytearray(il.bin.d)
    data[clear-ENTRY:clear-ENTRY+8] = bytes.fromhex('48c70100000000c3' if change != 'clear' else '48c70101000000c3')
    il.bin.d = bytes(data)
    if change == 'registered':
        il.addr_candidates[HELPER] = [('method', 0)]
    if change == 'partial':
        il.bin.sections[0].rawsize = HELPER - ENTRY + len(wrapper.assemble()) - 1
    lift = Lifter(il)
    dec = Decompiler(lift)
    method = il.meta.methods[0]
    if change:
        with pytest.raises(IncompleteLift, match='truncated'):
            dec._decode(method)
    else:
        seq, skip = dec._decode(method)
        assert len(seq) == 1 and seq[0].is_call_near
        dec.entry_ip, dec.last_ip = seq[0].ip, seq[-1].next_ip
        blocks, _ = dec._make_blocks(seq, skip)
        assert blocks[0].term == ('stop',)
        lift.regs = {'RCX': Expr('exception', (0, 0x12 << 16), 'obj')}
        lift.out, lift._u = [], 0
        lift._insn(seq[0], seq, 0, None, seq[-1].next_ip)
        assert lift.out == [(ENTRY, 'throw exception;', None)]


def raising_runtime(message, change):
    corlib, lookup, new, init, raise_core = range(0x1100, 0x1600, 0x100)
    getter, empty, shim, wrapper = 0x1600, 0x1700, 0x1800, 0x1900
    apis = {0x1a00: 'il2cpp_get_corlib', 0x1b00: 'il2cpp_class_from_name',
            0x1c00: 'il2cpp_object_new', 0x1d00: 'il2cpp_runtime_object_init',
            EXPORT: 'il2cpp_raise_exception'}
    body = Asm(ENTRY)
    if change != 'unsampled':
        body.call(HELPER)
    outer = Asm(HELPER).sub_rsp(40).call(shim if message else wrapper)
    export = Asm(EXPORT).sub_rsp(40).raw('33d2').call(raise_core).raw('cc')
    il = sample(body.ret().assemble(), helper=outer.raw('cc').assemble(), exports=apis, export=export.assemble())
    name = 'NullReferenceException' if message else 'IndexOutOfRangeException'
    literals = b'System\0' + name.encode() + b'\0'
    il.bin.sections.append(Section('ro', 0x4000, len(literals), len(il.bin.d), len(literals), 0x40000040))
    data = bytearray(il.bin.d + literals)

    def install(a):
        code = a.assemble()
        data[a.base-ENTRY:a.base-ENTRY+len(code)] = code

    for addr, dest in zip(apis, [corlib, lookup, new, init]):
        install(Asm(addr).jmp(dest))
        install(Asm(dest).ret())
    install(Asm(raise_core).raw('cc'))
    install(Asm(empty).raw('33c0 488901 48894108 488bc1 c3'))
    install(Asm(shim).sub_rsp(56).lea_rcx_rsp(32).call(empty).raw('488bc8').call(wrapper).raw('cc'))
    install(Asm(wrapper).sub_rsp(40).call(getter).raw('488bc8 33d2').call(raise_core).raw('cc'))
    if message:
        a = Asm(getter).raw('48895c2408 57 4883ec20 488bf9')
    else:
        a = Asm(getter).raw('4053 4883ec30 33c0 4889442420 4889442428')
    start = getter + len(a.assemble())
    a.call(corlib)
    a.items.append(('rip', (bytes.fromhex('4c8d05'), 0x4007, b'')))
    a.raw('488bc8')
    a.items.append(('rip', (bytes.fromhex('488d15'), 0x4000, b'')))
    a.call(lookup).raw('488bc8').call(new).raw('488bc8 488bd8').call(init)
    if message:
        a.raw('48837f0800 7602 cccc 488bc3 488b5c2430 4883c420 5f c3')
    else:
        a.raw('48837c242800 7602 cccc 488bc3 4883c430 5b c3')
    install(a)
    corrupt = {'corlib': start+1, 'name register': start+5, 'image': start+14,
               'lookup': start+23, 'allocation': start+31, 'initialization': start+42,
               'saved object': start+40, 'condition': start+46, 'raised object': wrapper+11,
               'raise': wrapper+15, 'returning': wrapper+19, 'wrong export': EXPORT+7,
               'message': empty+7, 'other view': shim+16, 'return': getter+len(a.assemble())-1}
    if change in corrupt:
        data[corrupt[change]-ENTRY] ^= 1
    if change == 'unrelated name':
        data[-2] = ord('X')
    if change == 'other namespace':
        data[-len(literals)] = ord('s')
    if change == 'managed':
        il.addr_candidates[getter] = [('method', 0)]
    if change == 'absent':
        del il.bin.exports[0x1b00]
    il.bin.d = bytes(data)
    return il, name


@pytest.mark.parametrize('message', [True, False])
@pytest.mark.parametrize('change', ['', 'unsampled', 'corlib', 'name register', 'image', 'lookup',
                                    'allocation', 'initialization', 'saved object', 'condition',
                                    'raised object', 'raise', 'returning', 'wrong export', 'return',
                                    'unrelated name', 'other namespace', 'managed', 'absent'])
def test_named_raise_requires_system_class_construction_and_raised_object_identity(message, change):
    il, name = raising_runtime(message, change)
    lift = Lifter(il)
    if change in ('', 'unsampled'):
        assert lift._call_name(HELPER) == 'raise_' + name
        assert [s for _, s, _ in helper_call(il, {}).out] == ['throw new System.%s();' % name]
    else:
        assert lift._call_name(HELPER) == 'sub_2000'


@pytest.mark.parametrize('change', ['message', 'other view'])
def test_null_reference_message_must_be_empty(change):
    il, _ = raising_runtime(True, change)
    assert Lifter(il)._call_name(HELPER) == 'sub_2000'


def test_unsampled_array_and_jump_alias_have_the_same_identity():
    il = array_runtime()
    il.meta.images = []
    alias = Asm(ENTRY + 64).jmp(HELPER).assemble()
    il.bin.d = il.bin.d[:64] + alias + il.bin.d[64 + len(alias):]
    lift = Lifter(il)
    assert lift._call_name(ENTRY + 64) == lift._call_name(HELPER) == 'il2cpp_array_new_specific'
    assert lift.rt_arrnew == {HELPER, ENTRY + 64}


def test_named_raise_jump_alias_keeps_the_same_throw():
    il, name = raising_runtime(False, 'unsampled')
    alias = Asm(ENTRY + 64).jmp(HELPER).assemble()
    il.bin.d = il.bin.d[:64] + alias + il.bin.d[64 + len(alias):]
    lift = Lifter(il)
    assert lift._named_raise_throw(ENTRY + 64, lift._call_name(ENTRY + 64)) == 'System.' + name


def message_getter(getter, corlib, factory):
    a = Asm(getter).raw('4053 4883ec20 488bd9').call(corlib).raw('488bc8')
    a.items.append(('rip', (bytes.fromhex('4c8d05'), 0x4007, b'')))
    a.raw('4c8bcb')
    a.items.append(('rip', (bytes.fromhex('488d15'), 0x4000, b'')))
    return a.raw('4883c420 5b').jmp(factory)


@pytest.mark.parametrize('change', ['', 'slot', 'type', 'mutable', 'target', 'ambiguous', 'not exception'])
def test_message_factory_returns_a_typed_exception_not_a_nonreturning_call(change):
    corlib, factory = 0x1100, 0x1200
    text = b'System\0OverflowException\0bad "amount"\n\0'
    message = 0x4000 + text.index(b'bad')
    wrapper = Asm(HELPER)
    reg = '488d15' if change == 'slot' else '488d0d'
    wrapper.items.append(('rip', (bytes.fromhex(reg), message, b'')))
    wrapper.jmp(OTHER)
    il = sample(Asm(ENTRY).call(HELPER).ret().assemble(), helper=wrapper.assemble(),
                other=message_getter(OTHER, corlib, factory).assemble(),
                exports={0x1a00: 'il2cpp_get_corlib', 0x1b00: 'il2cpp_exception_from_name_msg'})
    il.bin.sections.append(Section('ro', 0x4000, len(text), len(il.bin.d), len(text),
                                   0xc0000040 if change == 'mutable' else 0x40000040))
    data = bytearray(il.bin.d + text)
    for item in (Asm(0x1a00).jmp(corlib), Asm(0x1b00).jmp(factory + (change == 'target'))):
        seq = item.assemble()
        data[item.base-ENTRY:item.base-ENTRY+len(seq)] = seq
    il.bin.d = bytes(data)
    td = il.meta.typedefs[0]
    td.name, td.namespace, td.index = 'OverflowException' if change != 'type' else 'Error', 'System', 0
    if change == 'ambiguous':
        il.meta.typedefs.append(td)
    il.base_chain_tds = lambda i: (0,) if change == 'not exception' else (0, 1)
    il.typedef_full = lambda i: ('System.OverflowException', 'System.Exception')[i]
    result = helper_call(il, {})
    if change:
        assert not any('new System.OverflowException' in s for _, s, _ in result.out)
    else:
        assert result.regs['RAX'].ty == il.types[0]
        assert result.out[0][1] == r'var t0 = new System.OverflowException("bad \"amount\"\n");'
        assert not result._call_stops(HELPER)


@pytest.mark.parametrize('change', [
    '', 'object class', 'message', 'exception', 'method info', 'raise', 'epilogue',
    'wrong namespace', 'wrong name', 'mutable text', 'unregistered getter', 'different factory',
    'wrong image', 'managed', 'missing bytes',
])
def test_invalid_cast_throw_requires_the_complete_nonreturning_chain(change):
    from iced_x86 import Mnemonic
    corlib, factory, getter, fmt, chars, core = range(0x1100, 0x1700, 0x100)
    name = b'InvalidCastException\0'
    api = Asm(EXPORT).sub_rsp(40).raw('33d2').call(core).raw('cc')
    exports = {0x1a00: 'il2cpp_get_corlib', 0x1b00: 'il2cpp_exception_from_name_msg',
               EXPORT: 'il2cpp_raise_exception'}
    body = Asm(ENTRY).call(HELPER).raw('90 b807000000 c3')
    helper = (Asm(HELPER).sub_rsp(72).raw('4c8bc2 488b11 488b5240').lea_rcx_rsp(32)
              .call(fmt).raw('90').lea_rcx_rsp(32).call(chars).raw('488bc8').call(OTHER)
              .raw('33d2 488bc8').call(core).raw('cc'))
    il = sample(body.assemble(), helper=helper.assemble(), other=Asm(OTHER).jmp(getter).assemble(),
                export=api.assemble(), exports=exports)
    a = message_getter(getter, corlib, factory)
    text = b'System\0' + name
    ro = Section('ro', 0x4000, len(text), len(il.bin.d), len(text), 0x40000040)
    il.bin.sections.append(ro)
    data = bytearray(il.bin.d + text)
    for routine in [a, Asm(0x1a00).jmp(corlib), Asm(0x1b00).jmp(factory),
                    Asm(fmt).ret(), Asm(chars).ret(), Asm(factory).ret(), Asm(corlib).ret()]:
        machine = routine.assemble()
        data[routine.base-ENTRY:routine.base-ENTRY+len(machine)] = machine
    corrupt = {'object class': HELPER+13, 'message': HELPER+37, 'exception': HELPER+47,
               'method info': HELPER+44, 'raise': HELPER+49, 'epilogue': HELPER+53,
               'different factory': getter+40, 'wrong image': getter+10,
               'wrong name': 0x4007, 'wrong namespace': 0x4000}
    if change in corrupt:
        data[il.bin.va2off(corrupt[change])] ^= 1
    if change == 'unregistered getter':
        del il.bin.exports[0x1b00]
    if change == 'mutable text':
        ro.chars |= 0x80000000
    if change == 'managed':
        il.addr_candidates[getter] = [('method', 0)]
    if change == 'missing bytes':
        ro.rawsize -= 1
    il.bin.d = bytes(data)
    lift = Lifter(il)
    dec = Decompiler(lift)
    seq, skip = dec._decode(il.meta.methods[0])
    if change:
        assert seq[-1].mnemonic == Mnemonic.RET and lift._call_name(HELPER) == 'sub_2000'
    else:
        assert len(seq) == 1 and seq[0].is_call_near
        dec.entry_ip, dec.last_ip = ENTRY, seq[-1].next_ip
        assert dec._make_blocks(seq, skip)[0][0].term == ('stop',)
        assert [s for _, s, _ in helper_call(il, {}).out] == ['throw new System.InvalidCastException();']


@pytest.mark.parametrize('change', ['', 'unsealed', 'other source', 'nonzero', 'inverted'])
def test_exact_class_selection_preserves_nulls_and_requires_a_sealed_target(tmp_path, change):
    from il2cpp import demo
    from il2cpp.cli import _load_runtime, find_game_files
    from test_computed_values import execute
    demo.write_demo(tmp_path)
    meta, template = _load_runtime(*find_game_files(tmp_path), False)
    method = meta.methods[2]
    method.addr = ENTRY
    param = meta.method_params(method)[0]
    param.name, param.type = 'value', len(template.types)
    template.types.append((0, 0x1c << 16))
    if change != 'unsealed':
        meta.typedefs[1].flags |= 0x100
    seq = (Asm(ENTRY).raw('ba01000000' if change == 'nonzero' else '31d2')
           .raw('4885c9').je('done').mov_rax_rip(SLOT).raw('483901'))
    seq.raw({'other source': '490f44d0', 'inverted': '480f45d1'}.get(change, '480f44d1'))
    seq.label('done').raw('4885d2 0f95c0 c3')
    il = sample(seq.assemble())
    il.meta, il.types, il.field_offsets = meta, template.types, template.field_offsets
    il.decode_slot = lambda va: (dict(kind=1, idx=1, type=il.types[1], td=1, text='typeof(Demo.ScoreBoard)')
                                 if va == SLOT else None)
    body = '\n'.join(Decompiler(Lifter(il)).lift_method(method, meta.typedefs[0]))
    if change:
        assert ' as Demo.ScoreBoard' not in body
        return
    assert 'getClass()' not in body and ' as Demo.ScoreBoard' in body, body
    execute(tmp_path, 'namespace Demo { sealed class ScoreBoard {} } class Program { static bool Is(object value){' +
            body + '''}
        static void Main(){
            if(Is(null) || Is(new object()) || !Is(new Demo.ScoreBoard())) throw new Exception();
        }
    }''')


@pytest.mark.parametrize('helper', ['B_DISPATCH', 'ISINST_BODY', 'IFACE_RESOLVE_BODY'])
def test_runtime_signatures_cannot_fit_into_a_truncated_function(helper):
    import test_recovery_followup as examples
    code = getattr(examples, helper)
    il = sample(Asm(ENTRY).call(HELPER).ret().assemble(), helper=code)
    il.bin.sections[0].size = HELPER - ENTRY + len(code)
    il.function_extent = lambda addr: (addr, addr + len(code) + 7)
    lift = Lifter(il)
    assert HELPER not in lift.rt_iface
    assert HELPER not in lift.rt_isinst
    assert HELPER not in lift.rt_names


@pytest.mark.parametrize('actual_mark', [True, False])
def test_compare_exchange_cannot_drop_an_arbitrary_second_call(actual_mark):
    il = barrier_runtime()
    addr = ENTRY + 128
    body = Asm(addr).raw('40534883ec20498bd8498bc0f0480fb111480f45d8')
    code = body.call(HELPER if actual_mark else OTHER).raw('488bc34883c4205bc3').assemble()
    il.bin.d = il.bin.d[:128] + code + il.bin.d[128+len(code):]
    lift = Lifter(il)
    lift._call_name(addr)
    assert (addr in lift.rt_interlocked) == actual_mark


def test_metadata_guard_accepts_equivalent_jump_wrappers():
    code = guard(guard(Asm(ENTRY), HELPER), OTHER, 'end2').ret()
    il = sample(code.assemble(), helper=Asm(HELPER).jmp(OTHER).assemble())
    lift = Lifter(il)
    assert lift.rt_init_meta == HELPER
    assert Decompiler(lift)._guards(code.insns()) == {i.ip for i in code.insns()[:-1]}


def put_strings(il, values):
    data = bytearray(il.bin.d)
    for offset, text in values.items():
        start = il.bin.va2off(SLOT + offset)
        raw = text.encode() + b'\0'
        data[start:start+len(raw)] = raw
    il.bin.d = bytes(data)


@pytest.mark.parametrize('change', ['ok', 'thunk', 'wrong namespace', 'not exported', 'wrong helper',
                                    'wrong register', 'other writer', 'byte writer', 'word writer',
                                    'word straddle', 'dword straddle', 'qword straddle', 'truncated',
                                    'ambiguous', 'readonly', 'side entry', 'partial cell'])
def test_runtime_class_cache_requires_the_actual_lookup_and_one_writer(change):
    a = Asm(ENTRY)
    if change == 'side entry':
        a.jne('lookup')
    for opcode, value in [('4c8d05', SLOT+16), ('488d15', SLOT+32), ('488b0d', SLOT+48)]:
        a.items.append(('rip', (bytes.fromhex(opcode), value, b'')))
    a.label('lookup').call(OTHER if change in ('wrong helper', 'thunk') else HELPER)
    a.items.append(('rip', (bytes.fromhex('48891d' if change == 'wrong register' else '488905'), FLAG, b'')))
    if change == 'other writer':
        a.mov_rip_rax(FLAG)
    if change == 'byte writer':
        a.st_b(FLAG+4)
    if change == 'word writer':
        a.items.append(('rip', (bytes.fromhex('66c705'), FLAG+6, b'\x10\x00')))
    if change == 'word straddle':
        a.items.append(('rip', (bytes.fromhex('668905'), FLAG-1, b'')))
    if change == 'dword straddle':
        a.items.append(('rip', (bytes.fromhex('c705'), FLAG-3, bytes(4))))
    if change == 'qword straddle':
        a.items.append(('rip', (bytes.fromhex('48c705'), FLAG-7, bytes(4))))
    il = sample(a.ret().assemble(), helper=Asm(HELPER).jmp(OTHER).assemble() if change == 'thunk' else b'\xc3',
                exports={} if change == 'not exported' else {HELPER: 'il2cpp_class_from_name'})
    put_strings(il, {16: 'Thing', 32: 'Other' if change == 'wrong namespace' else 'Sample'})
    if change == 'truncated':
        il.bin.sections[0].size = len(a.assemble()) - 2
    if change == 'ambiguous':
        il.meta.typedefs *= 2
    if change == 'readonly':
        il.bin.sections[1].chars = 0x40000040
    if change == 'partial cell':
        il.bin.sections[1].size = FLAG - SLOT + 4
    assert il.decode_slot(FLAG) is None
    il.scan_runtime_class_cache()
    if change in ('ok', 'thunk'):
        assert il.decode_slot(FLAG)['text'] == 'typeof(Sample.Thing)'
        il.bin.exports.clear()
        il.scan_runtime_class_cache()
    assert il.decode_slot(FLAG) is None and not il.bss_usage_map


@pytest.mark.parametrize('extra', ['none', 'invalid signature', 'second helper', 'other writer', 'short',
                                   'managed', 'unmapped helper', 'wrong export', 'readonly', 'data cell'])
def test_icall_cache_validates_signatures_before_counting_and_traces_writers(extra):
    a = Asm(ENTRY).lea_rcx(SLOT+16).call(FLAG if extra == 'unmapped helper' else HELPER)
    a.mov_rip_rax(SLOT if extra == 'data cell' else FLAG)
    if extra in ('invalid signature', 'second helper'):
        for cell in (FLAG+8, FLAG+16):
            a.lea_rcx(SLOT+64).call(OTHER).mov_rip_rax(cell)
    elif extra == 'other writer':
        a.mov_rip_rax(FLAG)
    il = sample(a.ret().assemble())
    if extra == 'short':
        il.bin.sections[0].size = il.bin.sections[0].rawsize = len(a.assemble())
        il.bin.sections.append(Section('.helpers', HELPER, 1, HELPER-ENTRY, 1, 0x60000020))
    if extra == 'managed':
        il.addr_candidates[HELPER] = [('method', 0)]
    if extra == 'wrong export':
        il.bin.exports[HELPER] = 'other_export'
    if extra == 'readonly':
        il.bin.sections[1].chars = 0x40000040
    put_strings(il, {16: 'Sample.Thing::Add(System.Int32)',
                     64: 'Sample.Thing::Other()' if extra == 'second helper' else 'Sample::Bad(,)'})
    il.scan_icall_cache()
    if extra == 'second helper':
        assert il.rt_icall_resolve is None
    if extra not in ('none', 'invalid signature', 'short'):
        assert not il.icall_cells and il.decode_slot(FLAG) is None
    else:
        assert il.icall_cells == {FLAG: 'Sample.Thing::Add(System.Int32)'}


@pytest.mark.parametrize('sig', ['A::Bad(,)', 'A::Bad(T,)', 'A::Bad(List<T)', 'A::Bad(T[>)',
                                  'A::Bad(T))', 'A::Bad((T)', 'A::Bad(T,,U)', '::Bad()', 'A::()',
                                  'A::X::Z()', 'A::M(  ,T)', 'A::M(T<,U>)'])
def test_malformed_icall_arguments_are_not_an_arity_proof(sig):
    assert Il2Cpp._icall_sig_params(sig) is None


@pytest.mark.parametrize('code,expected', [
    ('458bca', 'write'), ('4531c9', 'write'), ('4589ca', 'read'), ('410fc1c1', 'read'),
    ('4901c1', 'read'), ('41d1e9', 'read'), ('4c0f44ca', 'read'),
])
def test_r9_dataflow_covers_aliases_and_read_modify_writes(code, expected):
    assert Lifter._r9_touch(Asm().raw(code).insns()[0]) == expected


@pytest.mark.parametrize('shape', ['immediate', 'moves', 'xor', 'test', 'saved', 'overwritten',
                                   'partial', 'other register', 'clobber', 'volatile call', 'wrong edge',
                                   'flag write', 'class changed', 'side entry', 'result helper',
                                   'segment', 'wrong size', 'cold effect', 'alternate flag entry'])
def test_class_guard_preserves_interleaved_moves_and_requires_zero_and_single_entry(shape):
    from il2cpp.initguard import runtime_guards
    a = Asm(ENTRY)
    if shape == 'side entry':
        a.je('gap')
    if shape == 'alternate flag entry':
        a.je('branch')
    if shape in ('test', 'wrong edge'):
        a.raw('85c0')
        (a.jne if shape == 'test' else a.je)('exit')
    elif shape == 'saved':
        a.raw('31db').call(OTHER)
    elif shape == 'partial':
        a.raw('6631c0')
    elif shape == 'other register':
        a.raw('31d2')
    else:
        a.xor_eax_eax()
    if shape == 'volatile call':
        a.call(OTHER)
    if shape == 'clobber':
        a.raw('f7e2')  # mul edx writes eax implicitly
    if shape == 'overwritten':
        a.raw('b401')  # ah changes the compared dword
    a.items.append(('rip', (bytes.fromhex('488b0d'), SLOT, b'')))
    a.label('gap')
    if shape in ('moves', 'immediate'):
        a.raw('8b7e10 4889542420')
    if shape == 'class changed':
        a.raw('b102')
    a.label('cmp')
    a.raw({'immediate':'83b9e400000000', 'moves':'83b9e400000000',
           'saved':'3999e4000000', 'wrong size':'6683b9e400000000',
           'segment':'6583b9e400000000'}.get(shape,'3981e4000000'))
    if shape == 'moves':
        a.raw('0fb65714')
    elif shape == 'flag write':
        a.raw('85db')
    a.label('branch').jne('exit').call(EXPORT)
    if shape == 'cold effect':
        a.raw('ff4310')
    a.label('exit').ret()
    il = sample(a.assemble(), exports={EXPORT:'il2cpp_runtime_class_init'})
    lift = Lifter(il)
    if shape == 'result helper':
        lift.rt_class_result.add(EXPORT)
    skip = runtime_guards(lift, a.insns())
    expected = {a.addr_of('cmp'), a.addr_of('branch')} if shape in (
        'immediate', 'moves', 'xor', 'test', 'saved') else set()
    assert skip == expected


def test_argument_read_in_a_class_guard_gap_is_evaluated_before_the_constructor(tmp_path):
    from il2cpp import demo
    from il2cpp.cli import _load_runtime, find_game_files
    from test_computed_values import execute
    a = Asm(ENTRY).raw('53 4883ec20 488bd9')
    a.items.append(('rip', (bytes.fromhex('488b0d'), SLOT, b'')))
    a.raw('8b5b10 83b9e400000000').jne('end').call(EXPORT).label('end')
    a.raw('8bc3 4883c420 5b c3')
    il = sample(a.assemble(), exports={EXPORT:'il2cpp_runtime_class_init'})
    demo.write_demo(tmp_path)
    meta, runtime = _load_runtime(*find_game_files(tmp_path), False)
    il.meta, il.types, il.field_offsets = meta, runtime.types, runtime.field_offsets
    method = meta.methods[6]
    method.addr = ENTRY
    body = '\n'.join(Decompiler(Lifter(il)).lift_method(method, meta.typedefs[1]))
    assert 'initialized' not in body and body.index('this.score') < body.index('RunClassConstructor'), body
    execute(tmp_path, """namespace Demo {
        static class ScoreRules { static ScoreRules(){ScoreBoard.instance.score=87;} }
        class ScoreBoard {
            internal static ScoreBoard instance;
            internal int score;
            int Get(){""" + body + """}
            static void Main(){
                instance=new ScoreBoard{score=42};
                if(instance.Get()!=42||instance.Get()!=87)throw new Exception("initialization order");
            }
        }
    }""")


@pytest.mark.parametrize('change', ['', 'dead float', 'live flags', 'live carry', 'live integer', 'live float',
                                    'live float argument', 'partial overwrite', 'float return',
                                    'other class', 'other value', 'extra store', 'wrong target',
                                    'side entry', 'no reload'])
def test_class_guard_over_a_join_requires_private_code_and_dead_scratch(tmp_path, change):
    from il2cpp import demo
    from il2cpp.cli import find_game_files, _load_runtime
    a = Asm(ENTRY).raw('8bd1')
    if 'float' in change:
        a.raw('660fefc0')
    a.mov_rax_rip(SLOT)
    if change == 'side entry':
        a.raw('85c9').je('init')
    a.jmp('gate').label('gate').raw('83b8e4000000' + ('01' if change == 'other value' else '00'))
    a.jne('ready').label('init').raw('488bc8')
    if change == 'extra store':
        a.raw('c744242801000000')
    a.call(OTHER if change == 'wrong target' else EXPORT)
    if change != 'no reload':
        a.mov_rax_rip(SLOT + (8 if change == 'other class' else 0))
    a.label('ready').raw({'live flags': '0f94c3', 'live carry': 'ffc3 0f92c3', 'live integer': '8bda',
                          'live float': 'f30f2cd8', 'dead float': '660fefc0 f30f2cd8',
                          'partial overwrite': 'b201 8bda'}.get(change, ''))
    if change != 'float return':
        a.raw('488bc8').call(OTHER if change == 'live float argument' else EXPORT).raw('b82a000000')
    a.ret()
    il = sample(a.assemble(), exports={EXPORT: 'il2cpp_runtime_class_init'})
    raw = bytearray(il.bin.d)
    struct.pack_into('<Q', raw, il.bin.va2off(SLOT+8), 0x20000003)
    il.bin.d = bytes(raw)
    demo.write_demo(tmp_path)
    meta, template = _load_runtime(*find_game_files(tmp_path), False)
    il.meta, il.types, il.field_offsets = meta, template.types, template.field_offsets
    method = meta.methods[3]
    method.addr = ENTRY
    if change == 'float return':
        method.return_type = len(il.types)
        il.types.append((0, 12 << 16))
    d = Decompiler(Lifter(il))
    body = '\n'.join(d.lift_method(method, meta.typedefs[0]))
    guard = next(b for b in d.L._blocks if b.insns[0].ip == a.addr_of('gate'))
    if change in ('', 'dead float'):
        assert guard.term[0] != 'jcc' and body.count('RunClassConstructor') == 1, body
    else:
        assert guard.term[0] == 'jcc', body


@pytest.mark.parametrize('conflict', ['name', 'registered', 'duplicate export'])
def test_helper_name_alone_cannot_elide_a_real_call(conflict):
    from test_stack_args import make_call_lifter
    exports = {HELPER: 'il2cpp_runtime_class_init', OTHER: 'il2cpp_runtime_class_init'}
    il = sample(b'\xc3', exports=exports if conflict == 'duplicate export' else {})
    lift, ins = make_call_lifter([], {'RCX': Expr('typeof(Sample.Thing)', il.types[0], 'klass')})
    lift.__init__(il)
    if conflict == 'registered':
        il.addr_candidates[HELPER] = [('method', 0)]
        lift.rt_names[HELPER] = 'il2cpp_runtime_class_init'
        from il2cpp.initguard import is_class_initializer
        assert not is_class_initializer(lift, HELPER)
        return
    if conflict == 'name':
        lift._call_name = lambda target: 'il2cpp_runtime_class_init'
    lift._call(ins, None)
    assert lift.out and all('RunClassConstructor' not in text for _, text, _ in lift.out)
    lift.regs['RCX'] = Expr('typeof(Sample.Thing)', il.types[0], 'klass')
    lift._current_method = NS(return_type=1)
    il.types.append((0, 1 << 16))
    lift.out.clear()
    jump = Asm(ENTRY).jmp(HELPER).insns()
    lift._direct_tail(jump[0], jump, None)
    assert lift.out and all('RunClassConstructor' not in text for _, text, _ in lift.out)


@pytest.mark.parametrize('operation,after', [
    ('488b03', ''),                   # reading through a nullable reference can throw
    ('48895c2428', '488b442428'),     # writes observable in a caller slot
    ('c644242003', '8b442420'),       # partial write
    ('4883ec10', '4883c410'),         # changes the frame on one edge
    ('8bda', '8bc3'),                 # changes the returned value
    ('31db', '8bc3'),
    ('8bda', '83cb01 8bc3'),
])
def test_metadata_initializer_keeps_other_conditional_effects(operation, after):
    from il2cpp.initguard import runtime_guards
    a = guard(Asm(ENTRY), HELPER)
    # Supply a real definition, then a second flag guarding the operation.
    a.raw('bb05000000').cmp_b(FLAG+1).jne('done').raw(operation)
    a.lea_rcx(SLOT).call(HELPER).st_b(FLAG+1).label('done').raw(after).ret()
    lift = Lifter(sample(a.assemble()))
    assert lift.rt_init_meta == HELPER
    seq = a.insns()
    assert runtime_guards(lift, seq) == {i.ip for i in seq[:5]}


@pytest.mark.parametrize('case', ['direct', 'two paths', 'backedge', 'partial', 'conflict', 'side entry',
                                  'branch into body', 'untouched', 'shifted', 'volatile', 'nonzero'])
def test_byte_initializer_needs_zero_from_every_path(case):
    from il2cpp.initguard import runtime_guards
    a=Asm(ENTRY)
    if case == 'side entry':
        a.je('test')
    if case != 'untouched':
        a.raw('31c0' if case == 'volatile' else 'bb01000000' if case == 'nonzero' else '31db')
    if case in ('two paths', 'conflict'):
        a.raw('85c9').jne('test').raw('31db' if case == 'two paths' else 'b301')
    if case == 'partial':
        a.raw('b301')
    if case == 'shifted':
        a.raw('48d3eb')
    if case == 'volatile':
        a.call(OTHER)
    if case == 'branch into body':
        a.je('inside')
    a.label('test')
    a.items.append(('rip', (bytes.fromhex('3805' if case == 'volatile' else '381d'), FLAG, b'')))
    a.jne('ready').lea_rcx(SLOT).label('inside').call(HELPER).st_b(FLAG).label('ready')
    if case == 'backedge':
        a.raw('ffce').jne('test')
    a.ret()
    lift = Lifter(sample(a.assemble()))
    valid = case in ('direct', 'two paths', 'backedge')
    seq = a.insns()
    ips = {i.ip for i in seq if a.addr_of('test') <= i.ip < a.addr_of('ready')}
    assert runtime_guards(lift, seq) == (ips if valid else set())
    if valid:
        assert not runtime_guards(lift, seq, {a.addr_of('test')})


@pytest.mark.parametrize('case', ['gpr', 'vector', 'klass', 'wrong value', 'clobber', 'overlap',
                                  'wrong slot', 'changed sp', 'other type', 'different klass', 'entry'])
def test_metadata_guard_only_omits_exact_restores(case):
    from il2cpp.initguard import runtime_guards
    a=Asm(ENTRY)
    if case == 'entry':
        a.je('test')
    a.raw('4c89442418 57 4883ec20')
    a.mov_rax_rip(SLOT)
    a.label('test').cmp_b(FLAG)
    if case == 'vector':
        a.raw('0f1002 0f29442420')
    if case == 'clobber':
        a.raw('41b001')
    if case == 'overlap':
        a.raw('c644244700')
    if case == 'changed sp':
        a.raw('53')
    a.label('branch').jne('ready').lea_rcx(SLOT).call(HELPER).label('restore')
    if case in ('klass', 'different klass', 'other type'):
        a.mov_rax_rip(SLOT if case == 'klass' else SLOT+8)
    else:
        a.raw({'wrong value':'4c8b4c2440', 'wrong slot':'4c8b442448', 'vector':'0f28442420'}.get(case,'4c8b442440'))
    a.st_b(FLAG).label('ready').ret()
    il = sample(a.assemble())
    data = bytearray(il.bin.d)
    struct.pack_into('<Q', data, il.bin.va2off(SLOT+8), 0x40000001 if case=='other type' else 0x20000001)
    il.bin.d = bytes(data)
    lift = Lifter(il)
    seq = a.insns()
    expected = {a.addr_of('test')} | {i.ip for i in seq if a.addr_of('branch')<=i.ip<a.addr_of('ready')}
    assert runtime_guards(lift, seq) == (expected if case in ('gpr','vector','klass') else set())


def array_getter(entry, corlib, factory):
    a = Asm(entry).raw('4883ec28').call(corlib).raw('488bc8')
    a.items.append(('rip', (bytes.fromhex('4c8d05'), 0x4007, b'')))
    a.raw('4533c9')
    a.items.append(('rip', (bytes.fromhex('488d15'), 0x4000, b'')))
    return a.raw('4883c428').jmp(factory)


def array_store_body(tmp_path, change=''):
    a = Asm(ENTRY).raw('53 56 57 4883ec20 488bda 488bf9')
    indexed = change.startswith('indexed')
    if indexed:
        a.raw('4963e8')
        if change == 'indexed read':
            a.raw('488b74e920')
    else:
        a.raw({'different index': '488b7128', 'without read': '488bf3',
               'short read': '8b7120'}.get(change, '488b7120'))
    if change == 'side entry':
        a.je('check')
    if change == 'indexed saved':
        a.raw('488bc2')
    a.raw('4885c9' if change=='guard' else '4885d2').je('store').label('check')
    a.raw('488b13' if change=='other class' else '488b11')
    a.raw({'other value':'488bcf','indexed saved':'488bc8','indexed stale':'488bc8'}.get(change,'488bcb'))
    a.raw('488b5248' if change=='offset' else '488b5240').call(HELPER)
    a.raw('4885c0')
    (a.jne if change=='reverse' else a.je)('fail')
    a.label('store')
    if indexed:
        if change == 'indexed restores':
            a.raw('488b742430 488bc3 4c8b542438')
        a.raw({'indexed scale':'48895caf20', 'indexed volatile':'4a895cc720',
               'indexed unaligned':'48895cef21', 'indexed short':'895cef20',
               'indexed other value':'488974ef20', 'indexed live':'4889c3 48895cef20'}.get(change,'48895cef20'))
    else:
        a.raw({'store':'48897720', 'receiver':'48895e20',
               'partial':'895f20', 'header':'48895f18'}.get(change,'48895f20'))
    if change == 'live':
        a.raw('488bd8')
    a.raw('488bc3' if indexed and change != 'indexed read' else '488bc6')
    a.raw('4883c420 5f 5e 5b c3')
    return lift_store(tmp_path, a, change, indexed=indexed)


def lift_store(tmp_path, a, change, *, indexed=False, loop=False):
    from il2cpp import demo
    from il2cpp.cli import _load_runtime, find_game_files
    corlib, factory, raise_fn = 0x1100, 0x1200, 0x1300
    a.label('fail').call(OTHER)
    if change == 'effect':
        a.raw('ff4310')
    a.raw('488bc8 31d2').call(raise_fn).raw('cc')
    end = array_getter(OTHER, corlib, factory)
    api = Asm(EXPORT).raw('4883ec28 33d2').call(raise_fn).raw('cc')
    image = {EXPORT:'il2cpp_raise_exception',0x1a00:'il2cpp_get_corlib',0x1b00:'il2cpp_exception_from_name_msg'}
    il = sample(a.assemble(), other=end.assemble(), export=api.assemble(), exports=image)
    text = b'System\0ArrayTypeMismatchException\0'
    il.bin.sections.append(Section('ro',0x4000,len(text),len(il.bin.d),len(text),
                                   0xc0000040 if change=='mutable' else 0x40000040))
    data = bytearray(il.bin.d+text)
    for code in (Asm(0x1a00).jmp(corlib), Asm(0x1b00).jmp(factory), Asm(corlib).ret(),
                 Asm(factory).ret(),Asm(raise_fn).ret()):
        raw=code.assemble()
        data[code.base-ENTRY:code.base-ENTRY+len(raw)]=raw
    for key,addr in [('name',0x4007), ('namespace',0x4000), ('factory',OTHER+34),
                     ('message',OTHER+21), ('corlib',OTHER+5)]:
        if change==key:
            data[il.bin.va2off(addr)] ^= 1
    il.bin.d = bytes(data)
    demo.write_demo(tmp_path)
    meta, template = _load_runtime(*find_game_files(tmp_path), False)
    il.meta, il.types, il.field_offsets = meta, template.types, template.field_offsets
    m = meta.methods[1]
    m.addr,m.return_type=ENTRY,1
    arg,value=meta.method_params(m)
    value.name,value.type='v',1
    arg.name,arg.type='rows',len(il.types)
    if loop:
        m.return_type = demo.VOID
        if loop == 'copy':
            value.type = arg.type
    if indexed:
        from il2cpp import ParamDef
        m.param_count, m.parameter_start = 3, len(meta.params)
        meta.params.extend((arg, value, ParamDef('i', 2, demo.INT)))
    il.types.append((0x8800,0x1d<<16))
    il.type_from_ptr=lambda p:il.types[1] if p==0x8800 else None
    if change == 'managed':
        il.addr_candidates[OTHER] = [('method',2)]
    l = Lifter(il)
    if change != 'unverified':
        l.rt_isinst.add(HELPER)
    return '\n'.join(Decompiler(l).lift_method(m,meta.typedefs[0]))


def test_checked_covariant_store_preserves_old_element_and_exception(tmp_path):
    from test_computed_values import execute
    body = array_store_body(tmp_path)
    assert 'sub_' not in body and 'byte*' not in body and body.count('] = v;')==1, body
    execute(tmp_path, '''namespace Demo {
        class ScoreBoard {}
        class Child:ScoreBoard {}
        class Program {
            static ScoreBoard Change(ScoreBoard[] rows,ScoreBoard v){''' + body + '''}
            static void Main(){
                var x=new ScoreBoard();var y=new Child();var a=new[]{x};
                if(Change(a,y)!=x||a[0]!=y||Change(a,null)!=y||a[0]!=null)throw new Exception("value");
                var b=new Child[]{y};
                try{Change(b,x);throw new Exception("mismatch");}catch(ArrayTypeMismatchException){}
                if(b[0]!=y||Change(b,null)!=y||b[0]!=null)throw new Exception("covariance");
                try{Change(null,x);throw new Exception();}catch(NullReferenceException){}
                try{Change(new ScoreBoard[0],y);throw new Exception();}catch(IndexOutOfRangeException){}
            }
        }
    }''')


@pytest.mark.parametrize('change', ['guard','side entry','other class','other value','offset','reverse',
                                    'store','receiver','partial','header','live','effect','name','namespace',
                                    'factory','message','corlib','managed','unverified','mutable',
                                    'different index','without read','short read'])
def test_element_store_guard_requires_the_same_array_and_exception(tmp_path, change):
    body = array_store_body(tmp_path, change)
    assert 'sub_' in body or 'byte*' in body, body


@pytest.mark.parametrize('change', ['', 'wrong type', 'wrong parent', 'namespace', 'name', 'mutable',
                                    'message', 'factory', 'managed', 'ambiguous', 'abstract', 'open'])
def test_array_mismatch_factory_returns_a_real_parameterless_exception(change):
    corlib, factory = 0x1100, 0x1200
    data = b'System\0ArrayTypeMismatchException\0'
    helper = array_getter(HELPER, corlib, factory)
    il = sample(Asm(ENTRY).call(HELPER).ret().assemble(), helper=helper.assemble(),
                exports={0x1a00: 'il2cpp_get_corlib', 0x1b00: 'il2cpp_exception_from_name_msg'})
    il.bin.sections.append(Section('ro', 0x4000, len(data), len(il.bin.d), len(data),
                                   0xc0000040 if change=='mutable' else 0x40000040))
    buf = bytearray(il.bin.d + data)
    for code in (Asm(0x1a00).jmp(corlib), Asm(0x1b00).jmp(factory), Asm(corlib).ret(), Asm(factory).ret()):
        raw = code.assemble()
        buf[code.base-ENTRY:code.base-ENTRY+len(raw)] = raw
    at = {'name': 0x4007, 'namespace': 0x4000, 'message': HELPER+21, 'factory': HELPER+34}.get(change)
    if at:
        buf[il.bin.va2off(at)] ^= 1
    il.bin.d = bytes(buf)
    td = il.meta.typedefs[0]
    td.namespace, td.name = 'System', 'ArrayTypeMismatchException'
    if change == 'wrong type':
        td.name = 'Error'
    if change == 'managed':
        il.addr_candidates[HELPER] = [('method', 0)]
    if change == 'ambiguous':
        il.meta.typedefs.append(td)
    if change == 'abstract':
        td.flags = 0x80
    if change == 'open':
        td.generic_container = 0
    il.base_chain_tds = lambda i: (0,) if change == 'wrong parent' else (0, 1)
    il.typedef_full = lambda i: ('System.ArrayTypeMismatchException', 'System.Exception')[i]
    lift = Lifter(il)
    if change:
        assert HELPER not in lift.rt_exceptions
        return
    assert lift.rt_exceptions[HELPER] == ('new System.ArrayTypeMismatchException()', il.types[0])
    assert not lift._call_stops(HELPER)
    assert helper_call(il, {}).regs['RAX'].ty == il.types[0]


@pytest.mark.parametrize('change', ['', 'duplicate export', 'managed', 'wrong export', 'mutable', 'unproven',
                                    'wrong literal', 'truncated', 'wrong type', 'open'])
def test_argument_null_export_requires_the_original_native_string(change):
    text = b'fieldName\0'
    il = sample(Asm(ENTRY).call(HELPER).ret().assemble(), exports={HELPER: 'il2cpp_get_exception_argument_null'})
    il.bin.sections.append(Section('ro', 0x4000, len(text), len(il.bin.d), len(text)-(change=='truncated'),
                                   0xc0000040 if change=='mutable' else 0x40000040))
    il.bin.d += text
    td = il.meta.typedefs[0]
    td.namespace, td.name = 'System', 'ArgumentNullException'
    if change == 'wrong type':
        td.name = 'ArgumentException'
    if change == 'open':
        td.generic_container = 0
    if change == 'duplicate export':
        il.bin.exports[OTHER] = il.bin.exports[HELPER]
    if change == 'managed':
        il.addr_to_method[HELPER] = ('method', 0)
    if change == 'wrong export':
        il.bin.exports[HELPER] = 'il2cpp_get_other_exception'
    il.base_chain_tds = lambda i: (0, 1)
    il.typedef_full = lambda i: ('System.ArgumentNullException', 'System.Exception')[i]
    arg = Expr('&"fieldName"', None, 'ptr')
    if change != 'unproven':
        arg._usage_slot = 0x4000 + (change == 'wrong literal')
    if change == 'managed':
        lift = Lifter(il)
        assert not getattr(lift, '_arg_null_api', None)
        return
    lift = helper_call(il, {'RCX': arg})
    if change:
        assert not any('new System.ArgumentNullException' in stmt for _, stmt, _ in lift.out)
    else:
        assert lift.out[0][1] == 'var t0 = new System.ArgumentNullException("fieldName");'
        assert lift.regs['RAX'].ty == il.types[0]


@pytest.mark.parametrize('change', ['', 'wrong api', 'cache', 'managed query', 'alias', 'executable data',
                                    'no export', 'wrong instruction', 'incomplete'])
def test_isinst_requires_the_assignability_api_and_the_full_native_body(change):
    from test_recovery_followup import ISINST_BODY
    code = bytearray(ISINST_BODY)
    body = Asm(ENTRY).call(HELPER).ret()
    # Only RIP-relative addresses vary. Both queries must visit the same cache.
    for off, target in [(40,0x1100), (113,0x1200), (167,0x1300), (193,0x1200), (214,SLOT)]:
        if change == 'cache' and off == 193:
            target += 1
        if change == 'alias' and off == 167:
            target = 0x1100
        if change == 'executable data' and off == 214:
            target = ENTRY
        struct.pack_into('<i',code,off,target-(HELPER+off+4))
    if change == 'wrong instruction':
        code[31] ^= 1
    api = Asm(EXPORT).jmp(0x1100 + (change=='wrong api'))
    il = sample(body.assemble(), helper=bytes(code), other=b'', export=api.assemble(),
                exports={} if change=='no export' else {EXPORT:'il2cpp_class_is_assignable_from'})
    if change == 'managed query':
        il.addr_candidates[0x1200] = [('method',0)]
    il.function_extent = lambda addr: (addr, addr+len(code)-(change=='incomplete'))
    assert (HELPER in Lifter(il).rt_isinst) == (not change)


@pytest.mark.parametrize('op0,op1', [('8b01','488b5040'), ('488b01','8b5040'), ('488d01','488b5040'),
                                      ('488b01','488d5040'), ('488b01','488b5048')])
def test_only_a_pair_of_full_pointer_reads_can_prove_an_element_class(op0, op1):
    from test_recovery_followup import execute, lifter
    il = sample(b'\xc3')
    arr = (0x7800, 0x1d << 16)
    il.meta.typedefs[0].is_enum = False
    il.type_from_ptr = lambda p: il.types[0] if p == arr[0] else None
    il.type_name = lambda t: 'Sample.Thing[]' if t == arr else 'Sample.Thing'
    lift = lifter(il=il)
    lift.meta = il.meta
    value = Expr('rows', arr, 'arr')
    value._newarr = True
    lift.regs['RCX'] = value
    execute(lift, '488b01 488b5040')
    assert lift.regs['RDX'].text == 'typeof(Sample.Thing)'
    execute(lift, op0+' '+op1)
    assert lift.regs['RDX'].kind != 'klass'


@pytest.mark.parametrize('change', ['indexed', 'indexed read', 'indexed saved', 'indexed restores', 'indexed stale',
                                    'indexed scale','indexed volatile',
                                    'indexed unaligned','indexed short','indexed other value','indexed live'])
def test_checked_indexed_store_needs_an_exact_element_and_a_saved_index(tmp_path, change):
    from test_computed_values import execute
    body = array_store_body(tmp_path, change)
    if change not in ('indexed','indexed read','indexed saved','indexed restores'):
        assert 'sub_' in body or 'byte*' in body, body
        return
    assert 'unsafe' not in body and 'sub_' not in body and body.count('] = v;')==1, body
    expected = 'x' if change=='indexed read' else 'y'
    execute(tmp_path, '''namespace Demo {
        class ScoreBoard {}
        class Child:ScoreBoard {}
        class Program {
            static ScoreBoard Put(ScoreBoard[] rows,ScoreBoard v,int i){''' + body + '''}
            static void Main(){
                var x=new ScoreBoard();var y=new Child();var a=new[]{x,x};
                if(Put(a,y,1)!=''' + expected + '''||a[0]!=x||a[1]!=y)throw new Exception("replace");
                var b=new Child[]{y};
                try{Put(b,x,0);throw new Exception("type");}catch(ArrayTypeMismatchException){}
                try{Put(b,x,1);throw new Exception("bounds first");}catch(IndexOutOfRangeException){}
                if(b[0]!=y)throw new Exception("changed");
                Put(b,null,0);
                if(b[0]!=null)throw new Exception("not cleared");
            }
        }
    }''')


@pytest.mark.parametrize('mode', ['copy','fill'])
@pytest.mark.parametrize('change', ['', 'offset','effect','unverified','clobbered','bad increment','wrong store'])
def test_reference_copy_and_fill_keep_every_covariant_store_and_prior_effect(tmp_path, mode, change):
    from test_computed_values import execute
    # RBX walks the destination payload; RDI holds the source value.
    a = Asm(ENTRY).raw('53 56 57 4156 4157 4883ec20 4531ff')
    a.raw('4c8bf2 4c8d6918' if mode == 'copy' else '4c8bf1')
    a.raw('44397918').je('exit')
    if mode == 'copy':
        a.raw('482bca 488bf1 488d5a20')
    else:
        a.raw('488bfa 488d5920')
    a.label('head')
    if mode == 'copy':
        a.raw('488b3c33')
    a.raw('4885ff').je('store').raw('498b16 488bcf')
    a.raw('488b5248' if change=='offset' else '488b5240').call(HELPER)
    a.raw('4885c0').je('fail').label('store')
    a.raw('488933' if change=='wrong store' else '48893b')
    if change == 'clobbered':
        a.raw('41b611')
    a.raw('41ffc7').raw('4883c304' if change=='bad increment' else '4883c308')
    a.raw('453b7d00' if mode=='copy' else '453b7e18')
    a.jne('head').label('exit').raw('4883c420 415f 415e 5f 5e 5b c3')
    body = lift_store(tmp_path, a, change, loop=mode)
    if change:
        assert 'sub_' in body or 'byte*' in body, body
        return
    assert 'unsafe' not in body and 'sub_' not in body and '] = ' in body, body
    if mode == 'copy':
        parameter = 'ScoreBoard[] v'
        checks = '''
            Apply(new[]{a,b}, dst);
            if(dst[0]!=a || dst[1]!=b)throw new Exception("contents");
            Apply(dst,dst);
            if(dst[0]!=a || dst[1]!=b)throw new Exception("alias");
            try{Apply(new ScoreBoard[]{b,other},dst);throw new Exception("copy type");}
            catch(ArrayTypeMismatchException){}
            if(dst[0]!=b || dst[1]!=b)throw new Exception("order");
            Apply(new ScoreBoard[]{null,null},dst);
        '''
    else:
        parameter = 'ScoreBoard v'
        checks = '''
            Apply(dst,a);
            if(dst[0]!=a || dst[1]!=a)throw new Exception("fill");
            try{Apply(dst,other);throw new Exception("fill type");}
            catch(ArrayTypeMismatchException){}
            if(dst[0]!=a || dst[1]!=a)throw new Exception("mutated");
            Apply(dst,null);
        '''
    execute(tmp_path, '''namespace Demo {
        class ScoreBoard {}
        class Child:ScoreBoard {}
        class Program {
            static void Apply(ScoreBoard[] rows,''' + parameter + '){' + body + '''}
            static void Main(){
                var a=new Child();var b=new Child();var other=new ScoreBoard();
                var dst=new Child[2];
                ''' + checks + '''
                if(dst[0]!=null || dst[1]!=null)throw new Exception("clear");
            }
        }
    }''')


@pytest.mark.parametrize('mi_reg,live_reg,expected', [
    ('rdx', 'R8', True),
    ('rdx', 'R9', True),
    ('r8', 'R9', True),
    ('r8', 'R8', True),
    ('r8', 'RDX', False),
    ('r8', 'ZMM1', False),
    ('r9', 'R8', False),
    ('r9', 'ZMM2', False),
    ('r9', 'R10', True),
    ('rdx', 'RBX', False),
    ('none', 'R8', False),
])
def test_dead_at_virtual_tail_only_discards_registers_past_method_info(mi_reg, live_reg, expected):
    from iced_x86 import Decoder, Register as IReg
    from il2cpp.cfg import Block
    from il2cpp.dec.ifaceprune import _dead_at
    # mov rcx,r14; mov r11,[r14]; mov rax,[r11+178h]; [mov mi,[r11+180h]]; jmp rax
    mi_bytes = {'rdx': '498b9380010000', 'r8': '4d8b8380010000',
                'r9': '4d8b8b80010000', 'none': ''}[mi_reg]
    code = bytes.fromhex('498bce 4d8b1e 498b8378010000 ' + mi_bytes + ' ffe0')
    b = Block(0, list(Decoder(64, code, ip=0x1000)))
    b.term = ('stop',)
    lift = NS(skip_ips=set(), meta=NS(version=31),
              _current_method=NS(return_type=0),
              il=NS(types=[(0, 8 << 16)], _type_enum=lambda t: 8, addr_candidates={}))
    assert _dead_at([b], 0, {getattr(IReg, live_reg)}, lift=lift) is expected


def test_dry_pass_does_not_turn_indirect_tail_into_plain_return(tmp_path, monkeypatch):
    # A loop forces the dry pass; an indirect tail block must keep term == ('stop',)
    # after pass 1 so pass-2 liveness checks never mistake it for a plain `ret`.
    from il2cpp import demo
    from il2cpp.cli import _load_runtime, find_game_files
    # xor eax,eax | loop: inc eax; cmp eax,2; jl loop | jmp rcx
    il = sample(bytes.fromhex('31c0 ffc0 83f802 7cf9 ffe1'))
    demo.write_demo(tmp_path)
    meta, template = _load_runtime(*find_game_files(tmp_path), False)
    il.meta, il.types, il.field_offsets = meta, template.types, template.field_offsets
    m = meta.methods[1]
    m.addr, m.return_type = ENTRY, demo.INT
    l = Lifter(il)
    dec = Decompiler(l)
    dry_calls, pass2_terms, captured = [], [], []
    real_call, real_make, real_new = l._call, dec._make_blocks, l._new_regs
    def spy_call(ins, asm):
        if l.dry:
            dry_calls.append(ins.ip)
        return real_call(ins, asm)
    def spy_make(*a, **kw):
        bs, bm = real_make(*a, **kw)
        captured.append(bs)
        return bs, bm
    def spy_new(*a, **kw):
        if captured and not pass2_terms:
            pass2_terms.append(captured[-1][-1].term)
        return real_new(*a, **kw)
    monkeypatch.setattr(l, '_call', spy_call)
    monkeypatch.setattr(dec, '_make_blocks', spy_make)
    monkeypatch.setattr(l, '_new_regs', spy_new)
    dec.lift_method(m, meta.typedefs[0])
    assert dry_calls, 'expected dry pass to execute the indirect tail block'
    assert pass2_terms == [('stop',)], pass2_terms


@pytest.mark.parametrize('one_imm', [1, 2])
def test_hierarchy_select_from_saved_one_and_zero_registers(tmp_path, one_imm):
    from il2cpp import demo
    from il2cpp.cli import _load_runtime, find_game_files
    # test rcx,rcx; je ret_null
    # xor edi,edi; mov r15d,one_imm; mov rdx,[SLOT]; mov r8,[rcx];
    # movzx eax,byte [rdx+130h]; cmp [r8+130h],al; jb fail
    # movzx ecx,al; mov rax,[r8+0c8h]; cmp [rax+rcx*8-8],rdx; mov eax,r15d; je sel
    # fail: mov eax,edi
    # sel: test eax,eax; mov rax,rdi; cmovne rax,rbx; ret
    # ret_null: xor eax,eax; ret
    a = Asm(ENTRY).raw('4889cb 4885c9').je('null')
    a.raw('31ff 41bf' + struct.pack('<I', one_imm).hex())
    a.items.append(('rip', (bytes.fromhex('488b15'), SLOT, b'')))
    a.raw('4c8b01 0fb68230010000 41388030010000')
    a.items.append(('rel32', (bytes.fromhex('0f82'), 'fail')))
    a.raw('0fb6c8 498b80c8000000 483954c8f8 4489f8').je('sel')
    a.label('fail').raw('89f8')
    a.label('sel').raw('85c0 4889f8 480f45c3 c3')
    a.label('null').raw('31c0 c3')
    il = sample(a.assemble())
    demo.write_demo(tmp_path)
    meta, template = _load_runtime(*find_game_files(tmp_path), False)
    il.meta, il.types, il.field_offsets = meta, template.types, template.field_offsets
    obj_ty = len(il.types)
    il.types.append((0, 0x1c << 16))
    m = meta.methods[1]
    m.addr, m.return_type, m.param_count = ENTRY, 1, 1
    meta.method_params(m)[0].type = obj_ty
    il.decode_slot = lambda va: (dict(kind=1, type=il.types[1], text='typeof(Demo.ScoreBoard)') if va == SLOT else None)
    body = '\n'.join(Decompiler(Lifter(il)).lift_method(m, meta.typedefs[0]))
    if one_imm == 1:
        assert 'as Demo.ScoreBoard' in body and 'typeHierarchy' not in body, body
    else:
        assert 'as Demo.ScoreBoard' not in body and 'typeHierarchy' in body, body
