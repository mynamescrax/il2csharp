"""Win64 stack arguments and stack parameters keep their real positions."""
from types import SimpleNamespace as NS

from iced_x86 import Decoder

from il2cpp import Expr, Lifter, MethodDef, ParamDef
from test_native_values import execute

VOID = (0, 0x01 << 16)
INT = (0, 0x08 << 16)
FLOAT = (0, 0x0C << 16)
REF_FLOAT = (0, (0x0C << 16) | (1 << 29))


def make_call_lifter(params, regs, *, returns=VOID, static=True, name="Target"):
    target = 0x2000
    m = MethodDef(0, name, 0, 0, 0, -1, 1, 0x10 if static else 0, 0, 0, len(params))
    types = [returns] + params
    meta = NS(
        methods=[m],
        typedefs=[NS(name="Example", namespace="", is_valuetype=False)],
        method_params=lambda method: [ParamDef(f"p{i}", i, i + 1) for i in range(len(params))],
    )
    il = NS(
        meta=meta,
        types=types,
        addr_candidates={target: [("method", 0)]},
        addr_to_method={target: ("method", 0)},
        function_extent=lambda va: (va, va + 16),
        returns_sret=lambda ty: False,
        _type_enum=lambda ty: ((ty[1] >> 16) & 0xFF) if ty else None,
        type_from_ptr=lambda ptr: None,
    )
    lift = Lifter.__new__(Lifter)
    lift.il, lift.meta = il, meta
    lift.bin = NS(is_exec_va=lambda va: va == target, qword=lambda addr: None)
    lift.regs = {r: (e if isinstance(e, Expr) else Expr(e, None, "float" if r.startswith("XMM") else "int"))
                 for r, e in regs.items()}
    lift.out = []
    lift.cur_va = 0x1000
    lift._type_hints, lift._var_types = {}, {}
    lift.slot_types, lift.stack_map, lift.stack_values, lift.addr_of = {}, {}, {}, {}
    lift.rsp_delta = lift.var_n = 0
    lift._call_class_args = None
    lift._xmm_pending = []
    lift.rt_init_meta = None
    lift.rethrow_va = None
    lift.raise_va = None
    lift.rt_value_box = None
    lift.rt_alloc = None
    lift.rt_arrnew = set()
    lift.rt_wbarrier = set()
    lift.rt_names = {}
    lift.vt_recv_slot = None
    lift.vt_recv = None
    lift.dry = lift.asm_comments = lift._copying = False
    lift._cur_ip = 0
    lift.flags = None
    ins = Decoder(64, b"\xe8\xfb\x0f\x00\x00", ip=0x1000).decode()  # call 0x2000
    return lift, ins


def test_resolved_call_recovers_the_fifth_stack_argument_without_xmm_tail_noise():
    lift, ins = make_call_lifter(
        [INT, INT, INT, INT, INT],
        {"RCX": "a", "RDX": "b", "R8": "c", "R9": "d", "XMM0": Expr("stale", FLOAT, "float")},
        returns=INT,
    )
    lift.stack_map[0x20] = "s_20"
    lift.stack_values["s_20"] = Expr("e", INT, "int")
    lift._insn(ins, [ins], 0, None, ins.next_ip)
    assert lift.out == [(ins.ip, "var %s = Example.Target(a, b, c, d, e);" % lift.regs["RAX"].text, None)]


def test_fifth_ref_argument_is_forwarded_and_invalidates_the_pointee():
    lift, ins = make_call_lifter([INT] * 4 + [REF_FLOAT],
                                 {'RCX': 'a', 'RDX': 'b', 'R8': 'c', 'R9': 'd'}, returns=INT)
    lift.il._sf_field_size = lambda ty, depth: 4 if ty == FLOAT else 8
    lift.stack_map = {0x20: 's_20', 0x38: 's_38', 0x3c: 's_3c'}
    p = Expr('&s_38', REF_FLOAT, 'ptr')
    p._stack_offset = 0x38
    lift.stack_values = {'s_20': p, 's_38': Expr('1.0f', FLOAT, 'float')}
    for off, val in ((0x38, '1.0f'), (0x3c, '2.0f')):
        lift._stack_store(off, 4, Expr(val, FLOAT, 'float'))
    lift._insn(ins, [ins], 0, None, ins.next_ip)
    assert 'Example.Target(a, b, c, d, ref s_38)' in lift.out[-1][1]
    assert lift.slot_types['s_38'] == FLOAT
    assert 's_38' not in lift.stack_values and lift._stack_piece(0x38, 4) is None
    assert lift._stack_piece(0x3c, 4).text == '2.0f'


