"""Recover Thread.MemoryBarrier only for a verified fence with no live result or argument effects."""

from types import SimpleNamespace as NS

from il2cpp import Decompiler, Lifter
from il2cpp.dec.highlevel import _HighLevelMixin as H


def state_stub(code_at=None, cands=None, exports=None, exec_ok=True):
    lift = Lifter.__new__(Lifter)
    lift.bin = NS(is_exec_va=lambda va: exec_ok and va in (code_at or {}),
                  read=lambda va, n: (code_at or {}).get(va, b"")[:n],
                  exports=exports or {})
    lift.il = NS(addr_candidates=cands or {}, addr_to_method={})
    return lift

FENCE = 0x6000
THUNK = 0x5000
PLAIN = 0x5100

FENCE_CODE = bytes((0xF0, 0x83, 0x0C, 0x24, 0x00, 0xC3))


def thunk_to_fence():
    # E9 rel32 from THUNK to FENCE
    import struct
    return bytes((0xE9,)) + struct.pack("<i", FENCE - (THUNK + 5))


def make_lift(code_at=None):
    """Lifter stub with a canned binary (VA -> bytes)."""
    lift = Decompiler.__new__(Decompiler)
    lift.L = NS()
    lift.L.bin = NS(
        is_exec_va=lambda va: va in (code_at or {}),
        read=lambda va, n: (code_at or {}).get(va, b"")[:n],
        exports={},
    )
    lift.L.il = NS(addr_candidates={})
    lift.L.meta = NS(methods=[], typedefs=[])
    lift._var_types = {}
    return lift


THUNK_BIN = {THUNK: thunk_to_fence(), FENCE: FENCE_CODE}
MB = "System.Threading.Thread.MemoryBarrier();"


def fence_target_of(code_at):
    def _ft(va):
        if va == FENCE:
            return FENCE
        if va == THUNK and code_at.get(THUNK) == thunk_to_fence():
            return FENCE
        return None
    return _ft


# --- structural proof ----------------------------------------------------------


def test_fence_body_proved():
    s = state_stub({FENCE: FENCE_CODE})
    assert s._is_fence_body(FENCE) is True
    # memoized second call
    assert s._is_fence_body(FENCE) is True
    # imm32-encoded twin (0x81) proves identically
    s2 = state_stub({FENCE: bytes((0xF0, 0x81, 0x0C, 0x24, 0x00, 0x00, 0x00, 0x00, 0xC3))})
    assert s2._is_fence_body(FENCE) is True


def test_fence_body_declines():
    def mk(code, cands=None, exports=None, exec_ok=True):
        blobs = {FENCE: code}
        return state_stub(blobs, cands, exports, exec_ok)

    # nonzero immediate would corrupt the return-address slot
    assert mk(bytes((0xF0, 0x83, 0x0C, 0x24, 0x01, 0xC3)))._is_fence_body(FENCE) is False
    # wrong base
    assert mk(bytes((0xF0, 0x83, 0x03, 0xC3, 0x90, 0x90)))._is_fence_body(FENCE) is False
    # displacement
    assert mk(bytes((0xF0, 0x83, 0x4C, 0x24, 0x08, 0x00, 0xC3)))._is_fence_body(FENCE) is False
    # An indexed or segment-relative memory operation is not the top of stack.
    assert not mk(bytes.fromhex('f0 83 0c 0c 00 c3'))._is_fence_body(FENCE)
    assert not mk(b'\x65' + FENCE_CODE)._is_fence_body(FENCE)
    assert not mk(FENCE_CODE[:-1] + bytes.fromhex('c2 08 00'))._is_fence_body(FENCE)
    # no lock prefix
    assert mk(bytes((0x83, 0x0C, 0x24, 0x00, 0xC3, 0x90)))._is_fence_body(FENCE) is False
    # call instead of ret
    assert mk(bytes((0xF0, 0x83, 0x0C, 0x24, 0x00, 0xE8)))._is_fence_body(FENCE) is False
    # qword width
    assert mk(bytes((0xF0, 0x49, 0x83, 0x0C, 0x24, 0x00, 0xC3)))._is_fence_body(FENCE) is False
    # registered / exported / non-exec / unreadable
    assert mk(FENCE_CODE, cands={FENCE: [("method", 1)]})._is_fence_body(FENCE) is False
    assert mk(FENCE_CODE, exports={FENCE: "x"})._is_fence_body(FENCE) is False
    assert mk(FENCE_CODE, exec_ok=False)._is_fence_body(FENCE) is False
    assert mk(b"", exec_ok=True)._is_fence_body(FENCE) is False
    assert mk(FENCE_CODE)._is_fence_body(None) is False


