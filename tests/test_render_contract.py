"""Text cleanup must preserve the value and the evaluation order of emitted C#."""
from types import SimpleNamespace as NS

import pytest

from dotnet_case import run_case
from il2cpp import Decompiler, Lifter, demo
from il2cpp.cli import _load_runtime, find_game_files
from il2cpp.emitter import Emitter
from il2cpp.expr import _bind_replace, unwrap_accessor_markers
from il2cpp.runtime.meta import meta_lit_repr
from il2cpp.stmt_text import _fix_cond_line, _rsplit_op, _split_top


def renderer():
    dec = Decompiler.__new__(Decompiler)
    dec.L = NS(slot_types={}, _var_types={}, _type_hints={})
    dec._var_types = {}
    return dec


def numeric_cases(constants, subject='x', other='return -1;'):
    lines = []
    for i, value in enumerate(constants):
        lines += [('else ' if i else '') + f'if ({subject} == {value})',
                  '{', f'return {i};', '}']
    return lines + ['else', '{', other, '}']


def test_synthesized_switch_preserves_control_flow_in_every_arm():
    d = renderer()
    simple = numeric_cases(['1', '2', '3'])
    assert d._switch_synth(simple)[0] == 'switch (x)'
    for action in ('break;', 'goto L_ff;', 'L_aa:'):
        for pos in (2, 6, 10, 14):
            lines = simple.copy()
            lines[pos] = action
            assert d._switch_synth(lines) == lines
    literal = numeric_cases(['1', '2', '3'], other='Log("break; goto L_ff;");')
    assert d._switch_synth(literal)[0] == 'switch (x)'
    for case in [simple[:-1], simple[:-5], numeric_cases(['1', '2', '3'], 'obj.Value')]:
        assert d._switch_synth(case) == case


@pytest.mark.parametrize('last', ['1', '0x1', '001', '1u', '1L', r"'\u0001'", '1UL'])
def test_different_spellings_of_one_case_cannot_create_a_duplicate_label(last):
    lines = numeric_cases(['1', '2', last])
    assert renderer()._switch_synth(lines) == lines


def string_cases(values):
    d = renderer()
    rows = []
    for i, value in enumerate(values):
        text = meta_lit_repr(value)
        rows.extend([('else ' if i else '') + f'if (h == {d._hash_fnv1a(value)})', '{',
                     'if (System.String.Equals(key, ' + text + '))', '{', f'return {i};', '}', '}'])
    return ['uint h = <PrivateImplementationDetails>.ComputeStringHash(key);', *rows]


def test_string_switch_uses_utf16_code_units_and_compiles_non_bmp_literals(tmp_path):
    from test_computed_values import execute
    d = renderer()
    values = ['test', '\U0001f3c6', 'quote"and\\slash', '\ud800']
    assert d._hash_fnv1a(values[1]) == d._hash_fnv1a('\ud83c\udfc6')
    lines = d._hash_string_switch(string_cases(values))
    assert lines[0] == 'switch (key)' and 'case "🏆":' in '\n'.join(lines)
    execute(tmp_path, 'class Program { static int F(string key){\n' + '\n'.join(lines) + r'''
        return -1; }
        static void Main(){
            if (F("test")!=0 || F("🏆")!=1 || F("quote\"and\\slash")!=2 || F("\ud800")!=3 ||
                F("other")!=-1 || F(null)!=-1) throw new Exception();
        }
    }''')


def test_string_switch_needs_a_proven_callee_and_a_reachable_hash_path():
    d = renderer()
    values = sorted(['alpha', 'beta', 'gamma'], key=d._hash_fnv1a)
    rows = string_cases(values)
    assert d._hash_string_switch(rows)[0] == 'switch (key)'
    low, *rest = values
    first = string_cases([low])[1:]
    later = string_cases(rest)[1:]
    def tree(op):
        return [rows[0], f'if (h {op} {d._hash_fnv1a(low)})', '{', *first, '}', 'else', '{', *later, '}']
    assert d._hash_string_switch(tree('<='))[0] == 'switch (key)'
    for bad in [
        tree('>'), tree('<'), tree('!='), tree('>='),
        [rows[0].replace('<PrivateImplementationDetails>', 'Effects'), *rows[1:]],
        [s.replace('System.String.Equals', 'Effects.Equals') for s in rows],
        [*rows[:3], 'object t1 = System.String.Equals(key, SideEffect());', *rows[3:]],
        [*rows[:3], 'object t1 = other.Equals(key, "extra");', *rows[3:]],
    ]:
        assert d._hash_string_switch(bad) == bad


@pytest.mark.parametrize('call', [
    'System.String.Concat(1, 2)',
    'System.String.Concat(a, b)',
    'System.String.Concat(Get(), Get(), "x")',
    'System.String.Concat("prefix", Next().ToString("X"))',
    'System.String.Format("{0} {0}", Next())',
    'System.String.Format("{1} {0}", First(), Second())',
    'System.String.Format("{0}", First(), Second())',
    'System.String.Format("none", SideEffect())',
    'System.String.Format("{{{0}}}", Next())',
    'System.String.Format("{9}", Next())',
    'System.String.Format("{0,6}", x.ToString("x2"))',
    'System.String.Format("{0:broken", Next())',
    'System.String.Format("{0}", flag ? a : b)',
])
def test_no_unproved_call_rewrites(call):
    line = 'return ' + call + ';'
    assert renderer()._render([line]) == [line]


