"""One native array allocation, one reference, one store per GC twin."""
import pytest
from types import SimpleNamespace as NS

from iced_x86 import Decoder

from il2cpp import Decompiler
from il2cpp import Expr
from test_native_values import ARRAY, lifter, execute

STRING = (0, 0x0E << 16)


def string_array_lifter():
    lift = lifter()
    lift.il.type_from_ptr = lambda ptr: STRING if ptr == ARRAY[0] else None
    return lift


def test_short_array_allocation_is_materialized_at_its_instruction():
    lift = string_array_lifter()
    result = lift._array_allocation("new string[2]", ARRAY, 0x1000, None)
    assert result.text == "t0" and result.kind == "arr" and result.ty == ARRAY
    assert lift.out == [(0x1000, "var t0 = new string[2];", None)]
    assert lift._var_types["t0"] == ARRAY


def test_identical_allocations_remain_distinct_objects():
    lift = string_array_lifter()
    first = lift._array_allocation("new string[2]", ARRAY, 0x1000, None)
    second = lift._array_allocation("new string[2]", ARRAY, 0x1020, None)
    assert (first.text, second.text) == ("t0", "t1")
    assert len(lift.out) == 2


def test_dry_pass_has_the_same_identity_without_emitting_statements():
    lift = string_array_lifter()
    lift.dry = True
    result = lift._array_allocation("new string[2]", ARRAY, 0x1000, None)
    assert result.text == "t0" and lift.out == []
    assert lift._var_types == {}


def test_loop_placement_guard_remains_in_force():
    lift = string_array_lifter()
    lift._memory_rhs_loop_guard = True
    result = lift._array_allocation("new string[2]", ARRAY, 0x1000, None)
    assert result.text == "new string[2]" and lift.out == []


def test_cfg_proof_can_accept_acyclic_backward_shared_tails():
    # Native instruction order is 0,1,2 but flow is 0 -> 2 -> 1 -> exit.
    blocks = [NS(succs=s, insns=[], term=("jmp",)) for s in ([2], [], [1])]
    assert Decompiler._allocation_needs_loop_guard(blocks) is False
    lift = string_array_lifter()
    lift._memory_rhs_loop_guard = True
    lift._array_allocation_loop_guard = False
    assert lift._array_allocation("new string[2]", ARRAY, 0x1000, None).text == "t0"


@pytest.mark.parametrize("edges", [
    [[0]], [[1], [0]], [[1, 2], [2], [1]], [[], [1]],  # includes unreachable cycles
])
def test_cfg_cycle_is_not_mistaken_for_a_shared_tail(edges):
    blocks = [NS(succs=s, insns=[], term=("jmp",)) for s in edges]
    assert Decompiler._allocation_needs_loop_guard(blocks) is True


def test_unresolved_indirect_dispatch_is_not_an_acyclicity_proof():
    jump = Decoder(64, bytes.fromhex("ffe0"), ip=0x1000).decode()
    block = NS(succs=[], insns=[jump], term=("stop",))
    assert Decompiler._allocation_needs_loop_guard([block]) is True


def test_fully_prewired_acyclic_switch_is_allowed():
    jump = Decoder(64, bytes.fromhex("ffe0"), ip=0x1000).decode()
    blocks = [NS(succs=[1, 2], insns=[jump], term=("switch",)),
              NS(succs=[], insns=[], term=("ret",)),
              NS(succs=[], insns=[], term=("ret",))]
    assert Decompiler._allocation_needs_loop_guard(blocks) is False


def lift_arrays(tmp_path, code, result=None):
    from il2cpp import Lifter, demo
    from il2cpp.cli import _load_runtime, find_game_files
    from test_runtime_helpers import ENTRY, SLOT, array_runtime
    demo.write_demo(tmp_path)
    meta, template = _load_runtime(*find_game_files(tmp_path), False)
    il = array_runtime()
    il.meta, il.types, il.field_offsets = meta, template.types, template.field_offsets
    vectors = {SLOT: (1, 0x1d << 16), SLOT+8: (2, 0x1d << 16)}
    il.decode_slot = lambda va: (dict(kind=1, type=vectors[va], text=f'typeof({il.type_name(vectors[va])})')
                                 if va in vectors else None)
    m = meta.methods[3]
    m.addr = ENTRY
    if result:
        m.return_type = len(il.types)
        il.types.append(vectors[result])
    meta.method_params(m)[0].name = 'n'
    il.bin.d = code + il.bin.d[len(code):]
    il.method_starts = [ENTRY, ENTRY+len(code)]
    return '\n'.join(Decompiler(Lifter(il)).lift_method(m, meta.typedefs[0]))


