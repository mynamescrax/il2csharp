"""Fix 113: legal type declarations.

Interfaces were misread as classes whenever the abstract bit was set
(which ECMA mandates for interfaces); abstract+sealed utility classes
render `static`; user delegates render `delegate` via Invoke; interface
members lose access/instance modifiers (DIM bodies kept).
"""

from types import SimpleNamespace as NS

from il2cpp.emitter import Emitter

I_VOID, I_BOOL, I_STR, I_INT = range(4)
T_VOID = (0, 0x01 << 16)
T_BOOL = (0, 0x02 << 16)
T_STR = (5, 0x0E << 16)
T_INT = (0, 0x08 << 16)
TYPES = [T_VOID, T_BOOL, T_STR, T_INT]
SPELL = {T_VOID: "void", T_BOOL: "bool", T_STR: "string", T_INT: "int"}


def P(ti, name="p"):
    return NS(type=ti, name=name)


def make_emitter(methods=(), fields=(), typedefs=(), ifaces=()):
    e = Emitter.__new__(Emitter)
    il = NS(addr_candidates={}, types=TYPES,
            type_name=lambda t: SPELL.get(
                (t[0], t[1]) if isinstance(t, tuple) else t, "object"),
            base_chain_tds=lambda td: (td,))
    meta = NS(methods=list(methods), fields=list(fields),
              typedefs=list(typedefs), interfaces=list(ifaces),
              generic_containers=[], generic_parameters=[],
              param_default_values={},
              getstr=lambda i: "P",
              method_params=lambda m: getattr(m, "ps", []),
              type_methods=lambda td: getattr(td, "mis", []),
              type_fields=lambda td: getattr(td, "fis", []))
    e.il = il
    e.meta = meta
    il.meta = meta
    return e


def td_base(index=10, name="Foo", flags=0, parent=-1, ifaces=(),
            methods=(), fields=(), generic_container=-1):
    return NS(index=index, name=name, namespace="", flags=flags,
              parent=parent, declaring=-1, is_enum=False,
              is_valuetype=False, generic_container=generic_container,
              field_start=0, field_count=0, method_start=0,
              method_count=len(methods), property_count=0, event_count=0,
              nested_count=0, interfaces_count=len(ifaces),
              interfaces_start=0, mis=list(methods), fis=list(fields))


def test_interface_flag_with_abstract():
    e = make_emitter()
    td = td_base(name="IFoo", flags=0x20 | 0x80)
    assert e.type_decl_line(td) == ["internal partial interface IFoo"]


def test_nested_base_same_name_survives_using_shortening():
    from il2cpp.csharp import strip_namespaces
    parent, inner = td_base(index=0, name='Traits'), td_base(index=1, name='Traits', parent=0)
    inner.declaring = 2
    e = make_emitter(typedefs=[parent, inner])
    e.il.td_of_ty = lambda t: 0
    e.il.type_name = lambda t: 'Demo.Traits'
    result = strip_namespaces(e.type_decl_line(inner), {'Demo'}, 'Demo')
    assert result == ['internal partial class Traits : global::Demo.Traits']


def test_static_class():
    e = make_emitter()
    td = td_base(name="Math", flags=0x80 | 0x100)
    assert e.type_decl_line(td) == ["internal static partial class Math"]
    td = td_base(name="C", flags=0x80)
    assert e.type_decl_line(td) == ["internal abstract partial class C"]
    td = td_base(name="D", flags=0x100)
    assert e.type_decl_line(td) == ["internal sealed partial class D"]
    td = td_base(name="E", flags=0)
    assert e.type_decl_line(td) == ["internal partial class E"]


def test_delegate_emit():
    inv = NS(name="Invoke", is_static=False, return_type=I_BOOL,
             declaring=30, generic_container=-1, parameter_start=0,
             ps=[P(I_STR, "s")])
    td = td_base(index=30, name="Action_1", flags=0x100, parent=-1,
                 methods=[inv])
    td.mis = [7]
    e = make_emitter(methods=[None] * 7 + [inv], typedefs=[None] * 32)
    e.meta.typedefs[30] = td
    e.il.base_chain_tds = lambda td: (30, 31)
    e.meta.typedefs[31] = NS(name="MulticastDelegate")
    assert e._is_delegate_td(td) is True
    out = []
    assert e.emit_delegate(td, out, "    ") is True
    assert out[1] == "    internal delegate bool Action_1(string s);"


def test_delegate_fallback_and_bases():
    e = make_emitter()
    td = td_base(index=30, name="Weird")
    assert e._is_delegate_td(td) is False
    sysdel = NS(index=40, name="MulticastDelegate", namespace="System")
    assert e._is_delegate_td(sysdel) is False


def test_interface_method_sig():
    e = make_emitter()
    td = td_base(name="IFoo", flags=0x20 | 0x80)
    m = NS(name="Bar", is_static=False, return_type=I_BOOL,
           flags=0x400 | 0x10, declaring=10, generic_container=-1,
           parameter_start=0, ps=[P(I_INT, "x")])
    assert e.method_sig(m, td) == "bool Bar(int x)"
    m2 = NS(name="Baz", is_static=True, return_type=I_BOOL,
            flags=0x10, declaring=10, generic_container=-1,
            parameter_start=0, ps=[])
    assert e.method_sig(m2, td) == "static bool Baz()"


