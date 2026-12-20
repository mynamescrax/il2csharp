"""Exercise the real x64 JMP handler, not a reimplementation of the fix."""
from types import SimpleNamespace as NS

import pytest
from iced_x86 import Decoder

from il2cpp import Expr, Lifter, MethodDef, ParamDef

VOID = (0, 0x01 << 16)
BOOL = (0, 0x02 << 16)
INT = (0, 0x08 << 16)
FLOAT = (0, 0x0C << 16)
DOUBLE = (0, 0x0D << 16)
REF_INT = (0, (0x08 << 16) | (1 << 29))
REF_FLOAT = (0, (0x0C << 16) | (1 << 29))
POINTER = (0x1234, 0x0F << 16)
STRUCT = (0, 0x11 << 16)
GENERIC = (0, 0x15 << 16)


def make_lifter(params, regs, *, returns=VOID, static=True, name="Target", sret=False):
    target = 0x2000
    m = MethodDef(0, name, 0, 0, 0, -1, 1, 0x10 if static else 0, 0, 0, len(params))
    types = [returns] + params
    meta = NS(
        methods=[m],
        typedefs=[NS(name="Example", namespace="")],
        method_params=lambda method: [ParamDef(f"p{i}", i, i + 1) for i in range(len(params))],
    )
    il = NS(
        meta=meta,
        types=types,
        addr_candidates={target: [("method", 0)]},
        addr_to_method={target: ("method", 0)},
        function_extent=lambda va: (va, va + 16),
        returns_sret=lambda ty: sret,
        _type_enum=lambda ty: ((ty[1] >> 16) & 0xFF) if ty else None,
        type_from_ptr=lambda ptr: INT if ptr == POINTER[0] else None,
    )
    lift = Lifter.__new__(Lifter)
    lift.il, lift.meta = il, meta
    lift.bin = NS(is_exec_va=lambda va: va == target)
    lift.regs = {
        r: (e if isinstance(e, Expr) else Expr(e, None, "ptr" if e.startswith("&") else "int"))
        for r, e in regs.items()
    }
    lift.out = []
    lift.cur_va = 0x1000
    lift._type_hints, lift.slot_types = {}, {}
    lift._call_class_args = None
    lift._xmm_pending = []
    # jmp 0x2000 from 0x1000, as a real iced-x86 instruction.
    ins = Decoder(64, b"\xe9\xfb\x0f\x00\x00", ip=0x1000).decode()
    return lift, ins


def run_tail(params, regs, **kwargs):
    lift, ins = make_lifter(params, regs, **kwargs)
    lift._insn(ins, [ins], 0, None, ins.next_ip)
    return lift, " ".join(code for _, code, _ in lift.out)


def test_float_tail_uses_xmm_instead_of_stale_meaningful_gpr():
    _, text = run_tail(
        [DOUBLE, INT, INT],
        {"RCX": "typeof(Math)", "RDX": "digits", "R8": "0", "XMM0": "value"},
        returns=DOUBLE,
    )
    assert text == "return Example.Target(value, digits, 0); /* tail */"


@pytest.mark.parametrize('change', ['', 'different receiver', 'wrong slot', 'static', 'missing argument',
                                    'non-interface', 'unknown helper', 'mismatched return'])
