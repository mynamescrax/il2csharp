"""Keep ASCII spellings stable and escape Unicode names consistently at declarations and uses."""
import re

import pytest

from il2cpp.names import CSHARP_KEYWORDS, emit_ident, safe_ident, sanitize
from il2cpp.dec.textpass import _TextPassMixin

# U+0D3B is MALAYALAM SIGN VERTICAL BAR VIRAMA (Mn) -- the character that
# makes a raw name illegal as the FIRST character of a C# identifier.
OBF = "\u0d3b\u0d32\u0d32\u0d2a\u0d36\u0d2f\u0d1c\u0d21\u0d2c"
OBF2 = "\u0d3b\u0d28\u0d21\u0d37\u0d31\u0d27\u0d2a\u0d37\u0d25"


ASCII_CASES = {
    "": "_",
    "Awake": "Awake",
    "get_Item": "get_Item",
    "Foo`1": "Foo_1",
    "System.Collections.Generic.List_1": "System.Collections.Generic.List_1",
    "<Module>": "<Module>",
    "<>c": "<>c",
    "<Foo>k__BackingField": "<Foo>k__BackingField",
    "op_Implicit": "op_Implicit",
    "class": "class",
    "int": "int",
    "1Foo": "_1Foo",
    "a-b": "a_b",
    "a b": "a_b",
    "$BurstManaged": "_BurstManaged",
    "ReaderWriter@Fusion_NetworkString": "ReaderWriter_Fusion_NetworkString",
    "A.B.C": "A.B.C",
    "_private": "_private",
    "x" * 200: "x" * 200,
}


@pytest.mark.parametrize("name", ASCII_CASES)
def test_ascii_sanitize_is_byte_identical_to_the_old_rule(name):
    expected = ASCII_CASES[name]
    assert sanitize(name) == expected
    assert safe_ident(name) == (expected + "_" if expected in CSHARP_KEYWORDS else expected)


@pytest.mark.parametrize("name", ASCII_CASES)
def test_ascii_reference_spelling_is_untouched(name):
    """Reference sites must not move for anything already ASCII."""
    assert emit_ident(name) == name


def test_nonascii_names_escape_per_codepoint():
    assert sanitize(OBF) == "_u0d3b_u0d32_u0d32_u0d2a_u0d36_u0d2f_u0d1c_u0d21_u0d2c"
    assert sanitize(OBF2) != sanitize(OBF)


def test_escaped_names_are_distinct_and_legal():
    names = [OBF, OBF2, "\u0d32\u0d32\u0d2a\u0d36\u0d2f\u0d1c\u0d21\u0d2c"]
    spelled = [sanitize(n) for n in names]
    assert len(set(spelled)) == len(spelled)
    for s in spelled:
        # C# identifier: legal start, and only [A-Za-z0-9_] afterwards
        assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", s), s


def test_escape_is_idempotent():
    once = sanitize(OBF)
    assert sanitize(once) == once


def test_reference_matches_declaration_spelling():
    """The whole point: a use site spells what the declaration spells."""
    assert emit_ident(OBF) == safe_ident(sanitize(OBF))
    assert emit_ident("GhostAI." + OBF) == "GhostAI." + safe_ident(sanitize(OBF))


def test_keyword_cannot_escape_through_the_escape_form():
    assert safe_ident("class") == "class_"
    assert emit_ident("class") == "class"  # ASCII keeps today's spelling


def test_sanitize_unicode_escapes_code_but_not_text():
    line = 'this.%s(); // %s stays' % (OBF, OBF)
    out = _TextPassMixin._sanitize_unicode(line)
    assert "_u0d3b_u0d32" in out
    # the trailing comment keeps its bytes
    assert out.endswith("// %s stays" % OBF)


def test_sanitize_unicode_leaves_string_literals_alone():
    line = 'Debug.Log("%s");' % OBF
    assert _TextPassMixin._sanitize_unicode(line) == line


def test_sanitize_unicode_handles_verbatim_and_char_literals():
    assert _TextPassMixin._sanitize_unicode('var s = @"%s";' % OBF) == 'var s = @"%s";' % OBF
    assert _TextPassMixin._sanitize_unicode("char c = '%s';" % OBF[0]) == "char c = '%s';" % OBF[0]


def test_sanitize_unicode_ascii_fast_path_returns_identical_object_text():
    line = "this.Look(); return;"
    assert _TextPassMixin._sanitize_unicode(line) == line