def test_conditional_allocation_keeps_one_identity_through_a_loop(tmp_path):
    from test_computed_values import execute as run
    from test_runtime_helpers import Asm, ENTRY, HELPER, SLOT
    a = Asm(ENTRY).raw('53 57 4883ec28 8bd9 85db').je('empty')
    a.items.append(('rip', (bytes.fromhex('488b0d'), SLOT, b'')))
    a.raw('ba01000000').call(HELPER).raw('488bf8 895f20')
    a.label('loop').raw('ff4720 83eb01').jne('loop')
    a.raw('8b4720').jmp('exit').label('empty').raw('31c0')
    code = a.label('exit').raw('4883c428 5f 5b c3').assemble()
    body = lift_arrays(tmp_path, code)
    assert body.count('new int[1]') == 1 and 'unsafe' not in body, body
    run(tmp_path, 'class T { static int Test(int n){' + body + '''}
        static void Main(){
            for(int i=0;i<128;i++)if(Test(i)!=i*2)throw new Exception("array identity");
        }
    }''')


@pytest.mark.parametrize('table', [False, True])
def test_allocation_in_loop_is_new_each_iteration_and_shared_with_its_consumers(tmp_path, table):
    from test_computed_values import execute as run
    from test_runtime_helpers import Asm, ENTRY, HELPER, SLOT
    a = Asm(ENTRY).raw('48895c2408 4889742410 57 4883ec20 8bf1 33db')
    if table:
        a.items.append(('rip', (bytes.fromhex('488b0d'), SLOT+8, b'')))
        a.raw('8bd6').call(HELPER).raw('4889442440 85f6').je('end')
        a.raw('488d7820')
    else:
        a.raw('33ff 85f6').je('empty').nop()
    a.label('loop')
    a.items.append(('rip', (bytes.fromhex('488b0d'), SLOT, b'')))
    if table:
        a.raw('ba03000000').call(HELPER)
        a.raw('8d0c1b 488d7f08 894824 8d4b05 895820 ffc3 894828 488947f8')
        a.raw('3bde').jne('loop').label('end').raw('488b442440')
    else:
        a.raw('ba02000000').call(HELPER).raw('895820 4885ff').je('first')
        a.raw('8b5724 03d3').jmp('store').label('first').raw('ba0d000000')
        a.label('store').raw('ffc3 895024 488bf8 3bde').jne('loop')
        a.label('empty').raw('488bc7')
    code = a.raw('488b5c2430 488b742438 4883c420 5f c3').assemble()
    body = lift_arrays(tmp_path, code, SLOT+8 if table else SLOT)
    assert body.count('new int[') == (2 if table else 1) and 'unsafe' not in body, body
    kind = 'int[][]' if table else 'int[]'
    check = ('''if(a.Length!=n)throw new Exception();
        for(int i=0;i<n;i++)if(a[i][0]!=i||a[i][1]!=2*i||a[i][2]!=i+5||
            (i>0 && ReferenceEquals(a[i-1],a[i])))throw new Exception("rows");''' if table else
        '''if(n==0 ? a!=null : a[0]!=n-1||a[1]!=13+n*(n-1)/2)throw new Exception("reuse");''')
    run(tmp_path, 'class T { static ' + kind + ' Test(int n){' + body + '''}
        static void Main(){for(int n=0;n<110;n++){var a=Test(n);''' + check + '}}}')


def test_allocation_operands_are_parenthesized_before_multiplication():
    from il2cpp.text import _term_up
    assert _term_up('new short[736]', mul=True) == '(new short[736])'
    assert _term_up('x', mul=True) == 'x'


