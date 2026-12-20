"""Regression tests for fix 90: EH helper naming is per-method evidence.

`_seh_helpers` used to write `raise_va` / `rethrow_va` onto the shared lifter
with no guard of any kind, so the values survived into every later method: a
body's rendering depended on what had been lifted before it.

A census of 4,526 pad-bearing methods showed the helper VA is not a program
constant (99 distinct rethrow targets, 9 raise targets, two taught as both),
and that 51 of the rethrow targets were ordinary registered methods --
AsyncTaskMethodBuilder.SetException, Debug.LogException, Marshal.FreeHGlobal,
even DateTime.AddYears -- so any caller of one of those printed `throw;` in
place of the call.

Fix 90 clears both fields for every method and requires a candidate to be
unregistered native code.
"""
import types

from il2cpp import Decompiler


def _dec(addr_to_method=None, addr_candidates=None, exports=None):
    """A Decompiler over a stub lifter; __init__ only stores what it is given."""
    il = types.SimpleNamespace(
        addr_to_method=addr_to_method or {},
        addr_candidates=addr_candidates or {},
        bin=types.SimpleNamespace(exports=exports or {}),
    )
    return Decompiler(types.SimpleNamespace(il=il))


def test_registered_managed_methods_are_rejected():
    dec = _dec(addr_to_method={0x180435740: ("method", 7)})
    assert dec._eh_helper_ok(0x180435740) is False


def test_generic_and_thunk_owners_are_rejected():
    dec = _dec(addr_to_method={0x1000: ("generic", 3), 0x2000: ("thunk", ("m", 1))})
    assert dec._eh_helper_ok(0x1000) is False
    assert dec._eh_helper_ok(0x2000) is False


def test_candidate_owners_are_rejected_without_a_primary_owner():
    # addr_to_method keeps only the first owner of a VA; addr_candidates keeps
    # every one, so a shared address is still a managed method
    dec = _dec(addr_candidates={0x3000: [("method", 9), ("method", 10)]})
    assert dec._eh_helper_ok(0x3000) is False


def test_exports_are_rejected():
    dec = _dec(exports={0x4000: "il2cpp_init"})
    assert dec._eh_helper_ok(0x4000) is False


def test_unregistered_native_code_is_accepted():
    dec = _dec(addr_to_method={0x1000: ("method", 7)})
    assert dec._eh_helper_ok(0x180435670) is True


def test_missing_targets_are_rejected():
    dec = _dec()
    assert dec._eh_helper_ok(0) is False
    assert dec._eh_helper_ok(None) is False
