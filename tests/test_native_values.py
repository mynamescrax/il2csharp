"""Native register, pointer and memory operations on synthetic x64 instructions."""
import struct
from types import SimpleNamespace as NS

import pytest
from iced_x86 import Decoder

from il2cpp import Binary, Expr, Il2Cpp, Lifter

BOOL = (0, 0x02 << 16)
SHORT = (0, 0x06 << 16)
INT = (0, 0x08 << 16)
FLOAT = (0, 0x0C << 16)
ARRAY = (0x9000, 0x1D << 16)
OBJECT = (0, 0x12 << 16)


def lifter(regs=None, fields=None, field_types=None):
    types = field_types or [BOOL, BOOL]
    chain = fields if fields is not None else {0x10: ('first', 0), 0x11: ('second', 1)}
    il = NS(types=types, _type_enum=lambda t: (t[1] >> 16) & 0xFF if t else 0,
            instance_field_chain=lambda td: chain,
            type_from_ptr=lambda ptr: INT if ptr == ARRAY[0] else None,
            _sf_field_size=lambda fty, depth: Il2Cpp._SF_PRIM.get(Il2Cpp._type_enum(fty), 8)
            if fty is not None else None)
    meta = NS(typedefs=[NS(is_valuetype=False)])
    lift = Lifter.__new__(Lifter)
    lift.il, lift.meta = il, meta
    lift.bin = NS()
    lift.regs = dict(regs or {'RCX': Expr('this', OBJECT, 'obj')})
    lift.out, lift._type_hints, lift._var_types = [], {}, {}
    lift.slot_types, lift.stack_map, lift.addr_of = {}, {}, {}
    lift.rsp_delta = lift.var_n = 0
    lift.dry = lift.asm_comments = lift._copying = False
    lift._cur_ip = 0
    lift.flags = None
    return lift


def execute(lift, hex_bytes):
    insns = list(Decoder(64, bytes.fromhex(hex_bytes), ip=0x1000))
    for index, ins in enumerate(insns):
        lift._insn(ins, insns, index, None, insns[-1].next_ip)
    return [text for _, text, _ in lift.out]


@pytest.mark.parametrize('name, family', [
    ('RAX', 'RAX'), ('AH', 'RAX'), ('EDI', 'RDI'), ('R9D', 'R9'), ('R12W', 'R12'),
    ('R15L', 'R15'), ('XMM0', 'XMM0'), ('YMM9', 'XMM9'), ('ZMM31', 'XMM31'),
])
def test_register_family_is_the_same_for_numeric_and_symbolic_inputs(name, family):
    from iced_x86 import Register
    from il2cpp import reg_name
    assert reg_name(getattr(Register, name)) == family
    assert reg_name(name) == reg_name('Register.' + name) == family


def test_unsupported_wide_simd_write_invalidates_the_low_scalar_lane():
    lift = lifter({'XMM0': Expr('old', FLOAT, 'float'), 'XMM1': Expr('other', FLOAT, 'float')})
    execute(lift, 'c5f877')  # vzeroupper preserves the low 128 bits
    assert lift.regs['XMM0'].text == 'old'
    execute(lift, '62f17d486fc1')  # vmovdqa32 zmm0,zmm1
    assert lift.regs['XMM0']._unk and lift.regs['XMM1'].text == 'other'


@pytest.mark.parametrize('code', ['89c8', '6689c8', '88c8', '0fb6c1', '4863c1', '8d4110', '91'])
def test_a_partial_address_never_names_the_original_object(code):
    lift = lifter()
    execute(lift, code)
    result = lift.regs.get('RAX')
    assert not result or (result._unk and result.ty is None)


@pytest.mark.parametrize('code', ['89d0', '6689d0', '0fb7c2', '8d4208'])
def test_a_truncated_stack_address_loses_its_home(code):
    lift = lifter()
    execute(lift, '4889e2' + code)
    assert lift.regs['RDX']._stack_offset == 0
    result = lift.regs.get('RAX')
    assert not result or (result._unk and result._stack_offset is None)


@pytest.mark.parametrize('code', ['678b4110', '67895110', '658b4110', '64895110', '678b442420', '67488d0424'])
def test_segment_or_address_size_override_cannot_select_a_flat_home(code):
    from il2cpp.prelude import IncompleteLift
    lift = lifter()
    with pytest.raises(IncompleteLift, match='address'):
        execute(lift, code)
    assert not lift.stack_map