def test_fence_target_follow():
    s = state_stub(dict(THUNK_BIN))
    assert s._fence_target(THUNK) == FENCE
    assert s._fence_target(FENCE) == FENCE
    assert s._fence_target(PLAIN) is None
    assert s._fence_target(None) is None
    assert state_stub(THUNK_BIN, cands={THUNK: [('method', 1)]})._fence_target(THUNK) is None
    assert state_stub(THUNK_BIN, exports={THUNK: 'Other'})._fence_target(THUNK) is None


def test_runtime_identity_stops_at_an_intermediate_named_thunk():
    from synth_x64 import Asm
    first = THUNK - 0x100
    code = {first: Asm(first).jmp(THUNK).assemble(), **THUNK_BIN}
    for named in (False, True):
        s = state_stub(code, cands={THUNK: [('method', 1)]} if named else {})
        s._thunk_cache = {}
        assert s._native_entry(first) == (None if named else FENCE)
        assert s._fence_target(first) == (None if named else FENCE)


# --- argument triviality ---------------------------------------------------------


def test_trivial_args():
    d = make_lift({})
    ok = d._fence_trivial_arg
    assert ok("obj34") and ok("this") and ok("this.x") and ok("value")
    assert ok("s_abc") and ok("0") and ok("5") and ok("0f")
    assert ok("1.5f") and ok("0x10") and ok("-3") and ok("5u")
    assert ok("true") and ok("false") and ok("null") and ok("default")
    assert ok("typeof(X)") and ok('"str"') and ok("'c'")
    bad = d._fence_trivial_arg
    assert not bad("&x") and not bad("x + y") and not bad("Foo()")
    assert not bad("new Foo()") and not bad("x++") and not bad("x = y")
    assert not bad("(int)x") and not bad("a ? b : c") and not bad("")
    assert not bad(None) and not bad("((byte*)x)[0]") and not bad("x[0]")


def test_args_clean():
    d = make_lift({})
    assert d._fence_args_clean("sub_1(a, b)", "sub_1(a, b)", 5, 10) is True
    assert d._fence_args_clean("sub_1()", "sub_1()", 5, 6) is True
    assert d._fence_args_clean("sub_1(a, Foo())", "sub_1(a, Foo())", 5, 14) is False
    assert d._fence_args_clean("sub_1(typeof(D<K, V>))",
                               "sub_1(typeof(D<K, V>))", 5, 21) is True


# --- pass shapes -------------------------------------------------------------------


def lift_pass(code_at=None, ret_void=True, name="M", td=("T", "")):
    d = make_lift(code_at or THUNK_BIN)
    d.L._fence_target = fence_target_of(code_at or THUNK_BIN)
    m = NS(return_type=0 if ret_void else 1, name=name, declaring=0,
           is_static=True)
    d.L.meta = NS(
        typedefs=[NS(name=td[0], namespace=td[1])],
        method_params=lambda m: [],
    )
    d.L.il.types = [(0, 0x01 << 16), (0, 0x08 << 16)]
    d.L.il.type_name = lambda t: "void" if t[1] == 0x01 << 16 else "int"
    return d, m


def run(d, m, lines):
    return d._fence_void_calls(lines, m)


def test_decl_dead_names():
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(this);",
                     "return obj2;"])
    assert out == [MB,
                   "return obj2;"]


def test_decl_live_keeps_stub():
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(this);",
                     "return obj1;"])
    assert out[0] == "object obj1 = sub_5000(this);"


def test_decl_effectful_args_keep_stub():
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(this, Foo());",
                     "return 1;"])
    assert out[0] == "object obj1 = sub_5000(this, Foo());"
    out = run(d, m, ["object obj1 = sub_5000(&t1);",
                     "return 1;"])
    assert out[0] == "object obj1 = sub_5000(&t1);"


def test_bare_and_tailret():
    d, m = lift_pass()
    assert run(d, m, ["sub_5000(a, b);"]) == \
        [MB]
    assert run(d, m, ["sub_5000(a); return;"]) == \
        [MB, "return;"]
    d2, m2 = lift_pass(ret_void=False)
    assert run(d2, m2, ["sub_5000(a); return;"]) == \
        ["sub_5000(a); return;"]


