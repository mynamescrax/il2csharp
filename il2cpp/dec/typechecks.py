"""Win64 class checks with edge-local receiver and result proofs."""
from iced_x86 import MemorySizeExt, Mnemonic, OpKind, Register as IReg, RegisterExt

from il2cpp.dec.ifaceprune import _dead_at
from il2cpp.expr import Expr
from il2cpp.sret_copy import _own_field
from il2cpp.text import reg_name, sdisp
from il2cpp.x64 import KLASS_ELEMENT_CLASS, VOLATILE
from il2cpp.runtime.helpers import array_mismatch


def null_guard(block, skip):
    """The exact reference on the zero edge of a full-width test."""
    if (not block.term or block.term[0] != 'jcc' or block.term[1] == block.term[2] or
            len(block.insns) < 2 or not block.end_state):
        return None
    branch = block.insns[-1]
    if branch.mnemonic not in (Mnemonic.JE, Mnemonic.JNE) or branch.ip in skip:
        return None
    written = set()
    ip = branch.ip
    for test in reversed(block.insns[-6:-1]):
        if test.ip in skip or test.next_ip != ip or test.has_segment_prefix:
            return None
        ip = test.ip
        if test.mnemonic == Mnemonic.MOV and test.op0_kind == test.op1_kind == OpKind.REGISTER:
            written.add(RegisterExt.full_register(test.op0_register))
            continue
        if (not RegisterExt.is_gpr64(test.op0_register) or test.op0_register in written or
                not (test.mnemonic == Mnemonic.TEST and test.op0_register == test.op1_register or
                     test.mnemonic == Mnemonic.CMP and test.op1_kind in (OpKind.IMMEDIATE8TO64, OpKind.IMMEDIATE32TO64)
                     and test.immediate(1) == 0)):
            return None
        break
    else:
        return None
    value = block.end_state.get(reg_name(test.op0_register))
    if not value or value._unk or value.kind not in ('obj', 'str', 'arr'):
        return None
    return value, block.term[1 if branch.mnemonic == Mnemonic.JE else 2]


def class_receiver_loads(blocks, skip):
    """Find the load used for both the null test and the subsequent klass
    lookup. The field can change even while the register still holds it.
    """
    sites = {}
    for b in blocks:
        if len(b.insns) < 4 or len(b.preds) != 1 or b.preds[0] < 0:
            continue
        cmp = b.insns[-2]
        if cmp.mnemonic == Mnemonic.MOV:
            cmp = b.insns[-3]
        if cmp.mnemonic != Mnemonic.CMP or cmp.memory_displacement not in (0x130, KLASS_ELEMENT_CLASS):
            continue
        pred = blocks[b.preds[0]]
        if len(pred.insns) < 3 or pred.term[0] != 'jcc':
            continue
        test, jump = pred.insns[-2:]
        reg = test.op0_register
        if (test.mnemonic != Mnemonic.TEST or not RegisterExt.is_gpr64(reg) or test.op1_register != reg or
                jump.mnemonic not in (Mnemonic.JE, Mnemonic.JNE) or
                pred.term[2 if jump.mnemonic == Mnemonic.JE else 1] != b.bid or
                not any(i.mnemonic == Mnemonic.MOV and i.memory_base == reg and not i.memory_index and
                        not i.memory_displacement and i.op0_register == cmp.memory_base
                        for i in b.insns[:-2])):
            continue
        for i in reversed(pred.insns[:-2]):
            if i.mnemonic != Mnemonic.MOV or i.ip in skip or i.has_segment_prefix:
                break
            if RegisterExt.full_register(i.op0_register) == reg:
                if (i.op0_register == reg and i.op1_kind == OpKind.MEMORY and not i.memory_index and
                        RegisterExt.is_gpr64(i.memory_base) and i.memory_base not in (IReg.RSP, IReg.RBP)):
                    sites[i.ip] = reg_name(reg)
                break
    return sites


