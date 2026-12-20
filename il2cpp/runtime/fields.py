from il2cpp.prelude import *  # noqa: F401,F403
from bisect import bisect_right
from il2cpp.common import csharp_type_name
from il2cpp.x64 import direct_entry
from il2cpp.csharp import FA_HASRVA, FA_LITERAL, FA_STATIC, declared_member_names, field_attrs, source_field_name
from il2cpp.names import safe_ident
from il2cpp.runtime.meta import meta_lit_repr


def _storage_name(il, fi):
    # Preserve the backing-field marker through expression binding. The
    # existing late member fold removes it after evaluation order is fixed.
    name = source_field_name(il, fi)
    raw = il.meta.fields[fi].name
    if name != raw and raw.startswith('<') and raw.endswith('>k__BackingField'):
        # A non-ASCII inner name is already escaped (and still carries the
        # marker), so wrapping it again would produce
        # `<<_u..>k__BackingField>k__BackingField`, which no later fold sees.
        if name.startswith('<') and name.endswith('>k__BackingField'):
            return name
        return '<' + name + '>k__BackingField'
    return name


class _FieldsMixin:
    USG_KINDS = {1: 'TypeInfo', 2: 'Il2CppType', 3: 'MethodDef', 4: 'FieldInfo',
                 5: 'StringLiteral', 6: 'MethodRef', 7: 'FieldRva'}

    def field_rva_data(self, fi):
        """A HasFieldRVA payload is fixed-width storage, even in compressed metadata."""
        if not 0 <= fi < len(self.meta.fields):
            return None
        field = self.meta.fields[fi]
        default = self.meta.field_default_values.get(fi)
        attrs = field_attrs(self, field)
        if not default or attrs & (FA_STATIC | FA_HASRVA | FA_LITERAL) != FA_STATIC | FA_HASRVA:
            return None
        data_type, offset = default
        ty = self._sf_ty_of(field.type)
        key = self._closed_type_key(ty)
        if not key or key[-1] or self._closed_type_key(self._sf_ty_of(data_type)) != key:
            return None
        size = self._sf_field_size(ty, 0)
        if not size or size < 0 or not 0 <= offset <= self.meta.tsize('fieldAndParameterDefaultValueData') - size:
            return None
        start = self.meta.dv_off + offset
        if start < 0 or start + size > len(self.meta.d):
            return None
        return memoryview(self.meta.d)[start:start + size]

    def _field_usage(self, idx, rva):
        refs = getattr(self.meta, 'field_refs', ())
        if not 0 <= idx < len(refs):
            return None
        ti, local = refs[idx]
        ty = self._sf_ty_of(ti)
        owner = self.td_of_ty(ty)
        if owner is None or ty[1] & (1 << 29):
            return None
        td = self.meta.typedefs[owner]
        fi = td.field_start + local
        if not (0 <= local < td.field_count and 0 <= fi < len(self.meta.fields)):
            return None
        field = self.meta.fields[fi]
        if rva and self.field_rva_data(fi) is None:
            return None
        text = '%s.%s' % (self.type_name(ty), _storage_name(self, fi))
        return {'field': fi, 'ftype': field.type, 'text': '&' + text if rva else text}

    def decode_slot(self, slot_va) -> Optional[dict]:
        """Decode a lazy metadata usage slot; returns annotation dict."""
        cache = self.__dict__.setdefault('_slot_cache', {})
        if slot_va in cache:
            return cache[slot_va]
        legacy = getattr(getattr(self, 'meta', None), 'version', 31) < 27
        q = getattr(self, '_legacy_slots', {}).get(slot_va) if legacy else self.bin.qword(slot_va)
        r = None
        if q and (legacy or q & 1) and (q >> 32) == 0:
            kind = (q >> 29) & 7
            idx = (q & 0x1fffffff) if legacy else (q & 0x1ffffffe) >> 1
            if kind in self.USG_KINDS:
                r = {'kind': kind, 'idx': idx, 'raw': q}
                if kind == 1 or kind == 2:  # TypeInfo / Il2CppType
                    t = self.types[idx] if idx < len(self.types) else None
                    if t:
                        r['type'] = t
                        r['td'] = self.td_of_ty(t)
                        name = self.type_name(t)
                        # A primitive has no CLASS tag. Its canonical byval row
                        # can still prove the owner of e.g. System.String.Empty.
                        if (kind == 1 and 2 <= self._type_enum(t) <= 14 and not t[1] & (1 << 29)
                                and 0 <= t[0] < len(self.meta.typedefs)):
                            owner = self.meta.typedefs[t[0]]
                            if (owner.byval == idx and owner.namespace == 'System' and owner.declaring == -1
                                    and csharp_type_name('System.' + owner.name) == name):
                                r['td'] = t[0]
                        r['text'] = 'typeof(%s)' % name
                elif kind == 3:  # MethodDef
                    if idx < len(self.meta.methods):
                        r['method'] = idx
                        r['text'] = self.method_simple_name(idx)
                elif kind in (4, 7):
                    r.update(self._field_usage(idx, kind == 7) or {})
                elif kind == 5:  # StringLiteral
                    if idx < len(self.meta.string_literals):
                        r['text'] = meta_lit_repr(self.meta.string_literal(idx))
                elif kind == 6 and idx < len(self.method_specs):  # MethodRef
                    if 0 <= self.method_specs[idx][0] < len(self.meta.methods):
                        r['text'] = self.generic_method_name(idx)
                if 'text' not in r or legacy and kind in (3, 6) and idx == 0:
                    r = None
        elif q is None:
            r = getattr(self, 'bss_usage_map', {}).get(slot_va)
            sig = getattr(self, 'icall_cells', {}).get(slot_va)
            if sig:
                r = self._icall_annotation(sig)
        cache[slot_va] = r
        return r

    # Direct RIP-relative MOV stores. A partial store anywhere in the same
    # aligned cell also disqualifies it as a constant class or function pointer.
    _CELL_STORE = re.compile(rb'[\x88\x89\xc6\xc7][\x05\x0d\x15\x1d\x25\x2d\x35\x3d]')

    def _cache_stores(self):
        b = self.bin
        ranges = [(s.addr + s.rawsize, s.addr + s.size) for s in b.sections
                  if s.size > s.rawsize and not s.is_exec and s.chars & 0x80000000]
        if not ranges:
            return
        for sec in b.sections:
            if not sec.is_exec or not sec.rawsize:
                continue
            data = b.read(sec.addr, sec.rawsize)
            if not data:
                continue
            for hit in self._CELL_STORE.finditer(data):
                pos = hit.start()
                opcode = data[pos]
                rex = data[pos-1] if pos and 0x40 <= data[pos-1] < 0x50 else 0
                prefix = pos - 1 - bool(rex)
                word = prefix >= 0 and data[prefix] == 0x66
                width = 1 if opcode in (0x88, 0xc6) else 8 if rex & 8 else 2 if word else 4
                # C7 takes imm16 under the operand-size override, imm32 for
                # dword and qword writes. RIP is relative to the entire store.
                end = pos + 6 + (min(width, 4) if opcode in (0xc6, 0xc7) else 0)
                if end > len(data):
                    continue
                dst = sec.addr + end + struct.unpack_from('<i', data, pos + 2)[0]
                for cell in range(dst & ~7, dst + width, 8):
                    if not any(lo <= cell and cell + 8 <= hi for lo, hi in ranges):
                        continue
                    # A straddling store invalidates both affected cells.
                    p = pos - 1
                    if dst == cell and p >= 5 and data[p:p + 3] == b'\x48\x89\x05' and data[p - 5] == 0xe8:
                        yield cell, sec.addr, data, p
                    else:
                        yield cell, sec.addr, data, None

    def _cache_window(self, start, end, decoded):
        """The whole fill must be a straight-line instruction sequence."""
        idx = bisect_right(getattr(self, '_starts', ()), start) - 1
        if idx >= 0 and start < self.func_ranges[idx][1]:
            lo, hi = self.func_ranges[idx]
        else:
            starts = getattr(self, 'method_starts', ())
            idx = bisect_right(starts, start) - 1
            if idx < 0 or idx + 1 >= len(starts):
                return False
            lo, hi = starts[idx:idx + 2]
        if end > hi or hi - lo > 0x10000:
            return False
        if lo not in decoded:
            code = self.bin.read(lo, hi - lo) or b''
            ips, targets = set(), set()
            if len(code) == hi - lo:
                for ins in Decoder(64, code, ip=lo):
                    if ins.is_invalid:
                        break
                    ips.add(ins.ip)
                    if ins.flow_control in (FlowControl.UNCONDITIONAL_BRANCH, FlowControl.CONDITIONAL_BRANCH):
                        targets.add(ins.near_branch_target)
            decoded[lo] = ips, targets
        ips, targets = decoded[lo]
        return start in ips and end - 7 in ips and not any(start < t < end for t in targets)

    def scan_runtime_class_cache(self):
        """Discover class and icall caches together so both see all competing stores."""
        b = self.bin
        lookup = b.unique_export('il2cpp_class_from_name')
        core = direct_entry(b, lookup)
        classes, signatures, helpers, conflicts, decoded = {}, {}, set(), set(), {}
        names = {}
        if core:
            for i, td in enumerate(self.meta.typedefs):
                if td.declaring == -1:
                    key = td.namespace, td.name
                    names[key] = None if key in names else i
        for cell, base, data, p in self._cache_stores():
            if p is None or cell in classes:
                conflicts.add(cell)
                continue
            site = base + p
            target = site + struct.unpack_from('<i', data, p - 4)[0]
            if (not b.is_exec_va(target) or target in getattr(self, 'addr_to_method', {})
                    or getattr(self, 'addr_candidates', {}).get(target)):
                conflicts.add(cell)
                continue
            if (p >= 12 and data[p-12:p-9] == b'\x48\x8d\x0d' and
                    b.exports.get(target) in (None, 'il2cpp_resolve_icall')):
                # lea rcx, signature; call resolve_icall; mov [cell], rax
                sig = b.cstr(site - 5 + struct.unpack_from('<i', data, p - 9)[0], 4096)
                if (self._icall_sig_params(sig) is not None and
                        self._cache_window(site - 12, site + 7, decoded)):
                    helpers.add(target)
                    if signatures.setdefault(cell, sig) != sig:
                        conflicts.add(cell)
                    continue
            elif (core and p >= 26 and data[p-26:p-23] == b'\x4c\x8d\x05' and
                  data[p-19:p-16] == b'\x48\x8d\x15' and data[p-12:p-9] == b'\x48\x8b\x0d' and
                  direct_entry(b, target) == core and self._cache_window(site - 26, site + 7, decoded)):
                # lea r8, name; lea rdx, namespace; mov rcx, [image]; call class_from_name
                name = b.cstr(site - 19 + struct.unpack_from('<i', data, p - 23)[0])
                ns = b.cstr(site - 12 + struct.unpack_from('<i', data, p - 16)[0])
                image = site - 5 + struct.unpack_from('<i', data, p - 9)[0]
                td = names.get((ns, name))
                if td is not None and cell not in signatures and b.valid_va(image) and b.valid_va(image + 7):
                    ti = self.meta.typedefs[td].byval
                    ty = self.types[ti] if 0 <= ti < len(self.types) else None
                    classes[cell] = {'kind': 1, 'text': 'typeof(%s)' % csharp_type_name(self.typedef_full(td)),
                                     'type': ty, 'td': td}
                    continue
            conflicts.add(cell)
        for cell in conflicts:
            classes.pop(cell, None)
            signatures.pop(cell, None)
        self.rt_icall_resolve = next(iter(helpers)) if len(helpers) == 1 else None
        if self.rt_icall_resolve is None:
            signatures.clear()
        cache = self.__dict__.get('_slot_cache', {})
        for cells in (getattr(self, 'bss_usage_map', {}), getattr(self, 'icall_cells', {}), classes, signatures):
            for cell in cells:
                cache.pop(cell, None)
        self.bss_usage_map, self.icall_cells = classes, signatures

    scan_icall_cache = scan_runtime_class_cache

    def _declaring_full(self, ti: int) -> Optional[str]:
        """Full name of the type that DECLARES typedef `ti`, or None.

        `Il2CppTypeDefinition.declaringTypeIndex` indexes `self.types`,
        not `meta.typedefs`; the type's `data` field is the outer
        typedef row when its enum is CLASS (0x12) or VALUETYPE (0x11).
        """
        if not (0 <= ti < len(self.meta.typedefs)):
            return None
        d = self.meta.typedefs[ti].declaring
        if not (0 <= d < len(self.types)):
            return None
        t = self.types[d]
        if not t or ((t[1] >> 16) & 0xFF) not in (0x11, 0x12):
            return None
        if not (0 <= t[0] < len(self.meta.typedefs)):
            return None
        return self.typedef_full(t[0])

    def _icall_annotation(self, sig):
        """Method annotation for an icall signature string: resolved to the
        managed method when the declaring type and name exist in metadata,
        else the bare `Type::Method` part of the signature."""
        tpart, sep, mrest = sig.partition('::')
        mname = mrest.split('(', 1)[0]
        if not sep or not mname:
            return None
        if not hasattr(self, '_td_by_full'):
            self._td_by_full: Dict[str, List[int]] = {}
            for i in range(len(self.meta.typedefs)):
                self._td_by_full.setdefault(self.typedef_full(i), []).append(i)
        tds = self._td_by_full.get(tpart) or self._td_by_full.get(
            tpart.replace('/', '.'))
        if not tds and '/' in tpart:
            # fix 66b: `typedef_full` does not qualify a nested type, so a
            # signature naming one (`UnityEngine.ParticleSystem/MainModule`)
            # matches neither the raw form nor the dotted fallback.  Match
            # the inner name and confirm the DECLARING type is the outer one.
            # `declaring` is a TYPE index (not a typedef index -- that is
            # also why typedef_full's own walk never fires for a nested
            # type), so go through `types` to reach the outer typedef row.
            outer, _, inner = tpart.rpartition('/')
            tds = [i for i in (self._td_by_full.get(inner) or [])
                   if self._declaring_full(i) == outer] or None
        if tds:
            cands = []
            for td in tds:
                cands.extend(
                    mi for mi in self.meta.type_methods(self.meta.typedefs[td])
                    if self.meta.methods[mi].name == mname)
            mi = self._icall_pick_overload(sig, cands)
            if mi is not None:
                    m = self.meta.methods[mi]
                    t2 = self.meta.typedefs[m.declaring] \
                        if 0 <= m.declaring < len(self.meta.typedefs) else None
                    if t2 is not None:
                        ns2 = (t2.namespace + '.') if t2.namespace else ''
                        # `method` is the whole point of resolving here:
                        # a call through the cell is a call to THIS
                        # method, and `_call` needs the index (not just
                        # the text) to trim arguments and hint types.
                        return {'kind': 3, 'method': mi, 'icall': True,
                                'text': '%s.%s' % (
                                    csharp_type_name(ns2 + t2.name),
                                    m.name.lstrip('.'))}
        # Unresolved: keep the best-effort name, but spell the separator
        # with `.`. This text is not a comment -- it lands in
        # `regs['RAX']` as an `fptr` Expr and `_call` renders `e.text` as
        # the CALLEE, so `ParticleSystem.MainModule::get_duration(...)`
        # was emitted verbatim. `::` is the namespace-alias qualifier and
        # is only legal after an alias identifier, so `A.B::c` is a hard
        # syntax error; `.` costs no honesty (the name is best-effort
        # either way) and parses.
        return {'kind': 3, 'icall': True,
                'text': '%s.%s' % (csharp_type_name(tpart),
                                   safe_ident(mname.lstrip('.')))}

    _ICALL_PRIM = {
        'System.SByte': 'sbyte', 'System.Byte': 'byte',
        'System.Int16': 'short', 'System.UInt16': 'ushort',
        'System.Int32': 'int', 'System.UInt32': 'uint',
        'System.Int64': 'long', 'System.UInt64': 'ulong',
        'System.Single': 'float', 'System.Double': 'double',
        'System.Boolean': 'bool', 'System.Char': 'char',
        'System.Void': 'void',
    }

    @staticmethod
    def _icall_sig_params(sig):
        """Top-level parameter tokens of an icall signature, or None.

        The runtime's own resolve string spells the callee's full
        parameter list (`Type::Method(System.Type,System.Boolean)`); a
        plain comma split must respect the nesting of generic arguments,
        arrays and pointer groups.
        """
        if not sig or not sig.endswith(')'):
            return None
        head, sep, rest = sig.partition('(')
        if not sep or not re.fullmatch(r'[\w.`/+]+::[\w.]+', head):
            return None
        inner = rest[:-1].strip()
        if not inner:
            return []
        pairs = {'<': '>', '[': ']', '(': ')'}
        out, stack, start = [], [], 0
        previous = ''
        for i, ch in enumerate(inner):
            if ch.isspace():
                continue
            if ch in pairs:
                stack.append(pairs[ch])
            elif ch in '>])':
                if not stack or stack.pop() != ch or ch == '>' and previous in ('<', ','):
                    return None
            elif ch == ',':
                if not stack:
                    out.append(inner[start:i].strip())
                    start = i + 1
                elif stack[-1] != ']' and previous in ('<', '(', ','):
                    return None
            elif not (ch.isalnum() or ch in '_.`/+*&'):
                return None
            previous = ch
        out.append(inner[start:].strip())
        return out if not stack and all(out) else None

    def _icall_type_key(self, text, byref=False):
        """Normalize one parameter type for signature comparison.

        The signature spells CLI primitives (`System.Int32`) where
        metadata renders C# keywords (`int`), nested types with `/`
        where metadata uses `.`, and generic arity with a backtick
        (`Action`6`) where metadata uses an underscore. The primitive
        substitution runs on token boundaries so nested generic
        arguments and pointer/byref markers stay attached: a pointer is
        not an array, and a byref is not a value.
        """
        t = (text or '').replace('/', '.').replace(' ', '')
        t = re.sub(r'`(\d+)', r'_\1', t)
        for cli, kw in self._ICALL_PRIM.items():
            t = re.sub(r'(?<![\w.])' + re.escape(cli) + r'(?!\w)', kw, t)
        if byref and not t.endswith('&'):
            t += '&'
        return t

    def _icall_pick_overload(self, sig, cands):
        """The one same-named overload whose parameter list matches `sig`.

        The old scan returned the first metadata row with the name, so an
        overload with a different arity seated `_call`'s trim and a real
        native argument disappeared (`UnityEngine.Object::
        FindObjectsOfType(System.Type,System.Boolean)` rendered
        `FindObjectsOfType(type)`; mi 124214's `(sbyte*, int)` rendered
        `ToSByteArray(array)`). The signature string carries the exact
        parameter list, so an overload set is settled by a unique arity,
        or -- among same-arity candidates -- by normalized parameter
        types. Anything else declines to the text-only annotation rather
        than guessing an identity.
        """
        if not cands:
            return None
        want = self._icall_sig_params(sig)
        if want is None:
            return None
        same = [mi for mi in cands
                if 0 <= mi < len(self.meta.methods)
                and self.meta.methods[mi].param_count == len(want)]
        if len(same) == 1:
            return same[0]
        if not same:
            return None
        want_keys = [self._icall_type_key(t) for t in want]
        typed = []
        for mi in same:
            got = []
            for p in self.meta.method_params(self.meta.methods[mi]):
                ty = self.types[p.type] if 0 <= p.type < len(self.types) else None
                got.append(self._icall_type_key(
                    self.type_name(ty) if ty is not None else None,
                    byref=bool(ty is not None and (ty[1] >> 29) & 1)))
            if got == want_keys:
                typed.append(mi)
        return typed[0] if len(typed) == 1 else None

    def value_type_size(self, td_index) -> Optional[int]:
        """sizeof() a value type, object header excluded, straight from
        Il2CppMetadataRegistration.typeDefinitionsSizes -- exact, unlike
        the field-offset guessing this codebase used before (a struct
        whose single field is itself a 64-byte struct has one field at
        offset 0x10 and no larger offset anywhere). None when the size
        is not knowable statically: an open generic definition stores 0.
        """
        ts = getattr(self, 'type_sizes', None)
        if not ts or not (0 <= td_index < len(ts)):
            return None
        return ts[td_index]

    def op_collision_conv(self, td_idx, name, ptypes):
        """'explicit'/'implicit' when static op_ twins sharing (td, name,
        param types) have 2+ distinct returns (Decimal.op_Explicit x4),
        else None. Same name+params cannot coexist as methods (CS0111);
        C# spells the whole group as conversion operators. Byref groups
        are included with the `ref` dropped: user operators cannot take
        ref params, and the real sources take these views by value (a
        pure view read; a mutating conversion would be pathological).
        Cached per Il2Cpp lifetime; metadata never changes during a
        build. ponytail: one shared proof for emitter decls and lifter
        call recasts; singletons cost one dict hit."""
        try:
            key = tuple((self.type_name(t), bool((t[1] >> 29) & 1)) for t in ptypes)
        except Exception:
            return None
        try:
            cache = getattr(self, '_op_collision_cache', None)
            if cache is None:
                cache = self._op_collision_cache = {}
            tbl = cache.get(td_idx)
            if tbl is None:
                tbl = {}
                td = self.meta.typedefs[td_idx] \
                    if 0 <= td_idx < len(self.meta.typedefs) else None
                if td is not None:
                    for mj in self.meta.type_methods(td):
                        m3 = self.meta.methods[mj]
                        if m3.name not in ('op_Explicit', 'op_Implicit') or not m3.is_static:
                            continue
                        try:
                            p3 = self.meta.method_params(m3)
                            k3 = tuple((self.type_name(self.types[p.type]), bool((self.types[p.type][1] >> 29) & 1)) for p in p3)
                            r3 = self.type_name(self.types[m3.return_type])
                        except Exception:
                            continue
                        tbl.setdefault((m3.name, k3), set()).add(r3)
                cache[td_idx] = tbl
            rets = tbl.get((name, key), set())
            if len(rets) < 2:
                return None
            return 'explicit' if name == 'op_Explicit' else 'implicit'
        except Exception:
            return None

    def returns_sret(self, rty) -> bool:
        """Does a call returning `rty` spend an argument register on a
        hidden return buffer? Win64/MSVC returns a trivially copyable
        struct of size 1, 2, 4 or 8 by value (in RAX, or XMM0 when it is
        all floats -- either way no buffer) and everything else through a
        caller-supplied pointer in the FIRST argument slot, which shifts
        the receiver and every parameter one register right.

        Disasm ground truth (work/probe_b51_sretabi.py):
          Panel.get_IMGUIEventInterests 0x182ef7bc0, size 3, instance,
            no parameters -- `movzx eax,word [rdx+188h]; mov [rcx],ax;
            ...; mov rax,rcx`: RCX is the buffer, `this` is RDX, and the
            buffer comes back in RAX. 3 is not one of the by-value sizes,
            which is exactly what a field-offset guess cannot see.
          TimeZoneInfo.get_BaseUtcOffset 0x18063aab0, size 8, instance --
            `mov rax,[rcx+30h]; ret`: RCX is `this`, no buffer at all.
          AdjustmentRule.get_DaylightTransitionStart 0x180935e40, size 24
            -- buffer RCX, `this` RDX, `mov rax,rcx`.

        A GENERICINST (0x15) return uses the hidden buffer exactly when
        its closed layout proves a non-trivial size (S6: the 72-byte
        closed Enumerator); anything unproven keeps the old stand-down
        (fix 54), as do by-value sizes and byref returns.
        """
        if rty is None:
            return False
        bits = rty[1]
        if (bits >> 29) & 1:
            return False               # byref: a pointer, comes back in RAX
        te = (bits >> 16) & 0xFF
        if te == 0x16:
            return self.td_of_ty(rty) is not None
        if te == 0x15:
            sz = self._sf_field_size(rty, 0)
            if sz is None:
                return False
            return sz not in (1, 2, 4, 8)
        if te != 0x11:
            return False
        sz = self.value_type_size(rty[0])
        if sz is None:
            return True                # unknown size: keep the old
                                       # unconditional-shift behaviour
        return sz not in (1, 2, 4, 8)

    def instance_field_chain(self, td_index) -> Optional[Dict[int, tuple]]:
        """offset -> (name, field type idx) merged over the whole base chain."""
        cache = self.__dict__.setdefault('_chain_cache', {})
        if td_index in cache:
            return cache[td_index]
        merged: Dict[int, tuple] = {}
        path = self.base_chain_tds(td_index)
        names = set()
        for level, cur in enumerate(path):
            td = self.meta.typedefs[cur]
            fo = self.field_offsets[cur] if cur < len(self.field_offsets) else None
            if fo and not td.is_valuetype:
                # fix 133: an open generic class level stores all-zero
                # instance offsets; lay it out (or skip it) instead of
                # naming the object header after its first field
                fo = self._class_level_offsets(cur, fo)
            if fo:
                for k in self._inst_field_ks(td):
                    if k < len(fo) and fo[k] not in merged:
                        fi = td.field_start + k
                        merged[fo[k]] = (_storage_name(self, fi), self.meta.fields[fi].type)
                        if level and source_field_name(self, fi) in names:
                            hidden = self.__dict__.setdefault('_hidden_fields', {})
                            hidden[td_index, fo[k]] = cur
            if level + 1 < len(path) and any(self.meta.typedefs[i].field_count for i in path[level + 1:]):
                names.update(declared_member_names(self, td))
        cache[td_index] = merged or None
        return merged or None

    # element types whose storage never depends on generic arguments:
    # primitives, string, pointers, class/array references, object
    _LAYOUT_INVARIANT_TE = frozenset((0x02, 0x03, 0x04, 0x05, 0x06, 0x07,
                                      0x08, 0x09, 0x0a, 0x0b, 0x0c, 0x0d,
                                      0x0e, 0x0f, 0x12, 0x14, 0x18, 0x19,
                                      0x1b, 0x1c, 0x1d))

    def _inst_field_ks(self, td):
        """Local indices of a typedef's instance (non-static) fields."""
        out = []
        for k in range(td.field_count):
            fi = td.field_start + k
            if 0 <= fi < len(self.meta.fields) and not (
                    field_attrs(self, self.meta.fields[fi]) & (FA_STATIC | FA_LITERAL)):
                out.append(k)
        return out

    def _class_field_size_align(self, ty):
        """(size, align) of an argument-invariant class field type, else None."""
        if ty is None:
            return None
        if (ty[1] >> 29) & 1:
            return 8, 8
        te = (ty[1] >> 16) & 0xFF
        if te == 0x15:
            g = self.td_of_ty(ty)
            if g is None or self.meta.typedefs[g].is_valuetype:
                return None
            return 8, 8
        if te in self._LAYOUT_INVARIANT_TE:
            sa = self._sf_ty_size_align(ty, (), 1)
            if sa is None:
                return None
            return sa[0], max(1, min(sa[1], 8))
        return None                     # VAR / struct by value: arg-dependent

    def _class_level_offsets(self, td_index, fo):
        """Fix 133: one class level's offsets -- the binary's, or rebuilt.

        Returns `fo` itself when any instance offset is non-zero (the
        real table) or the level has no instance fields. An all-zero
        table is an open generic definition: returns a rebuilt list
        (static entries untouched) when the level is argument-invariant
        and its parent's instance size is known, else None -- the level
        then names nothing, never offset 0 (the object header).
        """
        try:
            td = self.meta.typedefs[td_index]
            inst = [k for k in self._inst_field_ks(td) if k < len(fo)]
            if not inst or any(fo[k] for k in inst):
                return fo
            cache = self.__dict__.setdefault('_class_level_cache', {})
            if td_index in cache:
                return cache[td_index]
            cache[td_index] = None      # cycle guard
            if (getattr(td, 'flags', 0) & 0x18) == 0x10:
                return None             # explicit layout
            cur = self._class_instance_end(td.parent, 0)
            if cur is None:
                return None
            out = list(fo)
            for k in inst:
                sa = self._class_field_size_align(
                    self.types[self.meta.fields[td.field_start + k].type])
                if sa is None:
                    return None
                sz, al = sa
                cur = (cur + al - 1) & ~(al - 1)
                out[k] = cur
                cur += sz
            cache[td_index] = out
            return out
        except Exception:
            return None

    def _class_instance_end(self, parent_type_index, depth):
        """Fix 133: header-inclusive instance size of a parent, or None.

        No parent / System.Object -> 0x10. A class with a real offset
        table -> its recorded instance size (type_sizes is
        header-excluded). A class without instance fields -> its own
        parent's end. A rebuilt generic level -> its last field's end,
        rounded to 8 like every IL2CPP class instance size.
        """
        try:
            if depth > 8:
                return None
            if parent_type_index < 0 or parent_type_index >= len(self.types):
                return 0x10
            t = self.types[parent_type_index]
            if not t:
                return 0x10
            te = (t[1] >> 16) & 0xFF
            if te == 0x1c:
                return 0x10
            if te == 0x12:
                ptd = t[0]
            elif te == 0x15:
                ptd = self.td_of_ty(t)
            else:
                return None
            if ptd is None or not (0 <= ptd < len(self.meta.typedefs)):
                return None
            row = self.meta.typedefs[ptd]
            inst = self._inst_field_ks(row)
            if not inst:
                return self._class_instance_end(row.parent, depth + 1)
            pfo = self.field_offsets[ptd] if ptd < len(self.field_offsets) else None
            if not pfo:
                return None
            lvl = self._class_level_offsets(ptd, pfo)
            if lvl is None:
                return None
            if lvl is pfo:
                ts = self.type_sizes[ptd] if ptd < len(self.type_sizes) else None
                return ts + 0x10 if ts else None
            end = 0
            for k in inst:
                if k >= len(lvl):
                    return None
                sa = self._class_field_size_align(
                    self.types[self.meta.fields[row.field_start + k].type])
                if sa is None:
                    return None
                end = max(end, lvl[k] + sa[0])
            return (end + 7) & ~7
        except Exception:
            return None

    def _system_object_td(self) -> Optional[int]:
        """The unique System.Object TypeDef, or None on malformed metadata."""
        if hasattr(self, '_system_object_td_index'):
            return self._system_object_td_index
        hits = [i for i, td in enumerate(self.meta.typedefs)
                if td.namespace == 'System' and td.name == 'Object']
        self._system_object_td_index = hits[0] if len(hits) == 1 else None
        return self._system_object_td_index

    def _system_array_td(self) -> Optional[int]:
        """The unique System.Array TypeDef, or None on malformed metadata."""
        if hasattr(self, '_system_array_td_index'):
            return self._system_array_td_index
        hits = [i for i, td in enumerate(self.meta.typedefs)
                if td.namespace == 'System' and td.name == 'Array']
        self._system_array_td_index = hits[0] if len(hits) == 1 else None
        return self._system_array_td_index

    def base_chain_tds(self, td_index) -> Tuple[int, ...]:
        """(td_index, its parent, its parent's parent, ...) up to object.

        This mirrors instance_field_chain's CLASS/VALUETYPE/GENERICINST walk,
        but also maps IL2CPP_TYPE_OBJECT (0x1c). Unity 6000 encodes the final
        parent edge that way, so stopping before it hid System.Object from
        constructor and receiver proofs despite this helper's contract.
        """
        cache = self.__dict__.setdefault('_bases_cache', {})
        if td_index in cache:
            return cache[td_index]
        chain = {}
        cur = td_index
        while cur is not None and 0 <= cur < len(self.meta.typedefs) and cur not in chain:
            chain[cur] = None
            td = self.meta.typedefs[cur]
            cur = self.td_of_ty(self.types[td.parent]) if 0 <= td.parent < len(self.types) else None
        result = tuple(chain)
        cache[td_index] = result
        return result

    def td_of_ty(self, ty) -> Optional[int]:
        """TypeDef for CLASS/VALUETYPE/OBJECT or GENERICINST-of-class.

        Kept in step with Lifter._td_of so usage-slot annotations and call-site
        receiver proofs agree about the terminal System.Object encoding.
        """
        if ty is None:
            return None
        data, bits = ty
        te = (bits >> 16) & 0xFF
        if te in (0x11, 0x12):
            return data if 0 <= data < len(self.meta.typedefs) else None
        if te == 0x1c:
            return self._system_object_td()
        if te == 0x16 and 0 <= data < len(self.meta.typedefs):
            # Only the registered three-word IL2CPP TypedReference layout
            # proves a hidden Win64 result buffer for this special type.
            td = self.meta.typedefs[data]
            if (td.namespace == 'System' and td.name == 'TypedReference' and
                    td.is_valuetype and self.value_type_size(data) == 24):
                return data
        if te == 0x15:
            base, _ = self._generic_parts(data)
            if self._type_enum(base) in (0x11, 0x12) and 0 <= base[0] < len(self.meta.typedefs):
                return base[0]
        return None

    def static_off_names(self, td_index) -> Optional[Dict[int, tuple]]:
        """offset -> (name, field type idx), same shape as
        `instance_field_chain` -- a static field's own type is metadata,
        same as any other field's, but the offset->name lookup used to
        throw it away (a static field read always rendered `.ty = None`,
        so `typeof(X).Instance` losing its own `X` type meant every
        further deref off the result -- `Instance.someField` -- could
        never resolve to a real member name either)."""
        if not 0 <= td_index < min(len(self.meta.typedefs), len(self.field_offsets)):
            return None
        cache = self.__dict__.setdefault('_static_names_cache', {})
        if td_index in cache:
            return cache[td_index]
        td, fo = self.meta.typedefs[td_index], self.field_offsets[td_index]
        if (fo is None or len(fo) != td.field_count or td.field_count and
                not 0 <= td.field_start <= len(self.meta.fields) - td.field_count):
            cache[td_index] = None
            return None
        m = {}
        for k in range(td.field_count):
            fi = td.field_start + k
            # 71a: static-blob storage only. Literal consts have no
            # runtime slot (every fo row forced to 0x0) and shadow
            # the first real static under setdefault (DateTime's 37
            # literals named s_daysToMonth365's own offset
            # TicksPerMillisecond); instance fields' header-relative
            # offsets collide with blob offsets.
            a = field_attrs(self, self.meta.fields[fi])
            if not (a & FA_STATIC) or (a & FA_LITERAL):
                continue
            m.setdefault(fo[k], (_storage_name(self, fi), self.meta.fields[fi].type))
        cache[td_index] = m
        return m

    def static_off_path(self, td_index, disp, ty=None):
        """offset -> (dotted path, field type) for a static-blob
        read, or None. A direct hit is the field's own (name, type).
        A miss resolves the largest static field base <= disp whose
        own value type's instance chain contains
        (disp - base + 0x10): static VALUE-TYPE storage in the blob is
        unboxed -- no 0x10 header, unlike the instance path -- so a
        read at [blob + zeroVector_off + 8] is the Vector3 component
        zeroVector.z (fix 72; probe_b72_static.py). Fix 73 generalized
        the miss walk to RECURSE through nested value-type members
        (the UIElements *Property statics are BindingIds -- 0x98
        bytes, a PropertyPath at chain 0x10 -- probe_b73_uiprop.py).
        Fix 74 adds the genericinst route: a static field whose type
        is a VALUETYPE-underlying GENERICINST (0x15) has no runtime
        layout row of its own -- the open definition's field_offsets
        row is all zeros and type_sizes[td] is None (probed 160/161
        open value types) -- so the instantiation's layout is
        RECONSTRUCTED from the open td's field list plus the gc class
        arguments (VAR fields substituted), IL2CPP sequential rules.
        Ground truth: TMP_Text..cctor copies the constructed
        TMP_TextProcessingStack<MaterialReference> into blob+0x10 as
        5x16B + 8B = 0x58 bytes (probe_b74_disasm.py) and the
        declaration-order reconstruction gives itemStack@0x10,
        index@0x18, m_DefaultItem@0x20 (MaterialReference 0x38),
        m_Capacity@0x58, m_RolloverSize@0x5c, m_Count@0x60 -- exact.
        The returned second element is now the Il2CppType TUPLE, not
        the field-table index (a substituted generic field has no
        index); padding and past-the-field disps stay honest (None).
        Fix 76 adds the closed-generic-CLASS route: when the open
        row is degenerate (all zeros -- open generics carry no
        runtime layout) and `ty` is the GENERICINST itself, the
        instantiation's static blob is RECONSTRUCTED declaration-
        order with natural alignment (the fix-74 rule) and searched
        the same way (EventBase<T>.EventCategory@0x10,
        BaseField<string>.mixedValueString@0x208, probe_b76)."""
        sm = self.static_off_names(td_index)
        if not sm:
            return self._sf_closed_static_disp(td_index, disp, ty)
        ent = sm.get(disp)
        if ent is not None:
            return (ent[0], self._sf_ty_of(ent[1]))
        best = None
        for off, (nm, ftidx) in sm.items():
            if off < disp and (best is None or off > best[0]):
                best = (off, nm, ftidx)
        if best is None:
            return self._sf_closed_static_disp(td_index, disp, ty)
        off, nm, ftidx = best
        fty = self._sf_ty_of(ftidx)
        sub = self._sf_field_path(fty, disp - off + 0x10, 1,
                                  frozenset())
        if sub is None:
            return self._sf_closed_static_disp(td_index, disp, ty)
        return ('%s.%s' % (nm, sub[0]), sub[1])

    def _sf_closed_static_map(self, td_index, args):
        """off -> (name, substituted type tuple) for a CLOSED generic
        CLASS instantiation whose open definition carries no runtime
        static layout. Declaration order, natural alignment capped 8
        (the fix-74 rule); VAR field types substituted through `args`.
        Cached per (td, args) -- failures too."""
        key = ('c', td_index, args)
        cache = self.__dict__.setdefault('_sf_infl_cache', {})
        if key in cache:
            return cache[key]
        td = self.meta.typedefs[td_index]
        cur = 0
        m = {}
        for k in range(td.field_count):
            fi = td.field_start + k
            f = self.meta.fields[fi]
            a = field_attrs(self, f)
            if not (a & FA_STATIC) or (a & FA_LITERAL):
                continue
            ty = self.types[f.type] \
                if 0 <= f.type < len(self.types) else None
            st = self._sf_subst(ty, args)
            sa = self._sf_ty_size_align(st, args, 0) \
                if st is not None else None
            if sa is None:
                cache[key] = None
                return None
            sz, al = sa
            al = min(max(al, 1), 8)
            cur = (cur + al - 1) // al * al
            m.setdefault(cur, (_storage_name(self, fi), st))
            cur += sz
        cache[key] = m
        return m

    def _sf_closed_static_disp(self, td_index, disp, ty):
        """the fix-76 fallback for static_off_path: `ty` is the
        GENERICINST base type itself. Fires only on a degenerate open
        row (all zeros) whose td matches the instantiation -- a td
        WITH a real row stays owned by the existing logic."""
        if ty is None or self._type_enum(ty) != 0x15:
            return None
        if self.td_of_ty(ty) != td_index:
            return None
        if not (0 <= td_index < len(self.meta.typedefs)):
            return None
        td = self.meta.typedefs[td_index]
        fo = self.field_offsets[td_index] \
            if td_index < len(self.field_offsets) else None
        if fo is None or any(fo[:td.field_count]):
            return None
        args = self._generic_inst_args(ty)
        if args is None:
            return None
        cm = self._sf_closed_static_map(td_index, args)
        if not cm:
            return None
        ent = cm.get(disp)
        if ent is not None:
            return (ent[0], self._sf_ty_of(ent[1]))
        best = None
        for off, (nm, st) in cm.items():
            if off < disp and (best is None or off > best[0]):
                best = (off, nm, st)
        if best is None:
            return None
        off, nm, st = best
        sub = self._sf_field_path(st, disp - off + 0x10, 1,
                                   frozenset())
        if sub is None:
            return None
        return ('%s.%s' % (nm, sub[0]), sub[1])

    def _sf_ty_of(self, ent_ty):
        """a chain entry's type: instance chains carry the field-table
        INDEX, inflated-layout chains carry the (substituted) type
        TUPLE -- normalize to the tuple."""
        if isinstance(ent_ty, int):
            return self.types[ent_ty] if 0 <= ent_ty < len(self.types) else None
        return ent_ty

    def _sf_subst(self, ty, args):
        """substitute a VAR (0x13) through the enclosing
        instantiation's class args. MVAR (0x1e) cannot appear in a
        field type -> fail honest."""
        if ty is None:
            return None
        te = self._type_enum(ty)
        if te == 0x13:
            if not args:
                return None
            gi = ty[0]
            if 0 <= gi < len(self.meta.generic_parameters):
                ordn = self.meta.generic_parameters[gi][4]
                if 0 <= ordn < len(args) and args[ordn] is not None:
                    a = args[ordn]
                    if self._type_enum(a) in (0x13, 0x1e):
                        return None
                    return a
            return None
        if te == 0x1e:
            return None
        return ty

    def _sf_subst_args(self, gargs, args):
        out = []
        for a in gargs or ():
            s = self._sf_subst(a, args)
            if s is None:
                return None
            out.append(s)
        return tuple(out)

    # size == natural alignment for every primitive/ref on x64. Enum
    # space is Il2CppTypeEnum: 0x18 IntPtr / 0x19 UIntPtr / 0x1b fnptr /
    # 0x1c object are all 8-byte refs here. TypedReference needs a layout row.
    _SF_PRIM = {0x01: 1, 0x02: 1, 0x03: 2, 0x04: 1, 0x05: 1, 0x06: 2,
                0x07: 2, 0x08: 4, 0x09: 4, 0x0a: 8, 0x0b: 8, 0x0c: 4,
                0x0d: 8, 0x18: 8, 0x19: 8, 0x1b: 8, 0x1c: 8}

    def _sf_ty_size_align(self, ty, args, depth):
        """(header-excluded size, alignment) of a concrete type tuple,
        or None when that is not knowable statically. This is the
        LAYOUT-BUILDING authority (inflated chains) -- alignment IS
        needed here, unlike the span check (_sf_field_size), which
        must stay alignment-free: fix 72/73's span check read
        type_sizes directly, and an alignment recursion that fails on
        an exotic field type would kill otherwise-valid descents."""
        if ty is None:
            return None
        te = self._type_enum(ty)
        if (ty[1] >> 29) & 1:
            return (8, 8)
        if te == 0x16:
            return (24, 8) if self.td_of_ty(ty) is not None else None
        if te in self._SF_PRIM:
            n = self._SF_PRIM[te]
            return (n, n)
        if te in (0x0e, 0x0f, 0x12, 0x14, 0x1d):
            return (8, 8)
        if te == 0x15:
            td2 = self.td_of_ty(ty)
            if td2 is None or not (0 <= td2 < len(self.meta.typedefs)):
                return None
            if not self.meta.typedefs[td2].is_valuetype:
                return (8, 8)
            sz = self.type_sizes[td2] if td2 < len(self.type_sizes) else None
            if sz is not None:
                al = self._sf_vt_align(td2, args, depth)
                return None if al is None else (sz, al)
            gargs = self._generic_inst_args(ty)
            sargs = self._sf_subst_args(gargs, args) \
                if gargs is not None else None
            if sargs is None:
                return None
            lay = self._sf_infl_chain(td2, sargs, depth)
            if lay is None:
                return None
            return (lay[1], lay[2])
        if te == 0x11:
            td2 = ty[0]
            if not (0 <= td2 < len(self.meta.typedefs)) \
                    or not self.meta.typedefs[td2].is_valuetype:
                return None
            sz = self.type_sizes[td2] if td2 < len(self.type_sizes) else None
            if sz is None:
                return None
            al = self._sf_vt_align(td2, None, depth)
            return None if al is None else (sz, al)
        return None

    def _sf_vt_align(self, td_index, args, depth):
        """alignment of a value type: max natural alignment of its
        instance fields, capped 8 (x64). Needs the REAL field list;
        VAR fields need `args`, so an open type without them fails
        honest. Cached per (td, args)."""
        key = ('a', td_index, args)
        cache = self.__dict__.setdefault('_sf_infl_cache', {})
        if key in cache:
            return cache[key]
        if depth > 6:
            return None
        td = self.meta.typedefs[td_index]
        al = 1
        for k in range(td.field_count):
            fi = td.field_start + k
            f = self.meta.fields[fi]
            a = field_attrs(self, f)
            if a & (FA_STATIC | FA_LITERAL):
                continue
            ty = self._sf_subst(self.types[f.type], args)
            if ty is None:
                return None
            sa = self._sf_ty_size_align(ty, args, depth + 1)
            if sa is None:
                return None
            al = max(al, sa[1])
        al = min(al, 8)
        cache[key] = al
        return al

    def _sf_infl_chain(self, td_index, args, depth):
        """(chain, size, align) of a valuetype INSTANTIATION whose open
        definition has no runtime layout row: the field list walked in
        declaration order with natural alignment (IL2CPP sequential
        rules), VAR fields substituted through `args`. Chain offsets
        are header-relative like instance_field_chain's; values carry
        the SUBSTITUTED type tuple so deeper descents need no context.
        The struct's own alignment rides back (a nested genericinst
        field's host layout needs it). Cached per (td, args) --
        failures too."""
        key = ('l', td_index, args)
        cache = self.__dict__.setdefault('_sf_infl_cache', {})
        if key in cache:
            return cache[key]
        if depth > 4:
            return None
        td = self.meta.typedefs[td_index]
        chain = {}
        cur = 0
        maxa = 1
        bad = False
        for k in range(td.field_count):
            fi = td.field_start + k
            f = self.meta.fields[fi]
            a = field_attrs(self, f)
            if a & (FA_STATIC | FA_LITERAL):
                continue
            ty = self._sf_subst(self.types[f.type], args)
            if ty is None:
                bad = True
                break
            if self._type_enum(ty) == 0x15 and self._closed_type_key(ty) is None:
                # a nested open instantiation (a KVP field inside an
                # Enumerator chain): close it through the enclosing args
                # so deeper descents see concrete field types. Fields can
                # never mention method params, so MVAR declines honestly.
                ty = self._subst_closed(ty, args, None)
                if ty is None:
                    bad = True
                    break
            sa = self._sf_ty_size_align(ty, args, depth + 1)
            if sa is None:
                bad = True
                break
            sz, al = sa
            off = (cur + al - 1) & ~(al - 1)
            chain[off + 0x10] = (_storage_name(self, fi), ty)
            cur = off + sz
            maxa = max(maxa, al)
        if bad or not chain:
            cache[key] = None
            return None
        size = (cur + maxa - 1) & ~(maxa - 1)
        res = (chain, size, min(maxa, 8))
        cache[key] = res
        return res

    def span_element(self, ty):
        """Verify the two-word CLR Span<T> layout before naming either member."""
        if not ty or self._type_enum(ty) != 0x15 or ty[1] & (1 << 29):
            return None
        cache = self.__dict__.setdefault('_span_elements', {})
        if ty in cache:
            return cache[ty]
        cache[ty] = None
        base, args = self._generic_parts(ty[0])
        if (self._type_enum(base) != 0x11 or not 0 <= base[0] < len(self.meta.typedefs) or
                not args or len(args) != 1):
            return None
        td = self.meta.typedefs[base[0]]
        if (td.namespace != 'System' or td.name not in ('ReadOnlySpan`1', 'Span`1') or
                not td.is_valuetype or td.flags & 0x18 != 8 or td.generic_container < 0 or
                td.field_count != 2 or args[0][1] & (1 << 29) or not self._closed_type_key(args[0])):
            return None
        image = next((img for img in self.meta.images if img.type_start <= td.index < img.type_start + img.type_count), None)
        if not image or image.name not in ('mscorlib.dll', 'System.Private.CoreLib.dll'):
            return None
        layout = self._sf_infl_chain(td.index, args, 0)
        if (not layout or layout[1:] != (16, 8) or set(layout[0]) != {16, 24} or
                layout[0][24][0] != '_length' or self._closed_type_key(layout[0][24][1]) != (8, 0)):
            return None
        name, ptr = layout[0][16]
        if name != '_pointer' or self._type_enum(ptr) != 0x15 or ptr[1] & (1 << 29):
            return None
        ref, values = self._generic_parts(ptr[0])
        if (self._type_enum(ref) != 0x11 or not image.type_start <= ref[0] < image.type_start + image.type_count or
                not values or len(values) != 1 or self._closed_type_key(values[0]) != self._closed_type_key(args[0])):
            return None
        byref = self.meta.typedefs[ref[0]]
        if (byref.namespace != 'System' or byref.name != 'ByReference`1' or not byref.is_valuetype or
                byref.field_count != 1 or byref.flags & 0x18 != 8 or byref.generic_container < 0):
            return None
        # Generic definitions often have zero offset tables. Any concrete
        # layout supplied by this binary has to agree with the inference.
        for owner, size, offsets in ((td, 16, (16, 24)), (byref, 8, (16,))):
            recorded = self.field_offsets[owner.index] if owner.index < len(self.field_offsets) else None
            known = self.type_sizes[owner.index] if owner.index < len(self.type_sizes) else None
            if known not in (None, size) or recorded and any(recorded) and tuple(recorded) != offsets:
                return None
        pointer = self._sf_infl_chain(byref.index, values, 0)
        if (not pointer or pointer[1:] != (8, 8) or 16 not in pointer[0] or pointer[0][16][0] != '_value' or
                self._closed_type_key(pointer[0][16][1]) != (0x18, 0)):
            return None
        owner, count, is_method, first = self.meta.generic_containers[td.generic_container]
        if (owner, count, is_method) != (td.index, 1, 0):
            return None
        accessors = set()
        for mi in self.meta.type_methods(td):
            method = self.meta.methods[mi]
            if (method.name not in ('get_Item', 'get_Length') or method.is_static or
                    method.flags & 0x807 != 0x806 or method.declaring != td.index):
                continue
            result = self.types[method.return_type]
            if method.name == 'get_Length' and not method.param_count and self._closed_type_key(result) == (8, 0):
                accessors.add('length')
            elif (method.name == 'get_Item' and method.param_count == 1 and self._type_enum(result) == 0x13
                  and result[0] == first and result[1] & (1 << 29)
                  and self._closed_type_key(self.types[self.meta.method_params(method)[0].type]) == (8, 0)):
                accessors.add('item')
        if len(accessors) == 2:
            cache[ty] = args[0]
        return cache[ty]

    def _sf_field_size(self, fty, depth):
        """header-excluded size of a chain field's type, or None --
        the SPAN CHECK's authority. No alignment here (see
        _sf_ty_size_align's note): fix 72/73 read type_sizes directly
        and the span check must keep that exactness."""
        if fty is None:
            return None
        te = self._type_enum(fty)
        if (fty[1] >> 29) & 1:
            return 8
        if te == 0x16:
            return 24 if self.td_of_ty(fty) is not None else None
        if te in self._SF_PRIM:
            return self._SF_PRIM[te]
        if te in (0x0e, 0x0f, 0x12, 0x14, 0x1d):
            return 8
        if te == 0x11:
            td2 = fty[0]
            if not (0 <= td2 < len(self.meta.typedefs)) \
                    or not self.meta.typedefs[td2].is_valuetype:
                return None
            return self.type_sizes[td2] if td2 < len(self.type_sizes) else None
        if te == 0x15:
            td2 = self.td_of_ty(fty)
            if td2 is None:
                return None
            if not self.meta.typedefs[td2].is_valuetype:
                return 8
            sz = self.type_sizes[td2] if td2 < len(self.type_sizes) else None
            if sz is not None:
                return sz
            gargs = self._generic_inst_args(fty)
            if gargs is None:
                return None
            lay = self._sf_infl_chain(td2, gargs, depth)
            return None if lay is None else lay[1]
        return None

    def _sf_field_path(self, fty, key, depth, seen):
        """descend into a FIELD's type at header-relative `key` ->
        (dotted path, type tuple). The fix-73 recursion, generalized:
        0x11/0x12 walk the REAL instance chain (type_sizes span);
        0x15 walks the instantiation's layout -- the real row when the
        open definition carries one, else the reconstructed inflated
        chain (fix 74). Depth-capped 4; cycle-guarded by `seen` (which
        must seed EMPTY: self-typed statics like Vector3.zeroVector
        are legitimate first hops -- the batch-73 lesson)."""
        if fty is None or depth > 4:
            return None
        te = self._type_enum(fty)
        if (fty[1] >> 29) & 1:
            return None
        if te in (0x11, 0x12):
            td2 = fty[0]
            if not (0 <= td2 < len(self.meta.typedefs)) or td2 in seen:
                return None
            if not self.meta.typedefs[td2].is_valuetype:
                return None
            sz = self.type_sizes[td2] if td2 < len(self.type_sizes) else None
            if sz is None:
                return None
            ch = self.instance_field_chain(td2)
            if not ch:
                return None
            return self._sf_chain_walk(ch, sz, key, depth,
                                       seen | {td2})
        if te == 0x15:
            td2 = self.td_of_ty(fty)
            if td2 is None or not (0 <= td2 < len(self.meta.typedefs)) \
                    or td2 in seen:
                return None
            if not self.meta.typedefs[td2].is_valuetype:
                return None
            sz = self.type_sizes[td2] if td2 < len(self.type_sizes) else None
            fo = self.field_offsets[td2] \
                if td2 < len(self.field_offsets) else None
            if sz is not None and fo and any(fo):
                ch = self.instance_field_chain(td2)
                if not ch:
                    return None
                return self._sf_chain_walk(ch, sz, key, depth,
                                           seen | {td2})
            gargs = self._generic_inst_args(fty)
            if gargs is None:
                return None
            lay = self._sf_infl_chain(td2, gargs, depth)
            if lay is None:
                return None
            return self._sf_chain_walk(lay[0], lay[1], key, depth,
                                       seen | {td2})
        return None

    def _sf_chain_walk(self, chain, size, key, depth, seen):
        """one level of the inner walk over `chain` (a value type's
        instance layout, header-relative; `size` the header-excluded
        struct size). Exact hit wins; otherwise the largest entry < key
        whose own type SPANS the key descends -- the span test keeps
        padding and past-the-field reads honest."""
        if depth > 4 or not chain or not size or not 0x10 <= key < 0x10 + size:
            return None
        off = key if key in chain else max((k for k in chain if 0x10 <= k < key), default=None)
        if off is None:
            return None
        nm, ft = chain[off]
        fty = self._sf_ty_of(ft)
        fsz = self._sf_field_size(fty, depth + 1)
        if not fsz or not key < off + fsz <= 0x10 + size:
            return None
        if key == off:
            return nm, fty
        sub = self._sf_field_path(fty, key - off + 0x10, depth + 1,
                                  seen)
        if sub is None:
            return None
        return ('%s.%s' % (nm, sub[0]), sub[1])
