"""Import namespaces referenced by emitted types and attributes. Keep ambiguous names qualified."""
from types import SimpleNamespace as NS

from il2cpp.csharp import UsingTracker, collision_heads, strip_namespaces
from il2cpp.runtime.registration import _RegistrationMixin
from emitter_case import make_emitter, td_base


def test_prim_pointer_spellings_are_qualified():
    assert _RegistrationMixin.PRIM[0x18] == "System.IntPtr"
    assert _RegistrationMixin.PRIM[0x19] == "System.UIntPtr"
    assert _RegistrationMixin.PRIM[0x16] == "System.TypedReference"


def test_qualified_intptr_roundtrips_through_usings():
    tr = UsingTracker(None)
    tr.add_text("    private System.IntPtr _freeHead; // 0x18")
    assert tr.render() == ["using System;"]
    assert strip_namespaces(
        ["    private System.IntPtr _freeHead; // 0x18"],
        set(tr.used)) == ["    private IntPtr _freeHead; // 0x18"]


def test_bare_intptr_gains_no_using_without_qualification():
    tr = UsingTracker(None)
    tr.add_text("    private IntPtr _freeHead; // 0x18")
    assert tr.render() == []


def test_self_shadow_prefix_is_not_stripped():
    line = "    public UnityEngine.InputSystem.HID.HID.HIDDeviceDescriptor hid;"
    uses = {"UnityEngine", "UnityEngine.InputSystem",
            "UnityEngine.InputSystem.HID"}
    assert strip_namespaces([line], uses) == [line]


def test_ordinary_prefix_still_strips():
    assert strip_namespaces(["    private System.IntPtr _p;"],
                            {"System"}) == ["    private IntPtr _p;"]


def _emit_type_lines(td, em):
    em.il.field_offsets = [None] * 11
    out = []
    assert em.emit_type(td, out) is True
    return out


def test_serializable_attribute_is_qualified_pre_strip():
    e = make_emitter()
    td = td_base(name="C", flags=0x2000)
    lines = _emit_type_lines(td, e)
    assert any(l.strip() == "[System.Serializable]" for l in lines)


def test_serialize_field_attribute_is_qualified_pre_strip():
    e = make_emitter(fields=[NS(type=3, name="x")])
    e._unity_serialized = lambda *a: True
    td = td_base(name="C", flags=0)
    td.fis = [0]
    lines = _emit_type_lines(td, e)
    assert any("[UnityEngine.SerializeField]" in l for l in lines)


SHORT_TO_NS = {
    "Hashtable": {"System.Collections", "ExitGames.Client.Photon"},
    "Object": {"System", "UnityEngine"},
    "Transform": {"UnityEngine"},
}


def test_duplicate_short_is_ambiguous():
    buf = "private System.Collections.Hashtable t;"
    uses = {"System.Collections", "ExitGames.Client.Photon"}
    assert collision_heads(buf, "Game", uses, SHORT_TO_NS) == {"Hashtable"}


def test_unique_short_is_clean():
    buf = "private UnityEngine.Transform t;"
    uses = {"UnityEngine"}
    assert collision_heads(buf, "Game", uses, SHORT_TO_NS) == set()


def test_namespace_final_collides():
    buf = "public UnityEngine.InputSystem.HID.HID.HIDDeviceDescriptor h;"
    uses = {"UnityEngine.InputSystem.HID"}
    assert collision_heads(buf, "Game", uses, {}) == {"HID"}


def test_strip_keeps_ambiguous_full_chain():
    line = "    private System.Collections.Hashtable t;"
    uses = {"System.Collections", "ExitGames.Client.Photon"}
    assert strip_namespaces([line], uses, "Game", {"Hashtable"}) == [line]


def test_strip_still_shortens_clean_names():
    assert strip_namespaces(["    private System.IntPtr _p;"],
                            {"System"}, "Game", set()) == \
        ["    private IntPtr _p;"]
