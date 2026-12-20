"""Metadata-safe constructor chains and single-identity object allocation."""
from types import SimpleNamespace as NS

import pytest

from il2cpp import Emitter, Expr, Il2Cpp, Lifter, MethodDef

VOID = (0, 0x01 << 16)
INT = (0, 0x08 << 16)
OBJECT = (0, 0x1C << 16)


def class_ty(index, *, byref=False):
    return (index, (0x12 << 16) | ((1 << 29) if byref else 0))


def value_ty(index):
    return (index, 0x11 << 16)


def typedef(index, name, namespace="", *, parent=-1, value=False, generic=-1):
    return NS(index=index, name=name, namespace=namespace, parent=parent,
              is_valuetype=value, generic_container=generic)


def method(index, declaring, *, name=".ctor", params=0, static=False,
           return_type=0, generic=-1):
    return MethodDef(index, name, declaring, return_type, 0, generic, 1,
                     0x10 if static else 0, 0, 0xFFFF, params)


def bare_il(typedefs, types):
    il = Il2Cpp.__new__(Il2Cpp)
    il.meta = NS(typedefs=typedefs)
    il.types = types
    il.bin = NS()
    il._bases_cache = {}
    return il


@pytest.mark.parametrize('change', ['', 'saved wide input', 'overload', 'unrelated field', 'other source',
                                    'different offset', 'other call', 'effect before', 'effect after',
                                    'hidden', 'generic', 'side entrance', 'pad', 'partial store'])
def test_inlined_base_constructor_needs_exact_inherited_writes(change):
    from il2cpp import Block
    from il2cpp.iterator_ctor import fold_inlined_constructors
    from synth_x64 import Asm
    from test_runtime_helpers import ENTRY, EXPORT, HELPER, OTHER, sample
    prefix = '48895c2408 57 4883ec20 8bfa 488bd9 33d2'
    epilogue = '488b5c2430 4883c420 5f c3'
    parent = Asm(HELPER).raw(prefix).call(OTHER).raw('897b10 ' + epilogue).assemble()
    seq = Asm(ENTRY).raw(prefix).call(EXPORT if change == 'other call' else OTHER)
    seq.raw({'different offset': '897b14', 'partial store': '66897b10'}.get(change, '897b10'))
    seq.raw('897b14 ' + epilogue)
    il = sample(seq.assemble(), helper=parent)
    il.types = [VOID, INT, class_ty(0), class_ty(1), OBJECT]
    meta = il.meta
    meta.typedefs = [typedef(0, 'Child', parent=3), typedef(1, 'Parent', parent=4),
                     typedef(2, 'Object', namespace='System')]
    for td in meta.typedefs:
        td.declaring, td.flags, td.field_count = -1, 0, int(td.index != 2)
    if change == 'generic':
        meta.typedefs[1].generic_container = 0
    meta.fields = [NS(name='Score', type=1), NS(name='Seed', type=1)]
    meta.type_fields = lambda td: [td.index] if td.index != 2 else []
    il.field_offsets = [[20], [16], []]
    il.instance_field_chain = lambda i: {16: ('Seed', 1), 20: ('Score', 1)}
    if change == 'hidden':
        il._hidden_fields = {(0, 16): 1}
    meta.methods = [method(i, i, params=int(i != 2)) for i in range(3)]
    for row, addr in zip(meta.methods, (ENTRY, HELPER, OTHER)):
        row.addr, row.flags = addr, 6
        il.addr_candidates[addr] = [('method', row.index)]
    meta.method_params = lambda m: [NS(name='n', type=1)] if m.param_count else []
    meta.type_methods = lambda td: [td.index] * (2 if td.index == 1 and change == 'overload' else 1)
    il.function_extent = lambda a: (a, a + len(parent))
    lift = NS(il=il, meta=meta, _current_method=meta.methods[0])
    b = Block(0, seq.insns())
    b.term, b.ret, b.is_entry = ('ret',), '', True
    b.stmts = ['base..ctor();', 'this.Seed = n;', 'this.Score = n;']
    if change == 'other source':
        b.stmts[1] = 'this.Seed = Other();'
    elif change == 'saved wide input':
        b.stmts[1] = 'this.Seed = unchecked((int)(t0));'
        b.stmts.insert(0, 'var t0 = unchecked((long)(int)(n));')
    elif change == 'unrelated field':
        b.stmts[1] = 'this.Other = n;'
    elif change in ('effect before', 'effect after'):
        b.stmts.insert(int(change == 'effect after'), 'Observe();')
    elif change == 'side entrance':
        b.preds.append(1)
    before = b.stmts[:]
    fold_inlined_constructors(lift, meta.typedefs[0], [b], {0} if change == 'pad' else set())
    if change in ('', 'saved wide input'):
        assert b.stmts == before[:-3] + ['base..ctor(n);', 'this.Score = n;']
    else:
        assert b.stmts == before


def make_lifter(methods, chain=(0, 1), *, caller_name=".ctor",
                caller_declaring=0, typedefs=None, method_specs=()):
    typedefs = typedefs or [typedef(0, "Child"), typedef(1, "Base")]
    lift = Lifter.__new__(Lifter)
    lift.meta = NS(methods=methods, typedefs=typedefs,
                   method_params=lambda m: [])
    lift.il = NS(
        types=[VOID, INT],
        method_specs=list(method_specs),
        _type_enum=lambda ty: (ty[1] >> 16) & 0xFF if ty else 0,
        base_chain_tds=lambda td: tuple(chain) if td == chain[0] else (td,),
    )
    lift.bin = NS()
    lift._current_method = method(99, caller_declaring, name=caller_name)
    lift._current_td = typedefs[caller_declaring]
    return lift


def fresh(text="new Child()", ty=None):
    e = Expr(text, class_ty(0) if ty is None else ty, "obj")
    e._alloc = text
    return e


def test_inheritance_caches_are_isolated_per_il2cpp_instance():
    first = Il2Cpp(NS(typedefs=[]), NS())
    second = Il2Cpp(NS(typedefs=[]), NS())
    assert first._bases_cache is not second._bases_cache
    assert first._chain_cache is not second._chain_cache
    first._bases_cache[0] = (0,)
    first._chain_cache[0] = {16: ("value", 0)}
    assert second._bases_cache == {}
    assert second._chain_cache == {}