def test_unmodelled_rbp_write_does_not_reuse_a_previous_frame():
    lift = lifter()
    execute(lift, '4889e5')
    assert lift._rbp_is_frame()
    execute(lift, '480f38f029')   # movbe rbp,[rcx] (unmodelled)
    assert not lift._rbp_is_frame()
    execute(lift, '4889e5 4889dd')   # mov rbp,rsp; mov rbp,rbx (untracked)
    assert not lift._rbp_is_frame()
    execute(lift, '4889e5 480fbee9')  # movsx rbp,cl (part of a reference)
    assert not lift._rbp_is_frame()


@pytest.mark.parametrize('code', ['31c9', '29c9', '4831c9', '4829c9'])
def test_integer_zero_idiom_drops_a_previous_pointer_type(code):
    lift = lifter()
    execute(lift, code)
    value = lift.regs['RCX']
    assert value.text == '0' and value.kind == 'int' and not value._unk
    assert value.ty != OBJECT


@pytest.mark.parametrize('ty', [OBJECT, (0, 14 << 16), (0, 28 << 16), ARRAY])
def test_reference_compared_with_qword_zero_is_null(ty):
    lift = lifter(fields={0x10: ('item', 0)}, field_types=[ty])
    code = execute(lift, '48837910007401')
    assert code == ['if (this.item == null) goto L_1008;']


def test_scalar_zero_comparison_is_numeric():
    lift = lifter(fields={0x10: ('count', 0)}, field_types=[(0, 10 << 16)])
    assert execute(lift, '48837910007401') == ['if (this.count == 0) goto L_1008;']


def test_store_uses_low_dword_of_a_sign_extended_parameter():
    lift = lifter({'RCX': Expr('this', OBJECT, 'obj'), 'RDX': Expr('amount', INT, 'int')},
                  fields={0x10: ('count', 0)}, field_types=[INT])
    assert execute(lift, '4863d2 895110') == ['this.count = unchecked((int)(unchecked((long)(int)(amount))));']


def test_integer_store_to_unsigned_storage_preserves_all_bits():
    lift = lifter({'RCX': Expr('this', OBJECT, 'obj'), 'RDX': Expr('amount', INT, 'int')},
                  fields={0x10: ('mask', 0)}, field_types=[(0, 9 << 16)])
    assert execute(lift, '895110') == ['this.mask = unchecked((uint)(amount));']


def test_field_access_through_a_byref_struct_dereferences_the_argument_once():
    ty = (0, (0x11 << 16) | (1 << 29))
    lift = lifter({'RCX': Expr('&d', ty, 'byref'), 'RDX': Expr('value', INT, 'int')},
                  fields={16: ('x', 0), 20: ('y', 0)}, field_types=[INT])
    lift.meta.typedefs[0].is_valuetype = True
    assert execute(lift, '8b4104 8911') == ['d.x = value;']
    assert lift.regs['RAX'].text == 'd.y'


@pytest.mark.parametrize('offset,opcode,width', [(0x130, '0fb6', 5), (0xe4, '8b', 8)])
def test_class_layout_scalar_fields_are_not_truncated_managed_pointers(offset, opcode, width):
    lift = lifter({'RCX': Expr('typeof(Widget)', OBJECT, 'klass')})
    execute(lift, opcode + '81' + struct.pack('<I', offset).hex())
    result = lift.regs['RAX']
    assert not result._unk and result.kind == 'int'
    assert 'typeof(Widget).' in result.text and lift.il._type_enum(result.ty) in {width, 8}


def test_boolean_fields_accept_setcc_and_narrow_complement_with_real_metadata_bits():
    boolean = (45, 0x80020000)
    lift = lifter({'RCX': Expr('this', OBJECT, 'obj'), 'RDX': Expr('on', boolean, 'int')},
                  fields={16: ('a', 0), 17: ('b', 0)}, field_types=[(45, 0x80020006)])
    assert execute(lift, '80f201 885110 84d2 0f95c0 884111') == [
        'this.a = !(on);', 'this.b = !(on);']


def test_narrow_field_arithmetic_promotes_before_truncating_at_the_store():
    lift = lifter(fields={16: ('size', 0)}, field_types=[(0, 7 << 16)])
    body = execute(lift, '0fb75110 8d4201 66894110 8bc2')
    assert 'unchecked((ushort)(' in body[-1]
    assert all(not s.startswith('ushort ') for s in body)


def test_packed_zero_can_end_in_a_complete_enum_field():
    enum = (1, 0x11 << 16)
    lift = lifter(fields={16: ('a', 0), 17: ('b', 0), 18: ('mode', 1)},
                  field_types=[BOOL, enum, (0, 7 << 16)])
    lift.meta.typedefs.append(NS(is_valuetype=True, is_enum=True, element=2, name='Mode'))
    lift.il.enum_members = lambda td: {0: 'None'} if td == 1 else None
    lift.il.type_name = lambda ty: 'Options.Mode' if ty == enum else 'bool'
    lift.il._sf_field_size = lambda ty, _: 2 if ty == enum else 1
    assert execute(lift, 'c7411000000000') == ['this.a = false;', 'this.b = false;', 'this.mode = Options.Mode.None;']


