"""Metadata-init flag guards (the `s_Il2CppMethodInitialized` idiom) -- fix 142.

IL2CPP wraps a method's lazy runtime-metadata setup in a one-shot flag:

    cmp byte [rip+X],0 ; <gap> ; jne T
    (lea rcx,[rip+Y] ; call init_meta) x N ; <body>
    mov byte [rip+X],1
  T:

Skip the comparison, branch, `lea rcx` / `call init_meta` pairs, proven
register restores and final flag store. Keep the intervening instructions in
the gap; an unproven operation inside the conditional body keeps the guard. `Decompiler._guards` and the flat
`Lifter.lift` both call this one function, so the two cannot drift.

The windows come from a census of this fixture (116,178 methods, 64,017
guards, `work/overnight/probe_guard.py`), not from another binary:

* The guard branch is always `jne`, and in all 64,017 guards every
  instruction between the cmp and the jne leaves EFLAGS alone. The gap
  rule is therefore exact -- non-branching, no EFLAGS read or write, so
  the jne still consumes the cmp -- instead of a mnemonic list. The old
  rule (MOV/MOVZX within four instructions) missed 8,998 guards in 8,092
  methods: SIMD saves and spills sit in the gap, and the jne is often the
  fifth instruction or later. Recognized guards flatten at a gap of 8
  (63,651) and reach 63,980 of 64,016 at 16.
* The flag store lands at jne + 2N + 1 for N inlined inits, up to 157
  instructions, so the body is bounded by the jne target T and BODY_MAX
  is only a runaway cap. Conditional moves inside the body need a
  matching pre-branch value. A move alone can read memory or change a result.
* `lock or [rsp],0`, MSVC's memory barrier, counts in the body only once
  the init call has been seen. This fixture has none (0 of 116,178
  methods); other IL2CPP builds emit it ahead of the flag store.
"""
from il2cpp.prelude import *  # noqa: F401,F403
from il2cpp.equivalent_binary import _writable
from il2cpp.runtime.meta import IMM_OPS
from il2cpp.text import imm_of, reg_name
from il2cpp.x64 import KLASS_INITIALIZED, VOLATILE, direct_entry

GAP_MAX = 16
BODY_MAX = 1024

if HAVE_ICED:
    from iced_x86 import InstructionInfoFactory, OpAccess, RegisterExt
    _INFO = InstructionInfoFactory()
    _WRITES = (OpAccess.WRITE, OpAccess.READ_WRITE, OpAccess.COND_WRITE, OpAccess.READ_COND_WRITE)
    _MOVES = frozenset((Mnemonic.LEA, Mnemonic.MOV, Mnemonic.MOVZX, Mnemonic.MOVAPS,
                        Mnemonic.MOVUPS, Mnemonic.MOVSS, Mnemonic.MOVSD, Mnemonic.MOVQ,
                        Mnemonic.MOVD, Mnemonic.MOVDQA, Mnemonic.MOVDQU, Mnemonic.MOVSXD,
                        Mnemonic.MOVSX))


# cmp dword ptr [rcx+offset],0; je runtime_class_init; ret
_CLASS_TWIN = re.compile(rb'(?:\x83\xb9[\xe0\xe4]\x00{4}|\x81\xb9[\xe0\xe4]\x00{7})'
                         rb'(?:\x0f\x84.{4}|\x74.)\xc3', re.DOTALL)


def discover_class_init(il):
    """Both Win64 layouts occur with metadata v31. Follow the actual export."""
    b = il.bin
    il.class_init_export = b.unique_export('il2cpp_runtime_class_init')
    core = direct_entry(b, il.class_init_export)
    twins = {}
    if core:
        for sec in b.sections:
            if not sec.is_exec:
                continue
            end = sec.offset + min(sec.size or sec.rawsize, sec.rawsize)
            for m in _CLASS_TWIN.finditer(b.d, sec.offset, end):
                va = sec.addr + m.start() - sec.offset
                if va in b.exports or va in il.addr_to_method or il.addr_candidates.get(va):
                    continue
                raw = m[0]
                width = 1 if raw[7 if raw[0] == 0x83 else 10] == 0x74 else 4
                target = va + len(raw) - 1 + int.from_bytes(raw[-width-1:-1], 'little', signed=True)
                if (target not in il.addr_to_method and not il.addr_candidates.get(target)
                        and direct_entry(b, target) == core):
                    twins[va] = raw[2]
    offsets = set(twins.values())
    # Keep the historical Unity 6000 layout when the twin was inlined away.
    il.cctor_offset = next(iter(offsets), KLASS_INITIALIZED) if len(offsets) <= 1 else None
    il.class_init_twins = frozenset(twins) if il.cctor_offset else frozenset()