def _nonnull(blocks, block, value, skip):
    """Require a test of the same object on every path. Decline loops and side entries."""
    work, seen = [block], set()
    while work:
        current = work.pop()
        if current.bid in seen:
            continue
        seen.add(current.bid)
        if current.is_entry or not current.preds or len(seen) > 64:
            return False
        for bid in current.preds:
            if bid < 0 or bid >= current.bid:
                return False
            pred = blocks[bid]
            check = null_guard(pred, skip)
            if check and check[0] is value:
                if check[1] == current.bid:
                    return False
            else:
                work.append(pred)
    return True


def _class_select(blocks, check, miss, hit, skip):
    """An equality bit picks the original object or a register holding zero."""
    fail, select = blocks[miss], blocks[hit]
    if (len(fail.insns) != 1 or fail.term != ('fall', hit) or set(select.preds) != {miss, check.bid} or
            len(select.insns) < 2 or set(fail.preds) != {check.bid, check.preds[0]}):
        return None
    bit, zero = check.insns[-2].op0_register, fail.insns[0]
    if (zero.mnemonic != Mnemonic.MOV or zero.op0_register != bit or
            not RegisterExt.is_gpr32(zero.op1_register) or zero.ip in skip):
        return None
    zero_reg = RegisterExt.full_register(zero.op1_register)
    bit_full = RegisterExt.full_register(bit)
    start = 0
    if (select.insns[0].mnemonic in (Mnemonic.MOV, Mnemonic.MOVZX) and
            select.insns[0].op0_kind == OpKind.REGISTER and len(select.insns) >= 3 and
            select.insns[0].ip not in skip and select.insns[0].next_ip == select.insns[1].ip and
            RegisterExt.full_register(select.insns[0].op0_register) not in (bit_full, zero_reg)):
        start = 1
    if len(select.insns) < start + 2:
        return None
    test, second = select.insns[start], select.insns[start + 1]
    if (test.mnemonic != Mnemonic.TEST or test.op0_register != bit or test.op1_register != bit or
            test.ip in skip or second.ip in skip or test.next_ip != second.ip):
        return None
    if second.mnemonic == Mnemonic.CMOVNE:
        move = second
        if move.op0_register != zero_reg:
            return None
    elif (second.mnemonic == Mnemonic.MOV and len(select.insns) >= start + 3 and
          RegisterExt.is_gpr64(second.op0_register) and second.op1_register == zero_reg):
        move = select.insns[start + 2]
        if (move.mnemonic != Mnemonic.CMOVNE or move.ip in skip or second.next_ip != move.ip or
                move.op0_register != second.op0_register):
            return None
    else:
        return None
    if move.op0_register not in (IReg.RSP, IReg.RBP) and RegisterExt.is_gpr64(move.op1_register):
        return move.ip
    return None


