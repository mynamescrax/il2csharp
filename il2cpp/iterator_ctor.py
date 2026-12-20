"""Recover inlined Int32 field constructors and iterator captures."""
import re

from il2cpp.awaiter import _object_new_abi
from il2cpp.binary import PE
from il2cpp.metadata import source_params
from il2cpp.names import safe_ident
from il2cpp.prelude import HAVE_ICED
from il2cpp.shared_action import _plain_return
from il2cpp.sret_copy import _own_field

if HAVE_ICED:
    from iced_x86 import Decoder, MemorySizeExt, Mnemonic as M, OpKind as K, Register as R, RegisterExt
    from il2cpp.stack_local_frame import _slot_move


def _plain(seq):
    return not any(i.has_segment_prefix or i.has_lock_prefix or i.has_rep_prefix or
                   i.has_repne_prefix or i.memory_index!=R.NONE for i in seq)


def _rr(i,mn,dst,src): return i.mnemonic==mn and i.op0_register==dst and i.op1_register==src


def _sp(i,mn):
    return i.mnemonic==mn and i.op0_register==R.RSP and i.op1_kind==K.IMMEDIATE8TO64 and i.immediate8to64==0x20


def _field_constructor(il, td, base_call):
    """Map each disjoint private write to its Int32 argument or a literal."""
    chain = il.base_chain_tds(td.index)
    if (len(chain) < 2 or il.typedef_full(chain[-1]) != 'System.Object' or not _plain_return(il, base_call) or
            any(il.meta.typedefs[i].generic_container != -1 or il.meta.typedefs[i].flags & 0x18 == 0x10
                for i in chain[:-1])):
        return None

    def only_ctor(owner):
        rows = [il.meta.methods[j] for j in il.meta.type_methods(owner) if il.meta.methods[j].name == '.ctor']
        if len(rows) == 1 and ('method', rows[0].index) in il.addr_candidates.get(rows[0].addr, ()):
            return rows[0]
        return None

    ctor, root = only_ctor(td), only_ctor(il.meta.typedefs[chain[-1]])
    if (not root or root.addr != base_call or root.is_static or root.param_count or
            not ctor or ctor.is_static or ctor.generic_container != -1 or ctor.flags & 7 != 6 or
            not 1 <= ctor.param_count <= 3 or not 0 <= ctor.return_type < len(il.types) or
            il._closed_type_key(il.types[ctor.return_type]) != (1, 0)):
        return None
    ps = il.meta.method_params(ctor)
    if len(ps) != ctor.param_count or any(not 0 <= p.type < len(il.types) or
            il._closed_type_key(il.types[p.type]) != (8, 0) for p in ps):
        return None
    start, end = il.function_extent(ctor.addr)
    if start != ctor.addr or not 0 < end - start <= 128 or not il.bin.is_exec_va(start):
        return None
    raw = il.bin.read(start, end - start) or b''
    seq = list(Decoder(64, raw, ip=start))
    if len(raw) != end - start or len(seq) < 12 or not _plain(seq):
        return None
    # Home saves use the incoming shadow space. A single push and 0x20
    # allocation put each restore 0x28 above its original displacement.
    saved = {}
    k = 0
    while k < len(seq) and (save := _slot_move(seq[k])):
        reg, off, size = save
        if size != 8 or off not in (8, 16, 24, 32) or reg in saved or off in saved.values():
            return None
        saved[reg] = off
        k += 1
    if k + 5 >= len(seq):
        return None
    push, sub = seq[k:k + 2]
    add, pop, ret = seq[-3:]
    if (push.mnemonic != M.PUSH or push.op0_register not in (R.RBX, R.RDI, R.RSI) or
            push.op0_register in saved or not _sp(sub, M.SUB) or not _sp(add, M.ADD) or
            pop.mnemonic != M.POP or pop.op0_register != push.op0_register or ret.mnemonic != M.RET or ret.op_count):
        return None
    inputs = {reg: i for i, reg in enumerate((R.EDX, R.R8D, R.R9D)[:len(ps)])}
    preserved = {}
    receiver = None
    called = zeroed = False
    effects = {}
    for i in seq[k + 2:-3]:
        if not called:
            if _rr(i, M.XOR, R.EDX, R.EDX):
                inputs.pop(R.EDX, None)
                zeroed = True
            elif i.is_call_near and i.near_branch_target == base_call and receiver and zeroed:
                called = True
            elif i.mnemonic == M.MOV and i.op0_kind == i.op1_kind == K.REGISTER:
                reg = RegisterExt.full_register(i.op0_register)
                if (reg != push.op0_register and reg not in saved) or reg in preserved or reg == receiver:
                    return None
                if i.op1_register == R.RCX and i.op0_register == reg and receiver is None:
                    receiver = reg
                elif i.op1_register in inputs and RegisterExt.is_gpr32(i.op0_register):
                    preserved[reg] = inputs[i.op1_register]
                else:
                    return None
            else:
                return None
            continue
        reload = _slot_move(i, load=True)
        if reload:
            reg, off, size = reload
            if reg not in saved or size != 8 or off != saved.pop(reg) + 0x28:
                return None
            preserved.pop(reg, None)
            if reg == receiver:
                receiver = None
            continue
        if i.mnemonic != M.MOV or i.op0_kind != K.MEMORY or i.memory_base != receiver:
            return None
        off, width = i.memory_displacement, MemorySizeExt.size(i.memory_size)
        fields = [row for owner in chain[:-1] if (row := _own_field(il, il.meta.typedefs[owner], off, width))]
        if len(fields) != 1 or off in effects or (td.index, off) in getattr(il, '_hidden_fields', {}):
            return None
        field = fields[0]
        key = il._closed_type_key(field[1])
        if key == (8, 0) and i.op1_kind == K.REGISTER:
            source = preserved.get(RegisterExt.full_register(i.op1_register))
            if source is None:
                return None
        elif key == (2, 0) and i.op1_kind == K.IMMEDIATE8 and i.immediate8 in (0, 1):
            source = 'true' if i.immediate8 else 'false'
        else:
            return None
        effects[off] = (field[0][4:], width, source)
    if saved or not called or {v for _, _, v in effects.values() if isinstance(v, int)} != set(range(len(ps))):
        return None
    return effects