def test_rendered_calls_match_original_results_and_effects(tmp_path):
    lines = [
        'string a = System.String.Format("{1}-{0}-{1}", Next(), Next());',
        'string b = System.String.Format("{0}", Next(), Next());',
        'string c = System.String.Concat(Next(), Next());',
        'Next();',
        'var d = Next();',
    ]
    body = '\n'.join(renderer()._render(lines))
    runner = tmp_path / 'runner'
    runner.mkdir()
    (runner / 'Program.cs').write_text('''using System;
    class Program {
        static int calls;
        static int Next() => ++calls;
        static void Main() {
    ''' + body + '''
        Console.WriteLine($"{a}:{b}:{c}:{d}:{calls}");
    }}''', encoding='utf-8')
    assert run_case(tmp_path, runner).strip().endswith('2-1-2:3:56:8:8')


def test_balanced_condition_and_argument_splitting():
    assert _rsplit_op('a == table[i == j ? 1 : 0]', '==') == 2
    assert _rsplit_op(r'x == Find("\" == ")', '==') == 2
    assert _split_top(r'a, F("x\",y"), pairs[i,j], new[]{1,2}') == [
        'a', r' F("x\",y")', ' pairs[i,j]', ' new[]{1,2}']
    assert _fix_cond_line('if (!(!ready))', renderer()) == 'if (ready)'
    assert _fix_cond_line('if (!(a == b))', renderer()) == 'if (a != b)'
    for condition in ('!(!a && b)', '!(!a || b)', '!(!a) && (b)', '!(a == b || c == d)',
                      '!(a == b & c)', '!(a == b ? c : d)', '!(a >= b && c)', '!(a == b) && c'):
        line = f'if ({condition})'
        assert _fix_cond_line(line, renderer()) == line


def test_literals_survive_binding_accessor_and_final_cleanup():
    text = 'Value("obj1 __accget(x) (by default)", obj1, __accget(y)); // obj1 __accget(z)'
    assert _bind_replace(text, 'obj1', 'v4') == text.replace(', obj1,', ', v4,')
    assert unwrap_accessor_markers(text) == text.replace('__accget(y)', 'y')
    line = 'Log("(by default) <tag> default default"); // (by default)'
    assert renderer()._final_text([line]) == [line]
    assert renderer()._render(['Log("*(x) -> ((int*)y)");']) == ['Log("*(x) -> ((int*)y)");']
    assert renderer()._bool_sugar(['Log("flag1 != 0");']) == ['Log("flag1 != 0");']
    assert renderer()._final_text(['// Object.op_Equality(this, 0)']) == ['// Object.op_Equality(this, 0)']


def test_long_and_line_break_characters_are_preserved():
    data = 'α' * 160 + 'tail\n\t"\\\0\x85\u2028\u2029'
    assert meta_lit_repr(data) == '"' + 'α' * 160 + r'tail\n\t\"\\\u0000\u0085\u2028\u2029"'


def test_namespace_usage_ignores_comments_and_all_csharp_literal_forms():
    from il2cpp.csharp import UsingTracker
    tr = UsingTracker()
    tr.add_text('using Real.Binding; /* Block.Fake')
    tr.add_text('Comment.Continued */ Real.Thing value; // Line.Fake')
    tr.add_text('Log(@"a""Double.Fake""", "Escaped.\\"Fake.Name");')
    assert tr.used == {'Real'}


def test_namespace_and_nameof_rewrites_respect_comments_and_actual_identifier_values():
    from il2cpp.csharp import nameof_sugar, strip_namespaces
    lines = ['/* System.Type Foo("Green")', 'System.Type */ System.Type t;',
             'Log(@"abc""System.Type"""); // System.Type', 'Log("class");', 'Log("Green");']
    shortened = strip_namespaces(lines, {'System'})
    assert shortened == [lines[0], 'System.Type */ Type t;', *lines[2:]]
    assert nameof_sugar(lines, {'Green': 'Color', 'class': 'Code'}) == [
        *lines[:-1], 'Log(nameof(Color.Green));']


def test_nested_and_keyword_method_references_match_emitted_declarations(tmp_path):
    demo.write_demo(tmp_path)
    meta, il = _load_runtime(*find_game_files(tmp_path), False)
    outer, inner = meta.typedefs[:2]
    outer.namespace, outer.name = 'My.Company', 'Class'
    inner.namespace, inner.name, inner.declaring = '', 'event', outer.byval
    meta.nested_owners[inner.index] = outer.index
    method = meta.methods[6]
    method.name = 'return'
    method.flags |= 0x10
    l = Lifter(il)
    assert l._info_name(('method', method.index)) == 'My.Company.Class.event_.return_'
    assert il.type_name(il.types[inner.byval]) == 'My.Company.Class.event_'
    assert 'int return_()' in Emitter(il, tmp_path).method_sig(method, inner)


def test_mangling_only_changes_code(tmp_path, monkeypatch):
    demo.write_demo(tmp_path)
    meta, il = _load_runtime(*find_game_files(tmp_path), False)
    out = tmp_path / 'out'
    em = Emitter(il, str(out))
    lines = ['Use(<State>d__1, "<tag> <> <State>d__1"); // <tag>', 'return 1;']
    monkeypatch.setattr(Decompiler, 'lift_method', lambda self, m, td: list(lines))
    em.write_assembly_split(meta.images[0])
    text = '\n'.join(p.read_text(encoding='utf-8') for p in out.rglob('*.cs'))
    assert 'Use(_State_d__1, "<tag> <> <State>d__1"); // <tag>' in text