def class_flag(il, ins, base=None):
    """Check the class field; callers also prove the comparison's zero operand."""
    return (ins.mnemonic == Mnemonic.CMP and ins.op0_kind == OpKind.MEMORY
            and ins.memory_base == (IReg.RCX if base is None else base)
            and ins.memory_index == IReg.NONE and not ins.has_segment_prefix
            and ins.memory_displacement == getattr(il, 'cctor_offset', KLASS_INITIALIZED)
            and MemorySizeExt.size(ins.memory_size) == 4)


def _zero_cmp(ins):
    return ins.mnemonic == Mnemonic.CMP and ins.op1_kind in IMM_OPS and imm_of(ins) == 0


def _is_barrier(w):
    return (w.mnemonic == Mnemonic.OR and w.has_lock_prefix and not w.has_segment_prefix
            and w.op0_kind == OpKind.MEMORY and w.memory_base == IReg.RSP
            and w.memory_index == IReg.NONE and w.memory_displacement == 0
            and MemorySizeExt.size(w.memory_size) == 4 and w.op1_kind in IMM_OPS and imm_of(w) == 0)


def _entries(raw, extra):
    return set(extra).union(i.near_branch_target for i in raw if i.op0_kind == OpKind.NEAR_BRANCH64)


def _single_entry(raw, start, end, entries):
    return all(raw[i-1].next_ip == raw[i].ip and raw[i].ip not in entries
               and not raw[i].has_segment_prefix for i in range(start + 1, end))


def _zeros_register(ins, reg):
    return (RegisterExt.full_register(ins.op0_register) == reg and RegisterExt.size(ins.op0_register) >= 4 and
            (ins.mnemonic in (Mnemonic.XOR, Mnemonic.SUB) and ins.op0_register == ins.op1_register or
             ins.mnemonic == Mnemonic.MOV and ins.op1_kind in IMM_OPS and imm_of(ins) == 0))


def _saved_input(raw, j, reload, entries):
    """A cold reload can disappear only when it restores the hot register's bytes."""
    off, reg = reload.memory_displacement, reload.op0_register
    width = MemorySizeExt.size(reload.memory_size)
    if (reload.memory_base != IReg.RSP or reload.memory_index or not 32 <= off <= 0x10000 or
            not (reload.mnemonic == Mnemonic.MOV and RegisterExt.is_gpr(reg) and width in (4, 8)
                 or reload.mnemonic == Mnemonic.MOVZX and RegisterExt.is_gpr32(reg)
                 or reload.mnemonic in (Mnemonic.MOVAPS, Mnemonic.MOVUPS) and RegisterExt.is_xmm(reg))):
        return False
    extended = width >= 8
    for k in range(j-1, max(-1, j-33), -1):
        i = raw[k]
        if (i.next_ip != raw[k+1].ip or i.next_ip in entries or i.has_segment_prefix or
                i.flow_control != FlowControl.NEXT):
            return False
        if i.mnemonic == Mnemonic.PUSH and RegisterExt.is_gpr64(i.op0_register):
            off -= 8
        elif i.mnemonic == Mnemonic.SUB and i.op0_register == IReg.RSP and i.op1_kind in IMM_OPS:
            off -= imm_of(i)
        elif i.op0_kind == OpKind.MEMORY and i.mnemonic not in (Mnemonic.CMP, Mnemonic.TEST):
            if i.memory_base != IReg.RSP or i.memory_index or i.mnemonic not in (
                    Mnemonic.MOV, Mnemonic.MOVAPS, Mnemonic.MOVUPS):
                return False
            start, n = i.memory_displacement, MemorySizeExt.size(i.memory_size)
            if start < off + width and off < start + n:
                return extended and (start, n, i.op1_register) == (off, width, reg)
        elif (i.mnemonic in (Mnemonic.MOV, Mnemonic.MOVZX) and i.op0_register == reg and
              i.op1_kind == OpKind.REGISTER and RegisterExt.is_gpr(i.op1_register) and
              RegisterExt.size(i.op1_register) == width):
            reg, extended = i.op1_register, True
        elif any(u.access in _WRITES and RegisterExt.full_register(u.register) in
                 (IReg.RSP, RegisterExt.full_register(reg)) for u in _INFO.info(i).used_registers()):
            return False
        if off < 0 or RegisterExt.full_register(reg) == IReg.RSP:
            return False
    return False


