"""Prove SZArray allocation origins and element addresses."""
import re
from bisect import bisect_right
from struct import pack

from il2cpp.binary import PE
from il2cpp.common import reachable as _reachable
from il2cpp.prelude import HAVE_ICED
from il2cpp.runtime.meta import IMM_OPS
from il2cpp.text import reg_name, sdisp
from il2cpp.x64 import flags_dead

if HAVE_ICED:
    from iced_x86 import (FlowControl as F, InstructionInfoFactory, Mnemonic as M,
                          OpAccess, OpKind as K, Register as R, RegisterExt)
    from iced_x86 import MemorySizeExt
    from il2cpp.dec.ifaceprune import _dead_at, _gpr_writes
    _INFO = InstructionInfoFactory()
    _WRITES = {OpAccess.WRITE, OpAccess.COND_WRITE, OpAccess.READ_WRITE, OpAccess.READ_COND_WRITE}
    _SAVED = {R.RBX, R.RBP, R.RSI, R.RDI, R.R12, R.R13, R.R14, R.R15}
    _FLOAT_READS = {M.MOVSS, M.MOVSD, M.ADDSS, M.ADDSD, M.SUBSS, M.SUBSD,
                    M.MULSS, M.MULSD, M.DIVSS, M.DIVSD}


def _graph(il, seq, *, allow_tail=False, runtime_tails=(), chained=False, switch_slots=None, virtual_edges=None, nested_chains=False):
    """Instruction edges, including both arms of every skipped init guard."""
    lo, hi = seq[0].ip, seq[-1].next_ip
    if il.eh_regions(lo):
        return None
    # eh_regions also returns None for an unrecognized handler. Require an
    # exact runtime-function entry and plain unwind info (no handler/chain).
    image = il.bin.image_base
    n = bisect_right(getattr(il, '_eh4_begins', ()), lo - image) - 1
    if n < 0:
        return None
    start, end, unwind = il._eh4_entries[n]
    header = il.bin.read(image + unwind, 4) or b''
    if (lo != image + start or len(header) != 4 or header[0] != 1 or
            any(a.next_ip > b.ip for a, b in zip(seq, seq[1:]))):
        return None
    parents={pack('<III',start,end,unwind)}
    while chained and image+end<hi and n+1<len(il._eh4_entries):
        n+=1;entry,stop,ui=il._eh4_entries[n];h=il.bin.read(image+ui,4) or b''
        if (entry!=end or stop<=entry or len(h)!=4 or h[0]!=0x21 or
                il.bin.read(image+ui+4+2*((h[2]+1)&~1),12) not in parents):return None
        # A shrink-wrapped save may use another chained RUNTIME_FUNCTION as
        # its primary record. Every admitted record still descends from the
        # same root; an adjacent function alone does not authorize an edge.
        if nested_chains:parents.add(pack('<III',entry,stop,ui))
        end=stop
    tables = {}
    if switch_slots:
        from il2cpp.bounded_switch import bounded_switch
        ips = {i.ip for i in seq}
        for j,i in enumerate(seq):
            if i.flow_control != F.INDIRECT_BRANCH:continue
            t = bounded_switch(il.bin,seq,j,ips)
            if t is None or t[0]!=switch_slots.get(i.ip):return None
            tables[i.ip] = t
    if tables:
        # The table exactly fills the trailer of this runtime function. No
        # adjacent method, undecoded instruction gap, or truncated table.
        a,z=next(iter(tables.values()))[1]
        if (len(tables)!=1 or z!=image+end or (a!=hi and not (a==hi+3 and not a%4 and il.bin.read(hi,3)==b'\x0f\x1f\x00')) or
                any(a.next_ip!=b.ip for a,b in zip(seq,seq[1:]))):return None
    elif hi!=image+end:return None

    pred = {i.ip: [] for i in seq}
    succ = {}
    for i in seq:
        if i.is_invalid or i.ip != lo and i.ip in il.addr_candidates:
            return None
        fc = i.flow_control
        if fc == F.NEXT:
            edges = (i.next_ip,)
        elif fc == F.CALL and i.mnemonic == M.CALL and i.op0_kind == K.NEAR_BRANCH64:
            if lo <= i.near_branch_target < image+end or not il.bin.is_exec_va(i.near_branch_target):
                return None
            edges = (i.next_ip,)
        elif fc in (F.CONDITIONAL_BRANCH, F.UNCONDITIONAL_BRANCH) and i.op0_kind == K.NEAR_BRANCH64:
            edges = ((i.near_branch_target, i.next_ip) if fc == F.CONDITIONAL_BRANCH else (i.near_branch_target,))
            if (allow_tail and fc==F.UNCONDITIONAL_BRANCH and not lo<=i.near_branch_target<image+end and
                    (i.near_branch_target in il.addr_candidates or i.near_branch_target in runtime_tails) and il.bin.is_exec_va(i.near_branch_target)):
                edges=()  # known tail exit: it cannot feed a later lookup
        elif virtual_edges is not None and fc==F.INDIRECT_CALL and i.mnemonic==M.CALL and i.op0_kind==K.MEMORY:
            edges=(i.next_ip,)  # provisional until every indirect transfer has been justified
        elif i.ip in tables:
            edges = set(tables[i.ip][0])
        elif i.mnemonic in (M.RET, M.INT3, M.UD2):
            edges = ()
        else:
            return None  # an indirect transfer could enter with unknown registers
        for dest in edges:
            if dest not in pred:
                return None
            pred[dest].append(i.ip)
        succ[i.ip] = edges
    if len(_reachable(succ, [lo])) != len(seq):
        return None  # disconnected roots are not ordinary entry paths
    for targets,span,window in tables.values():
        if any(pred[b.ip]!=[a.ip] for a,b in zip(window,window[1:])):return None
        if span[0]<hi and lo<span[1]:return None
    if virtual_edges is not None:
        by={i.ip:i for i in seq}
        if any(not virtual_edges(i,by,pred,(lo,image+end)) for i in seq if i.flow_control==F.INDIRECT_CALL):return None
    return pred, succ