def test_liveness_ignores_quoted_names_and_keeps_real_effects():
    dec = renderer()
    dec.phi_names = {'v1', 'v2', 'v3'}
    lines = ['v1 = v2;', 'v2 = v1;', 'v3 = First();', 'value = First();',
             'Log("v1"); // v2']
    assert dec._drop_dead_copies(lines) == lines[2:]
    lines = ['var t1 = "NotACall()";', 'Log("t1"); /* t1 */']
    assert dec._drop_dead_temps(lines) == lines[1:]
    lines = ['int num1 = 42;', 'var obj1 = Read<T>/*note*/();',
             'int num2 = x++;', 'Log(@"num1"); // num1']
    assert dec._drop_dead_locals(lines) == lines[1:]
    chain = [f'var t{i} = t{i + 1};' for i in range(100)]
    assert dec._drop_dead_temps(chain + ['var t100 = First();']) == ['var t100 = First();']
    assert dec._drop_dead_temps(chain + ['Use(t0);']) == chain + ['Use(t0);']


def test_discarded_effectful_phi_definition_does_not_make_other_inputs_live():
    d = renderer()
    d.phi_names = {'v1', 'v2', 'v3', 'v4'}
    lines = ['v4 = 42;', 'v1 = v2;', 'v2 = v3;', 'v3 = v1;', 'v1 = Read(v4);', 'return;']
    assert d._drop_dead_copies(lines) == ['v4 = 42;', 'v1 = Read(v4);', 'return;']
    assert d._drop_dead_copies(lines[:-1] + ['return v1;']) == lines[:-1] + ['return v1;']


def test_empty_qualified_type_checks_only_drop_for_plain_operands():
    d = renderer()
    assert d._render(['if (value is Demo.Child)', '{', '}', 'return value;']) == ['return value;']
    for source in ('Read()', 'values[i]', 'holder.Child', 'Next().value'):
        lines = [f'if ({source} is Demo.Child)', '{', '}', 'return value;']
        assert lines[0] in d._render(lines)


def test_pointer_render_keeps_typed_casts_multiplication_and_the_full_address():
    d = renderer()
    for line in ('return *(long*)&value;', 'return *((int*)p);', 'return *(My.Pair*)p;',
                 'return *obj2Value;', 'x = left*obj21.member;', 'x = (a+b)*(c+d);',
                 'int n = count *(offset+1);', 'x = left /*kept*/ *obj3;'):
        assert d._unsafify(line) == line, line
    assert d._unsafify('return *obj1.member.address;') == 'return ((byte*)obj1.member.address)[0];'
    assert d._unsafify('return *(long*)&value + *(p + 4);') == 'return *(long*)&value + ((byte*)p + 4)[0];'
    assert d._unsafify('return (long)*(addr + 4);') == 'return (long)((byte*)addr + 4)[0];'
    assert d._unsafify('return *(Find("=;"));') == 'return ((byte*)Find("=;"))[0];'
    assert d._unsafify('return (__w_int)*(x == 0 ? p : q);') == 'return ((int*)((byte*)(x == 0 ? p : q)))[0];'
    assert d._unsafify('a = x * *(p + 4);') == 'a = x * ((byte*)p + 4)[0];'
    assert d._unsafify('a = x * *obj1;') == 'a = x * ((byte*)obj1)[0];'
    assert d._render(['return x*(y+1);']) == ['return x*(y+1);']


@pytest.mark.parametrize('line, expected, limit', [
    ('return score * bonus;', 'return score * bonus;', 1),
    ('return *(obj1 + 8);', 'return ((byte*)obj1 + 8)[0];', 2),
])
def test_pointer_cleanup_stops_at_the_first_unchanged_pass(line, expected, limit):
    from unittest.mock import Mock
    d = renderer()
    d._widen_marked = Mock(wraps=d._widen_marked)
    assert d._unsafify(line) == expected
    assert d._widen_marked.call_count <= limit


def test_offset_store_uses_the_assignment_after_the_complete_offset():
    d = renderer()
    for offset in ('(x == 0 ? 4 : 8)', 'Index(x != y)', 'Offset("=;")', 'n /* = */'):
        assert d._unsafify(f'p + {offset} = value;') == f'((byte*)p + {offset})[0] = value;'
    for line in ('p + i == limit;', 'p + i; other = value;', 'p + Index(i = 1) = value;'):
        assert d._unsafify(line) == line


def test_pointer_cast_applies_to_the_selected_address(tmp_path):
    from test_computed_values import execute
    d = renderer()
    dst, value = Lifter.__new__(Lifter)._wb_operands(['(first ? p : q + 1)', 'value'], [])
    body = '\n'.join(d._render([f'{dst} = {value};', 'return *(first ? p : q + 1);']))
    assert body.count('((byte*)(first ? p : q + 1))[0]') == 2
    execute(tmp_path, '''class Test {
        static unsafe byte Write(bool first, byte* p, byte* q, byte value) {''' + body + '''}
        static unsafe void Main() {
            byte* buf = stackalloc byte[] { 1, 2, 3 };
            if (Write(true, buf, buf + 1, 4) != 4 || buf[0] != 4 || buf[1] != 2 || buf[2] != 3) throw new Exception();
            if (Write(false, buf, buf + 1, 5) != 5 || buf[0] != 4 || buf[1] != 2 || buf[2] != 5) throw new Exception();
        }
    }''')


