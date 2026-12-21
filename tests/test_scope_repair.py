"""Compile-gate scope repair: escaping locals hoist, empty class-init
guards drop (il2cpp/dec/build.py)."""
from dotnet_case import execute
from il2cpp.dec.build import drop_empty_init_guards, hoist_escaping_locals


def test_hoists_arm_declared_local_used_after_join():
    body = [
        'if (flag1)',
        '{',
        '    object obj6 = a;',
        '}',
        'else',
        '{',
        '    object obj6 = b;',
        '}',
        'Use(obj6);',
    ]
    out, n = hoist_escaping_locals(body)
    assert n == 1
    assert out[0] == 'object obj6;'
    assert '    obj6 = a;' in out and '    obj6 = b;' in out
    assert not any(l.strip().startswith('object obj6 =') for l in out)


def test_leaves_well_scoped_locals_alone():
    body = ['int num1 = 3;', 'if (num1 > 2)', '{', '    int num2 = num1;',
            '    Use(num2);', '}']
    out, n = hoist_escaping_locals(body)
    assert n == 0 and out == body


def test_conflicting_types_decline():
    body = ['if (x)', '{', '    int num1 = 1;', '}', 'else', '{',
            '    float num1 = 2f;', '}', 'Use(num1);']
    out, n = hoist_escaping_locals(body)
    assert n == 0 and out == body


def test_never_hoists_into_switch_block():
    body = [
        'switch (k)',
        '{',
        '    case 0:',
        '    {',
        '        string text1 = "a";',
        '        break;',
        '    }',
        '    case 1:',
        '    {',
        '        string text1 = "b";',
        '        break;',
        '    }',
        '}',
    ]
    out, n = hoist_escaping_locals(body)
    assert n == 1
    assert out[0] == 'string text1;'      # above the switch, not inside


def test_parameters_and_pattern_vars_untouched():
    body = ['if (x)', '{', '    int a1 = 1;', '}', 'Use(a1);']
    out, n = hoist_escaping_locals(body, params={'a1'})
    assert n == 0 and out == body


def test_phi_declaration_search_uses_code_and_preserves_address_taken_locals():
    from il2cpp import Decompiler
    dec = Decompiler.__new__(Decompiler)
    arms = ['if (flag1)', '{', 'Check();', 'int num1 = 1;', '}', 'else', '{', 'int num1 = 2;', '}']
    assert dec._phi_decl_hoist(arms + ['Log("num1");']) == arms + ['Log("num1");']
    before = ['Log("ref num1");', '/* int num1 = 7; */']
    result = dec._phi_decl_hoist(before + arms + ['return num1;'])
    assert result[:3] == before + ['int num1;']
    for use in ['Update(ref num1);', 'var p = &num1;', 'Set(out num1);']:
        body = arms + [use]
        assert dec._phi_decl_hoist(body) == body


def test_multiline_comments_are_not_scopes_or_escaping_references():
    body = ['if (x)', '{', '    int a1 = 1;', '    Use(a1);', '}',
            '/* notes', 'Use(a1);', '*/', 'Log(@"a1 ""a1""");']
    assert hoist_escaping_locals(body) == (body, 0)
    escaped = ['if (x)', '{', '    int a1 = 1;', '    /*', '}', '*/', '}', 'Use(a1);']
    lines, count = hoist_escaping_locals(escaped)
    assert count == 1 and lines[0] == 'int a1;'


def test_empty_init_guard_dropped_only_when_empty():
    lines = [
        'if (typeof(UnityEngine.Object).initialized == 0)',
        '{',
        '}',
        'Foo();',
        'if (typeof(Bar).initialized == 0)',
        '{',
        '    Baz();',
        '}',
        'if (typeof(Q).initialized == 0)',
        '{',
        '}',
        'else',
        '{',
        '}',
    ]
    out = drop_empty_init_guards(lines)
    assert out[0] == 'Foo();'
    assert 'if (typeof(Bar).initialized == 0)' in out
    assert 'if (typeof(Q).initialized == 0)' in out


def test_runtime_initializer_already_guards_the_same_type_once(tmp_path):
    call = 'System.Runtime.CompilerServices.RuntimeHelpers.RunClassConstructor(typeof(Runs).TypeHandle);'
    guard = ['    if (typeof(Runs).initialized == 0)', '    {', '        ' + call, '    }']
    assert drop_empty_init_guards(guard) == ['    ' + call]
    for bad in [
        [guard[0].replace('==', '!='), *guard[1:]],
        [guard[0].replace('0', 'value'), *guard[1:]],
        [guard[0].replace('Runs', 'Other'), *guard[1:]],
        [*guard[:-1], '        Other();', '    }'],
        [*guard, '', '// comment', 'else', '{', 'FallBack();', '}'],
        ['/*', *guard, '*/'],
    ]:
        assert drop_empty_init_guards(bad) == bad
    execute(tmp_path, '''class Test {
        public static int count;
        class Runs { static Runs(){ count++; } }
        static void Run(){''' + '\n'.join(drop_empty_init_guards(guard)) + '''}
        static void Main(){
            if(count!=0)throw new Exception("early");
            Run(); Run();
            if(count!=1)throw new Exception("duplicate or missing");
        }
    }''')