def _definitions(insns, pred, entry, site, register, *, other_entries=()):
    """All reaching definitions, looking through full-width GPR copies only.

    A cycle isn't a definition: keep visiting its other incoming edges.
    Reaching the method entry without a definition invalidates the proof.
    """
    work, seen, defs = [(site, register)], set(), set()
    while work:
        ip, reg = work.pop()
        if (ip, reg) in seen:
            continue
        if ip == entry or ip in other_entries or reg == R.RSP:
            return set()
        seen.add((ip, reg))
        for p in pred[ip]:
            i = insns[p]
            if i.mnemonic == M.CALL and reg not in _SAVED:
                defs.add((p, reg))
            elif (i.mnemonic == M.MOV and i.op0_kind == i.op1_kind == K.REGISTER and
                  i.op0_register == reg and RegisterExt.is_gpr64(i.op1_register)):
                work.append((p, i.op1_register))
            elif any(u.access in _WRITES and RegisterExt.full_register(u.register) == reg
                     for u in _INFO.info(i).used_registers()):
                defs.add((p, reg))
            else:
                work.append((p, reg))
    return defs


def _concrete(il, key):
    """A closed signature key may still name a bare generic TypeDef or a
    byref. Neither describes an allocatable element of a managed vector."""
    if not key or key[-1] != 0:
        return False
    te = key[0]
    if te in (0x1d, 0x14):
        return (te != 0x14 or key[2] > 0) and _concrete(il, key[1])
    if te == 0x0f:
        return key[1] == (1, 0) or _concrete(il, key[1])
    if te in (0x11, 0x12, 0x15):
        base = key[1] if te == 0x15 else key
        if base[0] not in (0x11, 0x12) or base[-1] or not 0 <= base[1] < len(il.meta.typedefs):
            return False
        td = il.meta.typedefs[base[1]]
        if bool(td.is_valuetype) != (base[0] == 0x11):
            return False
        if te != 0x15:
            return td.generic_container == -1
        if not 0 <= td.generic_container < len(il.meta.generic_containers):
            return False
        owner, argc, method, _ = il.meta.generic_containers[td.generic_container]
        return (owner == base[1] and not method and argc == len(key[2]) > 0 and
                all(_concrete(il, arg) for arg in key[2]))
    return 2 <= te <= 0x0e or te in (0x18, 0x19, 0x1c)