def test_bitconverter_body_uses_a_typed_read_without_recursing(tmp_path):
    from test_computed_values import execute
    from test_runtime_helpers import ENTRY, sample
    demo.write_demo(tmp_path)
    meta, template = _load_runtime(*find_game_files(tmp_path), False)
    owner, m = meta.typedefs[0], meta.methods[3]
    owner.namespace, owner.name = 'System', 'BitConverter'
    m.addr = ENTRY
    functions = []
    for name, arg, ret, native_code in [
        ('SingleToInt32Bits', 12, 8, '660f7ec0'), ('DoubleToInt64Bits', 13, 10, '66480f7ec0'),
        ('Int32BitsToSingle', 8, 12, '660f6ec1'), ('Int64BitsToDouble', 10, 13, '66480f6ec1'),
    ]:
        il = sample(bytes.fromhex(native_code + 'c3'))
        il.meta, il.types = meta, template.types + [(0, arg<<16), (0, ret<<16)]
        m.name, m.return_type = name, len(il.types)-1
        param = meta.method_params(m)[0]
        param.name, param.type = 'x', len(il.types)-2
        body = '\n'.join(Decompiler(Lifter(il)).lift_method(m, owner))
        assert 'BitConverter.' not in body and 'unsafe' in body, body
        functions.append(f'static {il.PRIM[ret]} {name}({il.PRIM[arg]} x){{{body}}}')
    from tree_sitter import Language, Parser
    import tree_sitter_c_sharp
    tree = Parser(Language(tree_sitter_c_sharp.language())).parse(
        ('class T {' + '\n'.join(functions) + '}').encode())
    assert not tree.root_node.has_error, functions
    execute(tmp_path, 'class T {' + '\n'.join(functions) + '''
        static void Main(){
            foreach(int x in new[]{0,1,-1,int.MinValue,0x7fc12345}){
                if(SingleToInt32Bits(Int32BitsToSingle(x))!=x)throw new Exception();
                long y=(long)x<<32;
                if(DoubleToInt64Bits(Int64BitsToDouble(y))!=y)throw new Exception();
            }
        }
    }''')


@pytest.mark.parametrize('rhs', [
    'x / divisor', 'x % divisor', 'obj.field', 'array[index]', 'checked(a + b)',
    'typeof(Owner).Value', 'array[i++].getClass()', '(float2)(x++, 1.0f)',
])
def test_unused_values_keep_observable_failures(rhs):
    d = renderer()
    for drop, line in [(d._drop_dead_temps, f'var t4 = {rhs};'),
                       (d._drop_dead_locals, f'int num4 = {rhs};'),
                       (d._copy_prop, f'int num4 = {rhs};')]:
        assert drop([line, 'return;']) == [line, 'return;']
    head = f'if ({rhs} != 0)'
    assert head in d._render([head, '{', '}'])
    assert head in d._tidy_gotos([head, '{', 'goto L_1;', '}', 'L_1:'])


def test_unused_integer_lanes_are_removed_without_hiding_nested_effects():
    d = renderer()
    lines = [
        'object obj3 = unchecked((long)(int)(x));',
        'int num1 = unchecked((int)(x) - num2 * (int)(y));',
        'int num3 = unchecked((long)(int)(Read()));',
        'int num4 = unchecked((int)(x) - num2 * (int)(a[i]));',
        'int num5 = unchecked((int)(x) - num2 * (int)(y++));',
    ]
    assert d._drop_dead_locals(lines) == lines[2:]


def test_copy_propagation_keeps_declarations_for_escaping_or_reassigned_locals():
    d = renderer()
    escaped = ['int num1 = 0;', 'ref int num2 = ref num1;', 'num1 = 1;', 'Use(num2);']
    assert d._copy_prop(escaped) == escaped
    reassigned = ['int num1 = num2;', 'Use(num1);', 'num1 = Compute();', 'Use(num1);']
    assert d._copy_prop(reassigned) == [reassigned[0], 'Use(num2);', *reassigned[2:]]
    boxed = ['int num1 = 42;', 'object obj1 = num1;', 'Use(obj1, obj1);']
    assert d._copy_prop(boxed) == boxed


@pytest.mark.parametrize('value', ['(int)value', '(Widget)value', '(TheType) obj1', '(long)nullValue'])
def test_discarded_explicit_cast_can_still_throw(value):
    d = renderer()
    lines = ['int num1 = 0;', 'Use(num1);', f'num1 = {value};']
    assert d._drop_dead_lastdef(lines) == lines
    assert d._drop_dead_locals(lines[-1:]) == lines[-1:]


def test_ref_local_writes_and_later_alias_reads_are_observable(tmp_path):
    from test_computed_values import execute
    d = renderer()
    lines = ['ref int num1 = ref data[0];', 'int num2 = x;', 'num1 = num2;',
             'data[0] = 10;', 'int num3 = num1;', 'num1 = x + 1;', 'return num3;']
    rendered = d._copy_prop(lines)
    assert 'num1 = x + 1;' in rendered and 'return num2;' not in rendered
    execute(tmp_path, 'class T { static int Run(int[] data,int x){' + '\n'.join(rendered) + '''}
        static void Main(){
            var data=new[]{4};
            if(Run(data,3)!=10 || data[0]!=4)throw new Exception("escaped write");
        }
    }''')