def metadata_initializers(raw, il, entries, roots=()):
    """Yield the callee and bookkeeping IPs for each complete guarded initializer."""
    graph = None

    def sources(site, reg):
        nonlocal graph
        from il2cpp.array_origin import _definitions
        if graph is None:
            from il2cpp.captured_home import _normal_predecessors
            pred = _normal_predecessors(raw)
            starts = set(roots)
            if pred is not None:
                starts.update(w.ip for w in raw if not pred.get(w.ip))
            graph = {w.ip: w for w in raw}, pred, starts
        by, pred, starts = graph
        if pred is None:
            return ()
        defs = _definitions(by, pred, raw[0].ip, site, reg, other_entries=starts)
        return [(by[ip], r) for ip, r in defs]

    for i, ins in enumerate(raw):
        if not (ins.mnemonic == Mnemonic.CMP and ins.op0_kind == OpKind.MEMORY and
                ins.memory_base == IReg.RIP and ins.memory_size == 1 and not ins.has_segment_prefix):
            continue
        if not _zero_cmp(ins):
            if not RegisterExt.is_gpr8(ins.op1_register):
                continue
            defs = sources(ins.ip, RegisterExt.full_register(ins.op1_register))
            if not defs or not all(_zeros_register(w, r) for w, r in defs):
                continue
        flag = ins.ip_rel_memory_address
        if il is not None:
            sec = _writable(il.bin, flag, 1)
            if not sec or flag < sec.addr + sec.rawsize and il.bin.read(flag, 1) != b'\0':
                continue
        for j in range(i + 1, min(i + 1 + GAP_MAX, len(raw))):
            branch = raw[j]
            if branch.mnemonic == Mnemonic.JNE:
                break
            if branch.flow_control != FlowControl.NEXT or branch.rflags_read or branch.rflags_modified:
                break
        else:
            continue
        if branch.mnemonic != Mnemonic.JNE:
            continue
        target = None
        pending = []
        restored = set()
        k = j + 1
        limit = min(k + BODY_MAX, len(raw))
        while k < limit and raw[k].ip < branch.near_branch_target:
            w = raw[k]
            if w.mnemonic == Mnemonic.MOV and w.op0_kind == OpKind.MEMORY and w.memory_base == IReg.RIP:
                if (pending and w.memory_size == 1 and w.ip_rel_memory_address == ins.ip_rel_memory_address
                        and w.op1_kind == OpKind.IMMEDIATE8 and w.immediate8 == 1
                        and w.next_ip == branch.near_branch_target
                        and _single_entry(raw, i, k + 1, entries)):
                    yield target, (ins.ip, branch.ip, w.ip, *pending)
                break
            if w.mnemonic == Mnemonic.LEA and w.op0_register == IReg.RCX and w.memory_base == IReg.RIP:
                if restored or k + 1 >= limit:
                    break
                call = raw[k + 1]
                slot = w.ip_rel_memory_address
                if (not call.is_call_near or target not in (None, call.near_branch_target)
                        or slot <= flag < slot + 8):
                    break
                if il is not None and (slot % 8 or not _writable(il.bin, slot, 8)
                                       or not (il.decode_slot(slot) or {}).get('raw')):
                    break
                target = call.near_branch_target
                pending.extend((w.ip, call.ip))
                k += 1
            elif pending and _is_barrier(w):
                pending.append(w.ip)
            elif pending and w.op0_kind == OpKind.REGISTER and w.op1_kind == OpKind.MEMORY:
                reg = RegisterExt.full_register(w.op0_register)
                if reg in restored or reg == IReg.RSP:
                    break
                if w.memory_base == IReg.RIP and RegisterExt.is_gpr64(w.op0_register):
                    slot = w.ip_rel_memory_address
                    if (not il or w.mnemonic != Mnemonic.MOV or
                            (il.decode_slot(slot) or {}).get('kind') != 1):
                        break
                    defs = sources(branch.ip, reg)
                    if not defs or not all(_load(x, r, slot) and not x.has_segment_prefix for x, r in defs):
                        break
                elif not _saved_input(raw, j, w, entries):
                    break
                restored.add(reg)
                pending.append(w.ip)
            else:
                break
            k += 1