def test_deep_base_chain_keeps_inherited_fields_and_stops_at_cycles():
    rows = [typedef(i, f'Level{i}', parent=i+1) for i in range(24)]
    for td in rows:
        td.field_start, td.field_count = 0, 0
    rows[-1].parent, rows[-1].field_count = 5, 1
    il = bare_il(rows, [class_ty(i) for i in range(24)] + [INT])
    il.field_offsets = [[] for _ in rows[:-1]] + [[16]]
    il.meta.fields = [NS(name='root', type=24)]
    il.meta.type_fields = lambda td: range(td.field_count)
    assert il.base_chain_tds(0) == tuple(range(24))
    assert il.instance_field_chain(0) == {16: ('root', 24)}
    assert il.instance_field_chain(-1) is None
    assert il.static_off_names(-1) is None


def test_object_parent_edge_reaches_unique_system_object():
    tds = [typedef(0, "Child", parent=0), typedef(1, "Object", "System")]
    il = bare_il(tds, [OBJECT])
    assert il.base_chain_tds(0) == (0, 1)
    assert il.td_of_ty(OBJECT) == 1


def test_class_and_object_parent_edges_form_complete_chain():
    tds = [typedef(0, "Child", parent=0), typedef(1, "Base", parent=1),
           typedef(2, "Object", "System")]
    il = bare_il(tds, [class_ty(1), OBJECT])
    assert il.base_chain_tds(0) == (0, 1, 2)


@pytest.mark.parametrize("objects", [[], [typedef(1, "Object", "Other")],
                                      [typedef(1, "Object", "System"),
                                       typedef(2, "Object", "System")]])
def test_object_edge_declines_without_one_canonical_system_object(objects):
    tds = [typedef(0, "Child", parent=0)] + objects
    il = bare_il(tds, [OBJECT])
    assert il.base_chain_tds(0) == (0,)
    assert il.td_of_ty(OBJECT) is None


def test_inheritance_cycle_stops_without_duplicate_typedefs():
    tds = [typedef(0, "A", parent=0), typedef(1, "B", parent=1)]
    il = bare_il(tds, [class_ty(1), class_ty(0)])
    assert il.base_chain_tds(0) == (0, 1)


def test_this_in_constructor_selects_unique_parameterless_ancestor_ctor():
    methods = [method(0, 1), method(1, 7, name="Run")]
    lift = make_lifter(methods)
    recv = Expr("this", class_ty(0), "obj")
    assert lift._shared_parameterless_ctor_target(
        [("method", 0), ("method", 1)], recv) == ("method", 0)


def test_fresh_allocation_selects_its_own_parameterless_ctor():
    methods = [method(0, 0), method(1, 7, name="Run")]
    lift = make_lifter(methods)
    assert lift._shared_parameterless_ctor_target(
        [("method", 0), ("method", 1)], fresh()) == ("method", 0)


def test_current_type_candidate_is_not_a_base_initializer_proof():
    lift = make_lifter([method(0, 0)])
    recv = Expr("this", class_ty(0), "obj")
    assert lift._shared_parameterless_ctor_target([("method", 0)], recv) is None


def test_two_matching_ancestor_ctors_remain_ambiguous():
    tds = [typedef(0, "Child"), typedef(1, "Base"), typedef(2, "Object", "System")]
    lift = make_lifter([method(0, 1), method(1, 2)], chain=(0, 1, 2), typedefs=tds)
    recv = Expr("this", class_ty(0), "obj")
    assert lift._shared_parameterless_ctor_target(
        [("method", 0), ("method", 1)], recv) is None


def test_matching_generic_ctor_blocks_false_concrete_uniqueness():
    methods = [method(0, 1)]
    lift = make_lifter(methods, method_specs=[(0, -1, -1)])
    recv = Expr("this", class_ty(0), "obj")
    assert lift._shared_parameterless_ctor_target(
        [("method", 0), ("generic", 0)], recv) is None


@pytest.mark.parametrize("change", ["parameter", "static", "nonvoid",
                                     "generic_method", "generic_owner"])
def test_inexact_constructor_abi_or_open_identity_declines(change):
    tds = [typedef(0, "Child"), typedef(1, "Base")]
    m = method(0, 1)
    if change == "parameter":
        m.param_count = 1
    elif change == "static":
        m.flags = 0x10
    elif change == "nonvoid":
        m.return_type = 1
    elif change == "generic_method":
        m.generic_container = 0
    else:
        tds[1].generic_container = 0
    lift = make_lifter([m], typedefs=tds)
    recv = Expr("this", class_ty(0), "obj")
    assert lift._shared_parameterless_ctor_target([("method", 0)], recv) is None


@pytest.mark.parametrize("recv", [
    Expr("this", None, "obj"),
    Expr("this", class_ty(0), "ptr"),
    Expr("this", class_ty(0, byref=True), "obj"),
    Expr("other", class_ty(0), "obj"),
    fresh("new Child(1)"),
])
def test_unproved_receiver_or_allocation_declines(recv):
    lift = make_lifter([method(0, 1)])
    assert lift._shared_parameterless_ctor_target([("method", 0)], recv) is None


def test_unknown_and_value_type_receivers_decline():
    lift = make_lifter([method(0, 1)])
    unknown = Expr("this", class_ty(0), "obj")
    unknown._unk = True
    assert lift._shared_parameterless_ctor_target([("method", 0)], unknown) is None
    lift.meta.typedefs[0].is_valuetype = True
    value = Expr("this", value_ty(0), "obj")
    assert lift._shared_parameterless_ctor_target([("method", 0)], value) is None


def test_this_is_not_constructor_evidence_outside_a_constructor():
    lift = make_lifter([method(0, 1)], caller_name="Run")
    recv = Expr("this", class_ty(0), "obj")
    assert lift._shared_parameterless_ctor_target([("method", 0)], recv) is None


def test_initializer_kind_distinguishes_this_base_and_unrelated_targets():
    tds = [typedef(0, "Child"), typedef(1, "Base"), typedef(2, "Ancestor"),
           typedef(3, "Other")]
    lift = make_lifter([], chain=(0, 1, 2), typedefs=tds)
    recv = Expr("this", class_ty(0), "obj")
    assert lift._constructor_initializer_kind(method(0, 0), recv) == "this"
    assert lift._constructor_initializer_kind(method(1, 1), recv) == "base"
    assert lift._constructor_initializer_kind(method(2, 2), recv) == "base"
    assert lift._constructor_initializer_kind(method(3, 3), recv) is None
    assert lift._constructor_initializer_kind(method(4, 1), Expr("other", class_ty(0), "obj")) is None