@pytest.mark.parametrize('target', ['this.x', 'obj1.values[i]'])
@pytest.mark.parametrize('op', ['=', '+=', '>>=', '??='])
def test_subexpression_reuse_never_retargets_a_store(target, op):
    d = renderer()
    lines = [f'int num1 = {target};', f'int num2 = ({target} {op} 2);']
    assert d._subexpr_cse(lines.copy()) == lines


def test_unknown_store_cleanup_preserves_effectful_addresses_and_rhs():
    d = renderer()
    for dst, rhs in [('a[i++]', '1'), ('array[i]', 'GetValue()'), ('x', 'Invoke()')]:
        lines = [f'{dst} = unknown;', f'{dst} = {rhs};']
        assert d._drop_dead_unknown_store(lines) == lines


def test_field_declarations_and_offsets_share_unique_legal_identifiers():
    from il2cpp.csharp import source_field_name
    from il2cpp.runtime.fields import _storage_name
    from test_member_recovery import fixture, I_INT
    raw = ['_field-ABC', 'a-b', 'a_b', 'a.b', 'a_b_2', 'class', 'Class', '9a', 'name', 'Name']
    fields = [NS(name=n, type=I_INT) for n in raw]
    e, td = fixture(fields=fields)
    e._unity_serialized = lambda *a: False
    lines = []
    e.emit_type(td, lines, '')
    names = [source_field_name(e.il, i) for i in range(len(raw))]
    assert names == ['_field_ABC', 'a_b_3', 'a_b', 'a_b_4', 'a_b_2', 'class_', 'Class', '_9a', 'name', 'Name']
    assert names == [_storage_name(e.il, i) for i in range(len(raw))]
    assert all(f'int {name};' in '\n'.join(lines) for name in names)
    assert raw == [f.name for f in fields]


def test_multiline_comments_are_inert_in_local_optimizations():
    d = renderer()
    comment = ['/*', 'int num2 = num1;', 'num2 = num2;', 'obj2 = unknown;', 'obj2 = one;',
               'object obj1 = a.value;', 'object obj2 = a.value;', 'Use(obj2);', '*/']
    for process in (d._copy_prop, d._value_cse, d._subexpr_cse, d._drop_dead_lastdef,
                    d._drop_dead_unknown_store, d._selfcopy_drop, d._drop_dead_locals):
        assert process(comment.copy()) == comment, process.__name__
    source = ['int num2 = num1;', '/*', 'Use(num2);', '*/', 'return num2;']
    assert d._copy_prop(source) == source[1:-1] + ['return num1;']


def test_byref_names_are_never_compiler_destinations_or_copy_sources():
    d = renderer()
    d.L = NS(_param_names={'num1', 'obj1'}, _ref_params={'num1', 'obj1'})
    body = ['int num3 = num1;', 'MutateThroughAnAlias();', 'num1 = num3;', 'obj1 = null;']
    assert d._copy_prop(body) == body
    assert d._drop_dead_locals(body) == body
    assert d._drop_dead_lastdef(body) == body
    stores = ['obj1 = unknown;', 'obj1 = value;']
    assert d._drop_dead_unknown_store(stores) == stores
    copies = ['object obj2 = a.field;', 'obj1 = a.field;', 'Use(obj1);']
    assert d._value_cse(copies) == copies


def test_generated_name_rewrites_do_not_touch_members_and_named_parameters():
    d = renderer()
    d.L._param_names = {'flag1'}
    lines = ['flag1 = 1;', 'this.flag2 = 0;', 'p->flag3 = 0;', 'if (this.flag4 != 0)',
             '/*', 'flag5 = 0;', '*/', 'if (flag1 != 0)']
    assert d._bool_sugar(lines) == lines
    use = 'Use(obj2, this. /*old*/ obj2, p->obj2);'
    assert d._copy_prop(['object obj2 = obj1;', use]) == [use.replace('Use(obj2', 'Use(obj1')]
    assert d._value_cse(['object obj1 = this.x;', 'object obj2 = this.x;', use]) == [
        'object obj1 = this.x;', use.replace('Use(obj2', 'Use(obj1')]


def test_load_reuse_preserves_calls_writes_and_quoted_names():
    dec = renderer()
    a, b = 'var obj1 = this.field;', 'var obj2 = this.field;'
    use = 'Use(obj2, this.obj2, "obj2"); // obj2'
    assert dec._value_cse([a, b, use]) == [a, use.replace('Use(obj2', 'Use(obj1')]
    for between in ('Mutate();', 'obj1 = other;', 'this.field = next;', 'Use(ref obj1);'):
        lines = [a, between, b, 'Use(obj1, obj2);']
        assert dec._value_cse(lines) == lines
    for rhs in ('Fetch.Get<T>()', 'Cache.Read/*shared*/()', 'table[i++]'):
        lines = [f'var obj1 = {rhs};', f'var obj2 = {rhs};', 'Use(obj1, obj2);']
        assert dec._value_cse(lines) == lines
    for use in ('Update(ref obj2);', 'obj2.value = 42;', 'obj1.value++;'):
        lines = [a, b, use, 'Use(obj1, obj2);']
        assert dec._value_cse(lines) == lines


