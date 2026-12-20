"""Resolve a shared Win64 load leaf by its receiver layout, not by picking an owner."""
import re

from il2cpp.binary import PE
from il2cpp.csharp import FA_LITERAL, FA_STATIC, declares_member_name, field_attrs, source_field_name
from il2cpp.names import safe_ident
from il2cpp.prelude import HAVE_ICED
from il2cpp.runtime.registration import spec_indices
from il2cpp.sret_copy import _own_field
from il2cpp.text import reg_name

if HAVE_ICED:
    from iced_x86 import Decoder, MemorySizeExt, Mnemonic, OpKind, Register as R


def _signed_member(il, ty, offset, width):
    """A public, complete int or long inside a sequential value, possibly nested."""
    path = ''
    for _ in range(8):
        if (il._type_enum(ty) != 17 or not 0 <= ty[0] < len(il.meta.typedefs)
                or ty[1] & (1 << 29)):
            return None
        td = il.meta.typedefs[ty[0]]
        if not td.is_valuetype or td.is_enum or td.generic_container != -1:
            return None
        chain = il.instance_field_chain(td.index) or {}
        pos = max((p for p in chain if p <= offset + 16), default=None)
        if pos is None:
            return None
        ti = chain[pos][1]
        ty = il.types[ti] if 0 <= ti < len(il.types) else None
        size = il._sf_field_size(ty, 0)
        if (not size or ty[1] & 7 != 6 or not _own_field(il, td, pos, size)
                or not chain[pos][0].isidentifier()):
            return None
        offset -= pos - 16
        if offset + width > size:
            return None
        path += '.' + chain[pos][0]
        if not offset and width == size and il._closed_type_key(ty) == (8 if width == 4 else 10, 0):
            return path
    return None


def shared_struct_read(lift, target, candidates, args, xmm):
    """An instance method and a static wrapper can fold to the same field-only leaf.
    Prove the native result on an exact stack copy without choosing either name.
    """
    if (not candidates or len(candidates) < 2 or len(args) < 2 or not args[0] or
            args[0].kind != 'ptr' or args[0]._unk or args[0]._stack_offset is None or
            not args[1] or args[1]._unk or args[1].kind != 'int' or args[1].text != '0'):
        return None
    home = args[0]._stack_offset
    name = lift.stack_map.get(home)
    ty = lift.slot_types.get(name)
    il = lift.il
    if (not name or args[0].text != '&' + name or not ty or il._type_enum(ty) != 17 or
            ty[1] & (1 << 29) or not lift.bin.is_exec_va(target) or
            any(e and not e._unk and not lift._IDENTITY_PURE_ARG.fullmatch(e.text) for e in (*args[2:], *xmm))):
        return None
    size = il._sf_field_size(ty, 0)
    value = dict.get(lift.regs, f'!mem:{home}:{size}')
    if not size or size <= 8 or not value or value._unk or value.text != name or value.ty != ty:
        return None
    rt = il.shared_return_type(target)
    if il._closed_type_key(rt) not in ((8, 0), (10, 0)):
        return None
    for kind, mi in candidates:
        if kind != 'method' or not 0 <= mi < len(il.meta.methods):
            return None
        m = il.meta.methods[mi]
        if (m.addr != target or m.generic_container != -1 or m.param_count != int(m.is_static)
                or not 0 <= m.declaring < len(il.meta.typedefs) or il.meta.typedefs[m.declaring].generic_container != -1):
            return None
        if m.is_static:
            params = il.meta.method_params(m)
            if (len(params) != 1 or not 0 <= params[0].type < len(il.types) or
                    il._closed_type_key(il.types[params[0].type]) != il._closed_type_key(ty)):
                return None
        elif m.declaring != ty[0]:
            return None
    dest = R.RAX if il._type_enum(rt) == 10 else R.EAX
    parts = []
    for ins in Decoder(64, lift.bin.read(target, 96) or b'', ip=target):
        if ins.ip != target and ins.ip in il.addr_candidates:
            return None
        if ins.mnemonic == Mnemonic.RET and not ins.op_count and parts:
            return 'unchecked(' + ' + '.join(parts) + ')', rt
        extend = not parts and ins.mnemonic == Mnemonic.MOVSXD and dest == R.RAX
        if (not extend and ins.mnemonic != (Mnemonic.ADD if parts else Mnemonic.MOV) or
                ins.op0_register != dest or ins.op1_kind != OpKind.MEMORY or
                ins.memory_base != R.RCX or ins.memory_index or ins.has_segment_prefix or ins.has_lock_prefix):
            return None
        width = MemorySizeExt.size(ins.memory_size)
        if width != (4 if extend or dest == R.EAX else 8) or ins.memory_displacement + width > size:
            return None
        member = _signed_member(il, ty, ins.memory_displacement, width)
        if not member:
            return None
        parts.append(('(long)' if extend else '') + name + member)
    return None


