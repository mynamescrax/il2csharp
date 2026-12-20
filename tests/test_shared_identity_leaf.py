"""A native mov-rcx-to-rax leaf can replace a shared call by a copy."""
from types import SimpleNamespace as NS

import pytest

from il2cpp import Expr, Lifter


VA = 0x1234
CANDS = [('method', 0), ('generic', 1)]


def setup(code=b'\x48\x8b\xc1\xc3'):
    lift = Lifter.__new__(Lifter)
    lift.bin = NS(is_exec_va=lambda va: va == VA,
                  read=lambda va, n: code[:n])
    return lift


def test_exact_native_leaf_and_pure_registers_return_rcx():
    lift = setup()
    value = Expr('this.type', None, 'obj')
    args = [value, Expr('0', None, 'int'), None, None]
    assert lift._shared_identity_value(VA, CANDS, args, []) is value


def test_near_match_or_single_owner_declines():
    value = Expr('this.type', None, 'obj')
    args = [value, Expr('0', None, 'int')]
    assert setup(b'\x48\x8b\xc1\x90')._shared_identity_value(
        VA, CANDS, args, []) is None
    assert setup()._shared_identity_value(VA, CANDS[:1], args, []) is None


def test_side_effecting_or_unknown_inputs_decline():
    lift = setup()
    value = Expr('graph.GetType()', None, 'obj')
    assert lift._shared_identity_value(
        VA, CANDS, [value, Expr('0', None, 'int')], []) is None
    value = Expr('this.type', None, 'obj')
    assert lift._shared_identity_value(
        VA, CANDS, [value, Expr('DoWork()', None, 'obj')], []) is None
    assert lift._shared_identity_value(
        VA, CANDS, [value], [(0, Expr('DoWork()', None, 'obj'))]) is None
    value._unk = True
    assert lift._shared_identity_value(VA, CANDS, [value], []) is None


def test_address_and_float_values_decline():
    lift = setup()
    for value in (Expr('&s_8', None, 'ptr'), Expr('real1', None, 'float')):
        assert lift._shared_identity_value(VA, CANDS, [value], []) is None


def test_reference_comparison_leaf_has_one_meaning_at_calls_and_tails(tmp_path):
    from il2cpp import Decompiler, demo
    from il2cpp.cli import _load_runtime, find_game_files
    from test_runtime_helpers import Asm, ENTRY, HELPER, sample
    from test_computed_values import execute
    demo.write_demo(tmp_path)
    meta, original = _load_runtime(*find_game_files(tmp_path), False)
    method = meta.methods[1]
    method.addr, method.return_type = ENTRY, demo.BOOL
    for param, name in zip(meta.method_params(method), ('a', 'b')):
        param.name, param.type = name, len(original.types)
    methods, checks = [], []
    for i, (op, tail) in enumerate([('94', False), ('95', False), ('94', True), ('95', True)]):
        a = Asm(ENTRY)
        a.jmp(HELPER) if tail else a.call(HELPER).ret()
        helper = bytes.fromhex('483bca 0f' + op + 'c0 c3')
        il = sample(a.assemble(), helper=helper)
        il.meta, il.types = meta, original.types + [(0, 0x1c << 16)]
        il.addr_candidates[HELPER] = [('method', 2), ('method', 8)]
        meta.methods[2].addr = meta.methods[8].addr = HELPER
        body = '\n'.join(Decompiler(Lifter(il)).lift_method(method, meta.typedefs[0]))
        assert 'ReferenceEquals(a, b)' in body and 'sub_' not in body, body
        methods.append(f'static bool F{i}(object a, object b) {{ {body} }}')
        expected = ('!' if op == '95' else '') + 'ReferenceEquals(a,b)'
        checks.append(f'if(F{i}(a,b)!=({expected})) throw new Exception("{i}");')
    execute(tmp_path, 'class T {' + '\n'.join(methods) + '''
        static void Main(){
            var xs = new object[] {null, new object(), new string('A',2), new string('A',2), 42, 42};
            foreach(var a in xs) foreach(var b in xs) {
    ''' + '\n'.join(checks) + '}}}')


@pytest.mark.parametrize('bad', ['narrow', 'other lane', 'trailing write', 'numeric', 'unknown', 'byref',
                                 'extra call', 'other return', 'unresolved', 'one owner', 'klass'])
def test_shared_reference_comparison_requires_typed_references_and_an_exact_body(bad):
    body = bytes.fromhex({'narrow': '3bca0f94c0c3cc', 'other lane': '483bc10f94c0c3',
                          'trailing write': '483bca0f94c08901c3'}.get(bad, '483bca0f94c0c3'))
    lift = setup(body)
    ty = (0, 0x1c << 16)
    result = None if bad == 'unresolved' else (0, (8 if bad == 'other return' else 2) << 16)
    lift.il = NS(shared_return_type=lambda va: result, _type_enum=lambda t: t[1] >> 16 & 255)
    left = Expr('a', ty, 'obj')
    if bad == 'numeric':
        left.ty, left.kind = (0, 10 << 16), 'int'
    if bad == 'byref':
        left.ty = (0, ty[1] | 1 << 29)
    if bad == 'unknown':
        left._unk = True
    if bad == 'klass':
        left.kind = 'klass'
    args = [left, Expr('b', ty, 'obj')]
    if bad == 'extra call':
        args.append(Expr('Read()'))
    assert lift._shared_reference_test(VA, CANDS[:1] if bad == 'one owner' else CANDS, args, []) is None