def test_subexpression_reuse_needs_a_complete_stable_operand():
    dec = renderer()
    for lines in (
        ['int num1 = a + b;', 'int num2 = c * a + b;'],
        ['int num1 = a + b;', 'int num2 = a + b * c;'],
        ['int num1 = x - y;', 'int num2 = z - x - y;'],
        ['int num1 = this.x;', 'Mutate();', 'int num2 = this.x + 1;'],
        ['int num1 = this.x;', 'int num2 = F(Mutate(), this.x);'],
        ['int num1 = this.x;', 'int num2 = F(ref this.x);'],
        ['int num1 = items[i];', 'items[j] = item;', 'int num2 = items[i] + 1;'],
        ['int num1 = source.Next<int>();', 'int num2 = 1 + source.Next<int>();'],
        ['int num1 = a.b;', 'int num2 = F("a.b"); // a.b'],
    ):
        assert dec._subexpr_cse(lines.copy()) == lines


def test_copy_does_not_alias_mutable_structs_or_change_literals():
    dec = renderer()
    copies = ['Point obj2 = obj1;', 'obj2.x++;', 'Use(obj1, obj2);']
    assert dec._copy_prop(copies) == copies
    line = 'Use(obj2, @"obj2", this.obj2); // obj2'
    assert dec._copy_prop(['Point obj2 = obj1;', line]) == [line.replace('Use(obj2', 'Use(obj1')]
    assert dec._resolve_labels(['L_1:', 'Log("goto L_1;");']) == ['Log("goto L_1;");']


def test_goto_cleanup_never_discards_effectful_condition():
    dec = renderer()
    for call in ('Mutate()', 'Read<bool>()', 'Test/*shared*/()', 'i++ == 0'):
        head = f'if ({call})'
        lines = [head, '{', 'goto L_1;', '}', 'else', '{', 'goto L_1;', '}', 'L_1:']
        assert head in dec._tidy_gotos(lines.copy())
        assert head in dec._render([head, '{', '}'])


def test_negated_relations_still_include_unordered_inputs():
    for op in ('<', '<=', '>', '>='):
        condition = f'!(x {op} y)'
        assert Decompiler._simplify_cond(condition) == condition


def test_constant_folding_respects_width_and_operand_boundaries():
    fold = Decompiler._fold_consts
    assert fold('x = (1 << 32);') == 'x = 1;'
    assert fold('x = (1 << 31);') == 'x = -2147483648;'
    assert fold('x = (-8 >> -1);') == 'x = -1;'
    assert fold('x = (2147483647 + 1);') == 'x = -2147483648;'
    for text in ('x = (0xffffffff + 1);', 'x = (2147483648 >> 1);',
                 'x = (-2147483648 / -1);', 'x = (1 / 0);',
                 'x = num1 - 1 == 2.5;', 'x = num1 - 1 == 2L;',
                 'x = num1 - 1 == 2 + y;', 'x = y - num1 - 1 == 2;',
                 'x = -num1 - 1 == 2;', 'x = num1 - 1 == 2147483647;',
                 'x = -(0 - 1);', 'x = (1 + 2).ToString();',
                 'x = real1 - 1 == 2;'):
        assert fold(text) == text


def test_loop_and_compound_folds_keep_native_order():
    dec = renderer()
    for between in ('Observe(this.count);', 'Mutate();', 'if (flag1)', 'return;'):
        lines = ['int num1 = this.count + 1;', between, 'this.count = num1;']
        assert dec._compound_assign(lines.copy()) == lines
    body = ['while (v1 < limit)', '{', 'if (Retry())', '{', 'continue;', '}',
            'v1 = v1 + 1;', '}']
    assert dec._for_sugar(body.copy()) == body
    lines = ['v1 = this.offset;', 'Move();', 'while (v1 < limit)', '{',
             'Use(v1);', 'v1 = v1 + 1;', '}']
    assert dec._for_sugar(lines.copy())[:2] == lines[:2]
    dec._var_types['v1'] = (0, 10 << 16)
    lines = ['v1 = 0;', 'while (v1 < limit)', '{', 'Use(v1);', 'v1 = v1 + 1;', '}']
    assert dec._for_sugar(lines.copy()) == lines
    assert dec._var_types['v1'] == (0, 10 << 16)


def test_else_after_a_similarly_named_variable_is_not_fallthrough():
    lines = ['if (c)', '{', 'returnValue = 1;', '}', 'else', '{', 'returnValue = 2;', '}']
    assert renderer()._redundant_else(lines) == lines


@pytest.mark.parametrize('lhs', ['a[Next()]', 'Get().Value', 'a[i]', 'this.owner.X'])
def test_ternary_does_not_compute_the_destination_before_the_test(lhs):
    lines = ['if (Change())', '{', f'{lhs} = First();', '}', 'else', '{', f'{lhs} = Second();', '}']
    assert renderer()._ternary_pass(lines) == lines


@pytest.mark.parametrize('rhs', [
    'x == y', 'Check(x == y)', 'table[i, j]', 'Check<X, Y>()', 'other = true',
    'unknown.Value', 'global::Flags.Enabled', 'Check(arg: default)', 'inner ? a : default',
])
def test_render_keeps_the_default_arm_of_a_folded_branch(rhs):
    d = renderer()
    lines = ['if (ready)', '{', f'bool flag1 = {rhs};', '}', 'else', '{', 'bool flag1 = default;', '}']
    assert d._render(d._ternary(lines)) == [f'bool flag1 = ready ? {rhs} : default;']


@pytest.mark.parametrize('line', ['return (int?)x;', 'Use(F<int?, int>());', 'Use(typeof(int?));'])
def test_render_keeps_nullable_type_suffixes(line):
    assert renderer()._render([line]) == [line]