def test_property_staticness():
    e = make_emitter()
    e._lift_body = lambda *a: None
    get_s = NS(name="get_P", is_static=True, return_type=I_INT)
    get_i = NS(name="get_Q", is_static=False, return_type=I_INT)
    td = td_base(name="C", flags=0)
    out = []
    e.emit_property(td, out, "    ",
                    ("P", 0, 1, 0, 0), None)
    # no accessors resolvable: instance rendering, no static
    assert out[0].strip().startswith("public object ")
    assert "static" not in out[0]
    e2 = make_emitter()
    e2._lift_body = lambda *a: None
    e2.meta.methods = [get_s]
    td2 = td_base(name="D", flags=0)
    out2 = []
    e2.emit_property(td2, out2, "    ", ("P", 0, -1, 0, 0), None)
    assert "static" in out2[0] and "get;" in out2[0]


def test_generic_variance_and_where_constraints():
    e = make_emitter()
    # Types: 0=object, 1=ValueType, 2=BaseClass, 3=IFlag, 4=IEquatable_1<T>
    e.meta.typedefs = [
        td_base(index=0, name="Object", flags=1),
        td_base(index=1, name="ValueType", flags=1),
        td_base(index=2, name="Record", flags=1),
        td_base(index=3, name="IFlag", flags=0x21),
        td_base(index=4, name="IEquatable`1", flags=0x21),
    ]
    names = {0: "object", 1: "System.ValueType", 2: "Demo.Record", 3: "Demo.IFlag", 4: "System.IEquatable_1<T>"}
    e.il.types = [(0, 0x1c << 16), (1, 0x12 << 16), (2, 0x12 << 16), (3, 0x12 << 16), (4, 0x15 << 16)]
    e.il.type_name = lambda t: names.get(t[0], "T") if t else "object"
    e.il._type_enum = lambda t: (t[1] >> 16) & 0xFF
    e.il.td_of_ty = lambda t: t[0] if t and ((t[1] >> 16) & 0xFF) in (0x12, 0x15) else None
    e.meta.generic_parameter_constraints = [3, 2, 1, 4, 0]
    # Interface: <out T, in U> where T : class where U : Demo.Record, Demo.IFlag, new()
    # Notice constraint order in metadata puts interface (3) before base class (2): emitter must order base first.
    e.meta.generic_containers = [(10, 2, 0, 0), (11, 1, 0, 2), (12, 1, 1, 3)]
    e.meta.generic_parameters = [
        (0, "T", 4, 1, 0, 1 | 4),       # out T : class (System.Object constraint skipped)
        (0, "U", 0, 2, 1, 2 | 4 | 16),  # in U : Record, IFlag, new() (class omitted with base class)
        (1, "T", 2, 2, 0, 8 | 16),      # struct + new() -> struct, IEquatable_1<T> (ValueType & new() omitted)
        (2, "V", 0, 1, 0, 16),          # method param: where V : IFlag, new()
    ]
    iface = td_base(index=10, name="IPipe`2", flags=0x21, generic_container=0)
    assert e.type_decl_line(iface) == [
        "public partial interface IPipe_2<out T, in U> where T : class where U : Demo.Record, Demo.IFlag, new()"
    ]
    # Class must ignore variance bits even if present.
    cls = td_base(index=10, name="Pipe`2", flags=1, generic_container=0)
    assert e.type_decl_line(cls) == [
        "public partial class Pipe_2<T, U> where T : class where U : Demo.Record, Demo.IFlag, new()"
    ]
    # Struct constraint omits System.ValueType and redundant new().
    st = td_base(index=11, name="Box`1", flags=1, generic_container=1)
    st.is_valuetype = True
    assert e.type_decl_line(st) == [
        "public partial struct Box_1<T> where T : struct, System.IEquatable_1<T>"
    ]
    # Delegate preserves variance and where clauses.
    inv = NS(name="Invoke", is_static=False, return_type=0, flags=0x46, declaring=10,
             generic_container=-1, parameter_start=0, ps=[P(0, "x")])
    e._delegate_invoke = lambda td: inv
    out = []
    assert e.emit_delegate(cls, out, "    ") is True
    assert out[1] == "    public delegate object Pipe_2<out T, in U>(object x) where T : class where U : Demo.Record, Demo.IFlag, new();"
    # Generic method emits where on virtual/normal, omits on override and explicit impl.
    m_virt = NS(name="Wrap", is_static=False, return_type=0, flags=0x146, declaring=10,
                generic_container=2, parameter_start=0, ps=[])
    m_over = NS(name="Wrap", is_static=False, return_type=0, flags=0x46, declaring=10,
                generic_container=2, parameter_start=0, ps=[])
    m_expl = NS(name="IFoo.Wrap", is_static=False, return_type=0, flags=0x161, declaring=10,
                generic_container=2, parameter_start=0, ps=[])
    assert e.method_sig(m_virt, cls) == "public virtual object Wrap<V>() where V : Demo.IFlag, new()"
    assert e.method_sig(m_over, cls) == "public override object Wrap<V>()"
    assert e.method_sig(m_expl, cls) == "object IFoo.Wrap<V>()"
