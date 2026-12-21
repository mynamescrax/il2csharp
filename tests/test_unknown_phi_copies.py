"""An unknown register contributes no copy. A merge of only unknown values stays unknown."""
from types import SimpleNamespace

from il2cpp import Decompiler
from il2cpp.expr import Expr

FLAGS = '!flags'


def _unk(name):
    e = Expr(name, None, '?')
    e._unk = True
    return e


def _blk(preds, end_state):
    return SimpleNamespace(preds=list(preds), end_state=end_state)


def _dec():
    dec = Decompiler.__new__(Decompiler)
    dec.L = SimpleNamespace(out=None, _note_use=lambda v: None,
                            _aggregate_phi_types={}, _u=500, _cur_ip=0)
    dec.phi_pre = {}
    dec._var_types = {}
    return dec


def _loop_blocks(entry_val, body_val):
    # 0 entry -> 1 header <- 2 latch
    return {
        0: _blk([], {'RBX': entry_val}),
        1: _blk([0, 2], None),
        2: _blk([1], {'RBX': body_val}),
    }


def test_unknown_entry_edge_gets_no_copy_but_back_edge_does():
    blocks = _loop_blocks(_unk('v3'), Expr('v40', None, 'int'))
    dec = _dec()
    dec._build_phi_copies(blocks, {(1, 'RBX'): 'v40'}, FLAGS)
    # back edge carries the phi itself (no copy), entry is unknown (no copy)
    assert dec.phi_copies == {}

    blocks = _loop_blocks(_unk('v3'), Expr('v41 + 1', None, 'int'))
    dec = _dec()
    dec._build_phi_copies(blocks, {(1, 'RBX'): 'v41'}, FLAGS)
    assert dec.phi_copies == {(2, 1): ['v41 = v41 + 1;']}


def test_known_entry_value_still_copies():
    blocks = _loop_blocks(Expr('this.count', None, 'int'), Expr('v41 + 1', None, 'int'))
    dec = _dec()
    dec._build_phi_copies(blocks, {(1, 'RBX'): 'v41'}, FLAGS)
    assert dec.phi_copies[(0, 1)] == ['v41 = this.count;']
    assert dec.phi_copies[(2, 1)] == ['v41 = v41 + 1;']


def test_all_unknown_phi_propagates_through_a_chain():
    # 0 -> 1 (phi A over unk sources from 0 and 3), 1 -> 2 (phi B = A | unk)
    phi_a = Expr('v50', None, '?')
    blocks = {
        0: _blk([], {'RSI': _unk('v4')}),
        3: _blk([], {'RSI': _unk('v9')}),
        1: _blk([0, 3], {'RSI': phi_a}),
        4: _blk([], {'RSI': _unk('v11')}),
        2: _blk([1, 4], None),
    }
    phi = {(1, 'RSI'): 'v50', (2, 'RSI'): 'v51'}
    assert Decompiler._unknown_phis(blocks, phi, FLAGS) == {'v50', 'v51'}
    dec = _dec()
    dec._build_phi_copies(blocks, phi, FLAGS)
    assert dec.phi_copies == {}


def test_one_real_source_makes_the_phi_known():
    phi_a = Expr('v50', None, '?')
    blocks = {
        0: _blk([], {'RSI': _unk('v4')}),
        3: _blk([], {'RSI': Expr('arg', None, 'obj')}),
        1: _blk([0, 3], {'RSI': phi_a}),
        4: _blk([], {'RSI': _unk('v11')}),
        2: _blk([1, 4], None),
    }
    phi = {(1, 'RSI'): 'v50', (2, 'RSI'): 'v51'}
    assert Decompiler._unknown_phis(blocks, phi, FLAGS) == set()
    dec = _dec()
    dec._build_phi_copies(blocks, phi, FLAGS)
    assert dec.phi_copies == {(3, 1): ['v50 = arg;'], (1, 2): ['v51 = v50;']}


def test_flags_phis_are_never_candidates():
    blocks = {0: _blk([], {FLAGS: _unk('v1')}), 1: _blk([0], None)}
    assert Decompiler._unknown_phis(blocks, {(1, FLAGS): 'v2'}, FLAGS) == set()


def test_long_copy_chain_is_not_truncated():
    dec = _dec()
    copies = [(f'v{i}', f'v{i + 1}') for i in range(350)]
    assert dec._order_copies(copies) == [f'{dst} = {src};' for dst, src in copies]