def test_nullable_declaration_does_not_supply_a_conditional_operator():
    d = renderer()
    assert d._render(['int? x = Get() : default;']) == ['int? x = Get() ;']
    assert d._render(['int? x = (ready ? Get());']) == ['int? x = (ready ? Get() : default);']
    line = 'int? x = ready ? Get() : default;'
    assert d._render([line]) == [line]


@pytest.mark.parametrize('body', [
    'x.Counter++;', 'x.Next(); return;', 'x.Next(); Call();', 'x.Values[Next()] = value;',
    'x.Next().Value = y;', 'x.Next() /* note */; Later();',
])
def test_null_call_requires_one_unconditional_invocation(body):
    lines = ['if (x != null)', '{', body, '}']
    assert renderer()._null_conditional(lines) == lines


@pytest.mark.parametrize('line', [
    'int num1 = x == null ? 0 : x.Count;',
    'obj2 = x == null ? null : x.Get() + Next();',
    'obj2 = owner.Value != null ? owner.Value : fallback;',
    'obj2 = items[i] != null ? items[i] : fallback;',
])
def test_null_ternary_retains_defaults_and_repeated_access(line):
    assert renderer()._null_ternary_sugar([line]) == [line]


def test_resource_rewrites_require_complete_matching_finally_clauses():
    d = renderer()
    using = ['System.IDisposable resource = Open();', 'try', '{', 'Work();', '}',
             'finally', '{', 'resource?.Dispose();', '}']
    assert d._resource_blocks(using) == [using[0], 'using (resource)', '{', 'Work();', '}']
    lock = ['object gate = GetGate();', 'bool flag1 = false;', 'try', '{',
            'System.Threading.Monitor.Enter(gate, ref flag1);', 'Work();', '}', 'finally', '{',
            'if (flag1)', '{', 'System.Threading.Monitor.Exit(gate);', '}', '}']
    assert d._resource_blocks(lock) == [lock[0], 'lock (gate)', '{', 'Work();', '}']
    for lines in (using[:3] + ['Replace(ref resource);'] + using[3:],
                  using[:-1] + ['Audit();', '}'], lock + ['Read(flag1);'],
                  lock[:5] + ['gate = other;'] + lock[5:],
                  ['if (obj1 != 0)', '{', 'sub_123(0, typeof(System.IDisposable), obj1, 9);',
                   'obj2 = sub_456();', 'goto L_1;', '}'],
                  ['System.Threading.Monitor.Enter(gate, &flag1);', 'Work();',
                   'if (flag1 != 0)', '{', 'System.Threading.Monitor.Exit(gate);', '}']):
        assert d._resource_blocks(lines) == lines


def test_scope_repair_leaves_legal_labels_literals_and_unrelated_branches_intact():
    d = renderer()
    legal = ['L_1:', 'if (flag)', '{', 'goto L_1;', '}', 'Log("goto L_2;");',
             'if (next)', '{', 'L_2:', 'Work();', '}', '/* goto L_2; */']
    assert d._open_jump_scopes(legal) == legal
    broken = ['if (a)', '{', 'goto L_1;', '}', 'if (b)', '{', 'L_1:', 'Work();']
    assert d._open_jump_scopes(broken) == broken
    protected = ['goto L_2;', 'try', '{', 'Before();', 'L_2:', 'Work();', '}', 'finally', '{', 'Release();', '}']
    assert d._open_jump_scopes(protected) == protected


def test_external_entry_label_goes_before_the_try_without_moving_the_cleanup():
    d = renderer()
    prefix = ['if (repeat)', '{', 'goto L_2;', '}', 'Prepare();']
    clause = ['try', '{', 'L_2:', 'Work();', '}', 'finally', '{', 'Release();', '}']
    assert d._open_jump_scopes(prefix + clause) == prefix + ['L_2:'] + clause[:2] + clause[3:]
    # Moving an internal back edge past a finally would run the cleanup each time.
    retry = prefix + clause[:3] + ['if (Retry())', '{', 'goto L_2;', '}'] + clause[3:]
    assert d._open_jump_scopes(retry) == retry


