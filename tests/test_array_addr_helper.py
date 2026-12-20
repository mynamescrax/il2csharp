"""Bounds-checked element-address helpers are named and trimmed.

Ground truth: 0x1803ed830 (stride 0x178 via imul) and 0x1803ed860
(stride 0x60 via lea/shl) compute RCX+0x20+index*stride with an
unsigned OOB guard -- the Il2CppArray SZARRAY layout. Today they spray
four stale args; naming routes through `il2cpp_array_addr` with arity 2
(array, index). The stride rides in rt_array_addr for the indexed
render follow-up.
"""
from il2cpp import Lifter
from test_runtime_helpers import HELPER, sample

BODY_A = bytes.fromhex(
    '4883ec283b511873134869c2780100004883c0204803c14883c428c3e84f7e0400cc')
BODY_B = bytes.fromhex(
    '4883ec283b51187314488d045248c1e0054883c0204803c14883c428c3e81e7e0400cc')


def lifter_for(body, cands=None):
    il = sample(b'\xc3', helper=body)
    il.addr_candidates = cands or {}
    il.function_extent = lambda va: (va, va + len(body))
    return Lifter(il), HELPER


def test_imul_variant_proves_stride():
    lift, target = lifter_for(BODY_A)
    assert lift._is_array_addr_helper(target) == 0x178


def test_lea_variant_proves_stride():
    lift, target = lifter_for(BODY_B)
    assert lift._is_array_addr_helper(target) == 0x60


def test_rejects_mutated_skeleton():
    bad = bytearray(BODY_A)
    bad[5] ^= 0xFF                      # the [rcx+0x18] length guard
    lift, target = lifter_for(bytes(bad))
    assert lift._is_array_addr_helper(target) is None
    bad2 = bytearray(BODY_B)
    bad2[14] ^= 0xFF                    # the shl stride multiply
    lift2, target2 = lifter_for(bytes(bad2))
    assert lift2._is_array_addr_helper(target2) is None


def test_rejects_misdirected_guard():
    bad = bytearray(BODY_A)
    bad[8] = 0x00                       # jae no longer lands on the call
    lift, target = lifter_for(bytes(bad))
    assert lift._is_array_addr_helper(target) is None


def test_rejects_registered_targets():
    lift, target = lifter_for(BODY_A, cands={HELPER: [('method', 0)]})
    assert lift._is_array_addr_helper(target) is None


def test_lazy_name_memoizes():
    lift, target = lifter_for(BODY_A)
    assert lift._call_name(target) == 'il2cpp_array_addr'
    assert lift.rt_names[target] == 'il2cpp_array_addr'
    assert lift._call_name(target) == 'il2cpp_array_addr'


def test_lazy_name_declines_mutated_body():
    bad = bytearray(BODY_A)
    bad[5] ^= 0xFF
    lift, target = lifter_for(bytes(bad))
    assert lift._call_name(target) == 'sub_2000'
    assert target not in lift.rt_names


def test_lazy_name_caches_stride_not_true():
    lift, target = lifter_for(BODY_A)
    assert lift._call_name(target) == 'il2cpp_array_addr'
    assert lift.rt_array_addr[target] == 0x178
    lift2, target2 = lifter_for(BODY_B)
    assert lift2._call_name(target2) == 'il2cpp_array_addr'
    assert lift2.rt_array_addr[target2] == 0x60