def test_nonvoid_shapes_untouched():
    d, m = lift_pass(ret_void=False)
    assert run(d, m, ["return sub_5000(a);"]) == ["return sub_5000(a);"]
    assert run(d, m, ["if (sub_5000(a))"]) == ["if (sub_5000(a))"]
    assert run(d, m, ["int x = sub_5000(a) + 1;"]) == \
        ["int x = sub_5000(a) + 1;"]
    assert run(d, m, ["object o = sub_5100(a);",
                      "return o;"])[0] == "object o = sub_5100(a);"


def test_self_recursion_guard():
    d, m = lift_pass(name="MemoryBarrier", td=("Thread", "System.Threading"))
    out = run(d, m, ["object obj1 = sub_5000(this);",
                     "return;"])
    assert out[0] == "object obj1 = sub_5000(this);"
    d2, m2 = lift_pass(name="MemoryBarrier", td=("Thread", "Other"))
    out = run(d2, m2, ["object obj1 = sub_5000(this);",
                       "return;"])
    assert out[0] == MB


def test_comment_tail_kept():
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(a); // note",
                     "return 1;"])
    assert out == ["System.Threading.Thread.MemoryBarrier(); // note",
                   "return 1;"]


def test_same_scope_dup_decls_both_rewrite():
    # A duplicate declaration can use the same name without reading its predecessor.
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(a);",
                     "object obj1 = sub_5000(b);",
                     "return 1;"])
    assert out == [MB,
                   MB,
                   "return 1;"]


def test_sibling_if_else_redecl():
    d, m = lift_pass()
    out = run(d, m, ["if (c1) {",
                     "object obj1 = sub_5000(a);",
                     "}",
                     "else {",
                     "object obj1 = sub_5000(b);",
                     "}",
                     "return 1;"])
    assert out == ["if (c1) {", MB, "}", "else {", MB, "}", "return 1;"]


def test_nested_shadow_with_inner_use():
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(a);",
                     "if (c1) {",
                     "object obj1 = sub_5000(b);",
                     "use(obj1);",
                     "}",
                     "return 1;"])
    assert out == [MB,
                   "if (c1) {",
                   "object obj1 = sub_5000(b);",
                   "use(obj1);",
                   "}",
                   "return 1;"]


def test_use_between_decl_and_redecl_stays():
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(a);",
                     "use(obj1);",
                     "object obj1 = sub_5000(b);",
                     "return 1;"])
    assert out[0] == "object obj1 = sub_5000(a);"
    assert out[2] == MB


def test_genuine_later_use_stays():
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(a);",
                     "if (c1) {",
                     "use(obj1);",
                     "}",
                     "return 1;"])
    assert out[0] == "object obj1 = sub_5000(a);"


def test_nested_initializer_reading_outer_stays():
    # `= obj1` binds to the fence temp itself: a genuine read.
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(a);",
                     "if (c1) {",
                     "object obj1 = obj1;",
                     "}",
                     "return 1;"])
    assert out[0] == "object obj1 = sub_5000(a);"
    assert out[2] == "object obj1 = obj1;"


def test_foreach_binder_shadows():
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(a);",
                     "foreach (object obj1 in c1) {",
                     "use(obj1);",
                     "}",
                     "return 1;"])
    assert out[0] == MB
    assert out[1] == "foreach (object obj1 in c1) {"


def test_catch_binder_shadows():
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(a);",
                     "try {",
                     "risky();",
                     "}",
                     "catch (Exception obj1) {",
                     "}",
                     "return 1;"])
    assert out[0] == MB


def test_use_after_block_close_stays():
    d, m = lift_pass()
    out = run(d, m, ["if (c1) {",
                     "object obj1 = sub_5000(a);",
                     "}",
                     "use(obj1);",
                     "return 1;"])
    assert out[1] == "object obj1 = sub_5000(a);"


def test_shadow_ends_at_block_close():
    # The nested binding is gone after `}`: this use reads the fence
    # temp, so the site stays.
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(a);",
                     "if (c1) {",
                     "object obj1 = sub_5000(b);",
                     "}",
                     "use(obj1);",
                     "return 1;"])
    assert out[0] == "object obj1 = sub_5000(a);"


def test_keyword_headed_assign_is_no_rebind():
    # `return obj1 = ...` is an assignment, never a declaration.
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(a);",
                     "return obj1;",
                     "return 1;"])
    assert out[0] == "object obj1 = sub_5000(a);"