def test_opening_sibling_arms_preserves_condition_evaluation_and_shared_work(tmp_path):
    d = renderer()
    cases = [
        # A forward edge skips a condition and a statement before the label.
        (['if (x == 1)', '{', 'goto L_a;', '}', 'if (Check(x))', '{', 'n += 100;', 'L_a:', 'n += 2;', '}',
          'else', '{', 'n += 4;', '}', 'return n;'], 'x == 1 ? 2 : (Check(x) ? 102 : 4)'),
        # An edge from a nested catch jumps into the earlier sibling arm.
        (['try', '{', 'Fail();', '}', 'catch', '{', 'if (Check(x))', '{', 'n += 1;', 'L_a:', 'return n;', '}',
          'try', '{', 'Fail();', '}', 'catch', '{', 'n += 8;', 'goto L_a;', '}', '}', 'return 0;'],
         'Check(x) ? 1 : 8'),
        (['if (x == 1)', '{', 'goto L_b;', '}', 'if (Check(x))', '{', 'n += 2;', '}', 'else', '{',
          'n += 16;', 'L_b:', 'n += 8;', '}', 'return n;'], 'x == 1 ? 8 : (Check(x) ? 2 : 24)'),
        (['if (x == 1)', '{', 'goto L_a;', '}', 'while (Check(x))', '{', 'n += 10;',
          'L_a:', 'n += 1;', 'if (n > 10)', '{', 'break;', '}', 'continue;', '}', 'return n;'],
         'x == 1 ? (Check(x) ? 12 : 1) : (Check(x) ? 11 : 0)'),
        (['if (x == 1)', '{', 'goto L_b;', '}', 'do', '{', 'n += 10;', 'L_b:', 'n += 1;',
          'if (n > 10)', '{', 'break;', '}', 'continue;', '}', 'while (Check(x));', 'return n;'],
         'x == 1 ? (Check(x) ? 12 : 1) : 11'),
        (['if (x == 1)', '{', 'goto L_a;', '}', 'switch (Check(x) ? 1 : 0)', '{',
          'case 0:', '{', 'n += 4;', 'break;', '}', 'case 1:', 'default:', '{',
          'n += 2;', 'L_a:', 'n += 8;', 'break;', '}', '}', 'return n;'],
         'x == 1 ? 8 : (Check(x) ? 10 : 4)'),
    ]
    methods, checks = [], []
    for i, (lines, result) in enumerate(cases):
        fixed = d._open_jump_scopes(lines)
        assert fixed != lines and fixed.count('if (x == 1)') == lines.count('if (x == 1)')
        assert sum('Check(x)' in line for line in fixed) == 1
        methods.append(f'static int Test{i}(int x) {{ int n=0;\n' + '\n'.join(fixed) + '\n}')
        checks.append(f'count=0; int want{i} = {result}, calls{i}=count; count=0; '
                      f'if (Test{i}(x)!=want{i} || count!=calls{i}) throw new Exception("{i}");')
    runner = tmp_path / 'runner'
    runner.mkdir()
    (runner/'Program.cs').write_text('''using System;
class Program {
    static int count;
    static bool Check(int x) { count++; return x>0; }
    static void Fail() { throw new Exception(); }
    ''' + '\n'.join(methods) + '''
    static void Main() {
        for(int x=-2;x<4;x++) {
    ''' + '\n'.join(checks) + '}}}', encoding='utf8')
    run_case(tmp_path, runner)


def test_foreach_requires_one_stable_read_of_a_known_array():
    dec = renderer()
    header = ['for (int v0 = 0; v0 < arr.Length; v0++)', '{']
    for body in (['Use(arr[v0]);'], ['arr[v0]++;'], ['Use(xarr[v0]);'],
                 ['Use(arr[v0]);', 'Swap();', 'Use(arr[v0]);'],
                 ['Swap();', 'Use(arr[v0]);'], ['Use(arr[v0], "~E~");', 'arr = other;']):
        lines = header + body + ['}']
        assert dec._foreach_sugar(lines.copy()) == lines
    dec._var_types['arr'] = (7, 0x1d << 16)
    dec.L.il = NS(type_from_ptr=lambda _: (0, 8 << 16), type_name=lambda _: 'int')
    lines = header + ['Use(arr[v0], "~E~");', '}']
    assert dec._foreach_sugar(lines.copy()) == ['foreach (int v1 in arr)', '{',
                                                'Use(v1, "~E~");', '}']


def test_long_chains_of_out_of_line_blocks_reach_their_last_target():
    from il2cpp.cfg import Block, LBL
    dec = renderer()
    blocks = [Block(i, []) for i in range(100)]
    dec.rpo = list(range(len(blocks)))
    dec._pad_bids = set()
    for b in blocks:
        b.term = ('ret',)
    # Each visit discovers one more out-of-line jump after the initial walk.
    def visit(graph, start, stop, loop, output, depth):
        assert not graph[start].consumed
        graph[start].consumed = True
        output.extend([f'{LBL}L_{start:x}:', f'F({start});'])
        output.append(f'goto L_{start+1:x};' if start+1 < len(graph) else 'goto L_5;')

    class Complete(Exception):
        pass

    def check(lines):
        assert [s for s in lines if s.startswith('F(')] == [f'F({i});' for i in dec.rpo]
        raise Complete()

    dec._seq = visit
    dec._resolve_labels = check
    dec.phi_copies = {}
    dec.phi_alias = {}
    with pytest.raises(Complete):
        dec._structure(blocks, {i:i for i in dec.rpo}, None)


def test_boolean_writes_only_unwrap_the_outer_zero_one_choice():
    dec = renderer()
    flag = 'bool flag1 = '
    for predicate in ('(ok ? a : b)', '((a ? 1 : 0) & mask) != 0',
                      'Choose("a ? 1 : 0)", (ok ? x : y)) == 7'):
        for rhs in (predicate+' ? 1 : 0', '('+predicate+' ? 1 : 0)'):
            assert dec._bool_sugar([flag + rhs + ';']) == [flag + predicate + ';']
    for text in ('(a ? 1 : 0) | (b ? 1 : 0)', '(test ? 0 : other ? 1 : 0)',
                 'Log("x ? 1 : 0)")', '(test ? 1 : x)'):
        line = flag + text + ';'
        assert dec._bool_sugar([line]) == [line]


def test_multiline_comments_do_not_request_unreachable_labels():
    dec = renderer()
    lines = ['/* suppressed', 'goto L_af;', '*/', 'goto L_bc;', 'L_af:', 'L_bc:', 'return;']
    assert dec._resolve_labels(lines) == lines[:4] + lines[5:]