@pytest.mark.parametrize('code,te', [('8bc10fc8', 8), ('0fc98bc1', 9),
                                     ('488bc1480fc8', 10), ('480fc9488bc1', 11)])
def test_bswap_leaf_uses_typed_argument_and_preserves_flags(code, te):
    ty = (0, te << 16)
    lift = lifter({'RCX': Expr('bits', ty, 'int')}, field_types=[ty])
    lift._current_method = NS(addr=0x1000, return_type=0)
    lift.flags = saved = (Expr('old'), Expr('0'))
    output = execute(lift, code + 'c3')
    assert 'ReverseEndianness(bits)' in output[-1]
    assert lift.regs['RAX'].ty == ty
    assert lift.flags is saved


@pytest.mark.parametrize('code,arg,ret', [
    ('8bc10fc8c3', (8 << 16) | (1 << 29), 8 << 16),  # ref input
    ('8bc10fc8c3', 8 << 16, (8 << 16) | (1 << 29)),  # ref return
    ('8bc10fc8c3', 0x12 << 16, 0x12 << 16),  # reference type
])
def test_bswap_does_not_claim_unproven_return(code, arg, ret):
    lift = lifter({'RCX': Expr('bits', (0, arg), 'int')}, field_types=[(0, ret)])
    lift._current_method = NS(addr=0x1000, return_type=0)
    assert not any('ReverseEndianness' in line for line in execute(lift, code))


@pytest.mark.parametrize('code,te,match', [
    ('66c1c9080fb7c1c3', 7, True),      # ror cx,8; movzx eax,cx
    ('66c1c1080fb7c1c3', 7, True),      # rol has the same result for half a word
    ('66c1c9040fb7c1c3', 7, False),     # four-bit rotate
    ('66c1c9080fb7c2c3', 7, False),     # other source register
    ('c1c9080fb7c1c3', 7, False),       # 32-bit rotate
    ('66c1c9080fb7c1c3', 8, False),     # truncating a wider argument
])
def test_word_rotate_leaf_needs_matching_value_and_width(code, te, match):
    ty = (0, te << 16)
    lift = lifter({'RCX': Expr('word', ty, 'int')}, field_types=[ty])
    lift._current_method = NS(addr=0x1000, return_type=0)
    assert ('ReverseEndianness(word)' in execute(lift, code)[-1]) == match


@pytest.mark.parametrize('simd', ['0f57c0', '660f57c0', '660fefc0', '0f57c1'])
def test_xmm_zero_between_cmp_and_branch_preserves_live_condition(simd):
    lift = lifter({'RCX': Expr('points', INT, 'int'),
                   'XMM0': Expr('0f', FLOAT, 'float'), 'XMM1': Expr('0f', FLOAT, 'float')})
    out = execute(lift, '83f963' + simd + '7503')  # cmp ecx,99; SIMD; jne ...
    assert lift.regs['XMM0'].text == '0f'
    assert out[-1].startswith('if (points != 99)')


@pytest.mark.parametrize('value,expected', [
    ('0101', ['this.first = true;', 'this.second = true;']),
    ('0100', ['this.first = true;', 'this.second = false;']),
    ('0001', ['this.first = false;', 'this.second = true;']),
    ('0000', ['this.first = false;', 'this.second = false;']),
])
def test_packed_boolean_word_store_preserves_both_fields(value, expected):
    assert execute(lifter(), '66c74110' + value) == expected


def test_packed_boolean_dword_store_preserves_all_four_bytes():
    lift = lifter(fields={0x10+i: (f'b{i}', i) for i in range(4)}, field_types=[BOOL]*4)
    assert execute(lift, 'c7411001000100') == [
        'this.b0 = true;', 'this.b1 = false;', 'this.b2 = true;', 'this.b3 = false;']


def test_packed_store_preserves_adjacent_boolean_signed_and_unsigned_fields():
    lift = lifter(fields={16: ('yes', 0), 17: ('no', 0), 18: ('code', 1), 20: ('mask', 2)},
                  field_types=[BOOL, SHORT, (0, 9 << 16)])
    assert execute(lift, 'c74110010085ff 31c0 48894110') == [
        'this.yes = true;', 'this.no = false;', 'this.code = -123;',
        'this.yes = false;', 'this.no = false;', 'this.code = 0;', 'this.mask = 0;']


