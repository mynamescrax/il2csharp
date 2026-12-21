"""Exception helpers require consistent evidence across methods.

Exclude managed methods, exports, named runtime operations, and returning routines.
"""
import types

from il2cpp import Decompiler

# sub rsp,28h; add rsp,28h; ret; int3 padding -- ordinary code, it returns
RETURNING_CODE = b"\x48\x83\xec\x28\x48\x83\xc4\x28\xc3" + b"\xcc" * 8
# sub rsp,28h; call rel32; int3 padding -- the shape of a noreturn throw stub
NORETURN_CODE = b"\x48\x83\xec\x28\xe8\x00\x00\x00\x00" + b"\xcc" * 8


def _dec(code=None, exec_ok=True, reads=None, exports=None, **lifter):
    """A Decompiler over a stub lifter, optionally backed by crafted bytes."""
    def read(va, n):
        if reads is not None:
            reads.append(va)
        return (code or b"")[:n]

    il = types.SimpleNamespace(
        addr_to_method={},
        addr_candidates={},
        bin=types.SimpleNamespace(
            exports=exports or {},
            is_exec_va=lambda va: exec_ok,
            read=read,
        ),
    )
    return Decompiler(types.SimpleNamespace(il=il, **lifter))


def test_named_runtime_plumbing_is_rejected():
    dec = _dec(rt_names={0x180435660: "il2cpp_object_new"})
    assert dec._eh_helper_ok(0x180435660) is False


def test_discovered_runtime_helper_slots_are_rejected():
    dec = _dec(
        rt_init_meta=0x180435400,
        rt_alloc=0x180435660,
        rt_value_box=0x180434650,
        rt_sqrt=0x1804CE6D8,
        rt_arrnew={0x1804346F0},
        rt_wbarrier={0x180434670, 0x180435700},
    )
    for va in (0x180435400, 0x180435660, 0x180434650, 0x1804CE6D8,
               0x1804346F0, 0x180434670, 0x180435700):
        assert dec._eh_helper_ok(va) is False, hex(va)


def test_thunk_resolved_plumbing_is_rejected():
    # the census called 0x180435420 "clean" because the name map holds only
    # the inner address it jumps to, so membership must be tested after
    # resolving the chain
    dec = _dec(
        rt_names={0x180490FB0: "il2cpp_codegen_initialize_runtime_metadata"},
        _thunk_final=lambda va: 0x180490FB0 if va == 0x180435420 else va,
    )
    assert dec._eh_helper_ok(0x180435420) is False


def test_resolving_through_a_thunk_is_not_itself_disqualifying():
    # _thunk_final also walks `sub rsp,N; call T` noreturn forwarders, and
    # genuine throw helpers are shaped exactly like that, so the mere fact
    # that a candidate resolves somewhere must not reject it
    dec = _dec(
        code=NORETURN_CODE,
        rt_names={0x180490FB0: "il2cpp_codegen_initialize_runtime_metadata"},
        _thunk_final=lambda va: 0x18044FD00,
    )
    assert dec._eh_helper_ok(0x180435740) is True


def test_returning_routine_is_rejected():
    dec = _dec(code=RETURNING_CODE)
    assert dec._eh_helper_returns(0x180002650) is True
    assert dec._eh_helper_ok(0x180002650) is False


def test_noreturn_stub_is_accepted():
    dec = _dec(code=NORETURN_CODE)
    assert dec._eh_helper_returns(0x180435740) is False
    assert dec._eh_helper_ok(0x180435740) is True


def test_returns_probe_is_memoised():
    # the pre-pass asks about the same handful of targets thousands of
    # times, so each VA must be decoded once
    reads = []
    dec = _dec(code=RETURNING_CODE, reads=reads)
    assert dec._eh_helper_returns(0x180002650) is True
    assert dec._eh_helper_returns(0x180002650) is True
    assert reads == [0x180002650]


def test_unreadable_target_keeps_the_previous_behaviour():
    # only positive evidence of a `ret` rejects a candidate
    dec = _dec(code=b"", exec_ok=False)
    assert dec._eh_helper_returns(0x180435740) is False
    assert dec._eh_helper_ok(0x180435740) is True


def test_a_prebuilt_set_is_never_rebuilt():
    # An empty set of verified helpers is a completed scan.
    dec = _dec()
    dec.L.eh_helper_set = {}
    dec._ensure_eh_helper_set()
    assert dec.L.eh_helper_set == {}


def test_missing_metadata_publishes_an_empty_set():
    dec = _dec()
    dec._ensure_eh_helper_set()
    assert dec.L.eh_helper_set == {}


def test_acceptance_rule_stays_decisive():
    # Conflicting roles change whether the emitter produces a raise or a rethrow.
    assert Decompiler._EH_HELPER_MIN_WITNESSES >= 25
    assert Decompiler._EH_HELPER_MIN_DOMINANCE >= 4


def _candidate_dec(addr_to_method=None, addr_candidates=None, exports=None):
    """A Decompiler over a stub lifter; __init__ only stores what it is given."""
    il = types.SimpleNamespace(
        addr_to_method=addr_to_method or {},
        addr_candidates=addr_candidates or {},
        bin=types.SimpleNamespace(exports=exports or {}),
    )
    return Decompiler(types.SimpleNamespace(il=il))


def test_registered_managed_methods_are_rejected():
    dec = _candidate_dec(addr_to_method={0x180435740: ("method", 7)})
    assert dec._eh_helper_ok(0x180435740) is False


def test_generic_and_thunk_owners_are_rejected():
    dec = _candidate_dec(addr_to_method={0x1000: ("generic", 3), 0x2000: ("thunk", ("m", 1))})
    assert dec._eh_helper_ok(0x1000) is False
    assert dec._eh_helper_ok(0x2000) is False


def test_candidate_owners_are_rejected_without_a_primary_owner():
    # addr_to_method keeps only the first owner of a VA; addr_candidates keeps
    # every one, so a shared address is still a managed method
    dec = _candidate_dec(addr_candidates={0x3000: [("method", 9), ("method", 10)]})
    assert dec._eh_helper_ok(0x3000) is False


def test_exports_are_rejected():
    dec = _candidate_dec(exports={0x4000: "il2cpp_init"})
    assert dec._eh_helper_ok(0x4000) is False


def test_unregistered_native_code_is_accepted():
    dec = _candidate_dec(addr_to_method={0x1000: ("method", 7)})
    assert dec._eh_helper_ok(0x180435670) is True


def test_missing_targets_are_rejected():
    dec = _candidate_dec()
    assert dec._eh_helper_ok(0) is False
    assert dec._eh_helper_ok(None) is False