def hierarchy_test(lift, blocks, block, skip):
    """Prove the two comparisons of a non-null Win64 class test.

    The depth test alone only rejects shallow classes. The second comparison
    must test that same depth and class and fail to the same block.
    """
    if (getattr(lift.meta, 'version', None) != 31 or len(block.insns) < 3 or block.term[0] != 'jcc'):
        return None
    _, miss, next_bid = block.term
    if min(miss, next_bid) < 0 or miss == next_bid:
        return None
    check = blocks[next_bid]
    if (check.preds != [block.bid] or len(check.insns) not in (4, 5) or check.term[0] != 'jcc'):
        return None
    length = 4 if len(block.insns) >= 4 and block.insns[-3].mnemonic == Mnemonic.MOV else 3
    depth, *gap, cmp, jb = block.insns[-length:]
    index, table, item, *saved, match = check.insns
    if match.mnemonic == Mnemonic.JNE and check.term[1] == miss:
        hit = check.term[2]
    elif match.mnemonic == Mnemonic.JE and check.term[2] == miss:
        hit = check.term[1]
    else:
        return None
    if hit < 0 or len({block.bid, check.bid, miss, hit}) != 4:
        return None
    chain = [depth, *gap, cmp, jb, *check.insns]
    if (any(i.ip in skip or i.has_segment_prefix or i.has_lock_prefix or
            i.has_rep_prefix or i.has_repne_prefix for i in chain) or
            any(a.next_ip != z.ip for a, z in zip(chain, chain[1:]))):
        return None
    k, target = cmp.memory_base, depth.memory_base
    if k == target or not RegisterExt.is_gpr64(k) or not RegisterExt.is_gpr64(target):
        return None
    # The index instruction may reuse the original klass register once
    # a full copy has been made for both the lookup and later dispatch.
    lookup = k
    if gap:
        copy = gap[0]
        lookup = copy.op0_register
        if (copy.op1_register != k or not RegisterExt.is_gpr64(lookup) or
                lookup in (k, target, IReg.RSP, IReg.RBP)):
            return None
    byte = cmp.op1_register
    scratch = {RegisterExt.full_register(depth.op0_register), RegisterExt.full_register(index.op0_register),
               table.op0_register}
    if (depth.mnemonic != Mnemonic.MOVZX or not RegisterExt.is_gpr32(depth.op0_register) or
            depth.memory_index or depth.memory_displacement != 0x130 or MemorySizeExt.size(depth.memory_size) != 1 or
            cmp.mnemonic != Mnemonic.CMP or cmp.memory_index or cmp.memory_displacement != 0x130 or
            not RegisterExt.is_gpr8(byte) or byte in (IReg.AH, IReg.BH, IReg.CH, IReg.DH) or
            RegisterExt.full_register(byte) != RegisterExt.full_register(depth.op0_register) or
            jb.mnemonic != Mnemonic.JB or index.mnemonic != Mnemonic.MOVZX or index.op1_register != byte or
            not RegisterExt.is_gpr32(index.op0_register) or
            table.mnemonic != Mnemonic.MOV or not RegisterExt.is_gpr64(table.op0_register) or
            table.memory_base != lookup or table.memory_index or table.memory_displacement != 0xc8 or
            item.mnemonic != Mnemonic.CMP or item.memory_base != table.op0_register or
            item.memory_index != RegisterExt.full_register(index.op0_register) or
            item.memory_index == item.memory_base or item.memory_index_scale != 8 or
            sdisp(item.memory_displacement) != -8 or item.op1_register != target or
            RegisterExt.full_register(depth.op0_register) == k or scratch & {lookup, target, IReg.RSP, IReg.RBP}):
        return None
    loaded = dict.get(lift.regs, reg_name(k))
    obj_value = loaded.recv if loaded and loaded.kind == 'klass' and not loaded._unk else None
    wanted = dict.get(lift.regs, reg_name(target))
    if (not obj_value or obj_value._unk or not obj_value.text.isidentifier() or
            not _nonnull(blocks, block, obj_value, skip) or
            not wanted or wanted.kind != 'klass' or wanted._unk or not wanted.ty or wanted.ty[1] & (1 << 29) or
            lift.il._type_enum(wanted.ty) != 0x12 or not 0 <= wanted.ty[0] < len(lift.meta.typedefs)):
        return None
    td = lift.meta.typedefs[wanted.ty[0]]
    if (td.flags & 0x20 or td.is_valuetype or td.generic_container != -1 or
            wanted.text != 'typeof(%s)' % lift.il.type_name(wanted.ty)):
        return None
    source = lift._td_of(obj_value.ty)
    if (not lift._is_ref_elem(obj_value.ty) or
            lift.il._type_enum(obj_value.ty) != 0x1c and (
                source is None or not lift.meta.typedefs[source].flags & 0x20 and
                source not in lift.il.base_chain_tds(td.index) and td.index not in lift.il.base_chain_tds(source))):
        return None
    select = None
    hit_scratch = scratch
    if saved:
        one = saved[0]
        if (one.mnemonic != Mnemonic.MOV or not RegisterExt.is_gpr32(one.op0_register) or
                RegisterExt.full_register(one.op0_register) not in scratch):
            return None
        if one.op1_kind == OpKind.IMMEDIATE32:
            if one.immediate32 != 1:
                return None
        elif one.op1_kind == OpKind.REGISTER and RegisterExt.is_gpr32(one.op1_register):
            src = RegisterExt.full_register(one.op1_register)
            val = dict.get(lift.regs, reg_name(one.op1_register))
            if (src in scratch or src in (k, lookup, target) or
                    not val or val._unk or val.kind != 'int' or val.text != '1'):
                return None
        else:
            return None
        # The move is replayed on success. On failure both comparisons
        # must lead to an overwrite before any use of that register.
        hit_scratch = scratch - {RegisterExt.full_register(one.op0_register)}
        select = _class_select(blocks, check, miss, hit, skip)
    if (not _dead_at(blocks, miss, scratch, flags=cmp.rflags_modified, lift=lift) or
            not _dead_at(blocks, hit, hit_scratch, flags=cmp.rflags_modified, lift=lift)):
        return None
    return obj_value, wanted.ty, scratch, miss, hit, select, (lookup, loaded) if gap else None