def completion_lifter(*, dry=False):
    lift = Lifter.__new__(Lifter)
    lift.il = NS()
    lift.out = []
    lift.var_n = 0
    lift._var_types = {}
    lift._gp_blocked = set()
    lift._cur_ip = 0x1234
    lift.dry = dry
    return lift


def test_unbound_fresh_allocation_is_completed_and_bound_once():
    lift = completion_lifter()
    recv = fresh()
    assert lift._complete_fresh_constructor(recv, ["name", "false"])
    assert recv.text == "t0" and recv._alloc is None
    assert lift.out == [(0x1234, "var t0 = new Child(name, false);", None)]
    assert lift._var_types["t0"] == class_ty(0)
    assert not lift._complete_fresh_constructor(recv, [])


def test_already_bound_fresh_allocation_patches_its_exact_declaration():
    lift = completion_lifter()
    recv = fresh()
    recv.text = "t0"
    recv._defpos = (None, 0)
    lift.out = [(0x1000, "var t0 = new Child();", None)]
    assert lift._complete_fresh_constructor(recv, ["value"])
    assert lift.out == [(0x1000, "var t0 = new Child(value);", None)]
    assert recv.text == "t0" and recv._alloc is None


@pytest.mark.parametrize('earlier', ['t0.field = 1;', 'Observe(t0);', 'var t2 = t0.field;'])
def test_constructor_cannot_move_before_an_earlier_use_even_for_literal_arguments(earlier):
    lift = completion_lifter()
    recv = fresh()
    recv.text, recv._defpos = 't0', (None, 0)
    lift.out = [(0x1000, 'var t0 = new Child();', None), (0x1005, earlier, None)]
    before = list(lift.out)
    assert not lift._complete_fresh_constructor(recv, ['42'])
    assert lift.out == before and recv._alloc == 'new Child()'


def test_fresh_object_cannot_appear_in_its_own_constructor_arguments():
    lift = completion_lifter()
    recv = fresh()
    recv.text, recv._defpos = 't0', (None, 0)
    lift.out = [(0x1000, 'var t0 = new Child();', None)]
    assert not lift._complete_fresh_constructor(recv, ['t0'])
    assert lift._complete_fresh_constructor(recv, ['"t0"'])


def test_missing_bound_declaration_does_not_guess_or_consume_provenance():
    lift = completion_lifter()
    recv = fresh()
    recv.text = "t0"
    lift.out = [(0x1000, "var t1 = new Child();", None)]
    assert not lift._complete_fresh_constructor(recv, ["value"])
    assert recv._alloc == "new Child()"


def test_constructor_arguments_run_before_the_call_that_uses_them():
    lift = completion_lifter()
    recv = fresh()
    recv.text, recv._defpos = 't0', (None, 0)
    lift.out = [(0x1000, 'var t0 = new Child();', None),
                (0x1010, 'var t1 = Next();', None),
                (0x1020, 'Change(ref value);', None)]
    assert lift._complete_fresh_constructor(recv, ['t1', 'value'])
    assert [stmt for _, stmt, _ in lift.out] == [
        'var t1 = Next();', 'Change(ref value);', 'var t0 = new Child(t1, value);']
    assert lift.out[-1][0] == 0x1234


def test_constructor_cannot_capture_a_later_block_or_an_escaped_input():
    from il2cpp import Block
    from il2cpp.cfg import _Sink
    lift = completion_lifter()
    recv = fresh()
    earlier = Block(0, [])
    recv.text, recv._defpos = 't0', (earlier, 0)
    earlier.stmts = ['var t0 = new Child();']
    lift.out = _Sink(Block(1, []))
    assert not lift._complete_fresh_constructor(recv, ['t1'])
    assert earlier.stmts == ['var t0 = new Child();']
    lift.out = _Sink(earlier)
    earlier.stmts += ['Use(t0);', 'var t1 = Next();']
    assert not lift._complete_fresh_constructor(recv, ['t1'])
    assert earlier.stmts[0] == 'var t0 = new Child();'


def test_dry_pass_tracks_same_temp_without_emitting_a_declaration():
    lift = completion_lifter(dry=True)
    recv = fresh()
    assert lift._complete_fresh_constructor(recv, ["value"])
    assert recv.text == "t0" and recv._alloc is None and lift.out == []


def test_expr_copy_keeps_allocation_identity_until_constructor_completion():
    recv = fresh()
    copy = Lifter._copy_expr(recv)
    assert copy is not recv and copy._alloc == "new Child()"


def test_constructor_pseudo_calls_promote_with_arguments():
    emitter = Emitter.__new__(Emitter)
    init, body = emitter._ctor_body(["this..ctor(name, false);", "this.value = name;", "return;"])
    assert init == "this(name, false)"
    assert body == ["this.value = name;"]


def test_constructor_chaining_keeps_argument_order_and_single_evaluation(tmp_path):
    from test_computed_values import execute
    emitter = Emitter.__new__(Emitter)
    comment = '// 0x100: call first'
    lines = [comment, 'int num1 = Child.Observe(n);', 'int num2 = Child.Observe(n + 1);',
             'base..ctor(num1, num2);', 'this.seen = total;', 'return;']
    init, body = emitter._ctor_body(lines)
    assert init and init.index('Observe(n)') < init.index('Observe(n + 1)')
    assert body == [comment, 'this.seen = total;']
    execute(tmp_path, '''class Parent {
        public int first, second;
        public Parent(int a, int b){first=a; second=b;}
    }
    class Child:Parent {
        static int total;
        public int seen;
        static int Observe(int n){return total=total*10+n;}
        Child(int n) : ''' + init + '''{
        ''' + '\n'.join(body) + '''
        }
        static void Main(){
            Child c=new Child(3);
            if(c.first!=3 || c.second!=34 || c.seen!=34) throw new Exception();
        }
    }''')


