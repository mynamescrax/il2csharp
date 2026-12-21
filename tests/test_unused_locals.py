"""Remove unused pure local definitions after rendering control flow."""

from il2cpp import Decompiler


def ddl(lines):
    return Decompiler.__new__(Decompiler)._drop_dead_locals(list(lines))


def test_dead_typeof_load_drops():
    assert ddl([
        "    System.Type obj3 = typeof(UnityEngine.Object);",
        "    UnityEngine.Vector3 obj4 = default;",
        "    Foo(obj4);",
    ]) == [
        "    UnityEngine.Vector3 obj4 = default;",
        "    Foo(obj4);",
    ]


def test_live_typeof_load_survives_guard():
    lines = [
        "    System.Type obj3 = typeof(UnityEngine.Object);",
        "    if (!(obj3.initialized != 0))",
        "    {",
        "    }",
    ]
    assert ddl(lines) == lines


def test_dead_impure_call_stays():
    lines = ["    object obj1 = Foo();"]
    assert ddl(lines) == lines


def test_dead_init_call_binding_stays():
    lines = [
        "    object obj15 = "
        "il2cpp_codegen_initialize_runtime_metadata(typeof(AsyncTaskMethodBuilder));",
    ]
    assert ddl(lines) == lines


def test_live_load_read_later_survives():
    lines = [
        "    System.Type obj3 = typeof(Vector3);",
        "    Foo(obj3);",
    ]
    assert ddl(lines) == lines


def test_dead_getclass_load_drops():
    assert ddl([
        "    System.Type obj3 = obj1.getClass();",
        "    return;",
    ]) == ["    return;"]


def test_dead_typeof_member_chain_drops():
    assert ddl([
        "    object obj5 = typeof(X).__static_fields;",
        "    return;",
    ]) == ["    return;"]


def test_dead_pure_copy_drops():
    assert ddl([
        "    object obj9 = obj4;",
        "    return;",
    ]) == ["    return;"]


def test_dead_const_store_drops():
    assert ddl([
        "    int num1 = 0;",
        "    return;",
    ]) == ["    return;"]


def test_render_orphan_end_to_end():
    # Rendering removed the only guard that read obj3.
    assert ddl([
        "System.Type obj3 = typeof(UnityEngine.Object);",
        "UnityEngine.Vector3 obj4 = default;",
        "if (UnityEngine.Object.op_Inequality(this.actor, 0))",
        "{",
        "    Foo(obj4);",
        "}",
        "return;",
    ]) == [
        "UnityEngine.Vector3 obj4 = default;",
        "if (UnityEngine.Object.op_Inequality(this.actor, 0))",
        "{",
        "    Foo(obj4);",
        "}",
        "return;",
    ]
