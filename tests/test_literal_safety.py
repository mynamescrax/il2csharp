"""Literals and comments survive constant folding, local renaming and C# rendering."""
from types import SimpleNamespace as NS

from il2cpp import Decompiler


def _renderer():
    return Decompiler.__new__(Decompiler)


def _renamer():
    dec = Decompiler.__new__(Decompiler)
    dec.L = NS(slot_types={}, _var_types={}, _type_hints={})
    dec._var_types = {}
    return dec


def test_render_keeps_dollar_inside_literals_and_comments():
    lines = ['f("$5");', 's = "urn:x-$id";', "c = '$';", '// $keep']
    assert _renderer()._render(lines) == lines


def test_render_sanitizes_dollar_in_code():
    assert _renderer()._render(['x = $BurstManaged;']) == ['x = _BurstManaged;']


def test_render_keeps_interpolation_prefixes():
    d = _renderer()
    assert d._sanitize_dollar('y = $"a{b}";') == 'y = $"a{b}";'
    assert d._sanitize_dollar('y = $@"a""b";') == 'y = $@"a""b";'


def test_rename_locals_keeps_literal_tokens():
    dec = _renamer()
    assert dec._rename_locals(['v1 = "$type v1";', 'Use(v1);']) == \
        ['object obj1 = "$type v1";', 'Use(obj1);']


def test_rename_locals_keeps_comments_and_skips_literal_only_tokens():
    dec = _renamer()
    assert dec._rename_locals(['F("v1");', 'v2 = G();', '// v1 comment']) == \
        ['F("v1");', 'object obj1 = G();', '// v1 comment']


def render_line(ln):
    return _renderer()._render([ln])[0]


def fold_consts(ln):
    return Decompiler._fold_consts(ln)


def test_fold_consts_string_untouched():
    assert fold_consts('Log("(2 + 3)");') == 'Log("(2 + 3)");'


def test_fold_consts_verbatim_string_untouched():
    assert fold_consts('s = @"(2 + 3)";') == 's = @"(2 + 3)";'


def test_fold_consts_line_comment_untouched():
    assert fold_consts('// (4 * 5)') == '// (4 * 5)'


def test_fold_consts_block_comment_untouched():
    assert fold_consts('/* (4 * 5) */') == '/* (4 * 5) */'


def test_fold_consts_code_still_fires():
    assert fold_consts('x = (2 + 3);') == 'x = 5;'


def test_sub_cmp_string_untouched():
    assert fold_consts('s = "num1 - 1 == 2";') == 's = "num1 - 1 == 2";'


def test_sub_cmp_code_still_fires():
    assert fold_consts('x = num1 - 1 == 2;') == 'x = num1 == 3;'


def test_unsafify_dstar_string_untouched():
    d = _renderer()
    assert d._unsafify('Log("*obj5");') == 'Log("*obj5");'


def test_unsafify_nconst_string_untouched():
    d = _renderer()
    assert d._unsafify('Log("*16");') == 'Log("*16");'


def test_unsafify_cast_nconst_string_untouched():
    d = _renderer()
    assert d._unsafify('x = "(uint*)*16";') == 'x = "(uint*)*16";'


def test_unsafify_code_still_fires():
    d = _renderer()
    assert d._unsafify('x = *obj5;') == 'x = ((byte*)obj5)[0];'


def test_render_question_addr_string_untouched():
    assert render_line('s = "?addr";') == 's = "?addr";'


def test_render_question_addr_comment_untouched():
    assert render_line('// ?addr here') == '// ?addr here'


def test_render_unknown_collapse_string_untouched():
    assert render_line('s = "unknown unknown";') == 's = "unknown unknown";'


def test_render_default_op_string_untouched():
    assert render_line('s = "default > x";') == 's = "default > x";'


def test_render_rconst_string_untouched():
    assert render_line('s = "return *16;";') == 's = "return *16;";'


def test_render_question_addr_code_still_elides():
    assert render_line('?addr = v;') == '/* store into untracked ?addr elided */'