def saved_fp_consumers(blocks):
    """Find a direct call's XMM0 result saved across a second call.

    Inspect only one straight-line block: clear the hidden argument, restore
    the receiver from a nonvolatile register and save XMM0 into XMM6..15.
    The producer's return signature and the consumer's field proof are
    checked during lifting, when the receiver value is available.
    """
    sites = {}
    for block in blocks:
        ins = block.insns
        for j in range(4, len(ins)):
            consumer = ins[j]
            if consumer.mnemonic != Mnemonic.CALL or consumer.op0_kind != OpKind.NEAR_BRANCH64:
                continue
            producer, clear, receiver, save = ins[j-4:j]
            if (producer.mnemonic == Mnemonic.CALL and producer.op0_kind == OpKind.NEAR_BRANCH64
                    and clear.mnemonic == Mnemonic.XOR and clear.op0_register == clear.op1_register == R.EDX
                    and receiver.mnemonic == Mnemonic.MOV and receiver.op0_register == R.RCX
                    and receiver.op1_register in (R.RBX, R.RBP, R.RSI, R.RDI, R.R12, R.R13, R.R14, R.R15)
                    and save.mnemonic == Mnemonic.MOVAPS and save.op1_register == R.XMM0
                    and R.XMM6 <= save.op0_register <= R.XMM15
                    and all(ins[k].next_ip == ins[k+1].ip for k in range(j-4, j))):
                sites[producer.ip] = (consumer.near_branch_target, reg_name(receiver.op1_register))
    return sites


def whole_field_at(il, receiver, off, width):
    """One non-overlapping storage row for the entire native byte range."""
    if off < 0x10 or width<=0:
        return None
    meta = il.meta
    chain = il.base_chain_tds(receiver)
    if not chain or meta.typedefs[chain[-1]].parent >= 0:
        return None
    match = None
    for ti in chain:
        td = meta.typedefs[ti]
        if td.is_valuetype or td.generic_container != -1 or td.flags & 0x18 == 0x10:
            return None
        offsets = il.field_offsets[ti] if ti < len(il.field_offsets) else None
        for k, fi in enumerate(meta.type_fields(td)):
            f = meta.fields[fi]
            if not 0 <= f.type < len(il.types) or not il.types[f.type]:
                return None
            if field_attrs(il, f) & (FA_LITERAL | FA_STATIC):
                continue
            if not offsets or k >= len(offsets) or offsets[k] < 0x10 or not 0 <= f.type < len(il.types):
                return None
            pos, ty = offsets[k], il.types[f.type]
            if pos >= off + width:
                continue
            size = il._sf_field_size(ty, 0)
            if not size or size < 0:
                return None
            if pos + size > off:
                if match or pos != off or size != width or ty[1] & (1 << 29):
                    return None
                match = (ti, fi, ty)
    return match