def test_interface_helper_tail_obeys_the_slot_receiver_and_return_abi(tmp_path, change):
    from il2cpp import Decompiler, demo
    from il2cpp.cli import _load_runtime, find_game_files
    from test_recovery_followup import A_DISPATCH
    from test_runtime_helpers import Asm, ENTRY, HELPER, SLOT, sample
    from test_computed_values import execute
    a = Asm(ENTRY)
    if change != 'missing argument':
        a.raw('448bca')
    a.raw('4c8bc1 33c9')
    a.items.append(('rip', (bytes.fromhex('488b15'), SLOT, b'')))
    a.jmp(HELPER)
    helper = b'\xc3' if change == 'unknown helper' else A_DISPATCH
    il = sample(a.assemble(), helper=helper)
    il.function_extent = lambda va: (va, va + (len(helper) if va == HELPER else len(a.assemble())))
    offset = il.bin.va2off(SLOT)
    il.bin.d = il.bin.d[:offset] + (0x20000003).to_bytes(8, 'little') + il.bin.d[offset+8:]
    demo.write_demo(tmp_path)
    meta, original = _load_runtime(*find_game_files(tmp_path), False)
    il.meta, il.types = meta, original.types
    method, target = meta.methods[1], meta.methods[5]
    method.addr = ENTRY
    params = meta.method_params(method)
    params[0].type, params[0].name = (2 if change == 'different receiver' else 1), 'target'
    params[1].name = 'by'
    if change != 'non-interface':
        meta.typedefs[1].flags |= 0x20
    target.name, target.slot = 'Add', int(change == 'wrong slot')
    target.return_type = demo.BOOL if change == 'mismatched return' else demo.INT
    if change == 'static':
        target.flags |= 0x10
    body = '\n'.join(Decompiler(Lifter(il)).lift_method(method, meta.typedefs[0]))
    if change:
        assert 'target.Add(' not in body, body
    else:
        assert 'return target.Add(by);' in body, body
        execute(tmp_path, '''interface IScore { int Add(int n); }
        class T : IScore { int count;
            int IScore.Add(int n){return n + ++count;}
            static int Invoke(IScore target,int by) {''' + body + '''}
            static void Main(){
                var x = new T();
                if(Invoke(x,3)!=4 || Invoke(x,5)!=7)throw new Exception();
            }
        }''')


def test_instance_mixed_signature_uses_parameter_position():
    _, text = run_tail(
        [FLOAT, INT, DOUBLE],
        {"RCX": "this", "RDX": "stale", "R8": "count", "R9": "unrelated",
         "XMM0": "wrong", "XMM1": "amount", "XMM3": "scale"},
        static=False,
    )
    assert text == "this.Target(amount, count, scale); return;"


@pytest.mark.parametrize("value,expected", [("0", "false"), ("1", "true")])
def test_boolean_tail_arguments(value, expected):
    _, text = run_tail([BOOL], {"RCX": value})
    assert text == f"Example.Target({expected}); return;"


def test_byref_integer_and_float_still_use_gprs():
    lift, text = run_tail(
        [REF_INT, REF_FLOAT],
        {"RCX": "&s_20", "RDX": "&t7", "XMM0": "wrong", "XMM1": "alsoWrong"},
    )
    assert text == "Example.Target(ref s_20, ref t7); return;"
    assert lift.slot_types["s_20"] == INT
    assert lift._type_hints["t7"] == FLOAT


@pytest.mark.parametrize('attrs,keyword', [(0, 'ref'), (1, 'ref'), (2, 'out'), (3, 'ref'), (0x12, 'out')])
def test_parameter_attributes_match_at_declaration_call_and_tail(attrs, keyword):
    from il2cpp import Emitter
    pt = (0, REF_INT[1] | attrs)
    lift, text = run_tail([pt], {'RCX': '&s_20'})
    assert text == f'Example.Target({keyword} s_20); return;'
    lift.il.type_name = lambda ty: 'int'
    lift.meta.param_default_values = {}
    e = Emitter.__new__(Emitter)
    e.il, e.meta = lift.il, lift.meta
    method = lift.meta.methods[0]
    assert e.render_params(method) == f'{keyword} int p0'
    assert lift._positional_args(['&x'], method, VOID, [Expr('&x', pt, 'byref')]) == [keyword + ' x']


def test_out_attribute_on_a_value_argument_does_not_make_it_byref():
    _, text = run_tail([(0, INT[1] | 2)], {'RCX': 'value'})
    assert text == 'Example.Target(value); return;'


@pytest.mark.parametrize('name,op', [('op_Equality', '=='), ('op_Inequality', '!=')])
@pytest.mark.parametrize('change', ['', 'owner', 'signature', 'recursive', 'not special', 'untyped'])
def test_only_a_proved_string_operator_can_be_a_comparison(name, op, change):
    from il2cpp import Il2Cpp
    string = (0, 14 << 16)
    args = {'RCX': Expr('a', string, 'str'),
            'RDX': Expr('b', None if change == 'untyped' else string, 'str')}
    lift, ins = make_lifter([string, INT if change == 'signature' else string], args, returns=BOOL, name=name)
    lift.meta.typedefs[0] = NS(name='String', namespace='App' if change == 'owner' else 'System')
    lift.il._closed_type_key = Il2Cpp._closed_type_key.__get__(lift.il)
    m = lift.meta.methods[0]
    m.addr, m.flags = ins.near_branch_target, 0x16 if change == 'not special' else 0x896
    lift._current_method = NS(index=0 if change == 'recursive' else 42, return_type=0)
    lift._insn(ins, [ins], 0, None, ins.next_ip)
    text = lift.out[-1][1]
    assert (op in text) == (not change), text
    assert (name in text) == bool(change)