def metadata_init_guards(raw, init_meta, il=None, entries=None, roots=()):
    if not init_meta:
        return set()
    if entries is None:
        entries = _entries(raw, ())
    wrappers = (init_meta,) if isinstance(init_meta, int) else init_meta
    return {ip for target, ips in metadata_initializers(raw, il, entries, roots)
            if target in wrappers for ip in ips}


def _load(w, reg, slot):
    return (w.mnemonic == Mnemonic.MOV and w.op0_register == reg and w.op1_kind == OpKind.MEMORY
            and w.memory_base == IReg.RIP and w.ip_rel_memory_address == slot)


def _restored_class(lift, raw, i, reload, skip, extra):
    """A second klass can be reloaded only if the hot path already holds it."""
    if (reload.op0_register != IReg.RCX or reload.memory_base != IReg.RIP or
            reload.mnemonic != Mnemonic.MOV or reload.has_segment_prefix):
        return False
    slot = reload.ip_rel_memory_address
    if (lift.il.decode_slot(slot) or {}).get('kind') != 1:
        return False
    entries = _entries((ins for ins in raw if ins.ip not in skip), extra)
    for j in range(i-1, max(-1, i-17), -1):
        ins = raw[j]
        if (ins.next_ip != raw[j+1].ip or ins.next_ip in entries or ins.has_segment_prefix or
                ins.mnemonic not in _MOVES or ins.op0_kind != OpKind.REGISTER):
            return False
        if reg_name(ins.op0_register) == 'RCX':
            return _load(ins, IReg.RCX, slot)
    return False


def _zero_class_operand(raw, pos, entries):
    """MSVC reuses an already-zero dword for the cctor comparison."""
    cmp = raw[pos]
    if _zero_cmp(cmp):
        return True
    if cmp.op1_kind != OpKind.REGISTER or not RegisterExt.is_gpr32(cmp.op1_register):
        return False
    reg = RegisterExt.full_register(cmp.op1_register)
    if reg == IReg.RSP:
        return False
    for j in range(pos - 1, max(-1, pos - 65), -1):
        ins = raw[j]
        if ins.next_ip != raw[j+1].ip or ins.next_ip in entries or ins.has_segment_prefix:
            return False
        if ins.mnemonic == Mnemonic.JNE and j and ins.ip not in entries:
            test = raw[j-1]
            if (test.next_ip == ins.ip and RegisterExt.full_register(test.op0_register) == reg and
                    RegisterExt.size(test.op0_register) >= 4 and
                    (test.mnemonic == Mnemonic.TEST and test.op0_register == test.op1_register or _zero_cmp(test))):
                return True
        if ins.flow_control in (FlowControl.CALL, FlowControl.INDIRECT_CALL):
            if reg_name(reg) in VOLATILE:
                return False
            continue
        if ins.flow_control not in (FlowControl.NEXT, FlowControl.CONDITIONAL_BRANCH):
            return False
        if _zeros_register(ins, reg):
            return True
        if any(u.access in _WRITES and RegisterExt.full_register(u.register) == reg
               for u in _INFO.info(ins).used_registers()):
            return False
    return False


def is_class_initializer(lift, target):
    """Only verified void runtime checks may replace an initialization guard."""
    il = lift.il
    if (not target or target in getattr(lift, 'rt_class_result', ()) or
            target in getattr(il, 'addr_to_method', {}) or getattr(il, 'addr_candidates', {}).get(target)):
        return False
    helper = 'il2cpp_runtime_class_init'
    return (getattr(lift, 'rt_names', {}).get(target) == helper or
            getattr(il, 'class_init_export', None) == target)