def reference_field_at(il, receiver, off, *, constructed=False):
    match=whole_field_at(il,receiver,off,8)
    if not match:return None
    ty=match[2]
    if il._type_enum(ty)!=0x12:
        k=il._closed_type_key(ty) if constructed and il._type_enum(ty)==0x15 else None
        if not k or k[1][0]!=0x12 or k[1][-1] or k[-1]:return None
    return match


def _read(il, addr, receiver):
    # The load leaf proves the displacement; field layout proves the storage.
    if not il.bin.is_exec_va(addr):
        return None
    code = il.bin.read(addr, 5)
    if not code or len(code) != 5 or code[:3] != b'\x48\x8b\x41' or code[4] != 0xc3:
        return None
    match = reference_field_at(il,receiver,int.from_bytes(code[3:4], 'little', signed=True))
    if not match:
        return None
    meta = il.meta
    chain = il.base_chain_tds(receiver)
    owner, fi, ty = match
    # `base` resolves on the immediate parent. Avoid hidden members on
    # intervening classes, and don't assume that a private field is visible.
    if owner not in chain[:2]:
        return None
    own = owner == receiver
    field = meta.fields[fi]
    vis = field_attrs(il, field) & 7
    head = 'this.' if own else 'base.'
    # The load alone gives its bits, not a managed return ABI. Require a
    # matching set of receiver-chain MethodDefs: every such owner consumes
    # just this and returns the reference stored in this exact field.
    applicable = [meta.methods[mi] for kind, mi in il.addr_candidates[addr]
                  if kind == 'method' and meta.methods[mi].declaring in chain]
    if not applicable:
        return None
    for m in applicable:
        if (m.is_static or m.param_count or m.generic_container != -1 or m.addr != addr or
                not 0 <= m.return_type < len(il.types)):
            return None
        rt = il.types[m.return_type]
        if not rt or rt[1] & (1 << 29) or il._type_enum(rt) != 0x12 or rt[0] != ty[0]:
            return None
    if own or vis in (4, 5, 6):
        return head + safe_ident(source_field_name(il, fi)), ty

    # A private auto-property backing field can still be read from a derived
    # class through its accessible nonvirtual getter if its body is exactly
    # the load above. Other same-address getters don't establish its name.
    backing = re.fullmatch(r'<([A-Za-z_]\w*)>k__BackingField', field.name)
    if not backing:
        return None
    name = backing[1]
    td = meta.typedefs[owner]
    props = [pr for pr in meta.properties[td.property_start:td.property_start + td.property_count]
             if meta.getstr(pr[0]) == name]
    if len(props) != 1 or not 0 <= props[0][1] < td.method_count:
        return None
    mi = td.method_start + props[0][1]
    m = meta.methods[mi]
    if (('method', mi) not in il.addr_candidates[addr] or m.declaring != owner or
            m.name != 'get_' + name or m.flags & 0x40 or (m.flags & 7) not in (4, 5, 6)):
        return None
    return head + safe_ident(name), ty


def _scratch_lane(lift, e):
    """Pure floating arithmetic on already bound locals/struct fields only.

    A packed Expr prints `?` even when one of its hidden lanes contains a
    deferred property read. Inspect all four lanes before discarding it.
    No dereferences, getters, indexers, user operators or calls qualify.
    """
    if e.text == '?' and e.kind == 'bits':
        parts = getattr(e, '_parts', ())
        return len(parts) == 4 and all(
            off == 4*i and start == 0 and width == 4 and lane.kind == 'float' and
            _scratch_lane(lift, lane) for i,(off,lane,start,width) in enumerate(parts))
    if e.kind != 'float' or not e.text or len(e.text) > 256:
        return False
    # A flat product/sum of float locals has no overflow or conversion effects.
    atoms = re.split(r' [*+\-] ', e.text)
    il = lift.il
    for atom in atoms:
        m = re.fullmatch(r'(t\d+)(?:\.([xyzw]))?', atom)
        if not m: return False
        ty = getattr(lift, '_var_types', {}).get(m[1])
        if not ty: return False
        key = il._closed_type_key(ty)
        if not m[2]:
            if key != (0x0c,0): return False
            continue
        if key != (0x11,ty[0],0) or not 0 <= ty[0] < len(il.meta.typedefs): return False
        td = il.meta.typedefs[ty[0]]
        if not td.is_valuetype or td.generic_container != -1: return False
        fields = [il.meta.fields[fi] for fi in il.meta.type_fields(td) if source_field_name(il,fi) == m[2]]
        if len(fields) != 1: return False
        field, = fields
        if (field_attrs(il,field) & (FA_LITERAL | FA_STATIC | 7) != 6 or
                not 0 <= field.type < len(il.types) or il._closed_type_key(il.types[field.type]) != (0x0c,0)):
            return False
    return True