def test_initializer_keeps_shared_inputs_and_their_evaluation_order(tmp_path):
    from test_computed_values import execute
    emitter = Emitter.__new__(Emitter)
    init, body = emitter._ctor_body([
        'int num1 = Next(n);', 'int num2 = Next(num1);', 'int num3 = Next(32);',
        'base..ctor((num2 + 1), (num3 - 1), (long)num1);', 'seen = num3;', 'return;'])
    assert (init + ''.join(body)).count('Next(') == 3
    ordered, rest = emitter._ctor_body([
        'int num1 = Next(n);', 'int num2 = Next(n + 1);',
        'base..ctor(num2, num1, 1);', 'return;'])
    named, after = emitter._ctor_body([
        'int num1 = Next(n);', 'base..ctor(n, num1, 10);', 'return;'])
    execute(tmp_path, '''class Parent {
        public long result;
        public Parent(int a, int b, long c){result=a*10000+b*10+c;}
    }
    class Child:Parent {
        static int total;
        public int seen;
        static int Next(int n){return total=total*10+n;}
        Child(int n) : ''' + init + '{' + '\n'.join(body) + '''}
        Child(int n, int x) : ''' + ordered + '{' + '\n'.join(rest) + '''}
        Child(short n) : ''' + named + '{' + '\n'.join(after) + '''}
        static void Main(){
            Child c=new Child(3);
            if(c.result!=343613 || c.seen!=362 || total!=362) throw new Exception("shared");
            total=0; c=new Child(3,4);
            if(c.result!=340031 || total!=34) throw new Exception("order");
            total=0; c=new Child((short)4);
            if(c.result!=40050 || total!=4) throw new Exception("later");
        }
    }''')


def test_distinct_constructor_arms_do_not_lose_the_null_path(tmp_path):
    from test_computed_values import execute
    emitter = Emitter.__new__(Emitter)
    lines = [
        'if (s == null)', '{', '    base..ctor(0, 2);', '    other = -1;', '    return;', '}',
        'int num1 = s.Read();', 'base..ctor(num1, 2);', 'other = s.First;', 'return;']
    init, body = emitter._ctor_body(lines)
    assert init and 'Read()' in init and 'Read()' not in ''.join(body)
    comments = ['// 0x1000: test rdx,rdx', '// 0x1003: je short 0x1010']
    assert emitter._ctor_body(comments + lines) == (init, comments + body)
    execute(tmp_path, '''class Parent {
        public int First;
        public Parent(int a,int b){First=a+b;}
        public int Read(){return ++First;}
    }
    class Test:Parent {
        int other;
        Test(Parent s) : ''' + init + '{' + '\n'.join(body) + '''}
        static void Main(){
            var a=new Test(null);
            if(a.First!=2 || a.other!=-1) throw new Exception("null");
            Parent p=new Parent(4,1); var b=new Test(p);
            if(b.First!=8 || b.other!=6 || p.First!=6) throw new Exception("nonnull");
        }
    }''')


def test_constructor_literals_and_comments_cannot_capture_local_identifiers():
    e = Emitter.__new__(Emitter)
    init, body = e._ctor_body(['int num1 = Next("this");', 'base..ctor(num1, "num1");',
                               'Log("num1");', '// num1', 'return;'])
    assert init == 'base((int)(Next("this")), "num1")'
    assert body == ['Log("num1");', '// num1']


@pytest.mark.parametrize('lines', [
    ['base..ctor(1);', 'base..ctor(2);'],
    ['if (Probe())', '{', '    base..ctor(1);', '    return;', '}', 'base..ctor(2);'],
    ['if (s == null)', '{', '    this..ctor(1);', '    return;', '}', 'base..ctor(2);'],
    ['if (s == null)', '{', '    base..ctor(1);', '}', 'base..ctor(2);'],
])
def test_constructor_does_not_let_the_last_call_win(lines):
    from il2cpp.prelude import IncompleteLift
    with pytest.raises(IncompleteLift, match='initializer'):
        Emitter.__new__(Emitter)._ctor_body(lines)


def test_void_cleanup_preserves_the_statement_at_a_terminal_label():
    e = Emitter.__new__(Emitter)
    e.il = NS(types=[(0, 1 << 16)])
    lines = ['if (stop)', '{', 'goto L_10;', '}', 'Act();', 'L_10:', 'return;']
    assert e._void_tail_strip(lines.copy(), NS(return_type=0)) == lines
    assert e._ctor_body(lines) == (None, lines)


def test_legacy_shared_chain_keeps_object_only_for_an_object_receiver():
    tds = [typedef(0, "Child"), typedef(1, "Base"),
           typedef(2, "Object", "System")]
    lift = make_lifter([], chain=(0, 1, 2), typedefs=tds)
    lift.il._system_object_td = lambda: 2
    assert lift._legacy_shared_receiver_chain(0) == {0, 1}
    lift.il.base_chain_tds = lambda td: (2,)
    assert lift._legacy_shared_receiver_chain(2) == {2}


def test_initializer_preserves_overload_selection_and_boxed_values(tmp_path):
    from test_computed_values import execute
    e = Emitter.__new__(Emitter)
    init, rest = e._ctor_body(['long first = 1;', 'object second = "x";',
                               'base..ctor(first, second);', 'return;'])
    assert not rest
    execute(tmp_path, """class Parent {
        protected int n;
        protected Parent(long x,object y){ n=1; }
        protected Parent(long x,string y){ n=2; }
        protected Parent(int x,object y){ n=3; }
        protected Parent(int x,string y){ n=4; }
    }
    class Child:Parent {
        Child() : """ + init + """{}
        static void Main(){ if(new Child().n!=1)throw new Exception("wrong overload"); }
    }""")


@pytest.mark.parametrize('code', [
    ['Log();', 'int n = Read();', 'base..ctor(n);'],
    ['if (run)', '{', '    base..ctor(1);', '}'],
    ['int n = this.Value;', 'base..ctor(n);'],
    ['base..ctor(this.GetValue());'],
    ['int n = Read();', 'base..ctor(ref n);'],
    ['Before();', 'this..ctor();'],
    ['int n = Read();', 'base..ctor(other);'],
    ['int n = Read();', 'int n = Read();', 'base..ctor(n);'],
])
def test_unproved_constructor_preludes_stay_unrecovered(code):
    from il2cpp.prelude import IncompleteLift
    with pytest.raises(IncompleteLift, match='initializer'):
        Emitter.__new__(Emitter)._ctor_body(code)


def test_value_used_only_in_the_body_is_captured_before_the_base_call(tmp_path):
    from test_computed_values import execute
    e = Emitter.__new__(Emitter)
    init, body = e._ctor_body(['long num1 = Before(n);', 'base..ctor(n);', 'this.old = num1;'])
    execute(tmp_path, '''class Parent {
        protected static int State;
        protected Parent(int n){State=42;}
    }
    class Child:Parent {
        long old;
        static int Before(int n){State=n;return n+1;}
        Child(int n) : ''' + init + '{' + '\n'.join(body) + '''}
        static void Main(){var c=new Child(3);if(c.old!=4 || State!=42)throw new Exception();}
    }''')