def test_cycle_spills_and_aliases_replace_only_local_tokens():
    dec = _dec()
    dec.phi_names = {'v1', 'v2'}
    copies = [('v1', 'v2'), ('v2', 'Lookup(v1, "v1", this.v1) /* v1 */')]
    assert dec._order_copies(copies) == ['v501 = v1;', 'v1 = v2;',
                                        'v2 = Lookup(v501, "v1", this.v1) /* v1 */;']
    blocks = {0: {'v1': {1: 'x'}, 'v2': {1: 'x'}},
              1: {'v3': {0: 'Pair(v2, "v2")'}, 'v4': {0: 'Pair(v1, "v1")'}}}
    assert dec._coalesce_phis(blocks) == {'v2': 'v1'}
    assert blocks[1]['v3'][0] == 'Pair(v1, "v2")'


def test_long_expression_reaches_phi_assignment():
    text = '"' + 'x' * 401 + '"'
    blocks = _loop_blocks(Expr(text), Expr('v41'))
    dec = _dec()
    dec._build_phi_copies(blocks, {(1, 'RBX'): 'v41'}, FLAGS)
    assert dec.phi_copies == {(0, 1): [f'v41 = {text};']}


def test_unknown_cycles_with_and_without_a_real_seed():
    phi = {(1, 'RSI'): 'v1', (2, 'RSI'): 'v2'}
    blocks = {0: _blk([], {'RSI': _unk('v3')}),
              1: _blk([0, 2], {'RSI': Expr('v1')}),
              2: _blk([1], {'RSI': Expr('v2')})}
    assert Decompiler._unknown_phis(blocks, phi, FLAGS) == {'v1', 'v2'}
    blocks[0].end_state['RSI'] = Expr('42')
    assert not Decompiler._unknown_phis(blocks, phi, FLAGS)


def test_join_copies_follow_real_consumers_and_keep_unobserved_effects():
    from il2cpp import Block
    dec = _dec()
    dec.L._param_names = set()
    dec.phi_pre = {1: [('v100', 'v14 + 7')]}
    a, b = Block(0, []), Block(1, [])
    a.succs, b.preds = [1], [0]
    # Only v1 is read directly. v2 and v3 feed that use. v4 and v5
    # are an unreachable copy cycle, even though both names are in text.
    b.stmts = ['Use(v1, "v4", this.v5); // v6']
    b.ret, b.switch_idx, b.cond = 'v10', 'v11', 'v12 == 1'
    values = ['v2 + v3', 'v1', '23', 'v5', 'v4', 'v6', 'Read(v13)', 'a[i]', 'v8 / v3',
              'w', '10', '24', '5', 'tmp', '0', 'v13', 'v17', 'x.Name', 'v1 + 42']
    a.end_state = {f'k{n}':Expr(s) for n,s in enumerate(values,1)}
    phi = {(1,k):f'v{j}' for j,k in enumerate(a.end_state,1)}
    expected = {1,2,3,7,8,9,10,11,12,13,14,18}
    assert set(dec._live_phis([a,b],phi).values()) == {f'v{x}' for x in expected}


def test_unused_scratch_merge_does_not_make_an_observable_branch(tmp_path):
    from il2cpp import demo
    from il2cpp.cli import _load_runtime, find_game_files
    from il2cpp import Lifter
    from synth_x64 import Asm
    from test_runtime_helpers import ENTRY,sample
    a = Asm(ENTRY).raw('85c9').je('other').raw('41b907000000').jmp('join')
    a.label('other').raw('41b908000000').label('join').raw('8bc2').ret()
    il = sample(a.assemble())
    demo.write_demo(tmp_path)
    meta, template = _load_runtime(*find_game_files(tmp_path), False)
    il.meta, il.types, il.field_offsets = meta, template.types, template.field_offsets
    m = meta.methods[1]
    m.addr = ENTRY
    dec = Decompiler(Lifter(il))
    body = dec.lift_method(m, meta.typedefs[0])
    assert not dec.phi_copies, dec.phi_copies
    assert body == ['return bonus;']


def test_missing_and_unknown_values_are_all_unknown():
    assert Decompiler._phi_all_unknown([None, _unk('v16')])
    assert Decompiler._phi_all_unknown([_unk('v16'), _unk('v17')])
    assert Decompiler._phi_all_unknown([None, None])


def test_one_real_value_makes_the_phi_known():
    assert not Decompiler._phi_all_unknown(
        [_unk('v16'), Expr('arg', None, 'obj')])
    assert not Decompiler._phi_all_unknown(
        [Expr('this.count', None, 'int'), None])


def test_the_merge_flag_is_the_same_predicate():
    # the merge assigns `merged[k]._unk = True` exactly when the predicate
    # holds; a merged Expr starts from `_phi_all_unknown`'s answer.
    phi = Expr('v51', None, '?')
    phi._unk = Decompiler._phi_all_unknown([None, _unk('v16')])
    assert phi._unk is True
    real = Expr('v52', None, '?')
    real._unk = Decompiler._phi_all_unknown([_unk('v16'), Expr('x', None, 'obj')])
    assert real._unk is False