def test_adjacent_integer_fields_are_stored_in_little_endian_order():
    lift = lifter(fields={16: ('low', 0), 20: ('high', 0)}, field_types=[INT])
    assert execute(lift, '48b80100008002000000 48894110') == [
        'this.low = -2147483647;', 'this.high = 2;']


@pytest.mark.parametrize('second', [None, 17, 19])
def test_a_wide_store_across_a_hole_or_overlap_is_never_one_short_field(second):
    fields = {16: ('a', 0)}
    if second:
        fields[second] = ('b', 1)
    lift = lifter(fields=fields, field_types=[SHORT, SHORT])
    lines = execute(lift, 'c7411001000200')
    assert len(lines) == 1 and 'uint*' in lines[0] and '131073' in lines[0]


def test_single_byte_boolean_store_is_unchanged():
    assert execute(lifter(), 'c6411001') == ['this.first = true;']


def test_word_integer_immediate_is_not_an_unknown():
    lift = lifter(fields={0x10: ('value', 0)}, field_types=[SHORT])
    assert execute(lift, '66c741103412') == ['this.value = 4660;']


def test_signed_short_immediate_is_interpreted_at_field_width():
    lift = lifter(fields={0x10: ('value', 0)}, field_types=[SHORT])
    assert execute(lift, '66c74110ffff') == ['this.value = -1;']


@pytest.mark.parametrize('opcode,operator', [('03','+'), ('2b','-'), ('23','&'), ('0b','|'), ('33','^')])
def test_register_arithmetic_reads_its_memory_source(opcode, operator):
    lift = lifter({'RCX': Expr('30', INT, 'int'), 'R8': Expr('ammo', ARRAY, 'arr'),
                   'RAX': Expr('slot', INT, 'int')})
    execute(lift, '41' + opcode + '4c8020')  # op ecx,[r8+rax*4+20h]
    assert lift.regs['RCX'].text == f'30 {operator} ammo[slot]'
    assert '?' not in lift.regs['RCX'].text


def test_unresolved_memory_source_stays_visible_not_a_zero_default():
    lift = lifter({'RCX': Expr('30', INT, 'int'), 'RAX': Expr('slot', INT, 'int')})
    execute(lift, '412b4c8020')
    assert '?' in lift.regs['RCX'].text or 'mem_' in lift.regs['RCX'].text
    assert lift.regs['RCX'].text != '30'


def test_integer_address_math_does_not_hint_an_array_as_int():
    lift = lifter({'R8': Expr('t0', ARRAY, 'arr')})
    execute(lift, '4983c020')  # add r8,20h (skip array header)
    assert lift._type_hints.get('t0') != INT
    assert lift.regs['R8'].ty == ARRAY
    assert lift.regs['R8'].kind == 'arr'


@pytest.mark.parametrize('code,expected', [('4183c002', INT), ('4983c002', (0, 10 << 16))])
def test_unknown_scalar_arithmetic_receives_its_native_lane_type(code, expected):
    lift = lifter({'R8': Expr('t0', None, '?')})
    execute(lift, code)
    assert lift._type_hints['t0'] == expected
    assert lift.regs['R8'].ty == expected


def test_three_operand_imul_reads_its_memory_source():
    lift = lifter({'R8': Expr('ammo', ARRAY, 'arr'), 'RAX': Expr('slot', INT, 'int')})
    execute(lift, '416b4c802003')
    assert lift.regs['RCX'].text == 'ammo[slot] * 3'


@pytest.mark.parametrize('fields,types,value', [
    ({0x10: ('first', 0)}, [BOOL], '0101'),                 # unknown second byte
    ({0x10: ('first', 0), 0x12: ('second', 1)}, [BOOL]*2, '0101'),  # padding
    ({0x10: ('first', 0), 0x11: ('second', 1)}, [BOOL,INT], '0101'),
    ({0x10: ('first', 0), 0x11: ('first', 1)}, [BOOL]*2, '0101'),  # duplicate identity
    ({0x10: ('first', 0), 0x11: ('second', 1)}, [BOOL]*2, '0102'),  # noncanonical bool
])
def test_unproven_wide_boolean_store_is_not_split_or_narrowed(fields, types, value):
    lift = lifter(fields=fields, field_types=types)
    output = execute(lift, '66c74110' + value)
    assert len(output) == 1
    assert 'ushort*' in output[0] and '.first =' not in output[0]
    assert str(int.from_bytes(bytes.fromhex(value), 'little')) in output[0]
    from il2cpp import Decompiler
    from tree_sitter import Language, Parser
    import tree_sitter_c_sharp
    rendered = '\n'.join(Decompiler.__new__(Decompiler)._render(output))
    parser = Parser(Language(tree_sitter_c_sharp.language()))
    assert not parser.parse(('class C { void M() {' + rendered + '} }').encode()).root_node.has_error