@pytest.mark.parametrize('change', ['', 'array', 'namespace', 'assembly', 'signature', 'instance', 'result',
                                    'not private', 'recursive'])
def test_create_string_requires_a_core_library_constructor_shape(change):
    from il2cpp import Il2Cpp
    string, char, chars = (0, 14 << 16), (0, 3 << 16), (0x4100, 0x1d << 16)
    args = {'RCX': 'obj' if change == 'instance' else '0',
            'RDX': Expr('code', INT, 'int'), 'R8': Expr('n', INT, 'int')}
    params = [INT if change == 'signature' else char, INT]
    if change == 'array':
        params = [chars, INT, INT]
        args.update(RDX=Expr('chars', chars, 'arr'), R8=Expr('start', INT, 'int'), R9=Expr('size', INT, 'int'))
    lift, ins = make_lifter(params, args, static=False, returns=INT if change == 'result' else string, name='CreateString')
    lift.meta.images = [NS(name='Game.dll' if change == 'assembly' else 'mscorlib.dll')]
    lift.meta.typedefs[0] = NS(name='String', namespace='User' if change == 'namespace' else 'System')
    lift.il._closed_type_key = Il2Cpp._closed_type_key.__get__(lift.il)
    lift.il.type_from_ptr = lambda p: char if p == 0x4100 else None
    m = lift.meta.methods[0]
    m.addr, m.flags, m.image = ins.near_branch_target, (6 if change == 'not private' else 0x81), 0
    lift._current_method = NS(index=0 if change == 'recursive' else 42, return_type=0)
    lift._insn(ins, [ins], 0, None, ins.next_ip)
    text = lift.out[-1][1]
    if change == 'array':
        assert 'new string(chars, start, size)' in text
    elif not change:
        assert 'new string(unchecked((char)(code)), n)' in text
    else:
        assert 'new string(' not in text and 'CreateString' in text, text


def test_field_address_byref_is_rendered_as_ref():
    _, text = run_tail([REF_INT], {"RCX": "&this.position"})
    assert text == "Example.Target(ref this.position); return;"


def test_pointer_parameter_keeps_its_address():
    _, text = run_tail([POINTER], {"RCX": "&s_20"})
    assert text == "Example.Target(&s_20); return;"


def test_by_value_struct_is_not_rendered_as_ref():
    _, text = run_tail([STRUCT], {"RCX": "&s_20"})
    assert text == "Example.Target(s_20); return;"


def test_float_at_fifth_position_is_not_filled_by_xmm_tail():
    _, text = run_tail(
        [INT, INT, INT, INT, FLOAT],
        {"RCX": "a", "RDX": "b", "R8": "c", "R9": "d", "XMM0": "stale"},
    )
    assert text == "Example.Target(a, b, c, d); return;"


def test_unknown_float_register_does_not_reuse_gpr_or_old_pending():
    missing = Expr("v91", None, "?")
    missing._unk = True
    lift, ins = make_lifter([FLOAT], {"RCX": "stale", "XMM0": missing})
    lift._xmm_pending = [(0, Expr("previous_call_value", FLOAT, "float"))]
    lift._insn(ins, [ins], 0, None, ins.next_ip)
    text = " ".join(code for _, code, _ in lift.out)
    assert "stale" not in text
    assert "previous_call_value" not in text
    assert "v91" in text or "_" in text


def test_zero_arg_method_does_not_receive_xmm_residue():
    _, text = run_tail([], {"RCX": "junk", "XMM0": "junkFloat"})
    assert text == "Example.Target(); return;"


def test_sret_abi_is_left_unchanged_by_this_scoped_fix():
    _, text = run_tail([INT], {"RCX": "buffer", "RDX": "argument"}, returns=STRUCT, sret=True)
    assert text == "return Example.Target(buffer); /* tail */"