def type_with_initializers(tmp_path, first, second, *, chain=False):
    from il2cpp import demo
    from il2cpp.cli import _load_runtime, find_game_files
    demo.write_demo(tmp_path)
    meta, il = _load_runtime(*find_game_files(tmp_path), False)
    td = meta.typedefs[1]
    td.parent = 0
    for m in meta.methods[5:7]:
        m.name, m.return_type = '.ctor', demo.VOID
    em = Emitter(il, str(tmp_path/'generated'))
    bodies = {5: [*first, 'base..ctor(points);', 'this.score = points;'],
              6: [*second, 'this..ctor(9);' if chain else 'base..ctor(9);']}
    em.decompiler.lift_method = lambda m, owner: list(bodies[m.index])
    text = []
    em.emit_type(td, text, '')
    return em, '\n'.join(text)


@pytest.mark.parametrize('chain', [False, True])
def test_common_field_initializer_runs_once_before_the_base_observer(tmp_path, chain):
    from test_computed_values import execute
    prefix = ['int num1 = Demo.ScoreRules.StartingScore();', 'this.score = num1;']
    e, text = type_with_initializers(tmp_path, prefix, [] if chain else prefix, chain=chain)
    assert e.failed == 0 and text.count('StartingScore()') == 1, text
    execute(tmp_path, '''namespace Demo {
        public class ScoreRules {
            public static int Calls;
            public int Seen;
            public static int StartingScore(){Calls++;return 701;}
            public ScoreRules(int arg){Seen=((ScoreBoard)this).score;}
        }
        ''' + text + '''
        class Test {
            static void Main(){
                var a=new ScoreBoard(5);var b=new ScoreBoard();
                if(ScoreRules.Calls!=2 || a.Seen!=701 || b.Seen!=701 || a.score!=5)throw new Exception("order");
            }
        }
    }''')


@pytest.mark.parametrize('first,second', [
    (['this.score = 1;'], ['this.score = 2;']),
    (['this.score = points;'], ['this.score = points;']),
    (['this.score = 1;'], []),
    (['Log();', 'this.score = 1;'], ['Log();', 'this.score = 1;']),
    (['int num1 = Demo.ScoreRules.StartingScore();', 'this.score = num1;', 'Use(num1);'], ['this.score = 1;']),
])
def test_field_initializers_require_a_common_ordered_parameter_independent_prefix(tmp_path, first, second):
    _, text = type_with_initializers(tmp_path, first, second)
    assert 'int score =' not in text, text


def initializer_owner(tmp_path):
    from il2cpp import demo
    from il2cpp.cli import _load_runtime, find_game_files
    demo.write_demo(tmp_path)
    meta, il = _load_runtime(*find_game_files(tmp_path), False)
    parent, child = meta.typedefs[:2]
    parent.flags = 1
    parent.bitfield |= 8
    child.parent = 0
    init, pair, single = meta.methods[0], meta.methods[1], meta.methods[3]
    init.name, init.return_type, init.flags = '.cctor', demo.VOID, 0x11
    for m in (pair, single):
        m.name, m.return_type, m.flags = '.ctor', demo.VOID, 6
    meta.method_params(pair)[1].type = len(il.types)
    il.types.append((0, 14 << 16))
    return Emitter(il, str(tmp_path/'out')), child


TRIGGER = 'System.Runtime.CompilerServices.RuntimeHelpers.RunClassConstructor(typeof(Demo.ScoreRules).TypeHandle);'


def test_base_type_initializer_runs_after_argument_evaluation_and_before_constructor(tmp_path):
    from test_computed_values import execute
    e, child = initializer_owner(tmp_path)
    init, rest = e._ctor_body(['int num1 = Demo.Trace.Record(2);', TRIGGER, 'base..ctor(num1);'], child)
    execute(tmp_path, '''namespace Demo {
        static class Trace {
            public static int log;
            public static int Record(int n){log=10*log+n;return n;}
        }
        class ScoreRules {
            static ScoreRules(){Trace.Record(3);}
            protected ScoreRules(int n){Trace.Record(4);}
        }
        class ScoreBoard:ScoreRules {
            ScoreBoard() : ''' + init + '{' + '\n'.join(rest) + '''}
            static void Main(){
                new ScoreBoard();
                if(Trace.log!=234)throw new Exception("order "+Trace.log);
                new ScoreBoard();
                if(Trace.log!=23424)throw new Exception("once "+Trace.log);
            }
        }
    }''')


@pytest.mark.parametrize('change', ['wrong owner', 'no cctor', 'later effect', 'indirect target'])
def test_implicit_initialization_requires_a_proven_type_and_position(tmp_path, change):
    from il2cpp.prelude import IncompleteLift
    e, child = initializer_owner(tmp_path)
    guard = TRIGGER.replace('Demo.ScoreRules', 'Demo.RoundTimer') if change == 'wrong owner' else TRIGGER
    if change == 'no cctor':
        e.meta.methods[0].name = 'Other'
    prelude = [guard]
    if change == 'later effect':
        prelude.append('int num1 = Demo.Trace.Record(2);')
    arg = 'num1' if change == 'later effect' else 'Demo.Trace.Record(2)' if change == 'indirect target' else '1'
    with pytest.raises(IncompleteLift, match='initializer'):
        e._ctor_body([*prelude, 'base..ctor(' + arg + ');'], child)


def test_both_branches_may_end_in_the_same_overload(tmp_path):
    e, child = initializer_owner(tmp_path)
    init, body = e._ctor_body(['if (text == null)', '{', 'base..ctor(0, null); return;', '}',
                               'else', '{', 'base..ctor(text.Length, text); return;', '}'], child)
    assert init == 'base((text is null ? 0 : text.Length), text)' and body == []


def test_parameter_copy_can_precede_a_common_field_initializer(tmp_path):
    e, text = type_with_initializers(tmp_path, ['int old = points;', 'this.score = -1;'],
                                     ['this.score = -1;'])
    assert e.failed == 0 and 'int score = -1;' in text, text


@pytest.mark.parametrize('rhs', ['Read()', 'other', 'this.score', 'points++', '(short)points'])
def test_other_expressions_cannot_be_skipped_during_field_discovery(tmp_path, rhs):
    _, text = type_with_initializers(tmp_path, ['int old = ' + rhs + ';', 'this.score = -1;'],
                                    ['this.score = -1;'])
    assert 'int score = ' not in text


def test_receiver_capture_survives_parameterless_parent(tmp_path):
    e, child = initializer_owner(tmp_path)
    code = ['Demo.ScoreBoard self = this;', 'base..ctor();', 'Log(self);']
    assert e._ctor_body(code, child, e.meta.methods[5]) == ('base()', [code[0], code[2]])