def sealed_select(lift, source, klass):
    """Return the original reference or null. Boxing it again changes identity."""
    ty = klass.ty
    name = lift._bare_typeof_target(klass.text)
    block = getattr(lift.out, 'block', None)
    if (not ty or ty[1] & (1 << 29) or not name or name != lift.il.type_name(ty) or
            not lift._is_ref_elem(source.ty) or not source.text.isidentifier() or
            block is None or not _nonnull(lift._blocks, block, source, lift.skip_ips)):
        return None
    te = lift.il._type_enum(ty)
    obj = lift.il._type_enum(source.ty) == 0x1c
    if te in (0x11, 0x12):
        if not 0 <= ty[0] < len(lift.meta.typedefs):
            return None
        td = lift.meta.typedefs[ty[0]]
        if td.generic_container != -1 or td.flags & 0x20 or td.is_valuetype != (te == 0x11):
            return None
        if te == 0x12 and td.flags & 0x100 and (obj or lift._td_of(source.ty) in lift.il.base_chain_tds(ty[0])):
            return Expr('(%s as %s)' % (source.text, name), ty, 'obj')
    if obj and te == 0x0e:
        return Expr('(%s as string)' % source.text, ty, 'str')
    if obj and (2 <= te <= 13 or te == 0x11):
        return Expr('(%s is %s ? %s : null)' % (source.text, name, source.text), source.ty, 'obj')
    return None


def array_store_path(lift, blocks, block, skip):
    """Identify the null bypass, IsInst(value, array->klass->element_class),
    the exact mismatch exception and the common full-reference store.
    """
    if (lift.meta.version != 31 or len(block.insns) != 6 or len(block.preds) != 1 or
            block.preds[0] < 0 or block.term[0] != 'jcc' or min(block.term[1:]) < 0):
        return None
    test = blocks[block.preds[0]]
    fail, store = (blocks[i] for i in block.term[1:])
    if (len({test.bid, block.bid, fail.bid, store.bid}) != 4 or test.term != ('jcc', store.bid, block.bid) or
            set(store.preds) != {test.bid, block.bid} or fail.term != ('abort',) or
            len(fail.insns) != 5 or len(test.insns) < 2 or not store.insns):
        return None
    klass, arg, elem, check, result, branch = block.insns
    if arg.op0_register == IReg.RDX:
        arg, elem = elem, arg
    source = arg.op1_register
    if (klass.mnemonic != Mnemonic.MOV or klass.op0_register != IReg.RDX or
            not RegisterExt.is_gpr64(klass.memory_base) or klass.memory_displacement or
            arg.mnemonic != Mnemonic.MOV or arg.op0_register != IReg.RCX or
            not RegisterExt.is_gpr64(source) or source in (IReg.RDX, IReg.RSP) or
            elem.mnemonic != Mnemonic.MOV or elem.op0_register != IReg.RDX or elem.memory_base != IReg.RDX or
            elem.memory_displacement != KLASS_ELEMENT_CLASS or not check.is_call_near or
            check.near_branch_target not in lift.rt_isinst or result.mnemonic != Mnemonic.TEST or
            result.op0_register != IReg.RAX or result.op1_register != IReg.RAX or branch.mnemonic != Mnemonic.JE):
        return None
    # Restores can precede the write. They must leave all three operands intact.
    changed = set()
    for position, write in enumerate(store.insns):
        if write.mnemonic != Mnemonic.MOV or write.ip in skip or write.has_segment_prefix or write.has_lock_prefix:
            return None
        if write.op0_kind == OpKind.MEMORY:
            break
        if (not RegisterExt.is_gpr64(write.op0_register) or write.op0_register == IReg.RSP or
                not (RegisterExt.is_gpr64(write.op1_register) or
                     write.memory_base == IReg.RSP and not write.memory_index)):
            return None
        changed.add(write.op0_register)
    else:
        return None
    base, index = write.memory_base, write.memory_index
    if (not RegisterExt.is_gpr64(base) or base == IReg.RSP or reg_name(base) in VOLATILE or
            not RegisterExt.is_gpr64(write.op1_register) or reg_name(write.op1_register) in VOLATILE or
            write.op1_register == IReg.RSP or changed.intersection((base, index, write.op1_register)) or
            index and (not RegisterExt.is_gpr64(index) or reg_name(index) in VOLATILE or
                       write.memory_index_scale != 8 or write.memory_displacement != 32) or
            not 0 <= write.memory_displacement < 0x100000 or write.memory_displacement % 8):
        return None
    make, move, clear, throw, trap = fail.insns
    chain = (*block.insns, *store.insns[:position+1])
    if (test.insns[-1].next_ip != klass.ip or branch.near_branch_target != make.ip or
            any(a.next_ip != b.ip for seq in (chain, fail.insns) for a, b in zip(seq, seq[1:])) or
            any(i.ip in skip or i.has_segment_prefix or i.has_lock_prefix or i.memory_index
                for i in (*block.insns, *fail.insns))):
        return None
    if (not make.is_call_near or move.mnemonic != Mnemonic.MOV or move.op0_register != IReg.RCX or
            move.op1_register != IReg.RAX or clear.mnemonic != Mnemonic.XOR or
            clear.op0_register != IReg.EDX or clear.op1_register != IReg.EDX or
            not throw.is_call_near or trap.mnemonic != Mnemonic.INT3 or
            not lift._is_raise_call(throw.near_branch_target) or not array_mismatch(lift, make.near_branch_target)):
        return None
    return test, store, write, klass.memory_base, source


