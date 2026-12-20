from il2cpp.prelude import *  # noqa: F401,F403
from il2cpp.metadata import nested_owners
from il2cpp.csharp import FA_LITERAL, FA_STATIC, field_attrs, source_field_name
from il2cpp.names import method_ident, safe_ident, type_ident


def array_name(element, dimensions):
    """C# writes the outer rank first, including for mixed jagged and rectangular arrays."""
    suffix = re.search(r'(?:\[,*\])+$', element)
    split = suffix.start() if suffix else len(element)
    return element[:split] + '[' + dimensions + ']' + element[split:]


def nested_chain(il, index):
    """Type first, then its owners. The metadata nesting forest is validated at load."""
    chain = [index]
    parent = getattr(il, '_nested_owner', None)
    if parent:
        while (outer := parent(chain[-1])) is not None:
            if outer in chain:
                raise ValueError('cycle in nested types')
            chain.append(outer)
    return chain


class _TypesMixin:
    def _nested_owner(self, ti: int):
        """Owner typedef index for a nested type, or None. The typedef
        `declaring` field is -1 for top-level rows and out of range for
        nested ones, so owners resolve only through the forward
        `nested_types` table (inverted once per instance)."""
        rev = self.__dict__.get('_nested_owner_cache')
        if rev is None:
            rev = getattr(self.meta, 'nested_owners', None)
            if rev is None:
                rev = nested_owners(self.meta.typedefs, getattr(self.meta, 'nested_types', ()))
            self._nested_owner_cache = rev
        return rev.get(ti)

    def typedef_full(self, ti: int) -> str:
        if not (0 <= ti < len(self.meta.typedefs)):
            return '?'
        td = self.meta.typedefs[ti]
        parts = [td.name]
        ns = td.namespace
        for owner in nested_chain(self, ti)[1:]:
            outer = self.meta.typedefs[owner]
            parts.append(outer.name)
            ns = outer.namespace or ns
        base = '.'.join(reversed(parts))
        return (ns + '.' + base) if ns else base

    def type_from_ptr(self, ptr) -> Optional[Tuple[int, int]]:
        """Parse an Il2CppType struct at a native VA."""
        if not ptr:
            return None
        if ptr not in self._type_by_ptr:
            off = self.bin.va2off(ptr, 12)
            ty = None
            if off is not None:
                data, bits = struct.unpack_from('<QI', self.bin.d, off)
                if getattr(self, '_legacy_type_bits', getattr(getattr(self, 'meta', None), 'version', 31) < 27):
                    # Older headers allocate six modifier bits. Normalize their
                    # byref/pinned bits once, before any signature or ABI checks.
                    bits = (bits & 0x1fffffff) | ((bits >> 1) & 0x60000000)
                ty = data, bits
            self._type_by_ptr[ptr] = ty
        return self._type_by_ptr[ptr]

    def _array_element_rank(self, data):
        # Il2CppArrayType starts with an Il2CppType pointer and a rank byte.
        off = self.bin.va2off(data, 9) if data else None
        if off is None:
            return None, 0
        ptr, rank = struct.unpack_from('<QB', self.bin.d, off)
        if not ptr or not 1 <= rank <= 32:
            return None, 0
        element = self.type_from_ptr(ptr)
        return (element, rank) if element else (None, 0)

    def type_name(self, type_tuple, depth=0) -> str:
        """C# name for an Il2CppType tuple (data, bits)."""
        if type_tuple is None or depth > 6:
            return 'object'
        data, bits = type_tuple
        te = (bits >> 16) & 0xFF
        cache = self.__dict__.setdefault('_tn_cache', {})
        name = cache.get((data, bits, depth))
        if name:
            return name
        if te in self.PRIM and te != 0x12:
            nm = self.PRIM[te]
        elif te in (0x11, 0x12):  # valuetype / class
            td = self.meta.typedefs[data] if 0 <= data < len(self.meta.typedefs) else None
            if td is None or td.name == '<Module>':
                nm = 'object'
            else:
                nm = type_ident(self.typedef_full(data))
        elif te == 0x0f:  # ptr
            inner = self.type_from_ptr(data)
            nm = self.type_name(inner, depth + 1) + '*'
        elif te == 0x10:  # byref (enum)
            inner = self.type_from_ptr(data)
            nm = 'ref ' + self.type_name(inner, depth + 1)
        elif te == 0x1d:  # szarray
            inner = self.type_from_ptr(data)
            nm = array_name(self.type_name(inner, depth + 1), '')
        elif te == 0x15:  # genericinst
            nm = self._generic_inst_name(data, depth)
        elif te in (0x13, 0x1e):  # var / mvar
            gp = self.meta.generic_parameters[data] if 0 <= data < len(self.meta.generic_parameters) else None
            nm = safe_ident(gp[1]) if gp else ('T' if te == 0x13 else 'TArg')
        elif te == 0x14:  # multidim array
            inner, rank = self._array_element_rank(data)
            nm = array_name(self.type_name(inner, depth + 1), ',' * (rank - 1)) if rank else 'System.Array'
        else:
            nm = 'object'
        nm = nm.replace('@', '_')
        cache[(data, bits, depth)] = nm
        return nm

    @staticmethod
    def _type_enum(t):
        return (t[1] >> 16) & 0xFF if t else 0

    def _inst_record(self, ptr):
        # Il2CppGenericInst has a 32-bit count followed by pointer alignment.
        off = self.bin.va2off(ptr, 16) if ptr else None
        return struct.unpack_from('<I4xQ', self.bin.d, off) if off is not None else None

    def _generic_parts(self, gc_ptr):
        """Base type and the complete class argument list, native or synthetic."""
        synth = self.__dict__.get('_synthetic_insts', {}).get(gc_ptr)
        if synth is not None:
            return synth
        cache = self.__dict__.setdefault('_generic_parts_cache', {})
        if gc_ptr not in cache:
            off = self.bin.va2off(gc_ptr, 16) if gc_ptr else None
            if off is None:
                return None, None
            base_ptr, inst_ptr = struct.unpack_from('<QQ', self.bin.d, off)
            if getattr(self.meta, 'version', 31) < 27:
                # The first word holds a signed TypeDef index and four padding bytes.
                index = base_ptr & 0xffffffff
                if index >= len(self.meta.typedefs):
                    return None, None
                td = self.meta.typedefs[index]
                base = self.types[td.byval] if 0 <= td.byval < len(self.types) else None
                if (not base or base[0] != index or base[1] & (1 << 29) or
                        self._type_enum(base) != (0x11 if td.is_valuetype else 0x12)):
                    return None, None
            else:
                base = self.type_from_ptr(base_ptr)
            row = self._inst_record(inst_ptr)
            args = self._argv_type_tuples(*row) if row else None
            cache[gc_ptr] = base, args or None
        return cache[gc_ptr]

    def _generic_inst_args(self, ty):
        return self._generic_parts(ty[0])[1] if self._type_enum(ty) == 0x15 else None

    def _generic_inst_name(self, gc_ptr, depth) -> str:
        base, arg_types = self._generic_parts(gc_ptr)
        if self._type_enum(base) not in (0x11, 0x12) or not 0 <= base[0] < len(self.meta.typedefs):
            return 'object'
        full = type_ident(self.typedef_full(base[0]))
        if not arg_types:
            return full
        # Nested arguments belong on their declaring segments, even inside arrays.
        args = [self.type_name(t, depth + 1) for t in arg_types]
        return self._distribute_nested_args(base[0], full, args) or '%s<%s>' % (full, ', '.join(args))

    def _type_param_names(self, td) -> list:
        try:
            if getattr(td, 'generic_container', -1) == -1:
                return []
            gc = self.meta.generic_containers[td.generic_container]
            out = []
            for k in range(gc[1]):
                gi = gc[3] + k
                if gi < len(self.meta.generic_parameters):
                    out.append(safe_ident(self.meta.generic_parameters[gi][1]))
            return out
        except Exception:
            return []

    def _nested_own_params(self, td):
        """A nested type's OWN generic parameter names: its container holds
        the owner's mirrored leading parameters followed by exactly
        `backtick` own ones (`ConstraintComparer`1` carries `(T, K)` for
        owner `(T)`). A container without backtick that mirrors is fully
        shared (`DispatchDelegate`), contributing none. Returns None when
        the split is unprovable (including non-nested rows)."""
        try:
            oi = self._nested_owner(td.index)
            if oi is None:
                return None
            own_all = self._type_param_names(td)
            if not own_all:
                # No container to split: backtick (if any) decides below.
                return None
            m = re.match(r'^(.*)`(\d+)$', td.name or '')
            if not m:
                outer = self._type_param_names(self.meta.typedefs[oi])
                if len(own_all) <= len(outer) and list(own_all) == list(outer[:len(own_all)]):
                    return []
                return None
            b = int(m.group(2))
            if len(own_all) < b:
                return None
            prefix, own = own_all[:len(own_all) - b], own_all[len(own_all) - b:]
            outer = self._type_param_names(self.meta.typedefs[oi])
            if list(prefix) == list(outer[:len(prefix)]):
                return own
            return None
        except Exception:
            return None

    def _typedef_arity(self, td) -> int:
        # Nested arity is the OWN parameter count (mirror prefix excluded).
        try:
            oi = self._nested_owner(td.index)
            if oi is not None:
                own = self._nested_own_params(td)
                if own is not None:
                    return len(own)
        except Exception:
            pass
        try:
            m = re.match(r'^(.*)`(\d+)$', td.name or '')
        except Exception:
            return 0
        return int(m.group(2)) if m else 0

    def _distribute_nested_args(self, d, base, args):
        """Render `Owner_N<..>.Inner_M<..>` for a generic instantiation of a
        nested type: instantiation arguments fill outer parameters first,
        then the inner's own. Returns None unless the segment arities sum
        exactly to the argument count, in which case every segment spells
        the declared `_N` identifier. Non-nested and mismatched shapes keep
        the legacy single-argument-list rendering."""
        try:
            if not (0 <= d < len(self.meta.typedefs)):
                return None
            chain = nested_chain(self, d)
            if len(chain) < 2:
                return None
            arities = [self._typedef_arity(self.meta.typedefs[ti]) for ti in reversed(chain)]
            if sum(arities) != len(args):
                return None
            # base segments in source order; the last dotted component of
            # each rendered segment carries that segment's own suffix.
            segs = base.split('.')
            if len(segs) < len(chain):
                return None
            out = []
            pos = 0
            for seg, ar in zip(segs[-len(chain):], arities):
                short = seg.split('.')[-1]
                if ar:
                    out.append('%s<%s>' % (short, ', '.join(args[pos:pos + ar])))
                    pos += ar
                else:
                    out.append(short)
            if segs[:-len(chain)]:
                out = ['.'.join(segs[:-len(chain)])] + out
            return '.'.join(out)
        except Exception:
            return None

    def _argv_names(self, argv, argc, depth):
        args = self._argv_type_tuples(argc, argv)
        return [self.type_name(t, depth + 1) for t in args] if args else None

    _str_slots = None

    def string_slots(self):
        """[(slot VA, literal text)] for every StringLiteral usage slot in the binary."""
        if self._str_slots is not None:
            return self._str_slots
        out = []
        nlit = len(self.meta.string_literals)
        if getattr(self.meta, 'version', 31) < 27:
            self._str_slots = [(va, self.meta.string_literal(q & 0x1fffffff))
                               for va, q in sorted(getattr(self, '_legacy_slots', {}).items())
                               if q >> 29 == 5 and (q & 0x1fffffff) < nlit]
            return self._str_slots
        b = self.bin
        for sec in b.sections:
            if not sec.is_data or sec.is_exec or not sec.rawsize or not nlit:
                continue
            start = -sec.addr & 7
            available = min(sec.size or sec.rawsize, sec.rawsize) - start
            if available < 8:
                continue
            off = sec.offset + start
            slot_data = memoryview(b.d)[off:off + available // 8 * 8]
            for j, (q,) in enumerate(struct.iter_unpack('<Q', slot_data)):
                if q >> 29 == 5 and q & 1:
                    idx = (q & 0x1FFFFFFE) >> 1
                    if idx < nlit:
                        out.append((sec.addr + start + j * 8, self.meta.string_literal(idx)))
        self._str_slots = out
        return out

    def vtable_method(self, td_index, slot) -> Optional[int]:
        """global method index for virtual slot of typedef, or None.

        Fix 129: a vtable row is an encoded metadata usage, not a bare
        MethodDef index. Usage 6 (MethodRef) rows index the binary's
        methodSpec table -- a base method seen through a generic
        instantiation (`Task`1.InnerInvoke` in every Task-derived
        vtable) -- and decoding them as MethodDef rows named unrelated
        methods (TaskNode slot 13 read `DebugLogResizeListener..ctor`;
        only 64 of the fixture's 8,846 such rows agreed with their
        slot). An empty row (raw 0x0/0x1) is an abstract slot with no
        implementation in this type's chain; the declaring abstract
        method is the unique instance method of the type or an
        ancestor whose metadata `slot` equals it (1,523 fixture rows:
        1,020 own-type, 503 ancestor, 0 ambiguous)."""
        if not 0 <= td_index < len(self.meta.typedefs):
            return None
        td = self.meta.typedefs[td_index]
        row = td.vtable_start + slot
        if not 0 <= slot < td.vtable_count or not 0 <= row < len(self.meta.vtable_methods):
            return None
        v = self.meta.vtable_methods[row]
        legacy = getattr(self.meta, 'version', 31) < 27
        idx = (v & 0x1fffffff) if legacy else (v & 0x1ffffffe) >> 1
        if (legacy and not idx) or (not legacy and v in (0, 1)):
            return self._abstract_slot_method(td_index, slot)
        if v >> 29 == 6:
            return self._vt_method_ref(idx)
        if v >> 29 in (0, 3) and idx < len(self.meta.methods):
            return idx
        return None

    def _vt_method_ref(self, spec_idx) -> Optional[int]:
        """MethodDef behind a usage-6 (MethodRef) vtable row, or None."""
        specs = getattr(self, 'method_specs', None) or ()
        if 0 <= spec_idx < len(specs):
            md = specs[spec_idx][0]
            if 0 <= md < len(self.meta.methods):
                return md
        return None

    def _abstract_slot_method(self, td_index, slot) -> Optional[int]:
        """The abstract method owning an empty vtable row: the unique
        instance method of the type or its nearest ancestor whose
        metadata `slot` is `slot`; None when absent or ambiguous."""
        try:
            ti, depth = td_index, 0
            methods = self.meta.methods
            while ti is not None and 0 <= ti < len(self.meta.typedefs) and depth < 64:
                td = self.meta.typedefs[ti]
                hit = [j for j in range(td.method_start, td.method_start + td.method_count)
                       if 0 <= j < len(methods) and getattr(methods[j], 'slot', None) == slot
                       and not methods[j].is_static]
                if len(hit) == 1:
                    return hit[0]
                if hit:
                    return None
                p = td.parent
                ti = self.td_of_ty(self.types[p]) if 0 <= p < len(self.types) else None
                depth += 1
        except (AttributeError, IndexError, TypeError):
            return None
        return None

    def enum_members(self, td_idx):
        """Map decoded enum values to their emitted C# names. Keep the first alias."""
        cache = self.__dict__.setdefault('_enum_members_cache', {})
        if td_idx in cache:
            return cache[td_idx]
        cache[td_idx] = None
        if not 0 <= td_idx < len(self.meta.typedefs):
            return None
        td = self.meta.typedefs[td_idx]
        if not td.is_valuetype or not 0 <= td.element < len(self.types):
            return None
        te = self._type_enum(self.types[td.element])
        fields = self.meta.type_fields(td)
        if not 4 <= te <= 11 or not any(self.meta.fields[i].name == 'value__' for i in fields):
            return None
        out = {}
        for i in fields:
            field = self.meta.fields[i]
            attrs = field_attrs(self, field)
            dv = self.meta.field_default_values.get(i)
            if not (attrs & FA_STATIC and attrs & FA_LITERAL and dv):
                continue
            try:
                value = self.meta.default_value(te, dv[1])
            except (IndexError, ValueError, struct.error):
                continue
            out.setdefault(value, source_field_name(self, i))
        cache[td_idx] = out or None
        return cache[td_idx]

    def slot_max_arity(self, slot):
        """Largest declared arity (receiver included) of any
        instance method occupying this vtable slot across ALL
        typedefs -- a provable upper bound for trimming an
        unresolved VIRT_CALL's argument list (batch 21j's proof,
        applied to slot-indexed candidates). Lazy one-time scan."""
        cache = self.__dict__.setdefault('_slot_arity_cache', {})
        if not cache:
            mx = {}
            for ti, td in enumerate(self.meta.typedefs):
                for s in range(td.vtable_count):
                    idx = self.vtable_method(ti, s)
                    if idx is not None:
                        m = self.meta.methods[idx]
                        a = m.param_count + (0 if m.is_static else 1)
                        if a > mx.get(s, -1):
                            mx[s] = a
            cache.update(mx)
        return cache.get(slot)

    def interface_method_by_offset(self, type_text, rel_slot):
        """Resolve an interface-offset-search dispatch (todo lead
        #3): `type_text` is the interface's rendered typeof() display
        text (may be a closed generic, e.g. 'System.Collections.
        Generic.IEnumerator<Fusion.PlayerRef>'); `rel_slot` is the
        0-based index into THAT interface's own metadata method
        table. Ground truth (GameManager.CheckAllReady VA
        0x1806DF770): the runtime's linear scan of
        klass->interfaceOffsets[] lands on `offset` -- an ABSOLUTE
        slot in the receiver's class vtable where the interface's
        OWN method block begins -- and a call's further `+ K` bytes
        into that address reads the K/16'th method of the block.
        Interface typedefs carry no runtime vtable of their own
        (vtable_start is -1 -- interfaces are never instantiated), so
        metadata's method_start/method_count IS the authority for
        block order, not any BCL declaration-order assumption --
        verified against ground truth that IEnumerator's method[0]
        is MoveNext, not get_Current. Returns a global method index,
        or None when the type text or slot don't resolve."""
        idx = self.__dict__.setdefault('_td_by_full_name', None)
        if idx is None:
            idx = {}
            for i, td in enumerate(self.meta.typedefs):
                key = ('%s.%s' % (td.namespace, td.name)) if td.namespace else td.name
                idx[key] = i
            self._td_by_full_name = idx
        base, _, rest = type_text.partition('<')
        if rest:
            inner = rest[:-1] if rest.endswith('>') else rest
            depth = 0
            arity = 1
            for ch in inner:
                if ch == '<':
                    depth += 1
                elif ch == '>':
                    depth -= 1
                elif ch == ',' and depth == 0:
                    arity += 1
            key = '%s`%d' % (base, arity)
        else:
            key = base
        td_idx = idx.get(key)
        if td_idx is None and rest:
            # declaration spellings carry the arity as _N (fix
            # 113/117: EqualityComparer_1<T>) while metadata names
            # use `N -- try the exact key first so genuinely-named
            # Foo_2 rows still resolve, then the normalized one.
            norm = re.sub(r'_(\d+)$', r'`\1', base)
            td_idx = idx.get(norm) if norm != base else None
        if td_idx is None:
            return None
        td = self.meta.typedefs[td_idx]
        if not (0 <= rel_slot < td.method_count):
            return None
        return td.method_start + rel_slot

    def method_simple_name(self, method_index) -> str:
        m = self.meta.methods[method_index]
        td = self.meta.typedefs[m.declaring] if 0 <= m.declaring < len(self.meta.typedefs) else None
        return '%s.%s' % (safe_ident(td.name) if td else '?', method_ident(m.name))

    def generic_method_name(self, spec_index, short=True) -> str:
        """methodSpecs[i] = (methodDefinitionIndex, classIndexIndex, methodIndexIndex).
        Memoized: the address-collision disambiguation in `_call` calls this
        once per candidate at every ambiguous shared-generic-body call site,
        and some addresses carry thousands of candidates (MSVC/IL2CPP body
        sharing) -- unmemoized this made a subset build hang for 10+ minutes
        on mscorlib."""
        cache = self.__dict__.setdefault('_gmn_cache', {})
        ck = (spec_index, short)
        if ck in cache:
            return cache[ck]
        if not (0 <= spec_index < len(self.method_specs)):
            r = 'GenericMethod#%d' % spec_index
            cache[ck] = r
            return r
        md, ci, mi = self.method_specs[spec_index]
        m = self.meta.methods[md] if 0 <= md < len(self.meta.methods) else None
        if not m:
            r = 'GenericMethod#%d' % spec_index
            cache[ck] = r
            return r
        base = type_ident(self.typedef_full(m.declaring))
        name = method_ident(m.name)
        # method instantiation.  MethodSpec stores ZERO-based GenericInst
        # indices and spells "no instantiation" as -1, never as 0: across
        # all 175736 specs the zero-based read matches the declared generic
        # arity 100% of the time (32671 method rows, 144977 class rows, no
        # exceptions), while the former one-based read left 2749 rows whose
        # argument count contradicted the declaration it belongs to -- see
        # work/review89_spec_arity_census.py.  A row is None when its
        # registration data was unreadable; unpacking that would raise.
        margs = None
        mrow = self.generic_insts_list[mi] \
            if 0 <= mi < len(self.generic_insts_list) else None
        if mrow is not None:
            argc, argv = mrow
            margs = self._argv_names(argv, argc, 0)
        # class instantiation (only if declaring type is generic)
        cargs = None
        crow = self.generic_insts_list[ci] \
            if 0 <= ci < len(self.generic_insts_list) else None
        if crow is not None:
            argc, argv = crow
            cargs = self._argv_names(argv, argc, 0)
        if cargs:
            base = self._distribute_nested_args(m.declaring, base, cargs) or '%s<%s>' % (base, ', '.join(cargs))
        if margs:
            name += '<%s>' % ', '.join(margs)
        r = '%s.%s' % (base, name)
        cache[ck] = r
        return r

    def _argv_type_tuples(self, argc, argv):
        """Closed type arguments stored in one Il2CppGenericInst.

        Return ``None`` rather than a partial tuple when registration data is
        unreadable.  Return-type consensus is an all-candidates proof; one
        missing argument must therefore make it decline.
        """
        cache = self.__dict__.setdefault('_argv_type_tuple_cache', {})
        ck = (argc, argv)
        if ck in cache:
            return cache[ck]
        result = None
        if isinstance(argc, int) and 0 <= argc <= 64 and (argv or argc == 0):
            ptrs = self.bin.read_qword_array(argv, argc) if argc else []
            if len(ptrs) == argc:
                values = tuple(self.type_from_ptr(p) for p in ptrs)
                if None not in values:
                    result = values
        cache[ck] = result
        return result

    def _method_spec_type_args(self, inst_index):
        """Type tuples for a method-spec class/method instantiation.

        MethodSpec stores zero-based GenericInst indices; -1 means that the
        corresponding class or method has no instantiation.  The base is not
        an assumption: it is the only one of the two that agrees with every
        declared generic arity in the corpus (work/review89_spec_arity_census.py).
        """
        if not (0 <= inst_index < len(self.generic_insts_list)):
            return None
        row = self.generic_insts_list[inst_index]
        return self._argv_type_tuples(*row) if row is not None else None

    def _closed_type_key(self, ty):
        """Structural identity for a fully closed managed type.

        Parameter/field attributes in the low bits do not change type
        identity, but byref does change both meaning and ABI.  VAR/MVAR at
        any depth makes the key unavailable: printing an open ``T`` as a
        concrete call result would only replace one unknown with another.
        """
        cache = self.__dict__.setdefault('_closed_type_key_cache', {})
        if ty in cache:
            return cache[ty]

        def walk(cur, depth, seen):
            if cur is None or depth > 16:
                return None
            data, bits = cur
            te = (bits >> 16) & 0xFF
            byref = (bits >> 29) & 1
            marker = (data, te)
            if marker in seen:
                return None
            if te in (0x13, 0x1e):       # VAR / MVAR
                return None
            if 0x01 <= te <= 0x0e or te in (0x16, 0x18, 0x19, 0x1c):
                return (te, byref)
            if te in (0x11, 0x12, 0x55):
                return (te, data, byref)
            if te in (0x0f, 0x10, 0x1d):  # pointer / byref / szarray
                inner = self.type_from_ptr(data)
                ik = walk(inner, depth + 1, seen | {marker})
                return (te, ik, byref) if ik is not None else None
            if te == 0x14:               # Il2CppArrayType (multidim)
                inner, rank = self._array_element_rank(data)
                ik = walk(inner, depth + 1, seen | {marker})
                return (te, ik, rank, byref) if ik is not None else None
            if te == 0x15:               # GENERICINST
                base, args = self._generic_parts(data)
                if self._type_enum(base) not in (0x11, 0x12) or not args:
                    return None
                bk = walk(base, depth + 1, seen | {marker})
                if bk is None:
                    return None
                keys = tuple(walk(a, depth + 1, seen | {marker}) for a in args)
                return (te, bk, keys, byref) \
                    if all(k is not None for k in keys) else None
            # Unsupported/rare compound classes may hide type parameters;
            # declining is safer than treating an opaque pointer as closed.
            return None

        result = walk(ty, 0, set())
        cache[ty] = result
        return result

    def _synthetic_inst(self, base_tup, arg_tups, bits=(0x15 << 16)):
        """Closed GENERICINST tuple for `base_tup` applied to `arg_tups`.

        Some closed nested types (e.g. `Dictionary<K,V>.Enumerator` for a
        concrete `K,V`) have no row in `il.types`; without a tuple no
        consumer (names, keys, receiver proofs) can see them. The tuple's
        data is a per-runtime key outside the uint64 native address space.
        The base must be a CLASS/VALUETYPE and every argument closed."""
        if not isinstance(base_tup, tuple) or len(base_tup) != 2:
            return None
        if self._type_enum(base_tup) not in (0x11, 0x12):
            return None
        if not (0 <= base_tup[0] < len(self.meta.typedefs)):
            return None
        args = tuple(arg_tups) if arg_tups is not None else None
        if args is None or not args:
            return None
        for a in args:
            if not isinstance(a, tuple) or len(a) != 2:
                return None
            if self._closed_type_key(a) is None:
                return None
        cache = self.__dict__.setdefault('_synthetic_cache', {})
        key = (base_tup, args, bits)
        va = cache.get(key)
        if va is None:
            va = (1 << 64) + len(cache)
            cache[key] = va
            self.__dict__.setdefault('_synthetic_insts', {})[va] = (base_tup, args)
        return (va, bits)

    def _subst_closed(self, ty, class_args, method_args, depth=0):
        """Closed tuple for `ty` with VAR/MVAR substituted, even nested.

        Single-level VAR/MVAR uses the spec's class (0x13) or method
        (0x1e) instantiation, preserving the return signature's byref bit
        (the old `candidate_return_type` rule, unchanged). A GENERICINST
        whose every argument closes rebuilds through `_synthetic_inst`
        (no binary row need exist); anything unbound, unreadable, or
        partially closed declines with None -- never a half-open guess.
        Already-closed non-generic shapes pass through untouched."""
        if depth > 8:
            return None
        if ty is None or not isinstance(ty, tuple) or len(ty) != 2:
            return None
        data, bits = ty
        te = (bits >> 16) & 0xFF
        if te in (0x13, 0x1e):
            args = class_args if te == 0x13 else method_args
            if not args:
                return None
            if not (0 <= data < len(self.meta.generic_parameters)):
                return None
            ordinal = self.meta.generic_parameters[data][4]
            actual = args[ordinal] if 0 <= ordinal < len(args) else None
            if actual is None or not isinstance(actual, tuple) or len(actual) != 2:
                return None
            if self._closed_type_key(actual) is None:
                return None
            # Type arguments cannot themselves be byref.  The return
            # signature owns that bit; the argument owns enum/data.
            return (actual[0], (actual[1] & ~(1 << 29)) | (bits & (1 << 29)))
        if te == 0x15:
            base_tup, open_args = self._generic_parts(data)
            if open_args is None:
                return None
            closed = []
            for a in open_args:
                sa = self._subst_closed(a, class_args, method_args, depth + 1)
                if sa is None:
                    return None
                closed.append(sa)
            return self._synthetic_inst(base_tup, tuple(closed), bits)
        if self._closed_type_key(ty) is None:
            return None
        return ty

    def candidate_return_type(self, candidate):
        """Closed return type for one address candidate, if provable."""
        cache = self.__dict__.setdefault('_candidate_return_type_cache', {})
        if candidate in cache:
            return cache[candidate]
        result = None
        kind, index = candidate
        spec = None
        if kind == 'method':
            mi = index
        elif kind == 'generic' and 0 <= index < len(self.method_specs):
            spec = self.method_specs[index]
            mi = spec[0]
        else:
            mi = -1
        if 0 <= mi < len(self.meta.methods):
            ri = self.meta.methods[mi].return_type
            ty = self.types[ri] if 0 <= ri < len(self.types) else None
            if spec is not None:
                result = self._subst_closed(
                    ty, self._method_spec_type_args(spec[1]),
                    self._method_spec_type_args(spec[2]))
            elif self._closed_type_key(ty) is not None:
                result = ty
        cache[candidate] = result
        return result

    def _return_abi_is_known(self, ty):
        """Whether ``ty`` has an exact Win64 managed return ABI."""
        if ty is None:
            return False
        bits = ty[1]
        if (bits >> 29) & 1:
            return False                # ref-return syntax is not modelled
        te = (bits >> 16) & 0xFF
        if te == 0x11:
            size = self.value_type_size(ty[0])
            return size is not None and size > 0
        if te == 0x15:
            td = self.td_of_ty(ty)
            return td is not None and not self.meta.typedefs[td].is_valuetype
        if te == 0x16:
            return self.td_of_ty(ty) is not None
        # Everything below is scalar, pointer, or managed ref.
        return te in set(range(0x01, 0x10)) | {
            0x0f, 0x12, 0x14, 0x18, 0x19, 0x1c, 0x1d}

    def shared_return_type(self, target):
        """Return type agreed by every metadata owner of ``target``.

        Identity may remain ambiguous after receiver/rgctx argument proofs,
        yet its result ABI and managed type need not be.  Consensus reveals
        only what every possible owner states; a missing, open-generic, or
        disagreeing candidate keeps the old unknown result.
        """
        cache = self.__dict__.setdefault('_shared_return_type_cache', {})
        if target in cache:
            return cache[target]
        cands = self.addr_candidates.get(target)
        result = None
        if cands and len(cands) > 1:
            first_key = None
            first_type = None
            for candidate in cands:
                ty = self.candidate_return_type(candidate)
                key = self._closed_type_key(ty)
                if key is None or not self._return_abi_is_known(ty):
                    break
                if first_key is None:
                    first_key, first_type = key, ty
                elif key != first_key:
                    break
            else:
                result = first_type
        cache[target] = result
        return result