def _class_guard(lift, raw, i, skip, extra, entries):
    load = raw[i]
    reg, slot = load.op0_register, load.ip_rel_memory_address
    if not RegisterExt.is_gpr64(reg) or reg == IReg.RSP:
        return None
    check = None
    for j in range(i + 1, min(i + GAP_MAX + 2, len(raw) - 1)):
        ins = raw[j]
        if check is None and class_flag(lift.il, ins, reg):
            if not _zero_class_operand(raw, j, entries):
                return None
            check = j
        elif check is not None and ins.mnemonic == Mnemonic.JNE:
            branch = ins
            break
        elif (ins.mnemonic not in _MOVES or ins.rflags_read or ins.rflags_modified or
              not (ins.op0_kind == OpKind.REGISTER and RegisterExt.full_register(ins.op0_register) != reg or
                   ins.op0_kind == OpKind.MEMORY and not ins.memory_index and ins.memory_base == IReg.RSP)):
            return None
    else:
        return None
    k = j + 1
    arg = raw[k]
    if _load(arg, IReg.RCX, slot) or (arg.mnemonic == Mnemonic.MOV and arg.op0_register == IReg.RCX
                                      and arg.op1_register == reg):
        k += 1
    elif reg != IReg.RCX:
        return None
    if (k >= len(raw) or not raw[k].is_call_near or
            not is_class_initializer(lift, raw[k].near_branch_target)):
        return None
    if raw[k].next_ip != branch.near_branch_target:
        k += 1
        if (k + 1 < len(raw) and reg != IReg.RCX and _load(raw[k+1], reg, slot) and
                raw[k+1].next_ip == branch.near_branch_target and j == check + 1 and
                _restored_class(lift, raw, check, raw[k], skip, extra)):
            k += 1
        if k >= len(raw) or not _load(raw[k], reg, slot) or raw[k].next_ip != branch.near_branch_target:
            return None
    return k + 1, raw[check].ip, branch.ip


def merge_class_guards(lift, blocks):
    """A TypeInfo may be loaded outside a loop. Once the register merge
    proves that identity, join on the slow path only if the register and
    flag values lost by taking the call on both paths are dead.
    """
    from il2cpp.dec.ifaceprune import _dead_at
    from il2cpp.expr import same_value
    for bid, calls in lift._init_effects.items():
        slow = blocks[bid]
        if (len(slow.preds) != 1 or len(slow.succs) != 1 or slow.term[0] != 'fall' or
                len(slow.stmts) != 1 or not 1 <= len(slow.insns) <= 3):
            continue
        owner = calls.get(slow.stmts[0])
        guard, ready = blocks[slow.preds[0]], blocks[slow.succs[0]]
        if (not owner or not guard.end_state or not slow.end_state or guard.term != ('jcc', ready.bid, bid)
                or len(guard.insns) < 2 or not ready.insns or ready.bid == guard.bid):
            continue
        cmp, branch = guard.insns[-2:]
        reg = cmp.memory_base
        if (branch.mnemonic != Mnemonic.JNE or not RegisterExt.is_gpr64(reg) or not class_flag(lift.il, cmp, reg)
                or cmp.ip in lift.skip_ips or branch.ip in lift.skip_ips or branch.next_ip != slow.insns[0].ip
                or branch.near_branch_target != ready.insns[0].ip or cmp.next_ip != branch.ip):
            continue
        if not _zero_cmp(cmp):
            zero = guard.end_state.get(reg_name(cmp.op1_register))
            if not zero or zero._unk or zero.kind != 'int' or zero.text != '0':
                continue
        klass = guard.end_state.get(reg_name(reg))
        if (not klass or klass._unk or klass.kind != 'klass' or lift.il._closed_type_key(klass.ty) != owner or
                klass.text != 'typeof(%s)' % lift.il.type_name(klass.ty) or guard.cond != klass.text + '.initialized != 0'):
            continue
        seq = slow.insns
        if (any(i.ip in lift.skip_ips or i.has_segment_prefix or i.memory_index for i in seq)
                or any(a.next_ip != b.ip for a, b in zip(seq, (*seq[1:], ready.insns[0])))):
            continue
        if reg != IReg.RCX:
            if (seq[0].mnemonic != Mnemonic.MOV or seq[0].op0_register != IReg.RCX or
                    seq[0].op1_register != reg):
                continue
            seq = seq[1:]
        if (not 1 <= len(seq) <= 2 or not seq[0].is_call_near or
                not is_class_initializer(lift, seq[0].near_branch_target)):
            continue
        if len(seq) == 2:
            reload = seq[1]
            if (reload.mnemonic != Mnemonic.MOV or reload.op0_register != reg or reload.memory_base != IReg.RIP or
                    not same_value(klass, slow.end_state.get(reg_name(reg)))):
                continue
        lost = {getattr(IReg, r) for r in VOLATILE + ('XMM0', 'XMM1', 'XMM2', 'XMM3', 'XMM4', 'XMM5')
                if (v := guard.end_state.get(r)) and not v._unk and not same_value(v, slow.end_state.get(r))}
        if not _dead_at(blocks, ready.bid, lost, flags=cmp.rflags_modified, lift=lift):
            continue
        ready.preds.remove(guard.bid)
        guard.succs, guard.term, guard.cond = [bid], ('jmp', bid), None