@pytest.mark.parametrize('code', [
    ['int num1 = Get();', 'base..ctor(num1, );'],
    ['base..ctor(, var);'],
    ['int num1 = Read();', 'base..ctor(num1); return;', 'Act();'],
    ['if (p == null)', '{', 'base..ctor(1);', 'return;', '}', 'base..ctor(Change(ref p));'],
])
def test_ambiguous_or_malformed_constructor_arguments_never_promote(code):
    from il2cpp.prelude import IncompleteLift
    with pytest.raises(IncompleteLift, match='initializer'):
        Emitter.__new__(Emitter)._ctor_body(code)


def test_branch_computed_initializer_evaluates_only_the_taken_arm(tmp_path):
    from test_computed_values import execute
    e = Emitter.__new__(Emitter)
    lines = ['int score;', 'if (item == null)', '{', '    score = -1;', '}', 'else', '{',
             '    int read = item.Read();', '    if (read <= 0)', '    {', '        score = read;',
             '    }', '    else', '    {', '        int adjust = item.Adjust(read);',
             '        score = adjust;', '    }', '}', 'base..ctor(7, score);', 'this.check = score;']
    init, body = e._ctor_body(lines)
    execute(tmp_path, '''class Parent {
        public int Value;
        public Parent(int n,int v){Value=v; Test.log=Test.log*10+3;}
    }
    class Item {
        public int number;
        public int Read(){Test.log=Test.log*10+1;return number;}
        public int Adjust(int n){Test.log=Test.log*10+2;return n+70;}
    }
    class Test:Parent {
        public static int log;
        int check;
        Test(Item item) : ''' + init + '{' + '\n'.join(body) + '''}
        static void Check(Item item,int value,int order){
            log=0;var test=new Test(item);
            if(test.Value!=value||test.check!=value||log!=order)throw new Exception();
        }
        static void Main(){
            Check(null,-1,3);Check(new Item {number=-3},-3,13);Check(new Item {number=1},71,123);
        }
    }''')


@pytest.mark.parametrize('other', [
    ['Log();', 'n = 1;'], ['n = 1;', 'Log();'], ['n = 1;', 'n = 2;'], ['m = 1;'],
    ['n = this.score;'], ['return;'], ['n = n + 1;'], ['n = 1; Log();'], ['n = 1;', 'goto L_1;'],
])
def test_branch_computed_initializer_rejects_unaccounted_statements(other):
    from il2cpp.prelude import IncompleteLift
    e = Emitter.__new__(Emitter)
    with pytest.raises(IncompleteLift, match='initializer'):
        e._ctor_body(['int n;', 'if (flag)', '{', 'n = Next();', '}', 'else', '{',
                      *other, '}', 'this..ctor(n);'])


def field_parent(tmp_path, change):
    from il2cpp import demo
    from il2cpp.cli import _load_runtime, find_game_files
    from synth_x64 import Asm
    from test_runtime_helpers import ENTRY, HELPER, OTHER, EXPORT, sample

    def constructor(ip, setup, value, target, suffix=''):
        seq = Asm(ip).raw('48895c2408 57 4883ec20 488bd9 ' + setup + ' 33d2').call(target)
        return seq.raw(value + ' ' + suffix + ' 488b5c2430 4883c420 5f c3').assemble()

    root = EXPORT if change == 'different target' else OTHER
    base = constructor(HELPER, '0fb6fa', '40887b10', root,
                       'c6431000' if change == 'extra effect' else '')
    child_code = constructor(ENTRY, '', 'c6431001' if change != 'other field' else 'c6431401', OTHER)
    il = sample(child_code, helper=base)
    demo.write_demo(tmp_path)
    meta, original = _load_runtime(*find_game_files(tmp_path), False)
    il.meta, il.types = meta, original.types
    root, base_td, child = meta.typedefs
    root.name, root.namespace, root.flags = 'Object', 'System', 1
    base_td.parent, child.parent = 0, 1
    meta.fields[0].name, meta.fields[0].type = 'Active', demo.BOOL
    meta.fields[1].type = demo.BOOL
    if change == 'hidden':
        meta.fields[1].name = 'Active'
    il.field_offsets = [[], [16], [20]]
    il.type_sizes = [0, 8, 16]
    parent = meta.methods[5]
    meta.method_params(parent)[0].type = demo.BOOL if change != 'wider parameter' else demo.INT
    base_td.method_count, child.method_start, child.method_count = 1, 8, 1
    if change == 'generic':
        base_td.generic_container = 0
    if change == 'overload':
        base_td.method_count = 2
        meta.methods[6].name = '.ctor'
    for mi, address in ((0, OTHER), (5, HELPER), (8, ENTRY)):
        m = meta.methods[mi]
        m.addr, m.flags, m.name, m.return_type = address, 6, '.ctor', demo.VOID
        il.addr_candidates[address] = [('method', mi)]
        il.addr_to_method[address] = ('method', mi)
    il.method_starts = [ENTRY, ENTRY+len(child_code), HELPER, HELPER+len(base), OTHER, EXPORT]
    return Emitter(il, str(tmp_path/'generated')), child


@pytest.mark.parametrize('change', ['', 'different target', 'extra effect', 'hidden', 'generic',
                                    'overload', 'other field', 'wider parameter', 'internal across assemblies'])
def test_inlined_boolean_parent_needs_the_entire_effect_and_typed_field(tmp_path, change):
    e, child = field_parent(tmp_path, change)
    if change == 'internal across assemblies':
        e.meta.methods[5].flags = 3
        e.meta.methods[5].image, e.meta.methods[8].image = 0, 1
    out = []
    e.emit_method(e.meta.methods[8], child, out, '')
    text = '\n'.join(out)
    if change:
        assert ' : base(true)' not in text, text
    else:
        assert ' : base(true)' in text and 'this.Active' not in text, text
        assert (e.lifted, e.failed, e.fallbacks) == (1, 0, 0)


def test_both_constructor_arms_preserve_distinct_arguments_and_only_one_call(tmp_path):
    e, child = initializer_owner(tmp_path)
    lines = ['if (text == null)', '{', 'base..ctor(-1, "empty"); return;', '}', 'else', '{',
             'int n = text.Length;', 'base..ctor(n, "present"); return;', '}']
    init, body = e._ctor_body(lines, child)
    assert not body
    from test_computed_values import execute
    execute(tmp_path, '''class Parent {
        public string Result;
        public Parent(int n,string s){Result=n+s;}
    }
    class Test:Parent {
        Test(string text):''' + init + '''{}
        static void Main(){
            if(new Test(null).Result!="-1empty" || new Test("test").Result!="4present")throw new Exception();
        }
    }''')