def array_origin(lift, blocks, bid, base, *, through=None):
    """Return the concrete type tuple of the one allocation held at the CMP."""
    il = lift.il
    if (not HAVE_ICED or base not in _SAVED or not 0 <= bid < len(blocks) or
            not isinstance(getattr(il, 'bin', None), PE) or not il.bin.is64 or
            not getattr(lift, 'rt_arrnew', None) or getattr(lift, '_ref_array_pads', ())):
        return None
    check = blocks[bid].insns
    if (len(check) < 2 or check[-2].mnemonic != M.CMP or check[-2].memory_base != base or
            check[-2].next_ip != check[-1].ip or check[-1].mnemonic != M.JAE):
        return None
    seq = [i for b in blocks for i in b.insns]
    method = getattr(lift, '_current_method', None)
    if len(seq) > 4096 or not method or method.addr != seq[0].ip:
        return None
    graph = _graph(il, seq)
    if not graph:
        return None
    pred, succ = graph
    insns = {i.ip: i for i in seq}
    if through is not None:
        # No raw entry after the length compare may skip the check, the
        # index calculation, or either part of the sret setup.
        p=check[-2]
        while p.ip<through:
            q=insns.get(p.next_ip)
            if q is None or pred[q.ip]!=[p.ip]:return None
            p=q
        if p.ip!=through:return None
    defs = _definitions(insns, pred, method.addr, check[-2].ip, base)
    if len(defs) != 1:
        return None
    ip, reg = defs.pop()
    call = insns[ip]
    if (reg != R.RAX or call.mnemonic != M.CALL or call.near_branch_target not in lift.rt_arrnew or
            call.near_branch_target in il.addr_candidates or ip in _reachable(succ, succ[ip])):
        return None  # two executions of one allocation site are distinct objects, too

    result = None
    for p, reg in _definitions(insns, pred, method.addr, ip, R.RCX):
        load = insns[p]
        if (load.mnemonic != M.MOV or load.op0_kind != K.REGISTER or load.op0_register != reg or
                load.op1_kind != K.MEMORY or load.memory_base != R.RIP or load.has_segment_prefix):
            return None
        slot = il.decode_slot(load.ip_rel_memory_address) or {}
        ty, idx = slot.get('type'), slot.get('idx', -1)
        if (slot.get('kind') != 1 or not 0 <= idx < len(il.types) or not ty or ty != il.types[idx] or
                il._type_enum(ty) != 0x1d or not _concrete(il, il._closed_type_key(ty)) or
                result is not None and result != ty):
            return None
        result = ty
    return result


def _cursor_loop(blocks, pre, *, allow_jump=False):
    """A single-entry body with one back edge and no internal cycles."""
    header = blocks[pre.succs[0]]
    if (pre is header or header.is_entry or pre.bid not in header.preds or
            len(header.preds) != 2 or header.term[0] != 'jcc'):
        return None
    back = next((p for p in header.preds if p != pre.bid), -1)
    if back < header.bid or header.bid not in blocks[back].succs:
        return None
    if blocks[back].term[0] != 'jcc' and not (allow_jump and blocks[back].term[0] == 'jmp'):
        return None
    members, work = {header.bid}, [back]
    while work:
        bid = work.pop()
        if bid in members:
            continue
        if (bid <= header.bid or bid > back or bid == pre.bid or not blocks[bid].preds or
                any(p >= bid for p in blocks[bid].preds) or
                blocks[bid].term[0] not in ('fall', 'jmp', 'jcc')):
            return None
        members.add(bid)
        work.extend(blocks[bid].preds)
    exits = {s for bid in members for s in blocks[bid].succs} - members
    if not exits:
        return None
    return [i for bid in sorted(members) for i in blocks[bid].insns], blocks[back], exits


def _span_index_extended(lift, pred, index, span):
    """Prove that the full index came from sign extension or the span's nonnegative length."""
    prior = pred.insns[:-3]
    for _ in range(8):
        for ins in reversed(prior):
            if ins.ip in lift.skip_ips and index in _SAVED and span in _SAVED:
                continue
            writes = _gpr_writes(ins)
            if writes is None:
                return False
            if index in writes:
                return (ins.mnemonic == M.MOVSXD and ins.op0_register == index or
                        ins.mnemonic == M.MOV and RegisterExt.is_gpr32(ins.op0_register) and
                        ins.memory_base == span and not ins.memory_index and ins.memory_displacement == 8)
            if span in writes:
                return False
        if pred.is_entry or len(pred.preds) != 1 or not 0 <= pred.preds[0] < pred.bid:
            break
        pred = lift._blocks[pred.preds[0]]
        prior = pred.insns
    return False


