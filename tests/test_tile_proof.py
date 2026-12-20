"""Merge-side unanimous whole-tile proof pins (sidecar phase 1, record)."""
from il2cpp.expr import Expr, _tile_proof_for

VT = (7, 0x11 << 16)
INT = (0, 0x08 << 16)

KEY = lambda t: t


def frag(origin_text, ty, off, w, b=None):
    o = Expr(origin_text, ty, "obj")
    v = Expr("%s+%d" % (origin_text, off), ty, "obj")
    v._slice = (o, off, w)
    if b is not None:
        v._bytes = b
    return v


def test_fire_unanimous():
    b = b"12345678"
    assert _tile_proof_for(
        [frag("v", VT, 0, 8, b), frag("v", VT, 0, 8, b)], KEY) == \
        ("v", VT, 0, 8, b)


def test_fire_unanimous_no_bytes():
    assert _tile_proof_for(
        [frag("v", VT, 0, 8), frag("v", VT, 0, 8)], KEY) == \
        ("v", VT, 0, 8, None)


def test_decline_offset():
    assert _tile_proof_for(
        [frag("v", VT, 0, 8), frag("v", VT, 8, 8)], KEY) is None


def test_decline_origin():
    assert _tile_proof_for(
        [frag("v", VT, 0, 8), frag("w", VT, 0, 8)], KEY) is None


def test_decline_width():
    assert _tile_proof_for(
        [frag("v", VT, 0, 8), frag("v", VT, 0, 4)], KEY) is None


def test_decline_missing_slice():
    assert _tile_proof_for(
        [frag("v", VT, 0, 8), Expr("v", VT, "obj")], KEY) is None


def test_decline_non_expr():
    assert _tile_proof_for(
        [frag("v", VT, 0, 8), None], KEY) is None
    assert _tile_proof_for("nope", KEY) is None


def test_decline_empty():
    assert _tile_proof_for([], KEY) is None


def test_decline_bytes_vs_none():
    assert _tile_proof_for(
        [frag("v", VT, 0, 8, b"12345678"), frag("v", VT, 0, 8)],
        KEY) is None


def test_identical_low_text_cannot_hide_different_bytes_or_origins():
    from il2cpp.expr import same_value
    a, b = frag('v', VT, 0, 8), frag('v', VT, 0, 8)
    assert same_value(a, b)
    a._slice[0]._bytes = b'12345678'
    b._slice[0]._bytes = b'12345670'
    assert not same_value(a, b)
    assert _tile_proof_for([a,b], KEY) is None
    a, b = Expr('same', INT, 'int'), Expr('same', INT, 'int')
    a._stack_offset, b._stack_offset = 16, 24
    assert not same_value(a, b)
    a, b = Expr('low', INT, 'int'), Expr('low', INT, 'int')
    b._parts = [(4, Expr('hi', INT, 'int'), 0, 4)]
    assert not same_value(a, b)


def test_decline_uncomparable_key():
    assert _tile_proof_for(
        [frag("v", VT, 0, 8), frag("v", VT, 0, 8)],
        lambda t: None) is None


def test_decline_unhashable_bytes():
    assert _tile_proof_for(
        [frag("v", VT, 0, 8, bytearray(b"12345678")),
         frag("v", VT, 0, 8, bytearray(b"12345678"))], KEY) is None


def test_typeof_is_constant_across_branches_but_hidden_identities_must_match():
    from il2cpp.expr import Expr, same_value
    ty = 3, 0x12 << 16
    a, b = [Expr('typeof(Example.Foo)', ty, 'klass') for _ in range(2)]
    a._defpos, b._defpos = (object(), 1), (object(), 1)
    assert same_value(a, b)
    a._defpos = b._defpos = None
    for name in ('_td', '_field', '_usage_slot', '_mask_step', '_sign_of', '_zero_width',
                 '_index_terms', '_array_delta', '_byval_addr', 'recv'):
        setattr(a, name, object())
        assert not same_value(a, b), name
        setattr(a, name, None)