@pytest.mark.parametrize('change', ['', 'methodspec', 'wrong owner', 'not a constructor', 'varies',
                                    'current type', 'two parents', 'wrong value', 'not this', 'byref',
                                    'hidden argument', 'caller mismatch', 'generic', 'static', 'nonvoid'])
def test_parameterized_shared_base_constructor_requires_a_unanimous_signature(tmp_path, change):
    from il2cpp import ParamDef, demo
    from il2cpp.cli import _load_runtime, find_game_files
    demo.write_demo(tmp_path)
    meta, il = _load_runtime(*find_game_files(tmp_path), False)
    root, parent, child = meta.typedefs
    root.flags = 1
    child.parent = parent.byval
    caller, direct, other = [meta.methods[k] for k in (8, 5, 4)]
    for m in (caller, direct, other):
        m.name, m.return_type, m.flags = '.ctor', demo.VOID, 6
        m.param_count, m.parameter_start = 1, len(meta.params)
        meta.params.append(ParamDef('n', 0, demo.INT))
    candidates = [('method', direct.index), ('method', other.index)]
    lift = Lifter(il)
    lift._current_method, lift._current_td = caller, child
    args = [Expr('this', il.types[child.byval], 'obj'), Expr('n', INT, 'int'), Expr('0', INT, 'int')]
    if change == 'methodspec':
        candidates[1] = 'generic', 0
    elif change == 'wrong owner':
        child.parent = -1
    elif change == 'not a constructor':
        other.name = 'Init'
    elif change == 'varies':
        meta.method_params(other)[0].type = demo.BOOL
    elif change == 'current type':
        other.declaring = child.index
    elif change == 'two parents':
        other.declaring = parent.index
    elif change == 'wrong value':
        args[1].ty = il.types[demo.BOOL]
    elif change == 'not this':
        args[0].text = 'obj'
    elif change == 'byref':
        args[0].ty = class_ty(child.index, byref=True)
    elif change == 'hidden argument':
        args[-1].text = '1'
    elif change == 'caller mismatch':
        caller.name = 'Call'
    elif change == 'generic':
        root.generic_container = 0
    elif change == 'static':
        direct.flags |= 0x10
    elif change == 'nonvoid':
        other.return_type = demo.INT
    assert lift._shared_base_ctor_target(candidates, args) == (None if change else candidates[0])


@pytest.mark.parametrize('change', ['', 'not static', 'side effect', 'wrong type', 'ambiguous', 'other owner'])
def test_static_member_can_trigger_its_own_type_before_the_base_call(tmp_path, change):
    from il2cpp import demo
    from il2cpp.prelude import IncompleteLift
    e, child = initializer_owner(tmp_path)
    caller, method = e.meta.methods[5], e.meta.methods[4]
    arg = 'points'
    owner = 'Demo.ScoreRules'
    if change == 'not static':
        method.flags &= ~0x10
    elif change == 'side effect':
        arg = 'Read()'
    elif change == 'wrong type':
        e.meta.method_params(method)[0].type = demo.BOOL
    elif change == 'ambiguous':
        e.meta.methods[2].name = method.name
    elif change == 'other owner':
        owner = 'Demo.RoundTimer'
    body = [TRIGGER, 'int n = ' + owner + '.ClampAtZero(' + arg + ');', 'base..ctor(n);']
    if change:
        with pytest.raises(IncompleteLift, match='initializer'):
            e._ctor_body(body, child, caller)
    else:
        assert e._ctor_body(body, child, caller) == ('base((int)(Demo.ScoreRules.ClampAtZero(points)))', [])


def getter_owner(tmp_path, change, static=False):
    from dataclasses import replace
    from il2cpp import FieldDef, demo
    from il2cpp.cli import _load_runtime, find_game_files
    from synth_x64 import Asm
    from test_runtime_helpers import ENTRY, OTHER, sample
    demo.write_demo(tmp_path)
    meta, original = _load_runtime(*find_game_files(tmp_path), False)
    if static:
        code = bytes.fromhex('b801000000 c3' if change == 'not zero' else '33c0 c3')
    else:
        asm = Asm(ENTRY).raw('53 4883ec20 488b5910')
        if change != 'no fence':
            asm.call(OTHER)
        asm.raw('4885db').jne('load').raw('33c0 4883c420 5b c3').label('load')
        code = asm.raw('488b4310 4883c420 5b c3').assemble()
    il = sample(code, other=bytes.fromhex('f0830c2400 c3'))
    il.meta, il.types = meta, original.types
    parent, child, source = meta.typedefs
    child.parent, parent.flags = 0, 1
    first = len(il.types)
    token = replace(source, name='Token', index=3, field_start=2, field_count=0, method_count=0,
                    byval=first, element=first, flags=9, bitfield=1)
    state = replace(source, name='State', index=4, field_start=2, field_count=1, method_count=0,
                    byval=first+1, element=first+1)
    meta.typedefs.extend([token, state])
    il.types.extend([value_ty(3), class_ty(4)])
    meta.images[1].type_count += 2
    meta.fields[1] = FieldDef('state', first+1, 0)
    meta.fields.append(FieldDef('value', first, 0))
    il.field_offsets = [[], [16], [16], [], [16]]
    il.type_sizes = [0, 8, 8, 8, 8]
    caller, base, getter = meta.methods[5], meta.methods[3], meta.methods[7]
    for m in (caller, base):
        m.name, m.return_type, m.flags = '.ctor', demo.VOID, 6
    meta.method_params(caller)[0].type = 2
    meta.method_params(base)[0].type = first
    getter.name, getter.return_type, getter.addr = 'get_Result', first, ENTRY
    owner = token if static else source
    getter.declaring, getter.flags = owner.index, 0x896 if static else 0x886
    owner.method_start, owner.method_count = getter.index, 2
    if static:
        source.method_count = 0
        owner.bitfield |= 8
        cctor = meta.methods[8]
        cctor.name, cctor.flags, cctor.declaring, cctor.return_type = '.cctor', 0x11, owner.index, demo.VOID
        if change == 'missing cctor':
            cctor.name = 'Init'
    if change == 'virtual':
        getter.flags |= 0x40
    owner.property_start, owner.property_count = 0, int(change != 'no property')
    meta.properties = [(0, 0, -1, 0, 0)]
    getstr = meta.getstr
    meta.getstr = lambda i: 'Result' if i == 0 else getstr(i)
    il.addr_to_method[ENTRY] = 'method', getter.index
    il.addr_candidates[ENTRY] = [('method', getter.index)]
    if static:
        other = meta.methods[0]
        other.addr = ENTRY
        if change == 'second getter':
            other.return_type = first
        il.addr_candidates[ENTRY].append(('method', other.index))
    e = Emitter(il, 'unused')
    e._ctor_targets[caller.index] = (base.index,)
    return e, child, caller