def test_explicit_layout_is_not_assumed_nonoverlapping():
    lift = lifter()
    lift.meta.typedefs[0].flags = 0x10
    output = execute(lift, '66c741100101')
    assert len(output) == 1 and 'ushort*' in output[0]


def test_packed_store_materializes_old_field_values_before_both_writes():
    lift = lifter({'RCX': Expr('this', OBJECT, 'obj'),
                   'R8': Expr('this.first', BOOL, 'int'),
                   'R9': Expr('this.second', BOOL, 'int')})
    output = execute(lift, '66c741100101')
    assert output[:2] == ['var t0 = this.first;', 'var t1 = this.second;']
    assert output[2:] == ['this.first = true;', 'this.second = true;']
    assert lift.regs['R8'].text == 't0' and lift.regs['R9'].text == 't1'


def test_register_memory_arithmetic_does_not_invent_a_second_store():
    lift = lifter({'RCX': Expr('capacity', INT, 'int'), 'R8': Expr('ammo', ARRAY, 'arr'),
                   'RAX': Expr('slot', INT, 'int')})
    assert execute(lift, '412b4c8020') == []
    assert lift.regs['RCX'].text == 'capacity - ammo[slot]'


def test_one_operand_memory_imul_reads_memory_and_writes_the_accumulator():
    lift = lifter({'RCX': Expr('this', OBJECT, 'obj'), 'RAX': Expr('x', INT, 'int')},
                  fields={16: ('factor', 0)}, field_types=[INT])
    assert execute(lift, 'f76910') == []
    for reg in ('RAX', 'RDX'):
        assert 'this.factor' in lift.regs[reg].text and 'x' in lift.regs[reg].text


@pytest.mark.parametrize('code', [
    '8f01',          # pop [rcx]
    'f3a5',          # rep movsd
    'a5',            # movsd, string instruction, not the SSE scalar move
    'f0ff03',        # locked operation at an unknown address
    '488911',        # write to the object header, not proven bookkeeping
])
def test_unrepresented_memory_writes_cannot_disappear(code):
    from il2cpp.prelude import IncompleteLift
    with pytest.raises(IncompleteLift):
        execute(lifter(), code)


def test_locked_increment_is_not_rewritten_as_a_nonatomic_assignment():
    lift = lifter(fields={16: ('count', 0)}, field_types=[INT])
    text = '\n'.join(execute(lift, 'f0ff4110'))
    assert 'System.Threading.Interlocked.Increment(ref this.count)' in text


def test_fence_outside_a_metadata_guard_is_preserved():
    assert execute(lifter(), 'f0830c2400') == ['System.Threading.Thread.MemoryBarrier();']


def test_distinct_frame_homes_cannot_share_a_csharp_name():
    lift = lifter()
    first = lift.slot_var(8)
    second = lift.slot_var(-8)
    lift.rsp_delta -= 40
    third = lift.slot_var(8)
    assert len({first, second, third}) == 3
    assert lift.slot_var(48) == first
    assert lift.slot_var(32) == second


def test_unsplit_wide_store_preserves_known_first_field_old_value():
    lift = lifter({'RCX': Expr('this', OBJECT, 'obj'),
                   'R8': Expr('this.first', BOOL, 'int')},
                  fields={0x10: ('first', 0)}, field_types=[BOOL])
    output = execute(lift, '66c741100101')
    assert output[0] == 'var t0 = this.first;'
    assert 'ushort*' in output[1]
    assert lift.regs['R8'].text == 't0'


@pytest.mark.parametrize('encoding,guarded', [
    ('b801000000c3', False),  # straight-line
    ('750190c3', False),     # forward-only branch
    ('9075fd', False),       # direct loop: structured header replay is safe
    ('75fe', False),         # direct self-loop
    ('ffe0', True),          # unresolved/table/indirect dispatch
    ('e9fbefffff', False),   # tail to code outside the current extent
])
def test_memory_rhs_guard_is_reserved_for_unmodelled_control_flow(encoding, guarded):
    from il2cpp import Decompiler
    insns = list(Decoder(64, bytes.fromhex(encoding), ip=0x1000))
    assert Decompiler._memory_rhs_needs_loop_guard(insns) is guarded