def checked_span_read(lift, ins):
    """Read a span element only when its actual address uses the checked index."""
    b = getattr(getattr(lift, 'out', None), 'block', None)
    if (not b or b.is_entry or len(b.preds) != 1 or b.preds[0] < 0 or len(b.insns) < 2 or
            getattr(lift, '_ref_array_pads', None) or
            ins.mnemonic not in (M.MOV, M.MOVZX, M.MOVSX, M.MOVSXD) or ins.op1_kind != K.MEMORY):
        return None
    pointer = b.insns[0]
    if (pointer.mnemonic != M.MOV or pointer.op0_register != ins.memory_base or
            pointer.memory_index or pointer.memory_displacement or not RegisterExt.is_gpr64(pointer.memory_base) or
            not RegisterExt.is_gpr64(pointer.op0_register) or pointer.has_segment_prefix):
        return None
    pred = lift._blocks[b.preds[0]]
    if (not pred.end_state or len(pred.insns) < 2 or pred.term[0] != 'jcc' or pred.term[2] != b.bid or
            pred.term[1] == b.bid or pred.insns[-1].next_ip != pointer.ip):
        return None
    cmp, branch = pred.insns[-2:]
    src = dict.get(pred.end_state, reg_name(pointer.memory_base))
    if (cmp.mnemonic != M.CMP or cmp.memory_base != pointer.memory_base or cmp.memory_index or
            cmp.memory_displacement != 8 or MemorySizeExt.size(cmp.memory_size) != 4 or cmp.has_segment_prefix or
            not src or src._unk or src.kind != 'obj' or not src.text.isidentifier() or not src.ty or
            lift.il._type_enum(src.ty) != 0x15):
        return None
    elem = lift.il.span_element(src.ty)
    if not elem or not 3 <= lift.il._type_enum(elem) <= 11:
        return None
    stride = lift.il._sf_field_size(elem, 0)
    disp = sdisp(ins.memory_displacement)
    if not stride or MemorySizeExt.size(ins.memory_size) != stride or disp % stride:
        return None
    if not ins.memory_index:
        if (pointer.next_ip != ins.ip or branch.mnemonic != M.JBE or cmp.op1_kind not in IMM_OPS or
                not 0 <= cmp.immediate(1) == disp // stride < 0x80000000):
            return None
        index = str(disp // stride)
    else:
        reg = cmp.op0_register
        if (branch.mnemonic != M.JAE or not RegisterExt.is_gpr32(reg) or
                ins.memory_index_scale != stride or ins.memory_index == pointer.op0_register):
            return None
        if pointer.next_ip != ins.ip:
            extend = b.insns[1]
            if (disp or pointer.next_ip != extend.ip or extend.next_ip != ins.ip or extend.mnemonic != M.MOVSXD or
                    extend.op0_register != ins.memory_index or extend.op1_register != reg or
                    RegisterExt.full_register(reg) == pointer.op0_register):
                return None
        else:
            # LEA forms a 32-bit bounds operand while the load uses the
            # original 64-bit index. Prove that full input's extension.
            if len(pred.insns) < 3:
                return None
            add = pred.insns[-3]
            if (add.mnemonic != M.LEA or add.op0_register != reg or add.memory_index or
                    add.memory_base != ins.memory_index or RegisterExt.full_register(reg) == ins.memory_index or
                    sdisp(add.memory_displacement) != disp // stride):
                return None
            if not _span_index_extended(lift, pred, ins.memory_index, pointer.memory_base):
                return None
        value = dict.get(pred.end_state, reg_name(reg))
        if not value or value._unk or value.kind != 'int' or value.text in ('', '_', '?', 'unknown'):
            return None
        index = 'unchecked((int)(%s))' % value.text
    return src.text + '[' + index + ']', elem


def allocation_in_header(lift):
    """A single-entry loop header replays its definitions on every visit."""
    block = getattr(lift.out, 'block', None)
    blocks = getattr(lift, '_blocks', None)
    if not block or not blocks or getattr(lift, '_ref_array_pads', ()) or lift._memory_rhs_loop_guard:
        return False
    return any(0 <= p < block.bid and blocks[p].succs == [block.bid] and _cursor_loop(blocks, blocks[p])
               for p in block.preds)


def array_byte_offsets(blocks, pre, pos, skip):
    """Prove an aligned byte counter starting at the array payload. The array
    itself can be reloaded across a call, so resolve it at each load.
    """
    seed = pre.insns[pos]
    reg = RegisterExt.full_register(seed.op0_register)
    if (reg not in _SAVED or reg == R.RBP or RegisterExt.size(seed.op0_register) < 4 or
            len(pre.succs) != 1 or seed.mnemonic != M.MOV or seed.op1_kind not in IMM_OPS or
            seed.immediate(1) != 32):
        return None
    region = _cursor_loop(blocks, pre, allow_jump=True)
    if not region:
        return None
    body, latch, _ = region
    reads, step = {}, False
    for i in pre.insns[pos+1:] + body:
        if i.mnemonic == M.NOP or not any(RegisterExt.full_register(u.register) == reg
                                          for u in _INFO.info(i).used_registers()):
            continue
        if i.ip < body[0].ip or step or i.ip in skip or i.has_segment_prefix or i.has_lock_prefix:
            return None
        if i.op0_register == reg and i.ip >= latch.insns[0].ip and (
                i.mnemonic == M.LEA and i.memory_base == reg and not i.memory_index and i.memory_displacement == 8 or
                i.mnemonic == M.ADD and i.op1_kind in IMM_OPS and i.immediate(1) == 8):
            step = True
            continue
        peer = i.memory_index if i.memory_base == reg else i.memory_base
        if (i.mnemonic != M.MOV or not RegisterExt.is_gpr64(i.op0_register) or i.op0_register == reg or
                i.op1_kind != K.MEMORY or i.memory_displacement or i.memory_index_scale != 1 or
                reg not in (i.memory_base, i.memory_index) or not RegisterExt.is_gpr64(peer) or peer == reg):
            return None
        reads[i.ip] = reg_name(reg), reg_name(peer)
    return reads if step and reads else None


def _checked_cursor_store(lift, blocks, pre, latch, reg, base):
    """The single checked write of a reference copy/fill loop."""
    if reg not in _SAVED or not base.text.isidentifier():
        return None
    header = blocks[pre.succs[0]]
    if (header.term[0] != 'jcc' or len(header.insns) not in (2, 3) or header.term[1] != latch.bid or
            header.term[2] < 0 or header.insns[-2].mnemonic != M.TEST or header.insns[-1].mnemonic != M.JE):
        return None
    from il2cpp.dec.typechecks import array_store_path, _store_compatible
    check = blocks[header.term[2]]
    path = array_store_path(lift, blocks, check, lift.skip_ips)
    if not path:
        return None
    test, store, write, klass, value = path
    if (test is not header or store is not latch or write is not latch.insns[0] or
            write.memory_base != reg or write.memory_index or write.memory_displacement or
            klass not in _SAVED or klass in (reg, value) or value == reg or write.op1_register != value or
            dict.get(lift.regs, reg_name(klass)) is not base or
            header.insns[-2].op0_register != value or header.insns[-2].op1_register != value or
            any(i.ip in lift.skip_ips for i in header.insns)):
        return None
    read = None
    if len(header.insns) == 3:
        read = header.insns[0]
        if (read.mnemonic != M.MOV or read.op0_register != value or read.op1_kind != K.MEMORY or
                reg not in (read.memory_base, read.memory_index)):
            return None
    else:
        arg = dict.get(lift.regs, reg_name(value))
        if not arg or arg._unk or not _store_compatible(lift, lift._elem_type(base.ty), arg.ty):
            return None
    return check.insns[3].ip, write.ip, klass, value, read


def array_cursor(lift, blocks, pre, pos):
    """Change a private Win64 induction pointer to an index in a proven SZArray."""
    seed = pre.insns[pos]
    reg = seed.op0_register
    if (len(pre.succs) != 1 or not RegisterExt.is_gpr64(reg) or reg in (R.RSP, R.RBP) or
            seed.has_segment_prefix or seed.has_lock_prefix):
        return None
    index, scale = None, 1
    if seed.mnemonic == M.LEA and RegisterExt.is_gpr64(seed.memory_base):
        base = dict.get(lift.regs, reg_name(seed.memory_base))
        base, disp = lift._arr_unbias(base, sdisp(seed.memory_displacement))
        if seed.memory_index:
            index = dict.get(lift.regs, reg_name(seed.memory_index))
            if not index:
                return None
            scale = seed.memory_index_scale
    elif seed.mnemonic == M.ADD and seed.op1_kind in IMM_OPS:
        base = dict.get(lift.regs, reg_name(reg))
        disp = sdisp(seed.immediate(1))
        if base and base._array_addr:
            base, index, scale, bias = base._array_addr
            disp += bias
    else:
        return None
    if (not base or base._unk or base.kind != 'arr' or lift.il._type_enum(base.ty) != 0x1d or
            base.ty[1] & (1 << 29) or not re.fullmatch(r'[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*', base.text)):
        return None
    elem = lift._elem_type(base.ty)
    if not elem or elem[1] & (1 << 29):
        return None
    kind = lift.il._type_enum(elem)
    nested = kind == 0x1d and base._newarr and lift.il._closed_type_key(elem)
    reference = kind in (0x12, 0x1c) and _concrete(lift.il, lift.il._closed_type_key(elem))
    if not (3 <= kind <= 14 or kind == 17 or nested or reference):
        return None
    width = lift.il._sf_field_size(elem, 0)
    if index and scale != width:
        index, scale, disp = lift._array_index(index, scale, disp)
    if not width or (disp - 32) % width:
        return None
    start = (disp - 32) // width
    if index is not None:
        if (index._unk or index.kind != 'int' or scale != width or not index.ty or
                lift.il._type_enum(index.ty) != 10 or index.ty[1] & (1 << 29)):
            return None
        start = index.text if not start else '(%s) %s %d' % (index.text, '+' if start > 0 else '-', abs(start))
    elif start < 0:
        return None
    region = _cursor_loop(blocks, pre)
    if not region:
        return None
    body, latch, exits = region
    prefix = pre.insns[pos + 1:]
    sequence = prefix + body
    if seed.rflags_modified and not flags_dead(sequence, seed.rflags_modified):
        return None
    accesses, step = {}, None
    delta, other = None, None
    changed = {reg}
    reference = reference or kind == 14
    guard = _checked_cursor_store(lift, blocks, pre, latch, reg, base) if reference else None
    zero_sources = set()
    for i, ins in enumerate(sequence):
        if ins.mnemonic == M.NOP:
            continue
        if ins.has_segment_prefix or ins.has_lock_prefix:
            return None
        if (i < len(prefix) and ins.mnemonic == M.MOV and ins.memory_base == R.RSP and
                not ins.memory_index and ins.op0_kind == K.MEMORY and ins.op1_register in _SAVED and
                ins.op1_register != reg):
            continue
        if (nested and reg in _SAVED and not delta and ins.is_call_near and
                ins.near_branch_target in lift.rt_arrnew):
            # The allocator cannot see the private nonvolatile cursor.
            continue
        if guard and ins.ip == guard[0]:
            if (delta and delta not in _SAVED or guard[4] and guard[4].ip not in accesses):
                return None
            continue
        store = (ins.mnemonic == M.MOV and ins.op0_kind == K.MEMORY and
                 RegisterExt.is_gpr64(ins.memory_base) and
                 (ins.op1_kind in IMM_OPS or ins.op1_kind == K.REGISTER and
                  RegisterExt.full_register(ins.op1_register) != reg))
        xmm = (RegisterExt.is_xmm(ins.op0_register) and
               (ins.mnemonic in _FLOAT_READS or ins.mnemonic in (M.MOVAPS, M.MOVAPD, M.MOVUPS, M.MOVUPD)))
        writes = set() if store or xmm else _gpr_writes(ins)
        if writes is None:
            return None
        # Paired arrays can share one cursor: (a - b) + &b[i] == &a[i].
        # Both operands of the subtraction must still be the entry arrays.
        if (i < len(prefix) and ins.mnemonic == M.SUB and RegisterExt.is_gpr64(ins.op0_register)
                and ins.op1_register == seed.memory_base and ins.op0_register not in changed
                and ins.op1_register not in changed):
            value = dict.get(lift.regs, reg_name(ins.op0_register))
            if (value and not value._unk and value.kind == 'arr' and value.ty and
                    lift.il._closed_type_key(value.ty) == lift.il._closed_type_key(base.ty) and
                    value.text.isidentifier() and dict.get(lift.regs, reg_name(ins.op1_register)) is base):
                delta, other = ins.op0_register, value.text
        elif delta in writes:
            return None
        if guard and (guard[2] in writes or guard[3] in writes and ins is not guard[4]):
            return None
        changed.update(writes)
        if not any(RegisterExt.full_register(u.register) == reg for u in _INFO.info(ins).used_registers()):
            continue
        if i < len(prefix):
            return None
        if step and not (nested and store and ins.memory_base == reg and not ins.memory_index and
                         sdisp(ins.memory_displacement) == -step[1] * width):
            return None
        if not delta and ins.memory_index and reg in (ins.memory_base, ins.memory_index):
            peer = ins.memory_index if reg == ins.memory_base else ins.memory_base
            pair = getattr(dict.get(lift.regs, reg_name(peer)), '_array_delta', None)
            if pair and pair[1] is base and peer not in changed:
                delta, other = peer, pair[0].text
        array = base.text
        if (ins.mnemonic in (M.ADD, M.SUB) and ins.op0_register == reg and ins.op1_kind in IMM_OPS and
                flags_dead(sequence, ins.rflags_modified, start=i+1)):
            offset = sdisp(ins.immediate(1)) * (1 if ins.mnemonic == M.ADD else -1)
        elif ins.memory_base == reg and not ins.memory_index:
            offset = sdisp(ins.memory_displacement)
        elif (delta and ins.memory_index_scale == 1 and
              {ins.memory_base, ins.memory_index} == {reg, delta} and
              (store or ins.mnemonic in (M.MOV, M.MOVSXD, M.MOVSX, M.MOVZX) and ins.op1_kind == K.MEMORY)):
            array = other
            offset = sdisp(ins.memory_displacement)
        else:
            return None
        if ((ins.mnemonic == M.LEA or ins.mnemonic in (M.ADD, M.SUB) and ins.op1_kind in IMM_OPS)
                and ins.op0_register == reg and offset and not offset % width and
                i >= len(sequence) - len(latch.insns)):
            if step is not None:
                return None
            step = ins.ip, offset // width
            continue
        if (reg in writes or any(ins.op_kind(n) == K.REGISTER and RegisterExt.full_register(ins.op_register(n)) == reg
                                 for n in range(ins.op_count))):
            return None
        bias, inner = divmod(offset, width)
        if index is None and start + bias + (step[1] if step else 0) < 0:
            return None  # The first access would be inside the array header.
        size = MemorySizeExt.size(ins.memory_size)
        ty, member = elem, ''
        if kind == 17:
            field = lift._array_field(elem, width, inner, size)
            if not field:
                return None
            name, ty = field
            member = '.' + name
        elif inner or size != width:
            return None
        te = lift.il._type_enum(ty)
        if te in (12, 13):
            if not xmm or ins.mnemonic not in _FLOAT_READS:
                return None
        elif te == 14 or reference:
            if size != 8 or ins.mnemonic != M.MOV:
                return None
            if store:
                if not guard or ins.ip != guard[1]:
                    # A null can be stored in any reference array. A register
                    # source must stay zero on the back edge as well.
                    if ins.op1_kind in IMM_OPS:
                        if ins.immediate(1) != 0:
                            return None
                    else:
                        source = dict.get(lift.regs, reg_name(ins.op1_register))
                        if (not source or source._unk or source.kind not in ('int', 'null') or
                                source.text not in ('0', '0L', 'null')):
                            return None
                        zero_sources.add(ins.op1_register)
            elif ins.op1_kind != K.MEMORY or not RegisterExt.is_gpr64(ins.op0_register):
                return None
        elif te == 0x1d:
            if not nested or not store or not RegisterExt.is_gpr64(ins.op1_register):
                return None
        elif (not 3 <= te <= 11 or not (store or ins.mnemonic in (
                M.CMP, M.TEST, M.MOV, M.MOVZX, M.MOVSX, M.MOVSXD, M.ADD, M.SUB, M.IMUL, M.XOR, M.AND, M.OR))):
            return None
        accesses[ins.ip] = reg_name(reg), array, ty, bias, member
    if (not step or not accesses or zero_sources & changed or
            guard and (guard[1] not in accesses or zero_sources)):
        return None
    if all(_dead_at(blocks, s, {reg}, lift=lift) for s in exits):
        if '.' in base.text:
            # The cursor keeps the array loaded before the first iteration.
            saved = lift._materialize(base, limit=0)
            accesses = {ip: (r, saved if arr == base.text else arr, ty, bias, field)
                        for ip, (r, arr, ty, bias, field) in accesses.items()}
        return reg_name(reg), start, step, accesses
    return None