def shared_field_read(lift, addr, args, xmm):
    il = lift.il
    current = getattr(lift, '_current_method', None)
    recv = args[0] if args else None
    if (not isinstance(getattr(il, 'bin', None), PE) or not il.bin.is64 or current is None or
            current.is_static or not recv or recv.kind != 'obj' or recv._unk or recv.text != 'this' or
            not recv.ty or il._type_enum(recv.ty) != 0x12 or recv.ty[1] & (1 << 29) or
            recv.ty[0] != current.declaring or len(il.addr_candidates.get(addr, ())) < 2):
        return None
    # Dropping stale ABI slots must not discard an unevaluated expression.
    for extra in args[1:4]:
        if extra and not extra._unk and not re.fullmatch(r'[A-Za-z_]\w*|-?\d+(?:\.\d+)?[fd]?', extra.text or ''):
            return None
    for extra in xmm:
        if (extra and not extra._unk and not re.fullmatch(r'[A-Za-z_]\w*|-?\d+(?:\.\d+)?[fd]?', extra.text or '') and
                not _scratch_lane(lift, extra)):
            return None
    cache = il.__dict__.setdefault('_shared_field_reads', {})
    key = (addr, current.declaring)
    if key not in cache:
        cache[key] = _read(il, *key)
    return cache[key]


# One complete Win64 forwarder: read this's field into RCX, throw on a null
# reference, otherwise restore the stack and return the shared leaf's RAX.
_NESTED_TAIL = re.compile(rb'\x48\x83\xec\x28\x48\x8b\x49(.)\x48\x85\xc9\x74\x0b'
                          rb'\x33\xd2\x48\x83\xc4\x28\xe9(.{4})\xe8(.{4})\xcc', re.S)


def nested_field_tail(lift, ins, args):
    il = lift.il
    m = getattr(lift, '_current_method', None)
    if (not isinstance(getattr(il, 'bin', None), PE) or not il.bin.is64 or not m or m.is_static or
            m.param_count or m.generic_container != -1 or not 0 <= m.return_type < len(il.types) or
            ins.ip != m.addr + 19 or len(args) != 2 or args[1] != '0'):
        return None
    helper = il.meta.typedefs[m.declaring]
    outer = il._nested_owner(helper.index)
    if (outer is None or helper.is_valuetype or helper.generic_container != -1 or
            il.function_extent(m.addr) != (m.addr, m.addr + 30) or il.eh_regions(m.addr)):
        return None
    match = _NESTED_TAIL.fullmatch(il.bin.read(m.addr, 30) or b'')
    if not match:
        return None
    def target(group):
        return m.addr + match.end(group) + int.from_bytes(match[group], 'little', signed=True)
    addr, null = target(2), target(3)
    if (addr != ins.near_branch_target or
            lift._named_raise_throw(null, lift._call_name(null)) != 'System.NullReferenceException'):
        return None
    parent = _own_field(il, helper, int.from_bytes(match[1], 'little', signed=True), 8)
    if (not parent or parent[0] != args[0] or il._closed_type_key(parent[1]) != (0x12, outer, 0)):
        return None
    # _read proves the immediate base's accessible nonvirtual getter or
    # accessible field. C# extends the enclosing type's protected access to
    # a nested helper, but only through a receiver of the enclosing type.
    field = _read(il, addr, outer)
    if not field or not field[0].startswith('base.') or il._closed_type_key(field[1]) != il._closed_type_key(il.types[m.return_type]):
        return None
    member = field[0][5:]
    if declares_member_name(il, il.meta.typedefs[outer], member):
        return None
    return '%s.%s /* shared field read */' % (parent[0], member)