def _store_compatible(lift, target, source):
    if not lift._is_ref_elem(target) or not lift._is_ref_elem(source):
        return False
    key = lift.il._closed_type_key(target)
    actual = lift.il._closed_type_key(source)
    if not key or not actual:
        return False
    if key == (0x1c, 0) or key == actual:
        return True
    return (key[0] == actual[0] == 0x12 and key[1] in lift.il.base_chain_tds(actual[1]) and
            lift.meta.typedefs[key[1]].generic_container == -1)


def checked_array_store(lift, blocks, block, skip):
    """Return the remaining failure condition, or False if the managed store
    itself accounts for it. None means the native sequence must stay intact.
    """
    path = array_store_path(lift, blocks, block, skip)
    if not path:
        return None
    test, store, write, klass, source = path
    state = test.end_state or {}
    array = state.get(reg_name(klass))
    value = state.get(reg_name(source))
    if (not array or array._unk or array.kind != 'arr' or not array.ty or array.ty[1] & (1 << 29) or
            lift.il._type_enum(array.ty) != 0x1d or not value or value._unk or
            state.get(reg_name(write.op1_register)) is not value or
            not _store_compatible(lift, lift._elem_type(array.ty), value.ty) or null_guard(test, skip) != (value, store.bid)):
        return None
    cursor = lift._cursor_accesses.get(write.ip)
    condition = False
    if cursor:
        if cursor[1] != array.text or cursor[4]:
            return None
    elif state.get(reg_name(write.memory_base)) is not array or write.memory_displacement < 32:
        return None
    elif write.memory_index:
        # A reference stelem uses a sign-extended managed index at stride 8.
        index = state.get(reg_name(write.memory_index))
        if (not index or index._unk or index.kind != 'int' or not index.ty or
                lift.il._closed_type_key(index.ty) != (10, 0)):
            return None
    elif not array._newarr:
        # A preceding access to this same element establishes the bounds.
        read = test.insns[-3] if len(test.insns) >= 3 else None
        if (not read or read.mnemonic != Mnemonic.MOV or not RegisterExt.is_gpr64(read.op0_register) or
                not RegisterExt.is_gpr64(read.memory_base) or read.op0_register == read.memory_base or
                read.memory_displacement != write.memory_displacement or read.memory_index or
                read.has_segment_prefix or read.ip in skip or read.next_ip != test.insns[-2].ip or
                test.insns[-2].mnemonic not in (Mnemonic.CMP, Mnemonic.TEST) or
                state.get(reg_name(read.memory_base)) is not array):
            if not array.text.isidentifier() or not value.text.isidentifier():
                return None
            condition = '!(%s.GetType().GetElementType().IsInstanceOfType(%s))' % (array.text, value.text)
    # The return register changes even if it was unknown before the guard.
    lost = {IReg.RAX, IReg.RCX, IReg.RDX}
    lost.update(getattr(IReg, r) for r in VOLATILE + ('XMM0', 'XMM1', 'XMM2', 'XMM3', 'XMM4', 'XMM5')
                if (v := state.get(r)) and not v._unk)
    if _dead_at(blocks, store.bid, lost, flags=block.insns[-2].rflags_modified, lift=lift):
        return condition
    return None