@pytest.mark.parametrize("offset,index", [("20", "0x0"), ("28", "0x1"), ("70", "0xa")])
def test_string_element_address_uses_the_same_lvalue_as_the_store(offset, index):
    lift = string_array_lifter()
    lift.regs = {"RBX": Expr("t0", ARRAY, "arr"), "RDX": Expr('"value"', STRING, "str")}
    execute(lift, "488953" + offset)  # mov [rbx+offset],rdx
    execute(lift, "488d4b" + offset)  # lea rcx,[rbx+offset]
    pointer = lift.regs["RCX"]
    assert pointer.text == f"&t0[{index}]" and pointer.ty == STRING
    dst, src = lift._wb_operands([pointer.text, '"value"'], [pointer, lift.regs["RDX"]])
    jump = NS(ip=0x1010, near_branch_target=0x3000)
    assert dst == f't0[{index}]'
    lift.rt_gc_mark = {jump.near_branch_target}
    lift._write_barrier(jump, [pointer.text, src], [pointer, lift.regs['RDX']], None)
    assert [line for _, line, _ in lift.out] == [f't0[{index}] = "value";']


def test_barrier_to_a_different_element_is_not_dropped():
    lift = string_array_lifter()
    lift.regs = {"RBX": Expr("t0", ARRAY, "arr"), "RDX": Expr('"value"', STRING, "str")}
    execute(lift, "48895320")
    execute(lift, "488d4b28")
    pointer = lift.regs["RCX"]
    dst, src = lift._wb_operands([pointer.text, '"value"'], [pointer, lift.regs["RDX"]])
    jump = NS(ip=0x1010, near_branch_target=0x3000)
    assert dst == 't0[0x1]'
    lift.rt_gc_mark = set()
    lift._write_barrier(jump, [pointer.text, src], [pointer, lift.regs['RDX']], None)
    assert len(lift.out) == 2


def test_allocation_reference_is_reused_across_native_register_copies():
    lift = string_array_lifter()
    array = lift._array_allocation("new string[2]", ARRAY, 0x1000, None)
    lift.regs = {"RAX": array, "RDX": Expr('"value"', STRING, "str")}
    execute(lift, "4889c34889532048895328")  # rbx=rax; two stores
    text = "\n".join(line for _, line, _ in lift.out)
    assert text.count("new string[2]") == 1
    assert 't0[0x0] = "value";' in text
    assert 't0[0x1] = "value";' in text


VECTOR = (0, 0x11 << 16)


def stride_lifter(stride):
    """Array of a 12-byte (or given-stride) element type."""
    lift = string_array_lifter()
    lift.il.type_from_ptr = lambda ptr: VECTOR if ptr == ARRAY[0] else None
    lift.il._sf_field_size = lambda fty, depth: stride if fty == VECTOR else None
    return lift


def test_array_constant_offset_divides_by_element_stride():
    # 12-byte elements: [arr+0x2c] is element 1, regardless of the 8-byte
    # access width the instruction reads it with.
    lift = stride_lifter(12)
    e = lift._field_expr(Expr("t0", ARRAY, "arr"), 0x2C, 8)
    assert e.text == "t0[0x1]"


def test_array_mid_element_offset_keeps_the_raw_deref():
    lift = stride_lifter(12)
    e = lift._field_expr(Expr("t0", ARRAY, "arr"), 0x26, 8)
    assert e.text == "*(t0 + 0x26)"


def test_array_unknown_stride_keeps_the_raw_deref():
    lift = stride_lifter(None)
    e = lift._field_expr(Expr("t0", ARRAY, "arr"), 0x2C, 8)
    assert e.text == "*(t0 + 0x2c)"


@pytest.mark.parametrize('change', ['', 'width', 'explicit', 'padding', 'unaligned'])
def test_struct_array_fields_require_exact_nonoverlapping_storage(change):
    lift = lifter(fields={16: ('X', 0), 20: ('Y', 0)}, field_types=[(0, 8 << 16)])
    td = lift.meta.typedefs[0]
    td.is_valuetype, td.is_enum, td.flags = True, False, 0x10 if change == 'explicit' else 8
    lift.il._sf_field_size = lambda ty, depth: 12 if ty == VECTOR else 4
    lift.il.type_from_ptr = lambda _: VECTOR
    array = Expr('a', ARRAY, 'arr')
    index = Expr('i', (0, 8 << 16), 'int')
    width = 2 if change == 'width' else 4
    disp = 32 + {'padding': 8, 'unaligned': 5}.get(change, 4)
    const = lift._field_expr(array, 12 + disp, width, elem_fold=True)
    assert const.text == ('a[0x1].Y' if not change else '*(a + %#x)' % (12+disp))
    scaled = lift._arr_elem_expr(array, index, 12, disp, width)
    assert (scaled.text if scaled else None) == ('a[i].Y' if not change else None)