def _generic_object_ctor(il, entry, parent):
    """No fields touched; the only operation is Object..ctor(this, null)."""
    from il2cpp.shared_action import _plain_return
    raw = il.bin.read(entry, 7) or b''
    if len(raw) != 7 or raw[:2] not in (b'\x33\xd2', b'\x31\xd2') or raw[2] != 0xe9:
        return False
    target = entry + 7 + int.from_bytes(raw[3:], 'little', signed=True)
    if not _plain_return(il, target):
        return False
    ctors = [il.meta.methods[i] for i in il.meta.type_methods(il.meta.typedefs[parent])
             if il.meta.methods[i].name == '.ctor' and not il.meta.methods[i].param_count]
    return (len(ctors) == 1 and ctors[0].addr == target and not ctors[0].is_static and
            il._closed_type_key(il._sf_ty_of(ctors[0].return_type)) == (1, 0) and
            ('method', ctors[0].index) in il.addr_candidates.get(target, ()))


def _crt_copy(b, entry):
    """Identify the MSVC size dispatch and its 0/1/2/4/8-byte copy leaves."""
    raw = b.read(entry, 46) or b''
    if (len(raw) != 46 or raw[:6] != bytes.fromhex('488bc1 4c8d15') or
            entry + 10 + int.from_bytes(raw[6:10], 'little', signed=True) != b.image_base or
            raw[10:16] != bytes.fromhex('4983f80f 0f87') or raw[32:36] != bytes.fromhex('478b8c82') or
            raw[40:] != bytes.fromhex('4d03ca 41ffe1')):
        return False
    table = b.image_base + int.from_bytes(raw[36:40], 'little')
    if b.va2off(table, 16 * 4) is None:
        return False
    for n, copy in ((0, 'c3'), (1, '0fb60a8808c3'), (2, '0fb70a668908c3'),
                    (4, '8b0a8908c3'), (8, '488b0a488908c3')):
        addr = b.image_base + b.dword(table + 4 * n)
        if not b.is_exec_va(addr) or b.read(addr, len(copy) // 2) != bytes.fromhex(copy):
            return False
    return True


def _shared_var_getter(lift, entry, image, td, var):
    """Fully shared v31: RGCTX[0].fields[0] -> scratch -> hidden T result.
    RGCTX[1] supplies T's size. This ABI puts the receiver before the result.
    """
    il, b = lift.il, lift.bin
    context = il.class_context(image, td.token)
    if not context or len(context) != 2 or il._type_enum(context[0]) != 0x15 or context[1] != var:
        return False
    owner, args = il._generic_parts(context[0][0])
    if il._closed_type_key(owner) != (0x12, td.index, 0) or tuple(args or ()) != (var,):
        return False
    if il.function_extent(entry) != (entry, entry + 168):
        return False
    raw = b.read(entry, 168) or b''
    # No alternate stores or calls: save the receiver/result, load T's size,
    # allocate its aligned stack home, and fetch the first FieldInfo.
    if (raw[:78] != bytes.fromhex(
            '4055 4883ec20 488d6c2420 498b4020 48895d10 48897518 488bf2 48897d20 '
            '4c8b88c0000000 4c897528 4c8bf1 498b4108 8bb8fc000000 488d470f 483bc7 770a '
            '48b8f0ffffffffffff0f 4883e0f0 e8') or
            raw[82:115] != bytes.fromhex('482be0 498b4020 488b88c0000000 488d5c2420 488b11 498bce 488b9280000000 e8') or
            raw[119:129] != bytes.fromhex('4c8bc7 488bd0 488bcb e8') or
            raw[133:143] != bytes.fromhex('4c8bc7 488bd3 488bce e8') or
            raw[147:] != bytes.fromhex('488b5d10 488b7518 488b7d20 4c8b7528 488be5 5d c3')):
        return False
    from il2cpp.runtime.helpers import relative32
    if not lift._is_stack_probe(relative32(entry, raw, 82)):
        return False
    field = lift._native_entry(relative32(entry, raw, 119))
    copy = lift._native_entry(relative32(entry, raw, 133))
    if not field or not copy or copy != lift._native_entry(relative32(entry, raw, 147)):
        return False
    # Field::GetInstanceFieldDataPointer: add offset, unbox only value types.
    return (b.read(field, 27) == bytes.fromhex('488b4210 4c634218 4c03c1 83782800 498d48f0 490f4dc8 488bc1 c3')
            and _crt_copy(b, copy))


def generic_member_body(lift, m, td):
    """An open MethodDef has no address of its own. Require every registered
    specialization to prove the same constructor or single-field load."""
    il, meta = lift.il, lift.meta
    if (not HAVE_ICED or meta.version != 31 or td.generic_container < 0 or td.is_valuetype or
            td.flags & 0x30 or m.is_static or m.param_count or m.generic_container != -1 or
            m.declaring != td.index or not 0 <= td.generic_container < len(meta.generic_containers)):
        return None
    indices = spec_indices(il).get(m.index)
    chain = il.base_chain_tds(td.index)
    if not indices or len(chain) != 2 or il.typedef_full(chain[1]) != 'System.Object':
        return None
    owner, count, method, first = meta.generic_containers[td.generic_container]
    if owner != td.index or method or count != 1 or not 0 <= first < len(meta.generic_parameters):
        return None
    ctor = m.name == '.ctor'
    rt = il._sf_ty_of(m.return_type)
    if ctor:
        if il._closed_type_key(rt) != (1, 0):
            return None
    else:
        if td.field_count != 1 or not 0 <= td.field_start < len(meta.fields):
            return None
        field = meta.fields[td.field_start]
        ty = il._sf_ty_of(field.type)
        if (not rt or not ty or rt != (first, 0x13 << 16) or (ty[0], ty[1] & ~0xffff) != rt or
                field_attrs(il, field) & (FA_LITERAL | FA_STATIC) or meta.generic_parameters[first][0] != td.generic_container):
            return None
    concrete = False
    for si, index in indices.items():
        if not 0 <= index < il.generic_method_pointers_count:
            return None
        addr = il.bin.qword(il.generic_method_pointers + index * 8)
        _, ci, gi = il.method_specs[si]
        args = il._method_spec_type_args(ci)
        if (not addr or gi != -1 or not args or len(args) != 1 or not il.bin.is_exec_va(addr) or
                ('generic', si) not in il.addr_candidates.get(addr, ())):
            return None
        if ctor:
            if not _generic_object_ctor(il, addr, chain[1]):
                return None
            continue
        key = il._closed_type_key(args[0])
        if (key and key[0] == 0x11 and not key[-1] and 0 <= key[1] < len(meta.typedefs) and
                il.typedef_full(key[1]) == 'Unity.IL2CPP.Metadata.__Il2CppFullySharedGenericType'):
            if not _shared_var_getter(lift, addr, m.image, td, rt):
                return None
            continue
        if not key or key[-1] or key[0] not in (8, 9, 10, 11, 14, 18, 28):
            return None
        load = bytes.fromhex('8b4110c3' if key[0] in (8, 9) else '488b4110c3')
        if il.bin.read(addr, len(load)) != load:
            return None
        concrete = True
    if ctor:
        return []
    if concrete:
        return ['return this.%s;' % source_field_name(il, td.field_start)]
    return None