@pytest.mark.parametrize('encoding', ['412b4c8020', '416b4c802003'])
def test_forced_indirect_dispatch_guard_keeps_memory_operand_honest(encoding):
    lift = lifter({'RCX': Expr('30', INT, 'int'), 'R8': Expr('ammo', ARRAY, 'arr'),
                   'RAX': Expr('slot', INT, 'int')})
    lift._memory_rhs_loop_guard = True
    execute(lift, encoding)
    assert 'ammo[slot]' not in lift.regs['RCX'].text
    assert '?' in lift.regs['RCX'].text


def test_direct_loop_can_recover_memory_operand_after_header_replay():
    from il2cpp import Decompiler

    loop = list(Decoder(64, bytes.fromhex('412b4c802075fa'), ip=0x1000))
    assert Decompiler._memory_rhs_needs_loop_guard(loop) is False

    lift = lifter({'RCX': Expr('30', INT, 'int'), 'R8': Expr('ammo', ARRAY, 'arr'),
                   'RAX': Expr('slot', INT, 'int')})
    lift._memory_rhs_loop_guard = False
    execute(lift, '412b4c8020')
    assert lift.regs['RCX'].text == '30 - ammo[slot]'


def test_fresh_unknowns_seed_volatile_gprs_only():
    lift = lifter()
    lift._fresh_unknowns()
    assert lift.regs['RAX']._unk
    # XMM registers are not seeded here: the SSE handlers substitute an
    # unknown at the missing operand instead (temp numbering stays stable).
    assert 'XMM0' not in lift.regs


def test_missing_sse_operand_is_an_unknown_not_zero():
    lift = lifter({'XMM1': Expr('real5', FLOAT, 'float')})
    execute(lift, 'f30f58c1')       # addss xmm0, xmm1
    e = lift.regs['XMM0']
    assert 'real5' in e.text and '0f' not in e.text
    assert e.text.startswith('v')   # unknown left operand, honest vN


def test_maxss_minss_render_hardware_semantics():
    lift = lifter({'XMM0': Expr('real1', FLOAT, 'float'),
                   'XMM1': Expr('real2', FLOAT, 'float')})
    execute(lift, 'f30f5fc1')       # maxss xmm0, xmm1
    assert lift.regs['XMM0'].text == '(real1 > real2 ? real1 : real2)'
    lift = lifter({'XMM0': Expr('real1', FLOAT, 'float'),
                   'XMM1': Expr('real2', FLOAT, 'float')})
    execute(lift, 'f30f5dc1')       # minss xmm0, xmm1
    assert lift.regs['XMM0'].text == '(real1 < real2 ? real1 : real2)'


def test_maxss_missing_operand_is_unknown_not_zero():
    lift = lifter({'XMM1': Expr('real2', FLOAT, 'float')})
    execute(lift, 'f30f5fc1')       # maxss xmm0, xmm1 with xmm0 absent
    t = lift.regs['XMM0'].text
    assert '0f' not in t and 'real2' in t and t.startswith('(v')


VEC8 = (0, 0x11 << 16)


def whole_value_lifter(fields=None, field_types=None):
    lift = lifter(fields=fields if fields is not None else {},
                  field_types=field_types)
    lift.meta.typedefs[0].is_valuetype = True
    lift.il._sf_field_size = lambda ty, depth: 8 if ty == VEC8 else 4
    lift.il._closed_type_key = lambda t: t
    return lift


def test_whole_valuetype_load_is_the_value_not_its_first_field():
    lift = whole_value_lifter()
    lift.regs = {'RBX': Expr('particleColor', VEC8, 'obj')}
    execute(lift, '488b03')         # mov rax, [rbx] -- the whole 8-byte value
    assert lift.regs['RAX'].text == 'particleColor'


def test_whole_valuetype_load_from_an_address_base_declines():
    lift = whole_value_lifter()
    lift.regs = {'RBX': Expr('&s_8', VEC8, 'ptr')}
    ins = Decoder(64, bytes.fromhex('488b03'), ip=0x1000).decode()
    assert lift._aggregate_load(ins) is None


def test_partial_valuetype_load_still_declines():
    lift = whole_value_lifter()
    lift.regs = {'RBX': Expr('particleColor', VEC8, 'obj')}
    execute(lift, '8b03')           # mov eax, [rbx] -- 4 of 8 bytes
    assert lift.regs['RAX'].text != 'particleColor'


def test_scalar_sse_slices_a_whole_value_fragment():
    # A whole-value fragment consumed by a scalar op must render its low
    # lane (`particleColor.x`), not the whole struct.
    lift = whole_value_lifter(fields={0x10: ('x', 0)},
                              field_types=[FLOAT, FLOAT])
    lift.regs = {'RBX': Expr('particleColor', VEC8, 'obj'),
                 'XMM1': Expr('real2', FLOAT, 'float')}
    execute(lift, '488b03')         # rax = particleColor (whole fragment)
    lift.regs['XMM0'] = lift.regs['RAX']
    execute(lift, 'f30f58c1')       # addss xmm0, xmm1
    assert lift.regs['XMM0'].text == 'particleColor.x + real2'