def test_condition_read_stays():
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(a);",
                     "if (obj1 == null) {",
                     "}",
                     "return 1;"])
    assert out[0] == "object obj1 = sub_5000(a);"


def test_unbalanced_depth_declines():
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(a);",
                     "} // stray",
                     "use(obj1);",
                     "return 1;"])
    assert out[0] == "object obj1 = sub_5000(a);"


def test_outer_scope_redecl_ignored():
    # The later declaration lives outside the fence temp's block: a
    # different variable that neither reads nor rebinds it.
    d, m = lift_pass()
    out = run(d, m, ["if (c1) {",
                     "object obj1 = sub_5000(a);",
                     "}",
                     "object obj1 = sub_5000(b);",
                     "return 1;"])
    assert out == ["if (c1) {", MB, "}", MB, "return 1;"]


def test_depths_balanced():
    d, _ = lift_pass()
    masks = [d._stub_mask_line(x) for x in
             ["if (c1) {", "object obj1 = sub_5000(a);", "}",
              "else {", "object obj1 = sub_5000(b);", "}", "return 1;"]]
    assert d._fence_line_depths(masks) == [0, 1, 0, 0, 1, 0, 0]
    assert d._fence_line_depths(["}", "x();"]) is None


def test_bare_typeof_whole_string():
    ok = H._fence_bare_typeof
    assert ok("typeof(Foo)")
    assert ok("typeof (Foo)")
    assert ok("typeof(D<K, V>)")
    assert not ok("typeof(Foo).Get()")
    assert not ok("typeof(Foo).Bar")
    assert not ok("xtypeof(Foo)")
    assert not ok("typeof(Foo")
    assert not ok("")
    assert not ok(None)
    # legacy hole: the old prefix/suffix spelling took calls as bare.
    assert H._fence_trivial_arg("typeof(Foo)", None)
    assert not H._fence_trivial_arg("typeof(Foo).Get()", "typeof(Foo).Get()")


def test_typeof_member_shapes():
    ok = H._fence_typeof_member
    assert ok("typeof(Foo).Bar")
    assert ok("typeof (Foo).Bar")
    assert ok("typeof(Foo<T>).Bar")
    assert ok("typeof(A.B.C).D")
    assert ok("typeof(D<K, V>).X")
    assert not ok("typeof(Foo)")
    assert not ok("typeof(Foo).Bar.Baz")
    assert not ok("typeof(Foo).Bar()")
    assert not ok("typeof(Foo).Bar[0]")
    assert not ok("typeof(Foo).bar + 1")
    assert not ok("mytypeof(Foo).Bar")
    assert not ok("typeof(Foo.Bar")
    assert not ok("typeof(Foo).")
    assert not ok("typeof().")
    assert not ok("")
    assert not ok(None)


def test_trivial_arg_wires_masked():
    assert H._fence_trivial_arg("typeof(Foo).Bar", "typeof(Foo).Bar")
    assert not H._fence_trivial_arg("typeof(Foo).Bar.Baz",
                                    "typeof(Foo).Bar.Baz")
    # raw shape right but masked shows a string: not a member access.
    assert not H._fence_trivial_arg("typeof(Foo).Bar", '"typeof(Foo).Bar"')
    # legacy single-arg behavior unchanged without masked text.
    assert not H._fence_trivial_arg("typeof(Foo).Bar")


def test_end_to_end_rewrite():
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(typeof(InternalLogStreams).LogDebug);",
                     "return 1;"])
    assert out == [MB, "return 1;"]
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(typeof(DateTimeFormatInfo).s_invariantInfo, obj42);",
                     "return 1;"])
    assert out == [MB, "return 1;"]


def test_live_temp_still_stays():
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(typeof(Foo).Bar);",
                     "return obj1;"])
    assert out[0] == "object obj1 = sub_5000(typeof(Foo).Bar);"


def test_multilevel_and_calls_stay():
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(typeof(Foo).Bar.Baz);",
                     "return 1;"])
    assert out[0] == "object obj1 = sub_5000(typeof(Foo).Bar.Baz);"
    d, m = lift_pass()
    out = run(d, m, ["object obj1 = sub_5000(typeof(Foo).Get(), obj2);",
                     "return 1;"])
    assert out[0] == "object obj1 = sub_5000(typeof(Foo).Get(), obj2);"