def _factory_arguments(block, token, effects):
    """All constructor writes must occur exactly once, including repeated inputs."""
    seq = block.insns
    if (block.term != ('ret',) or block.ret != token or len(block.stmts) != 1 + len(effects) or
            seq[-1].mnemonic != M.RET or seq[-1].op_count or not _plain(seq)):
        return None
    args, seen = {}, set()
    returned = restored = False
    for i in seq[6:-1]:
        if _rr(i, M.MOV, R.RAX, R.RBX) and not returned and not restored:
            returned = True
            continue
        if reload := _slot_move(i, load=True):
            restored |= reload[0] == R.RBX
            continue
        if _sp(i, M.ADD) or i.mnemonic == M.POP and i.op0_register in (R.RDI, R.RSI, R.RBX):
            if not returned or len(seen) != len(effects):
                return None
            continue
        off = i.memory_displacement
        if (restored or i.mnemonic != M.MOV or i.memory_base != R.RBX or i.op0_kind != K.MEMORY or
                off not in effects or off in seen):
            return None
        field, width, source = effects[off]
        line = block.stmts[len(seen) + 1]
        seen.add(off)
        match = re.fullmatch(re.escape(token + field) + r' = ([A-Za-z_]\w*|-?\d+);', line)
        if not match or MemorySizeExt.size(i.memory_size) != width or match[1] in (token, '_', 'unknown'):
            return None
        if isinstance(source, int):
            if i.op1_kind not in (K.REGISTER, K.IMMEDIATE32) or args.setdefault(source, match[1]) != match[1]:
                return None
        elif (i.op1_kind != K.IMMEDIATE8 or i.immediate8 != int(source == 'true') or match[1] != source):
            return None
    if returned and len(seen) == len(effects):
        return [args[k] for k in range(len(args))]
    return None


def _inlined_base(il, method, owner, block):
    """A direct Object() call can be the remainder of an inlined parent initializer."""
    if (method.is_static or method.declaring != owner.index or owner.is_valuetype or
            owner.generic_container != -1 or owner.flags & 0x18 == 0x10 or block.preds or
            not block.is_entry or block.term != ('ret',) or block.stmts.count('base..ctor();') != 1):
        return
    chain = il.base_chain_tds(owner.index)
    if len(chain) < 3:
        return
    calls = [i for i, ins in enumerate(block.insns) if ins.mnemonic == M.CALL]
    if len(calls) != 1 or not block.insns[calls[0]].is_call_near:
        return
    effects = _field_constructor(il, il.meta.typedefs[chain[1]], block.insns[calls[0]].near_branch_target)
    if not effects:
        return
    start = block.stmts.index('base..ctor();')
    writes = block.stmts[start+1:start+1+len(effects)]
    stores = [i for i in block.insns[calls[0]+1:] if i.op0_kind == K.MEMORY]
    if len(writes) != len(effects) or len(stores) < len(effects):
        return
    params = {safe_ident(p.name) for p in source_params(il.meta, method)
              if 0 <= p.type < len(il.types) and il._closed_type_key(il.types[p.type]) == (8, 0)}
    inputs = {name: name for name in params}
    for line in block.stmts[:start]:
        if re.fullmatch(r's_[0-9a-f]+ = v\d+;', line):
            continue
        wide = re.fullmatch(r'var (t\d+) = unchecked\(\(long\)\(int\)\((\w+)\)\);', line)
        if not wide or wide[2] not in params:
            return
        inputs['unchecked((int)(%s))' % wide[1]] = wide[2]
    args = {}
    for (off, (field, width, source)), ins, line in zip(effects.items(), stores, writes):
        lhs = 'this' + field + ' = '
        if (not line.startswith(lhs) or not line.endswith(';') or ins.mnemonic != M.MOV or
                ins.memory_index or ins.has_segment_prefix or ins.memory_displacement != off or
                MemorySizeExt.size(ins.memory_size) != width or (owner.index, off) in getattr(il, '_hidden_fields', {})):
            return
        value = line[len(lhs):-1]
        if isinstance(source, int):
            arg = inputs.get(value)
            if arg is None or args.setdefault(source, arg) != arg:
                return
        elif source != value:
            return
    ordered = ', '.join(args[i] for i in range(len(args)))
    block.stmts[start:start+len(effects)+1] = ['base..ctor(%s);' % ordered]