# --- F1 lane modeling (SHUFPS/PSHUFD/UNPCKHPS/CVTDQ2PS/MOVSS-merge) ---
#
# Full shuffles need all consumed lanes. Scalar copies preserve only
# the known high lanes of their destination.

def lanes_lifter(regs=None):
    il = NS(types=[INT, FLOAT],
            _type_enum=lambda t: (t[1] >> 16) & 0xFF if t else 0,
            instance_field_chain=lambda td: {},
            type_from_ptr=lambda ptr: None,
            _closed_type_key=lambda t: t,
            _sf_field_size=lambda fty, depth: 4 if fty == FLOAT else None)
    meta = NS(typedefs=[NS(is_valuetype=False)])
    lift = Lifter.__new__(Lifter)
    lift.il, lift.meta = il, meta
    lift.bin = NS()
    lift.regs = dict(regs or {})
    lift.out, lift._type_hints, lift._var_types = [], {}, {}
    lift.slot_types, lift.stack_map, lift.stack_values, lift.addr_of = {}, {}, {}, {}
    lift.rsp_delta = lift.var_n = 0
    lift.dry = lift.asm_comments = lift._copying = False
    lift._cur_ip = 0
    lift.flags = None
    return lift


def _packed(*names):
    p = Expr(names[0], FLOAT, 'bits')
    p._parts = [(i * 4, Expr(n, FLOAT, 'float'), 0, 4) for i, n in enumerate(names)]
    return p


def _lane_texts(lift, reg):
    e = lift.regs.get(reg)
    out = []
    for off in (0, 4, 8, 12):
        v = lift._piece_value(e, off, 4, FLOAT)
        out.append(v.text if v is not None else None)
    return out


@pytest.mark.parametrize('hx,want', [
    ('0fc6c1e4', ['a', 'b', 'g', 'h']),    # shufps identity
    ('0fc6c100', ['a', 'a', 'e', 'e']),    # shufps broadcast
    ('0fc6c11b', ['d', 'c', 'f', 'e']),    # shufps reverse-ish
    ('660f70c1e4', ['e', 'f', 'g', 'h']),  # pshufd identity
    ('660f70c11b', ['h', 'g', 'f', 'e']),  # pshufd reverse
    ('0f15c1', ['c', 'g', 'd', 'h']),      # unpckhps upper interleave
    ('f30f10c1', ['e', 'b', 'c', 'd']),    # movss low-lane merge
])
def test_simd_lane_models(hx, want):
    lift = lanes_lifter({'XMM0': _packed('a', 'b', 'c', 'd'),
                         'XMM1': _packed('e', 'f', 'g', 'h')})
    execute(lift, hx)
    assert _lane_texts(lift, 'XMM0') == want


def test_shufps_with_unproven_lanes_invalidates_destination():
    dst = _packed('a', 'b', 'c', 'd')
    lift = lanes_lifter({'XMM0': dst,
                         'XMM1': Expr('stale', FLOAT, 'float')})
    execute(lift, '0fc6c1e4')
    assert lift.regs['XMM0']._unk and lift.regs['XMM0'] is not dst


def test_movss_with_unproven_dst_lanes_cannot_import_source_high_lanes():
    lift = lanes_lifter({'XMM0': Expr('stale', FLOAT, 'float'),
                         'XMM1': _packed('e', 'f', 'g', 'h')})
    execute(lift, 'f30f10c1')
    assert _lane_texts(lift, 'XMM0') == ['e', None, None, None]


def test_cvtdq2ps_models_int_lanes():
    src = Expr('src', None, 'bits')
    src._bytes = struct.pack('<4i', 1, -2, 3, 4)
    lift = lanes_lifter({'XMM0': _packed('a', 'b', 'c', 'd'), 'XMM1': src})
    execute(lift, '0f5bc1')
    assert _lane_texts(lift, 'XMM0') == [
        '(float)(1)', '(float)(-2)', '(float)(3)', '(float)(4)']


def test_cvtdq2ps_with_float_lanes_invalidates_destination():
    dst = _packed('a', 'b', 'c', 'd')
    lift = lanes_lifter({'XMM0': dst, 'XMM1': _packed('e', 'f', 'g', 'h')})
    execute(lift, '0f5bc1')
    assert lift.regs['XMM0']._unk and lift.regs['XMM0'] is not dst