def _unbox_inputs(lift, instructions):
    """Follow full-width moves through the two element-class reads. The
    receiver may already occupy RCX or be saved before the comparison.
    """
    regs = {r: dict.get(lift.regs, r) for r in VOLATILE}
    obj_class, element = object(), object()
    obj = expected = None
    compared = False
    for ins in instructions:
        dest, src = ins.op0_register, ins.op1_register
        base = ins.memory_base
        if ins.mnemonic == Mnemonic.CMP:
            if (compared or ins.memory_displacement != KLASS_ELEMENT_CLASS or
                    not RegisterExt.is_gpr64(base) or not RegisterExt.is_gpr64(src) or
                    regs.get(reg_name(base)) is not obj_class or regs.get(reg_name(src)) is not element):
                return None
            compared = True
            continue
        if ins.mnemonic != Mnemonic.MOV or dest not in (IReg.RAX, IReg.RCX, IReg.RDX):
            return None
        if RegisterExt.is_gpr64(src) and dest == IReg.RCX:
            reg = reg_name(src)
            regs['RCX'] = regs[reg] if reg in regs else dict.get(lift.regs, reg)
            continue
        if not RegisterExt.is_gpr64(base) or compared:
            return None
        reg = reg_name(base)
        value = regs[reg] if reg in regs else dict.get(lift.regs, reg)
        if not isinstance(value, Expr) or value._unk or not value.ty or value.ty[1] & (1 << 29):
            return None
        if not ins.memory_displacement and obj is None and lift.il._type_enum(value.ty) == 0x1c:
            obj = value
            regs[reg_name(dest)] = obj_class
        elif (ins.memory_displacement == KLASS_ELEMENT_CLASS and expected is None and value.kind == 'klass' and
              value.text == 'typeof(%s)' % lift.il.type_name(value.ty)):
            expected = value
            regs[reg_name(dest)] = element
        else:
            return None
    if compared and obj and obj.kind == 'obj' and obj.text.isidentifier() and expected:
        return regs, obj, expected
    return None


def _unbox_args(lift, seq, regs, obj, expected=None):
    """Follow the success and failure arguments independently."""
    state = regs.copy()
    for i in seq:
        if (i.mnemonic != Mnemonic.MOV or not RegisterExt.is_gpr64(i.op1_register) or
                i.op0_register not in ((IReg.RCX, IReg.RDX) if expected else (IReg.RCX,))):
            return False
        source = reg_name(i.op1_register)
        state[reg_name(i.op0_register)] = state[source] if source in state else dict.get(lift.regs, source)
    return state['RCX'] is obj and (expected is None or state['RDX'] is expected)