def _icall_guard(il, raw, i):
    reg, slot = raw[i].op0_register, raw[i].ip_rel_memory_address
    signature = getattr(il, 'icall_cells', {}).get(slot)
    if reg != IReg.RAX or not signature:
        return None  # The cached and freshly resolved paths must agree in RAX.
    for j in range(i + 1, min(i + 8, len(raw) - 4)):
        check = raw[j]
        if check.op0_register == reg and (_zero_cmp(check) or
                check.mnemonic == Mnemonic.TEST and check.op1_register == reg):
            break
        if check.mnemonic not in _MOVES or reg_name(check.op0_register) == reg_name(reg):
            return None
    else:
        return None
    branch, sig, call, store = raw[j + 1:j + 5]
    if (branch.mnemonic == Mnemonic.JNE and branch.near_branch_target == store.next_ip
            and sig.mnemonic == Mnemonic.LEA and sig.op0_register == IReg.RCX and sig.memory_base == IReg.RIP
            and call.is_call_near and call.near_branch_target == getattr(il, 'rt_icall_resolve', None)
            and call.near_branch_target not in getattr(il, 'addr_to_method', {})
            and not getattr(il, 'addr_candidates', {}).get(call.near_branch_target)
            and il.bin.cstr(sig.ip_rel_memory_address, 4096) == signature
            and store.mnemonic == Mnemonic.MOV and store.op0_kind == OpKind.MEMORY
            and store.memory_base == IReg.RIP and store.ip_rel_memory_address == slot
            and store.op1_register == IReg.RAX):
        return j, j + 5
    return None


def runtime_guards(lift, raw, extra=()):
    """Remove bookkeeping. A static constructor remains an observable call."""
    entries = _entries(raw, extra)
    skip = metadata_init_guards(raw, getattr(lift, 'rt_init_wrappers', lift.rt_init_meta), lift.il, entries, extra)
    for i, ins in enumerate(raw):
        if not (ins.mnemonic == Mnemonic.MOV and ins.op0_kind == OpKind.REGISTER
                and ins.op1_kind == OpKind.MEMORY and ins.memory_base == IReg.RIP
                and MemorySizeExt.size(ins.memory_size) == 8 and ins.ip not in skip and not ins.has_segment_prefix):
            continue
        usage = lift.il.decode_slot(ins.ip_rel_memory_address) or {}
        if usage.get('kind') == 1:
            guard = _class_guard(lift, raw, i, skip, extra, entries)
            if guard and _single_entry(raw, i, guard[0], entries):
                # Only skip the comparison and branch. Interleaved loads
                # and stores precede the observable RunClassConstructor call.
                skip.update(guard[1:])
        elif usage.get('kind') == 3 and usage.get('icall'):
            span = _icall_guard(lift.il, raw, i)
            if span and _single_entry(raw, i, span[1], entries):
                skip.update(raw[k].ip for k in range(*span))
    return skip
