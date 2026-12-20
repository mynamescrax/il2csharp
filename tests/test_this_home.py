from iced_x86 import Decoder
from types import SimpleNamespace as NS
import pytest

from il2cpp.this_home import _reloads


def cleanup_reload(*, before='', at_pad='', load='488b7c2430', save='48894c2408',
                   unwind='190a02000a320670'):
    # One normal edge carries RDI=this. An independent in-frame continuation
    # must recover it from entry+8 (the pad's RSP is entry-0x28).
    va = 0x2000
    pro = bytes.fromhex(save + ' 57 4883ec20 488bf9 ' + before)
    pad = bytes.fromhex(at_pad + load)
    start = va + len(pro) + 2
    data = pro + bytes([0xeb,len(pad)]) + pad + bytes.fromhex('488bcf 4883c420 5f c3')
    insns = list(Decoder(64, data, ip=va))
    return _reloads(insns, [start], bytes.fromhex(unwind)), start + len(bytes.fromhex(at_pad))


def test_pad_recovers_receiver_from_fixed_frame_not_register_seed():
    sites, load = cleanup_reload(at_pad='31ff')  # actual RDI is not this on pad entry
    assert sites == {load:True}


@pytest.mark.parametrize('changes', [dict(save='4889542408'), dict(load='8b7c2430'),
                                     dict(load='488b7c2438'), dict(unwind='190a02000a220670'),
                                     dict(at_pad='c644243401'), dict(before='488d4c2430'),
                                     dict(before='488bc4'), dict(before='4883ec08')])
def test_unproved_or_overlapping_home_declines(changes):
    sites, _ = cleanup_reload(**changes)
    assert not sites


def large_frame(*, after='', xmmoff='d8', scaled_alloc='16', scaled_save='09'):
    # Entry RSP in RAX, a single nonvolatile push and a 176-byte frame.
    # [rax-0x28] is [framed rsp+0x90]; [framed rsp+0xc0] is entry+8.
    pro = bytes.fromhex('488bc4 48894808 56 4881ecb0000000 0f2970' + xmmoff)
    assert len(pro) == 19
    normal = bytes.fromhex(after + ' 488bf1 eb08')
    pad = bytes.fromhex('488bb424c0000000')
    tail = bytes.fromhex('488bce 4881c4b0000000 5e c3')
    va = 0x4000
    start = va + len(pro) + len(normal)
    unwind = bytes.fromhex('19130500 1368' + scaled_save + '00 0f01' + scaled_alloc + '00 0860')
    return _reloads(list(Decoder(64, pro + normal + pad + tail, ip=va)), [start], unwind), start


def test_entry_rsp_alias_large_frame_and_xmm_save_match_unwind():
    sites, pad = large_frame()
    assert sites == {pad:True}


@pytest.mark.parametrize('changes', [dict(xmmoff='c8'), dict(xmmoff='d8', scaled_alloc='15'),
                                     dict(xmmoff='d8', scaled_save='08'),
                                     dict(xmmoff='d8', after='48895008'),  # alias clobbers home
                                     dict(xmmoff='d8', after='488bc8')])    # entry RSP escapes
def test_unverified_large_frame_declines(changes):
    sites, _ = large_frame(**changes)
    assert not sites


@pytest.mark.parametrize('change', ['', 'read', 'alias', 'overlap', 'wrong base', 'escape', 'stack arg',
                                    'unverified trap', 'read through index'])
def test_unread_finally_context_may_hold_an_address_of_the_saved_receiver(change):
    start = 0x7000
    prologue = '48894c2408 4883ec48'
    pointer = '488d442450 4889442430'
    if change == 'overlap':
        pointer = '488d442450 4889442450'
    if change == 'wrong base':
        pointer = '488d442450 48894330'
    extra = {'read': '488b742430', 'alias': '488d742431', 'escape': '488bf0'}.get(change, '')
    code = bytes.fromhex(prologue + pointer + extra + '4533c0 488b4c2450 e8ff6f0000 eb05')
    pad = start + len(code)
    after = {'unverified trap': 'e800600000 cc', 'read through index': '488b440420'}.get(change, '')
    seq = list(Decoder(64, code + bytes.fromhex('488b4c2450 ' + after + ' 4883c448 c3'), ip=start))
    target = next(i.near_branch_target for i in seq if i.is_call_near)
    method = NS(addr=target, param_count=5 if change == 'stack arg' else 1)
    il = NS(addr_candidates={target: [('method', 0)]}, meta=NS(methods=[method]))
    sites = _reloads(seq, [pad], bytes.fromhex('19090100 0982'), il=il)
    assert (pad in sites) == (not change), sites


@pytest.mark.parametrize('change', ['', 'different target', 'duplicate', 'missing', 'side entry'])
def test_generic_stack_borrow_requires_the_same_registered_method(change):
    from il2cpp.this_home import _bounded_borrows
    data = bytes.fromhex('4c8b0d00010000 488d4c2430 e850000000')
    seq = list(Decoder(64, data, ip=0x1000))
    target = seq[-1].near_branch_target
    method = NS(is_static=True, param_count=3, generic_container=0)
    meta = NS(methods=[method], method_params=lambda _: [NS(type=0)]*3)
    addr = target + (change == 'different target')
    rows = [] if change == 'missing' else [(0, 0, 0, 0)]
    if change == 'duplicate':
        rows.append((0, 1, 0, 0))
    il = NS(meta=meta, addr_candidates={}, types=[(2, 17 << 16)], method_specs=[(0, -1, 0)],
            generic_method_table_list=rows, generic_method_pointers_count=2, generic_method_pointers=0x2000,
            bin=NS(qword=lambda a:addr, is_exec_va=lambda p:p==target),
            _method_spec_type_args=lambda _:None, _return_abi_is_known=lambda _:True,
            returns_sret=lambda _:False, _sf_field_size=lambda *args:24, _type_enum=lambda _:17,
            decode_slot=lambda _:dict(kind=6,idx=0), candidate_return_type=lambda _: (0, 1<<16))
    pads = [seq[1].ip] if change=='side entry' else []
    assert _bounded_borrows(il, seq, pads) == ({} if change else {seq[1].ip:24})