def test_sret_call_kills_byref_register_and_stack_arguments():
    vec = (1, 0x11 << 16)
    dest = Expr('&s_50', vec, 'ptr')
    dest._stack_offset = 0x50
    first = Expr('&s_30', REF_FLOAT, 'ptr')
    first._stack_offset = 0x30
    lift, ins = make_call_lifter([REF_FLOAT, INT, INT, REF_FLOAT],
                                 {'RCX': dest, 'RDX': first, 'R8': 'b', 'R9': 'c'}, returns=vec)
    lift.il._sf_field_size = lambda ty, depth: 12 if ty == vec else 4
    lift.il._closed_type_key = lambda ty: ty
    lift.il.returns_sret = lambda ty: ty == vec
    lift.il.instance_field_chain = lambda td: {}
    lift.meta.typedefs.append(NS(name='Vec', is_valuetype=True))
    lift.stack_map = {0x20: 's_20', 0x30: 's_30', 0x34: 's_34', 0x50: 's_50'}
    lift.stack_values = {'s_20': Expr('&s_34', REF_FLOAT, 'ptr')}
    for off in (0x30, 0x34):
        lift._stack_store(off, 4, Expr('1.0f', FLOAT, 'float'))
    lift._insn(ins, [ins], 0, None, ins.next_ip)
    assert 'Example.Target(ref s_30, b, c, ref s_34)' in lift.out[-1][1]
    assert lift._stack_piece(0x30, 4) is None and lift._stack_piece(0x34, 4) is None


def test_missing_stack_position_does_not_erase_later_argument():
    lift, ins = make_call_lifter([INT]*6, {'RCX': 'a', 'RDX': 'b', 'R8': 'c', 'R9': 'd'})
    lift.stack_map = {0x28: 's_28'}
    lift.stack_values = {'s_28': Expr('after', INT, 'int')}
    lift._insn(ins, [ins], 0, None, ins.next_ip)
    assert 'Example.Target(a, b, c, d, _, after);' == lift.out[-1][1]


def test_entry_stack_parameter_survives_fixed_frame_allocation():
    m = MethodDef(0, "StackArgUser", 0, 0, 0, -1, 1, 0x10, 0, 0, 5)
    meta = NS(
        methods=[m],
        typedefs=[NS(index=0, is_valuetype=False)],
        method_params=lambda method: [ParamDef(f"p{i}", i, i) for i in range(5)],
    )
    il = NS(types=[INT] * 5,
            returns_sret=lambda ty: False,
            _type_enum=lambda ty: (ty[1] >> 16) & 0xFF if ty else None,
            type_from_ptr=lambda ptr: None,
            instance_field_chain=lambda td: {})
    lift = Lifter.__new__(Lifter)
    lift.il, lift.meta = il, meta
    lift.bin = NS()
    lift.regs = {"RCX": Expr("this", None, "obj")}
    lift.out, lift._type_hints, lift._var_types = [], {}, {}
    lift.slot_types, lift.stack_map, lift.stack_values, lift.addr_of = {}, {}, {}, {}
    lift.rsp_delta = lift.var_n = 0
    lift.dry = lift.asm_comments = lift._copying = False
    lift._cur_ip = 0
    lift.flags = None
    lift._setup_entry(m, meta.typedefs[0])
    out = execute(lift, "4883ec20448b442448")  # sub rsp,20h ; mov r8d,[rsp+48h]
    assert lift.regs["R8"].text == "p4"
    assert lift.stack_map[0x28] == "p4"
    assert out == []


def test_resolved_scalar_float_result_uses_xmm0():
    lift, ins = make_call_lifter([], {"RAX": "staleInt", "XMM0": "staleFloat"}, returns=FLOAT)
    lift._insn(ins, [ins], 0, None, ins.next_ip)
    assert lift.out == [(ins.ip, "var %s = Example.Target();" % lift.regs["XMM0"].text, None)]
    assert lift.regs["RAX"]._unk


def test_resolved_byref_float_result_uses_rax():
    lift, ins = make_call_lifter([], {"RAX": "staleInt", "XMM0": "staleFloat"}, returns=REF_FLOAT)
    lift._insn(ins, [ins], 0, None, ins.next_ip)
    assert lift.out == [(ins.ip, "var %s = Example.Target();" % lift.regs["RAX"].text, None)]
    assert lift.regs.get("XMM0") is None or lift.regs["XMM0"]._unk


def test_undefined_integer_registers_do_not_turn_into_local_arguments():
    missing = Expr('v85')
    missing._unk = True
    lift, ins = make_call_lifter([INT,INT,INT], {'RCX':'first','RDX':missing,'R8':'third'}, returns=INT)
    lift._insn(ins, [ins], 0, None, ins.next_ip)
    assert 'Example.Target(first, _, third)' in lift.out[-1][1], lift.out


def test_unresolved_call_does_not_restore_trailing_clobbers_after_xmm_truncation():
    from test_runtime_helpers import ENTRY, HELPER, sample
    from synth_x64 import Asm
    unknown = Expr('v70')
    unknown._unk = True
    lift, ins = make_call_lifter([], {'RCX':'x','RDX':unknown,'R8':unknown,'R9':unknown,
                                     'XMM0':Expr('stale',FLOAT,'float')}, returns=INT)
    il = sample(Asm(ENTRY).call(HELPER).ret().assemble())
    lift.__init__(il)
    lift._entry_live_call_args = lambda *args: None
    lift._insn(ins, [ins], 0, None, ins.next_ip)
    assert 'sub_2000(x)' in lift.out[-1][1], lift.out