@pytest.mark.parametrize('change', ['', 'virtual', 'no fence', 'other field', 'no property', 'extra statement'])
def test_initializer_restores_only_a_matching_fenced_getter(tmp_path, change):
    from il2cpp.prelude import IncompleteLift
    e, td, m = getter_owner(tmp_path, change)
    body = ['Demo.Token token1;', 'if (points == null)', '{', 'token1 = default;', '}', 'else', '{',
            'Demo.State s = points.state;', 'System.Threading.Thread.MemoryBarrier();',
            'token1 = s != null ? s.value : default;', '}', 'base..ctor(token1);']
    if change == 'other field':
        body[9] = body[9].replace('s.value', 's.other')
    elif change == 'extra statement':
        body.insert(8, 'Log();')
    if change:
        with pytest.raises(IncompleteLift, match='initializer'):
            e._ctor_body(body, td, m)
    else:
        init, rest = e._ctor_body(body, td, m)
        assert not rest and init.count('points.Result') == 1 and 'points' in init and 'default' in init


@pytest.mark.parametrize('change', ['', 'no property', 'missing cctor', 'not zero', 'second getter',
                                    'wrong consumer', 'wrong owner', 'argument', 'different address'])
def test_shared_default_getter_needs_exact_result_trigger_and_consumer(tmp_path, change):
    from il2cpp.prelude import IncompleteLift
    e, td, m = getter_owner(tmp_path, change, static=True)
    guard = TRIGGER.replace('Demo.ScoreRules', 'Demo.Token')
    body = [guard, 'Demo.Token t = (Demo.Token)sub_1000/*shared body, 2 candidates*/(0);', 'base..ctor(t);']
    if change == 'wrong consumer':
        e.meta.method_params(e.meta.methods[3])[0].type = 3
    elif change == 'wrong owner':
        body[0] = TRIGGER
    elif change == 'argument':
        body[1] = body[1].replace('(0);', '(3);')
    elif change == 'different address':
        body[1] = body[1].replace('1000', '1100')
    if change:
        with pytest.raises(IncompleteLift, match='initializer'):
            e._ctor_body(body, td, m)
    else:
        init, rest = e._ctor_body(body, td, m)
        assert not rest and init.count('Demo.Token.Result') == 1


@pytest.mark.parametrize('rhs', ['old.GetHashCode()', 'Unregistered.Call()', 'Demo.ScoreBoard.ReadScore()'])
def test_field_initializer_cannot_capture_a_constructor_local_or_an_unproved_call(tmp_path, rhs):
    prefix = ['int old = points;', 'this.score = ' + rhs + ';']
    _, text = type_with_initializers(tmp_path, prefix, [], chain=True)
    assert 'int score =' not in text, text


def test_argument_mutation_happens_before_the_earlier_parameter_is_read(tmp_path):
    from test_computed_values import execute
    e, td = initializer_owner(tmp_path)
    init, body = e._ctor_body(['int x = Change(ref points);', 'base..ctor(points, x);'], td, e.meta.methods[5])
    execute(tmp_path, '''class Base {
        public int result;
        public Base(int a,int b){result=a*10+b;}
    }
    class Test:Base {
        static int Change(ref int i){i++;return 7;}
        Test(int points):''' + init + '{' + '\n'.join(body) + '''}
        static void Main(){if(new Test(5).result!=67)throw new Exception();}
    }''')


@pytest.mark.parametrize('guard', ['if (ready)', 'else', 'while (ready)', 'L_1:', 'if (ready)\n{'])
def test_inert_base_does_not_justify_conditional_promotion(tmp_path, guard):
    from il2cpp.prelude import IncompleteLift
    e, td = initializer_owner(tmp_path)
    e._inert_base = lambda td: True
    lines = guard.splitlines() + ['base..ctor();']
    with pytest.raises(IncompleteLift, match='initializer'):
        e._ctor_body(lines, td, e.meta.methods[5])


@pytest.mark.parametrize('change', ['different overload', 'guard mutation', 'ref guard'])
def test_first_arm_with_continuation_needs_stable_guard_and_target(tmp_path, change):
    from il2cpp.prelude import IncompleteLift
    e, td = initializer_owner(tmp_path)
    caller, target = e.meta.methods[5], e.meta.methods[3]
    meta = e.meta
    meta.method_params(caller)[0].type = len(e.il.types)
    e.il.types.append((0, 14<<16 | ((1<<29) if change == 'ref guard' else 0)))
    e._ctor_targets[caller.index] = (target.index, 1 if change == 'different overload' else target.index)
    arg = 'Transform(points = "changed")' if change == 'guard mutation' else '0'
    code = ['if (points == null)', '{', 'base..ctor(' + arg + ');', 'Log();', 'return;', '}',
            'base..ctor(points.Length);']
    with pytest.raises(IncompleteLift, match='initializer'):
        e._ctor_body(code, td, caller)


def test_a_managed_or_unproved_helper_name_cannot_imply_class_initialization(tmp_path):
    from synth_x64 import Asm
    from test_runtime_helpers import ENTRY, HELPER, SLOT, sample
    e, _ = initializer_owner(tmp_path)
    a = Asm(ENTRY)
    a.items.append(('rip', (bytes.fromhex('488b0d'), SLOT, b'')))
    raw = a.call(HELPER).ret().assemble()
    il = sample(raw)
    il.function_extent = lambda p: (p, p+len(raw))
    il.decode_slot = lambda r: {'kind': 1, 'td': 0, 'type': class_ty(0)} if r == SLOT else None
    e.il = il
    e.lifter = Lifter(il)
    m = e.meta.methods[3]
    m.addr = ENTRY
    e.lifter._call_name = lambda target: 'il2cpp_runtime_class_init'
    assert not e._starts_with_trigger(m, 0)
    e.lifter.rt_names[HELPER] = 'il2cpp_runtime_class_init'
    assert e._starts_with_trigger(m, 0)
    il.addr_candidates[HELPER] = [('method', 1)]
    assert not e._starts_with_trigger(m, 0)