def checked_unbox(lift, blocks, block, skip, pos):
    """Prove UnBox(obj, expected), its failure call and the use of the pointer."""
    if (lift.meta.version != 31 or block.term[0] != 'jcc' or
            block.insns[-1].mnemonic != Mnemonic.JNE or min(block.term[1:]) < 0):
        return None
    fail, use = (blocks[p] for p in block.term[1:])
    if (len({block.bid, fail.bid, use.bid}) != 3 or use.preds != [block.bid] or
            fail.term[0] not in ('abort', 'stop') or not fail.insns or len(use.insns) < 2):
        return None
    match = _unbox_inputs(lift, block.insns[pos:-1])
    if not match:
        return None
    regs, obj, expected = match
    if not _nonnull(blocks, block, obj, skip):
        return None
    ty = expected.ty
    te = lift.il._type_enum(ty)
    if te == 0x11:
        if not 0 <= ty[0] < len(lift.meta.typedefs):
            return None
        td = lift.meta.typedefs[ty[0]]
        if not td.is_valuetype or td.generic_container != -1:
            return None
    elif not 2 <= te <= 13:
        return None
    failure = fail.insns[:-1] if fail.insns[-1].mnemonic == Mnemonic.INT3 else fail.insns
    if not 1 <= len(failure) <= 3 or not failure[-1].is_call_near:
        return None
    raise_va = failure[-1].near_branch_target
    offset = int(not use.insns[0].is_call_near)
    call = use.insns[offset]
    if (lift.rt_names.get(raise_va) != 'raise_InvalidCastException' or not lift._unregistered(raise_va) or
            not _unbox_args(lift, failure[:-1], regs, obj, expected) or
            not _unbox_args(lift, use.insns[:offset], regs, obj) or not call.is_call_near or
            call.near_branch_target != lift.rt_unbox):
        return None
    first = offset + 1
    restored = set()
    while first < len(use.insns):
        read = use.insns[first]
        if (read.mnemonic != Mnemonic.MOV or read.memory_base != IReg.RSP or
                not RegisterExt.is_gpr64(read.op0_register) or reg_name(read.op0_register) in VOLATILE or
                read.op0_register in (IReg.RSP, IReg.RBP)):
            break
        restored.add(read.op0_register)
        first += 1
    else:
        return None
    chain = block.insns[pos:] + use.insns[:first+1]
    if (any(i.ip in skip or i.memory_index or i.has_segment_prefix or i.has_lock_prefix or
            i.has_rep_prefix or i.has_repne_prefix for i in (*chain, *fail.insns)) or
            any(a.next_ip != b.ip for seq in (chain, fail.insns) for a,b in zip(seq, seq[1:])) or
            read.memory_base != IReg.RAX or read.op0_register in (IReg.RSP, IReg.RBP)):
        return None
    value = Expr('(%s)(%s)' % (lift.il.type_name(ty), obj.text), ty, lift._ty_kind(ty))
    size = lift.il._sf_field_size(ty, 0)
    if te == 17 and size and size > 8 and lift.il._closed_type_key(lift.slot_types.get('__ret')) == lift.il._closed_type_key(ty):
        from il2cpp.sret_copy import return_transfer
        transfer = return_transfer(lift, use.insns, first, size)
        if transfer and transfer[1] not in restored and reg_name(transfer[1]) not in VOLATILE:
            return value, use.insns[:offset+1] + use.insns[first:transfer[0]+1], True
    width, disp = MemorySizeExt.size(read.memory_size), read.memory_displacement
    if disp or size != width:
        field = _own_field(lift.il, td, disp + 16, width) if te == 0x11 else None
        if not field or field[1][1] & (1 << 29):
            return None
        te = lift.il._type_enum(field[1])
    if te in (12, 13):
        if not RegisterExt.is_xmm(read.op0_register) or read.mnemonic != (Mnemonic.MOVSS if te == 12 else Mnemonic.MOVSD):
            return None
    elif read.mnemonic in (Mnemonic.CMP, Mnemonic.TEST):
        if not 3 <= te <= 11 or IReg.RAX in (RegisterExt.full_register(read.op0_register),
                                             RegisterExt.full_register(read.op1_register)):
            return None
    elif (read.mnemonic not in (Mnemonic.MOV, Mnemonic.MOVZX, Mnemonic.MOVSX, Mnemonic.MOVSXD) or
          not RegisterExt.is_gpr(read.op0_register) or RegisterExt.size(read.op0_register) not in (4, 8) or
          RegisterExt.full_register(read.op0_register) in (IReg.RSP, IReg.RBP)):
        return None
    if read.op0_register not in (IReg.EAX, IReg.RAX) and not _dead_at(
            blocks, use.bid, {IReg.RAX}, lift=lift, first=first+1):
        return None
    # Replay the load or comparison through a typed reference to the
    # snapshot. The original box cannot be mutated or observed through it.
    return value, use.insns[:offset+1], False