def test_concat_name_in_string_untouched():
    assert (render_line('s = "use System.String.Concat(a, b) ok";')
            == 's = "use System.String.Concat(a, b) ok";')


def test_concat_preserves_unknown_argument_types():
    line = 'x = System.String.Concat(a, b);'
    assert render_line(line) == line


def test_format_name_in_string_untouched():
    line = r's = "use System.String.Format(\"{0}\", x) ok";'
    assert render_line(line) == line


def test_foreach_string_counter_declines():
    dec = _renamer()
    loop = ['for (int v0 = 0; v0 < arr.Length; v0++)', '{',
            '    Log("arr[v0]");', '}']
    out = dec._foreach_sugar(list(loop))
    assert out == loop


def test_live_array_property_is_not_a_foreach_value_snapshot():
    dec = _renamer()
    loop = ['for (int v0 = 0; v0 < arr.Length; v0++)', '{', 'var t1 = __accget(arr[v0].First);',
            'MayReplaceElement();', 'var t2 = __accget(arr[v0].Second);', '}']
    assert dec._foreach_sugar(list(loop)) == loop


def fix_select(ln):
    return _renderer()._fix_select(ln)


def len_sugar(cond):
    d = _renderer()
    d._var_types = {}
    return d._len_sugar(cond)


def test_select_line_comment_untouched():
    assert fix_select('x = 1; // (c ? d)') == 'x = 1; // (c ? d)'


def test_select_block_comment_untouched():
    assert fix_select('x = 1; /* (c ? d) */') == 'x = 1; /* (c ? d) */'


def test_select_string_untouched():
    assert fix_select('s = "(c ? d)";') == 's = "(c ? d)";'


def test_select_verbatim_untouched():
    assert fix_select('s = @"(c ? d)";') == 's = @"(c ? d)";'


def test_select_code_still_fires():
    assert fix_select('x = (c ? y);') == 'x = (c ? y : default);'


def test_default_arm_line_comment_untouched():
    assert _renderer()._render(['x = 1; // y : default']) == ['x = 1; // y : default']


def test_default_arm_block_comment_untouched():
    assert _renderer()._render(['x = 1; /* y : default */']) == ['x = 1; /* y : default */']


def test_default_arm_string_untouched():
    assert _renderer()._render(['s = "a : default";']) == ['s = "a : default";']


def test_default_arm_code_still_fires():
    assert _renderer()._render(['return x : default;']) == ['return x ;']


def test_unknown_operand_line_comment_untouched():
    assert _renderer()._render(['x = 1; // (? + b)']) == ['x = 1; // (? + b)']


def test_unknown_operand_equals_comment_untouched():
    assert _renderer()._render(['x = 1; // = ?;']) == ['x = 1; // = ?;']


def test_unknown_operand_call_comment_untouched():
    assert _renderer()._render(['y = f(a); // (? - c)']) == ['y = f(a); // (? - c)']


def test_unknown_operand_block_comment_untouched():
    assert _renderer()._render(['x = 1; /* (? + b) */']) == ['x = 1; /* (? + b) */']


def test_unknown_operand_string_untouched():
    assert _renderer()._render(['s = "a ? b";']) == ['s = "a ? b";']


def test_unknown_operand_code_still_fires():
    assert _renderer()._render(['x = ? + y;']) == ['x = unknown + y;']


def test_length_string_untouched():
    assert len_sugar('s == "i < *(a + 0x18)"') == 's == "i < *(a + 0x18)"'


def test_length_verbatim_untouched():
    assert len_sugar('s = @"i < *(a + 0x18)";') == 's = @"i < *(a + 0x18)";'


def test_length_line_comment_untouched():
    assert len_sugar('i < *(a + 0x18)) // n < *(b + 0x18)') == \
        'i < a.Length) // n < *(b + 0x18)'


def test_length_block_comment_untouched():
    assert len_sugar('/* n */ i < *(a + 0x18)') == '/* n */ i < a.Length'


def test_length_code_still_fires():
    assert len_sugar('i < *(a + 0x18)') == 'i < a.Length'