# --- IsInst slice 1: closed generic-instance class elements ---
#
# `_elem_klass_name` accepts a 0x15 (GENERICINST) element only when the
# instantiation is closed, its definition is a non-valuetype non-enum
# typedef, and the existing nameability guards pass. Open VAR/MVAR at
# any depth, unreadable args, nested-definition bases, valuetype
# definitions and unnameable spellings keep the honest marker.

_GCPTR = 0x18001000
_GENINST = (_GCPTR, 0x15 << 16)
_CLOSED_INT = (0, 0x08 << 16)


def geninst_lifter(synth=None, typedefs=None, names=None):
    meta = NS(typedefs=typedefs if typedefs is not None
              else [NS(is_valuetype=False, is_enum=False)])
    il = Il2Cpp(meta, Binary(b''))
    il.types = [INT, FLOAT]
    il._synthetic_insts = synth or {}
    il.type_name = lambda t: (names or {}).get(t, 'object')
    lift = Lifter.__new__(Lifter)
    lift.il, lift.meta = il, meta
    lift.bin = il.bin
    lift.regs = {}
    lift.out, lift._type_hints, lift._var_types = [], {}, {}
    lift.slot_types, lift.stack_map, lift.stack_values, lift.addr_of = {}, {}, {}, {}
    lift.rsp_delta = lift.var_n = 0
    lift.dry = lift.asm_comments = lift._copying = False
    lift._cur_ip = 0
    lift.flags = None
    return lift


def _closed_fire_lifter():
    base = (0, 0x12 << 16)
    return geninst_lifter(
        synth={_GCPTR: (base, [_CLOSED_INT])},
        typedefs=[NS(is_valuetype=False, is_enum=False)],
        names={_GENINST: 'List<int>'})


def test_closed_generic_instance_class_folds():
    lift = _closed_fire_lifter()
    assert lift._geninst_as_target(_GENINST) == ('List<int>', _GENINST)


def test_open_var_argument_declines():
    lift = geninst_lifter(
        synth={_GCPTR: ((0, 0x12 << 16), [(7, 0x13 << 16)])})
    assert lift._geninst_as_target(_GENINST) is None


def test_nested_open_argument_declines():
    inner = (_GCPTR + 8, 0x15 << 16)
    lift = geninst_lifter(
        synth={_GCPTR: ((0, 0x12 << 16), [inner]),
               _GCPTR + 8: ((0, 0x12 << 16), [(3, 0x1e << 16)])})
    assert lift._geninst_as_target(_GENINST) is None


def test_valuetype_definition_declines():
    base = (0, 0x12 << 16)
    lift = geninst_lifter(
        synth={_GCPTR: (base, [_CLOSED_INT])},
        typedefs=[NS(is_valuetype=True, is_enum=False)],
        names={_GENINST: 'Nullable<int>'})
    assert lift._geninst_as_target(_GENINST) is None


def test_object_spelling_declines():
    lift = _closed_fire_lifter()
    lift.il.type_name = lambda t: 'object'
    assert lift._geninst_as_target(_GENINST) is None


def test_paren_spelling_declines():
    lift = _closed_fire_lifter()
    lift.il.type_name = lambda t: 'A<B>(c)'
    assert lift._geninst_as_target(_GENINST) is None


def test_unreadable_args_decline():
    lift = geninst_lifter()
    assert lift._geninst_as_target(_GENINST) is None


def test_open_generic_direct():
    lift = geninst_lifter()
    assert lift._open_generic((7, 0x13 << 16)) is True
    assert lift._open_generic(None) is True
    assert lift._open_generic(_CLOSED_INT) is False
    assert lift._open_generic(_GENINST) is True


def test_movss_with_placeholder_src_lane_preserves_the_destination_high_lanes():
    lift = lanes_lifter({'XMM0': _packed('a', 'b', 'c', 'd'),
                         'XMM1': _packed('?', 'f', 'g', 'h')})
    execute(lift, 'f30f10c1')
    assert _lane_texts(lift, 'XMM0') == [None, 'b', 'c', 'd']


def test_shufps_with_placeholder_lane_text_invalidates_destination():
    # A lane carrying the bare `?` placeholder is proven-looking but
    # unspellable (`real27 * ?` is unparseable -- LegsAnimator gate).
    dst = _packed('a', 'b', 'c', 'd')
    lift = lanes_lifter({'XMM0': dst, 'XMM1': _packed('e', '?', 'g', 'h')})
    execute(lift, '0fc6c11b')
    assert lift.regs['XMM0']._unk and lift.regs['XMM0'] is not dst