@pytest.mark.parametrize('change', ['', 'other array', 'wrong rank', 'wrong width', 'extra add', 'wrong row'])
def test_rectangular_access_requires_the_original_row_column_and_owner(change):
    integer = (0, 8 << 16)
    matrix = (0x8000, 0x14 << 16)
    lift = lifter({'RCX': Expr('a', matrix, 'arr'), 'RDX': Expr('x', integer, 'int'),
                   'R8': Expr('y', integer, 'int'), 'RBX': Expr('b', matrix, 'arr')}, field_types=[integer])
    lift.il._array_element_rank = lambda _: (integer, 3 if change == 'wrong rank' else 2)
    code = '4c8b4b10' if change == 'other array' else '4c8b4910'
    code += ' 4863c2 4963d0 ' + ('490faf4108' if change == 'wrong row' else '490faf4110') + ' 4801d0 '
    if change == 'extra add':
        code += '4883c001 '
    code += '488b448120' if change == 'wrong width' else '8b448120'
    execute(lift, code)
    result = lift.regs['RAX'].text
    if change:
        assert 'a[' not in result
    else:
        assert result.startswith('a[') and result.index('x') < result.index(',') < result.index('y'), result


@pytest.mark.parametrize('scale,disp,width,expected', [
    (4, 32, 4, 'a[i]'), (4, 36, 4, 'a[i + 1]'), (8, 36, 4, 'a[i * 2 + 1]'),
    (2, 32, 4, None), (4, 34, 4, None), (4, 32, 8, None), (4, 32, 2, None),
])
def test_scaled_array_access_respects_registered_element_stride(scale, disp, width, expected):
    lift = lifter()
    lift.il._sf_field_size = lambda ty, depth: 4
    e = lift._arr_elem_expr(Expr('a', ARRAY, 'arr'), Expr('i', (0, 8 << 16), 'int'), scale, disp, width)
    assert (e.text if e else None) == expected


def test_element_address_and_indexed_store_need_the_same_stride_proof():
    lift = lifter({'RCX': Expr('a', ARRAY, 'arr'), 'RDX': Expr('i', (0, 8 << 16), 'int')})
    lift.il._sf_field_size = lambda ty, depth: 4
    assert lift._arr_add_fold('a + i * 2', '32', ARRAY) is None
    assert lift._arr_add_fold('a + i * 4', '32', ARRAY).text == 'a[i]'
    execute(lift, '488d445120')
    assert lift.regs['RAX'].text != '&a[i]'
    execute(lift, '89445120')
    assert all('a[i] =' not in stmt for _, stmt, _ in lift.out)


@pytest.mark.parametrize('scale,delta,valid', [('81', 32, True), ('41', 32, False), ('81', 34, False)])
def test_element_address_keeps_its_index_across_a_separate_header_add(scale, delta, valid):
    lift = lifter({'RCX': Expr('a', ARRAY, 'arr'), 'RDX': Expr('i', (0, 8 << 16), 'int')})
    execute(lift, '4863c2 488d04' + scale + f' 4883c0{delta:02x}')
    value = lift.regs['RAX']
    assert value.text.startswith('&a[') == valid
    if valid:
        assert 'i' in value.text and value.ty == (0, 8 << 16)
        execute(lift, '8b00')
        assert lift.regs['RAX'].text == value.text[1:]


def test_array_bounds_pointer_and_string_characters_are_not_lengths():
    lift = lifter()
    a = Expr('a', ARRAY, 'arr')
    s = Expr('s', STRING, 'str')
    assert lift._field_expr(a, 0x18, 4).text == 'a.Length'
    assert lift._field_expr(a, 0x10, 8).text != 'a.Length'
    assert lift._field_expr(s, 0x10, 4).text == 's.Length'
    assert lift._field_expr(s, 0x18, 2).text == 's[2]'
    assert lift._field_expr(s, 0x14, 4).text != 's[0]'