def test_generic_return_abi_is_not_guessed():
    _, text = run_tail([FLOAT], {"RCX": "legacy", "XMM0": "value"}, returns=GENERIC)
    assert text == "return Example.Target(legacy); /* tail */"


def test_nonfloat_tail_output_is_unchanged():
    _, text = run_tail([INT, INT], {"RCX": "first", "RDX": "second", "XMM2": "irrelevant"})
    assert text == "Example.Target(first, second); return;"

def test_proved_sqrt_helper_tail_uses_xmm0_without_gpr_spray():
    lift, ins = make_lifter(
        [], {"RAX": "stale", "RCX": "junk",
             "XMM0": Expr("value", DOUBLE, "float")}, returns=DOUBLE
    )
    lift.rt_sqrt = 0x2000
    lift._insn(ins, [ins], 0, None, ins.next_ip)
    text = " ".join(code for _, code, _ in lift.out)
    assert text == "return Math.Sqrt(value); /* tail */"
    assert "junk" not in text and "sub_" not in text


def test_tail_stack_arguments_follow_the_existing_return_address():
    lift, ins = make_lifter([INT] * 6, dict(RCX='a', RDX='b', R8='c', R9='d'), returns=INT)
    lift.stack_map = {0x20: 'home4', 0x28: 'fifth', 0x30: 'sixth'}
    lift._insn(ins, [ins], 0, None, ins.next_ip)
    assert lift.out[0][1] == 'return Example.Target(a, b, c, d, fifth, sixth); /* tail */'


@pytest.mark.parametrize('static', [False, True])
def test_forwarded_struct_return_buffer_preserves_float_and_receiver(static):
    regs = dict(RCX='&__ret', RDX='receiver' if not static else 'number',
                R8='number', XMM2='weight' if static else 'stale', XMM3='weight')
    lift, ins = make_lifter([INT, FLOAT], regs, returns=STRUCT, static=static, sret=True)
    lift._current_method = NS(return_type=0, name='Forward')
    lift.slot_types['__ret'] = STRUCT
    lift.il._closed_type_key = lambda t: t
    lift._insn(ins, [ins], 0, None, ins.next_ip)
    receiver = 'Example' if static else 'receiver'
    assert lift.out[0][1] == f'return {receiver}.Target(number, weight); /* tail */'


@pytest.mark.parametrize('destination', ['register', 'cell'])
@pytest.mark.parametrize('returns', [VOID, INT, DOUBLE])
def test_indirect_tail_emits_one_call_then_returns_its_actual_lane(destination, returns):
    from test_stack_args import make_call_lifter
    lift, _ = make_call_lifter([INT], dict(RCX='x', RDX='stale'), returns=returns)
    lift._current_method = NS(return_type=0, addr=0x1000, name='Forward')
    lift._return_reg = Lifter._return_value_register(returns)
    lift._thunk_cache = {}
    lift.il.bin = lift.bin
    lift.bin.exports = {}
    lift.il.decode_slot = lambda _: {'kind': 3, 'icall': True, 'method': 0, 'text': 'Example.Target'}
    if destination == 'cell':
        code = 'ff25fa0f0000'
    else:
        code = 'ffe0'
        lift.regs['RAX'] = lift._usage_value(lift.il.decode_slot(0x2000))
    ins = Decoder(64, bytes.fromhex(code), ip=0x1000).decode()
    lift._insn(ins, [ins], 0, None, ins.next_ip)
    lines = [line for _, line, _ in lift.out]
    if returns == VOID:
        assert lines == ['Example.Target(x);', 'return;']
    else:
        assert lines == ['var t0 = Example.Target(x);', 'return t0;']


def test_unmapped_direct_tail_is_not_a_silent_return_or_local_goto():
    from il2cpp.prelude import IncompleteLift
    lift, ins = make_lifter([], {})
    lift.il.addr_candidates.clear()
    lift.il.addr_to_method.clear()
    lift.bin.is_exec_va = lambda _: False
    with pytest.raises(IncompleteLift, match='tail target'):
        lift._insn(ins, [ins], 0, None, ins.next_ip)