def fold_inlined_constructors(lift, owner, blocks, pads):
    il = lift.il
    if not HAVE_ICED or pads or not isinstance(getattr(il, 'bin', None), PE) or not il.bin.is64:
        return
    method = getattr(lift, '_current_method', None)
    if method and method.name == '.ctor' and len(blocks) == 1:
        _inlined_base(il, method, owner, blocks[0])
    for b in blocks:
        if b.succs or len(b.stmts) < 2 or len(b.insns) < 8:
            continue
        m = re.fullmatch(r'var (t\d+) = new (.+)\(\);', b.stmts[0])
        if not m:
            continue
        tok, tn = m.groups()
        seq = b.insns
        klass, alloc, zero, arg, save, base = seq[:6]
        if any(x.next_ip != z.ip for x, z in zip(seq, seq[1:])) or not _plain(seq):
            continue
        if (klass.mnemonic != M.MOV or klass.op0_register != R.RCX or klass.memory_base != R.RIP or
                not alloc.is_call_near or not base.is_call_near or not _object_new_abi(lift, alloc.near_branch_target) or
                not _rr(zero, M.XOR, R.EDX, R.EDX) or not _rr(arg, M.MOV, R.RCX, R.RAX) or
                not _rr(save, M.MOV, R.RBX, R.RAX)):
            continue
        usage = il.decode_slot(klass.ip_rel_memory_address) or {}
        n = usage.get('td')
        if (usage.get('kind') != 1 or n is None or not 0 <= n < len(il.meta.typedefs) or
                il._closed_type_key(usage.get('type')) != (0x12, n, 0) or il.type_name(usage['type']) != tn):
            continue
        td = il.meta.typedefs[n]
        if td.is_valuetype or td.generic_container != -1 or td.flags & 0xa0:
            continue
        effects = _field_constructor(il, td, base.near_branch_target)
        if not effects:
            continue
        args = _factory_arguments(b, tok, effects)
        if args is not None:
            b.stmts.clear()
            b.ret = f'new {tn}({", ".join(args)})'
            continue
        factory = len(b.stmts) == 3
        if (il.meta.version != 31 or len(seq) < 11 or len(b.stmts) not in (3, 4) or
                b.stmts[1:3] != [f'{tok}.<>1__state = 0;', f'{tok}.<>4__this = this;'] or
                (factory and (b.term != ('ret',) or b.ret != tok)) or (not factory and
                 (b.term != ('stop',) or b.stmts[3] != f'this.StartCoroutine({tok}) /* shared implementation */; return;'))):
            continue
        ref, state, value, capture, barrier = seq[6:11]
        if (not barrier.is_call_near or barrier.near_branch_target not in lift.rt_wbarrier or
                ref.mnemonic!=M.LEA or ref.op0_register!=R.RCX or ref.memory_base!=R.RBX or
                state.mnemonic!=M.MOV or state.memory_base!=R.RBX or state.op1_kind!=K.IMMEDIATE32 or state.immediate32!=0 or
                value.mnemonic!=M.MOV or value.op0_register!=R.RDX or value.op1_register!=R.RDI or capture.mnemonic!=M.MOV or
                capture.memory_base!=R.RBX or capture.op1_register!=R.RDI or ref.memory_displacement!=capture.memory_displacement): continue
        if il._nested_owner(n) != owner.index or not td.flags & 0x100 or not re.fullmatch(r'<[^<>]+>d__\d+', td.name):
            continue
        st=_own_field(il,td,state.memory_displacement,4); parent=_own_field(il,td,capture.memory_displacement,8)
        if (not st or st[0]!='this.<>1__state' or il._closed_type_key(st[1])!=(8,0) or
                not parent or parent[0]!='this.<>4__this' or il._closed_type_key(parent[1])!=(0x12,owner.index,0) or
                parent[1][1]&0x27!=6 or effects != {state.memory_displacement: ('.<>1__state', 4, 0)}): continue
        expr=f'new {tn}(0) {{ <>4__this = this }}'
        if factory:
            b.stmts.clear(); b.ret=expr
        else:
            b.stmts[:]=[f'this.StartCoroutine({expr}) /* shared implementation */; return;']
