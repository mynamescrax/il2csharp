from il2cpp.prelude import *  # noqa: F401,F403
from il2cpp.binary import Binary, ELF
from bisect import bisect_right
from il2cpp.metadata import Metadata, MethodDef, check_acyclic
from il2cpp.names import source_path
from il2cpp.runtime.meta import CodeGenModule


def spec_indices(il, method=None):
    """Index explicit MethodSpec -> genericMethodPointers rows once per binary."""
    cache = il.__dict__.get('_awaiter_spec_indices')
    if cache is None:
        cache = {}
        for spec, index, _, _ in il.generic_method_table_list:
            if 0 <= spec < len(il.method_specs):
                group = cache.setdefault(il.method_specs[spec][0], {})
                if group.setdefault(spec, index) != index:
                    group[spec] = -1  # conflicting registrations cannot prove a target
        il._awaiter_spec_indices = cache
    return cache if method is None else cache.setdefault(method, {})


def spec_entry(il, si, mi):
    index = spec_indices(il, mi).get(si, -1)
    if 0 <= index < il.generic_method_pointers_count:
        return il.bin.qword(il.generic_method_pointers + 8 * index)
    return None


def shared_spec_entry(il, si):
    """Check the actual MethodRef or its one canonical reference instantiation."""
    if not 0 <= si < len(il.method_specs):
        return None
    mi, ci, gi = il.method_specs[si]
    indices = spec_indices(il, mi)
    if si in indices:
        # An explicit but invalid or conflicting row forbids falling back.
        return spec_entry(il, si, mi)

    def keys(inst, canonical=False):
        if inst == -1:
            return ()
        args = il._method_spec_type_args(inst)
        if not args:
            return None
        result = []
        for arg in args:
            key = il._closed_type_key(arg)
            if not key or key[-1]:
                return None
            if canonical and (key[0] in (0x0e, 0x12, 0x14, 0x1c, 0x1d)
                              or key[0] == 0x15 and key[1][0] == 0x12):
                key = (0x1c, 0)
            result.append(key)
        return tuple(result)

    # Only reference arguments share Object's ABI. Value arguments must
    # agree in their original position, including on generic owners.
    expected = keys(ci, True), keys(gi, True)
    if None in expected or expected == ((), ()):
        return None
    matches = [s for s in indices if tuple(keys(i) for i in il.method_specs[s][1:]) == expected]
    return spec_entry(il, matches[0], mi) if len(matches) == 1 else None


class _RegistrationMixin:
    def __init__(self, meta: Metadata, bin_: Binary):
        self.meta = meta
        self.bin = bin_
        self.code_reg_va = 0
        self.meta_reg_va = 0
        self._type_by_ptr = {}
        self.verbose = False
        # fix 72: per-typedef cache for static_off_names (it rebuilt
        # the dict on every sfblob read; the inner walk reads it again)
        self._static_names_cache = {}
        # These were historically class attributes.  TypeDef indices are
        # workspace-local, so sharing their results across Il2Cpp instances
        # can return another binary's inheritance/field chain.
        self._chain_cache = {}
        self._bases_cache = {}

    def log(self, *a):
        if self.verbose:
            print(*a, file=sys.stderr)

    @property
    def all_namespaces(self) -> set:
        """Every namespace referenced by a typedef, plus parent namespaces
        of dotted ones ('A.B' also yields 'A')."""
        if not hasattr(self, '_ns_set'):
            ns = set()
            for td in self.meta.typedefs:
                if td.namespace:
                    path = source_path(td.namespace)
                    ns.add(path)
                    parts = path.split('.')
                    for k in range(1, len(parts)):
                        ns.add('.'.join(parts[:k]))
            self._ns_set = ns
        return self._ns_set

    # ------------------------------------------------------------------
    def _data_sections(self):
        for s in self.bin.sections:
            if not s.is_exec and (s.is_data or isinstance(self.bin, ELF)) and s.rawsize:
                yield s

    def _data_hits(self, count):
        """Aligned uint32_t counts. The four bytes before a pointer are padding."""
        needle = struct.pack('<I', count)
        data = self.bin.d
        for s in self._data_sections():
            end = s.offset + min(s.size or s.rawsize, s.rawsize)
            pos = data.find(needle, s.offset, end)
            while pos >= 0:
                va = s.addr + pos - s.offset
                if not va & 7:
                    yield va
                pos = data.find(needle, pos + 1, end)

    def _record(self, va, length, counts):
        words = self.bin.read_qword_array(va, length)
        if words:
            for i in counts:
                words[i] &= 0xffffffff
        return words

    def _module_list(self, table, count, names, adjustors):
        b = self.bin
        if not table or b.va2off(table, count * 8) is None:
            return None
        modules = {}
        for mv in b.read_qword_array(table, count):
            if not mv:
                return None
            if adjustors:
                words = self._record(mv, 12, (1, 3, 6, 8, 10))
            else:
                words = self._record(mv, 10, (1, 4, 6, 8))
                if words:
                    words[3:3] = [0, 0]
            if not words:
                return None
            name = b.cstr(words[0]) if words[0] else None
            if not name or name not in names or name in modules:
                return None
            tables = ((1, 8), (3, 16))
            if self.meta.version == 31:
                tables += ((8, 12), (10, 16))  # token ranges and RGCTX entries
            for i, stride in tables:
                n, ptr = words[i:i + 2]
                if n and (not ptr or b.va2off(ptr, n * stride) is None):
                    return None
            # The reverse P/Invoke pair precedes both RGCTX pairs.
            modules[name] = CodeGenModule(name, *words[1:6], words[9], words[11], words[8], words[10])
        return modules

    def class_context(self, image, token):
        """Unity v31 RGCTX class entries for one module-local metadata token."""
        if self.meta.version != 31 or not 0 <= image < len(self.meta.images):
            return None
        module = self.modules.get(self.meta.images[image].name)
        if not module or not module.rgctx_ranges_count or not module.rgctx_count:
            return None
        cache = self.__dict__.setdefault('_context_ranges', {})
        b = self.bin
        if image not in cache:
            ranges = cache[image] = {}
            if (b.va2off(module.rgctx_ranges, 12 * module.rgctx_ranges_count) is not None and
                    b.va2off(module.rgctxs, 16 * module.rgctx_count) is not None):
                for key, first, count in self._registration_rows('rgctx ranges', module.rgctx_ranges,
                                                                 module.rgctx_ranges_count, '<III'):
                    ranges[key] = (first, count) if key not in ranges and first + count <= module.rgctx_count else None
        span = cache[image].get(token)
        if not span:
            return None
        first, count = span
        types = []
        for kind, ptr in self._registration_rows('rgctx', module.rgctxs + first * 16, count, '<I4xQ'):
            index = b.dword(ptr) if kind == 2 and ptr else None
            if index is None or index >= len(self.types) or not self.types[index]:
                return None
            types.append(self.types[index])
        return tuple(types)

    def find_registrations(self):
        if isinstance(self.bin, ELF):
            return self.find_registrations_android()
        self._find_registrations(android=False)

    def find_registrations_android(self):
        """ELF relocations are applied before discovery. Module order is immaterial."""
        if not isinstance(self.bin, ELF):
            raise ValueError('Android registration requires ELF')
        self._find_registrations(android=True)

    def _code_widths(self):
        """Unity changed CodeRegistration within v24, v27 and v29."""
        version = self.meta.version
        if version >= 31:
            return (17,)
        if version >= 29:
            return (15, 17)
        if version >= 27:
            return (14, 15)
        # The assembly name hash index disappeared before adjustor thunks.
        size = self.meta.tsize('assemblies')
        if size == len(self.meta.images) * 64:
            return (16, 17)
        if size == len(self.meta.images) * 68:
            return (14, 16)
        return (14, 16, 17)

    def _code_options(self, field, count, names, widths):
        """Normalize optional fields only after choosing the matching module layout."""
        b = self.bin
        table = b.qword(field)
        if not table or b.va2off(table, count * 8) is None:
            return
        legacy = self.meta.version < 27
        parsed = {}
        for n in widths:
            start = field - (n-1)*8
            words = b.read_qword_array(start, n)
            if not words:
                continue
            adjustors = n == 17 if legacy else n != 14
            if not adjustors:
                words.insert(4, 0)
            if legacy:
                del words[7:9]  # custom-attribute generators
                if n == 14:
                    words[-2:-2] = [0, 0]  # Windows Runtime factories
            if legacy or n < 17:
                words[9:9] = [0, 0]  # no separate instance/static unresolved arrays
            for j in (0, 2, 5, 7, 11, 13, 15):
                words[j] &= 0xffffffff
            if words[-2] != count:
                continue
            if adjustors not in parsed:
                parsed[adjustors] = self._module_list(table, count, names, adjustors)
            modules = parsed[adjustors]
            if not modules:
                continue
            # A known ABI width alone does not establish that the tables
            # are present or that a module can index the invoker table.
            if any(words[j] and (not words[j+1] or b.va2off(words[j+1], words[j]*8) is None)
                   for j in (0, 2, 5, 7, 11, 13)):
                continue
            if not self._invokers_fit(modules, words[5]):
                continue
            yield field, modules, start, words, adjustors

    def _invokers_fit(self, modules, count):
        for mod in modules.values():
            size = mod.method_pointer_count * 4
            if not mod.invoker_indices or not size:
                continue
            off = self.bin.va2off(mod.invoker_indices, size)
            if off is None:
                return False
            data = memoryview(self.bin.d)[off:off + size]
            if any(i < -1 or i >= count for i, in struct.iter_unpack('<i', data)):
                return False
        return True

    def _generic_indices_fit(self, words, adjustors):
        """A shifted header can mistake custom attributes for the invoker
        table. Check generic invokers too when module indices cannot decide.
        """
        b = self.bin
        count = b.dword(self.meta_reg_va + 32)
        ptr = b.qword(self.meta_reg_va + 40)
        specs = b.dword(self.meta_reg_va + 64)
        if not count:
            return True
        stride = 16 if adjustors else 12
        if not ptr or not specs or b.va2off(ptr, count * stride) is None:
            return False
        rows = self._registration_rows('generic methods', ptr, count, '<3i4x' if adjustors else '<3i')
        return all(0 <= spec < specs and -1 <= entry < words[2] and -1 <= invoker < words[5]
                   for spec, entry, invoker in rows)

    def _find_registrations(self, android):
        names = {image.name for image in self.meta.images}
        if not names or len(names) != len(self.meta.images):
            raise RuntimeError('empty or duplicate metadata image names')
        b = self.bin
        self.meta_reg_va = 0
        widths = self._code_widths()
        minimum = min(widths)

        def partial_tables():
            for s in self._data_sections():
                start = -s.addr & 7
                size = min(s.size or s.rawsize, s.rawsize) - start
                if size < minimum * 8:
                    continue
                off = s.offset + start
                view = memoryview(b.d)[off:off + size // 8 * 8]
                for i, (n,) in enumerate(struct.iter_unpack('<I4x', view)):
                    if i >= minimum - 2 and 0 < n < len(names):
                        yield s.addr + start + (i + 1) * 8, n

        # Prefer the full table. If some images are absent, require a unique
        # largest match; never pick a competing binary layout by scan order.
        full = ((addr + 8, len(names)) for addr in self._data_hits(len(names)))
        for entries in (full, partial_tables()):
            best, tie = None, False
            for field, count in entries:
                if best and count < len(best[1]):
                    continue
                options = self._code_options(field, count, names, widths)
                if len(widths) > 1:
                    options = list(options)
                    if len(options) > 1:
                        if not self.meta_reg_va:
                            self._find_metadata_registration()
                        options = [option for option in options if self._generic_indices_fit(*option[3:])]
                for option in options:
                    if best and count == len(best[1]):
                        tie = True
                    else:
                        best, tie = option, False
            if tie:
                raise RuntimeError('ambiguous codeGenModules registrations')
            if best:
                return self._load_registrations(*best, android=android)
        raise RuntimeError('codeGenModules pointer not found')

    def _load_registrations(self, field, modules, start, words, adjustors, android=False):
        self.code_gen_modules_field = field
        self.modules = modules
        self.code_reg_va = start
        self._has_adjustors = adjustors
        (self.reverse_p_invoke_count, self.reverse_p_invoke_wrappers,
         self.generic_method_pointers_count, self.generic_method_pointers,
         self.generic_adjustor_thunks, self.invoker_pointers_count, self.invoker_pointers,
         self.unresolved_virtual_call_count, self.unresolved_virtual_call_ptrs,
         self.unresolved_instance_call_ptrs, self.unresolved_static_call_ptrs) = words[:11]
        self.log('CodeRegistration @ %#x modules=%d' % (self.code_reg_va, len(modules)))
        if not self.meta_reg_va:
            self._find_metadata_registration()
        self._load_metadata_registration(android)
        self._check_type_references()
        self._build_method_address_map()
        self.load_function_bounds()
        self.bss_usage_map, self.icall_cells, self.rt_icall_resolve = {}, {}, None
        if not android and getattr(self.bin, 'machine', 0x8664) == 0x8664:
            from il2cpp.initguard import discover_class_init
            discover_class_init(self)
            if HAVE_ICED:
                self.scan_runtime_class_cache()

    def _find_metadata_registration(self):
        b = self.bin
        td = len(self.meta.typedefs)
        if not td:
            raise RuntimeError('no type definitions for MetadataRegistration')
        match = None
        for anchor in self._data_hits(td):
            if b.dword(anchor + 16) != td:
                continue
            words = self._record(anchor - 80, 14, range(0, 14, 2))
            if (not words or not words[6] or not words[7] or
                    b.va2off(words[7], words[6] * 8) is None or
                    any(not p or b.va2off(p, td * 8) is None for p in (words[11], words[13]))):
                continue
            # Every required byval row must point back to its own TypeDef.
            # An accidental zero in the first row alone proves nothing.
            table = b.va2off(words[7], words[6] * 8)
            for i, row in enumerate(self.meta.typedefs):
                if not 0 <= row.byval < words[6]:
                    break
                ptr = struct.unpack_from('<Q', b.d, table + row.byval * 8)[0]
                off = b.va2off(ptr, 12) if ptr else None
                if off is None or struct.unpack_from('<I', b.d, off)[0] != i:
                    break
            else:
                if match is not None:
                    raise RuntimeError('ambiguous MetadataRegistration')
                match = anchor
        if match is None:
            raise RuntimeError('MetadataRegistration not found')
        self.meta_reg_anchor = match
        self.meta_reg_va = match - 80

    def _registration_rows(self, label, ptr, count, fmt):
        if not count:
            return ()
        size = count * struct.calcsize(fmt)
        off = self.bin.va2off(ptr, size) if ptr else None
        if off is None:
            raise ValueError('unmapped or truncated registration table: ' + label)
        return struct.iter_unpack(fmt, memoryview(self.bin.d)[off:off + size])

    def _load_metadata_registration(self, android=False):
        b = self.bin
        words = self._record(self.meta_reg_va, 14, range(0, 14, 2))
        if len(words) != 14:
            raise ValueError('truncated MetadataRegistration')
        (self.generic_classes_count, self.generic_classes,
         self.generic_insts_count, self.generic_insts,
         self.generic_method_table_count, self.generic_method_table,
         self.types_count, self.types_ptr,
         self.method_specs_count, self.method_specs_ptr,
         self.field_offsets_count, self.field_offsets_ptr,
         self.type_sizes_count, self.type_sizes_ptr) = words
        if (android and self.generic_insts_count and
                (not self.generic_insts or b.va2off(self.generic_insts, self.generic_insts_count * 8) is None)):
            # Some Android builds do not expose a mapped GenericInst table.
            self.generic_insts_count = self.generic_insts = 0
        self.log('MetadataRegistration @ %#x types=%d' % (self.meta_reg_va, self.types_count))
        if any(n not in (0, len(self.meta.typedefs)) for n in (self.field_offsets_count, self.type_sizes_count)):
            raise ValueError('MetadataRegistration type counts disagree with metadata')
        rows = self._registration_rows
        rows('generic classes', self.generic_classes, self.generic_classes_count, '<Q')
        self.type_ptrs = [p for p, in rows('types', self.types_ptr, self.types_count, '<Q')]
        version = getattr(self.meta, 'version', 31)
        self._legacy_type_bits = version < 27
        if version == 27:
            # Unity 2020.3 and 2021.1 have the same registration widths.
            # Only the newer v27 layout marks value types in bit 31.
            layouts = set()
            for td in self.meta.typedefs:
                if not 0 <= td.byval < len(self.type_ptrs):
                    continue
                ptr = self.type_ptrs[td.byval]
                flags = b.dword(ptr + 8) if ptr else None
                if flags is None:
                    continue
                if flags & (1 << 30) or not td.is_valuetype and flags & (1 << 31):
                    raise ValueError('invalid v27 by-value type flags')
                if td.is_valuetype:
                    layouts.add(not flags & (1 << 31))
            # Pinned is valid only in locals. Check parameter witnesses
            # against definitions, even when both are present. Bit 29 on
            # its own could be a legacy modifier count or a modern byref.
            uncertain = False
            for i in {p.type for p in self.meta.params}:
                if not 0 <= i < len(self.type_ptrs) or not self.type_ptrs[i]:
                    continue
                flags = b.dword(self.type_ptrs[i] + 8) or 0
                if flags & (1 << 31):
                    layouts.add(False)
                if flags & (1 << 30):
                    layouts.add(True)
                uncertain |= bool(flags & (1 << 29))
            if len(layouts) > 1 or not layouts and uncertain:
                raise ValueError('ambiguous or conflicting v27 type flags')
            self._legacy_type_bits = next(iter(layouts), True)
            if self._type_by_ptr:
                self._type_by_ptr.clear()
                for cache in ('_argv_type_tuple_cache', '_generic_parts_cache', '_closed_type_key_cache',
                              '_tn_cache', '_gmn_cache', '_candidate_return_type_cache', '_shared_return_type_cache'):
                    self.__dict__.pop(cache, None)
        self.types = [self.type_from_ptr(p) for p in self.type_ptrs]
        self.generic_insts_list = [self._inst_record(p) for p, in rows(
            'generic instantiations', self.generic_insts, self.generic_insts_count, '<Q')]
        adjustors = getattr(self, '_has_adjustors', version >= 27)
        methods = rows('generic methods', self.generic_method_table, self.generic_method_table_count,
                       '<4i' if adjustors else '<3i')
        self.generic_method_table_list = list(methods) if adjustors else [(*row, -1) for row in methods]
        if version < 27 and getattr(self.meta, 'legacy_usages', None):
            self._load_usage_slots()
        self.method_specs = list(rows('method specs', self.method_specs_ptr, self.method_specs_count, '<3i'))

        self.field_offsets = []
        offsets = rows('field offsets', self.field_offsets_ptr, self.field_offsets_count, '<Q')
        for td, (ptr,) in zip(self.meta.typedefs, offsets):
            n = td.field_count
            off = b.va2off(ptr, n * 4) if ptr and n else None
            self.field_offsets.append(list(struct.unpack_from('<%di' % n, b.d, off)) if off is not None else None)

        # instance_size includes the object header. A zero/open or unreadable
        # size stays unknown; dropping its row would shift every following type.
        self.type_sizes = []
        for ptr, in rows('type sizes', self.type_sizes_ptr, self.type_sizes_count, '<Q'):
            size = b.dword(ptr) if ptr else None
            self.type_sizes.append(size - 16 if size and size >= 16 else None)

    # ------------------------------------------------------------------
    def _load_usage_slots(self):
        """Map pre-v27 metadata destinations to their actual writable cells."""
        b = self.bin
        count, ptr = b.qword(self.meta_reg_va + 112), b.qword(self.meta_reg_va + 120)
        if not count or not ptr or b.va2off(ptr, 8*count) is None:
            raise ValueError('missing or truncated metadata usage pointers')
        slots = {}
        for index, source in self.meta.legacy_usages.items():
            if index >= count:
                raise ValueError('metadata usage destination exceeds registration')
            cell = b.qword(ptr + index*8)
            if (not cell or cell & 7 or not any(s.chars & 0x80000000 and not s.is_exec and
                    s.addr <= cell and cell + 8 <= s.addr + (s.size or s.rawsize) for s in b.sections)):
                continue
            if slots.setdefault(cell, source) != source:
                slots[cell] = 0  # conflicting destinations cannot prove an identity
        self._legacy_slots = slots

    def _check_type_references(self):
        """Only the paired native registration gives the bounds of TypeIndex columns."""
        meta, types = self.meta, self.types
        for label, indices in (
                ('return', (m.return_type for m in meta.methods)), ('parameter', (p.type for p in meta.params)),
                ('field', (f.type for f in meta.fields)), ('event', (e[1] for e in meta.events)),
                ('interface', meta.interfaces),
                ('constraint', getattr(meta, 'generic_parameter_constraints', ()))):
            for row, index in enumerate(indices):
                if not 0 <= index < len(types) or types[index] is None:
                    raise ValueError('invalid %s type index %d at row %d' % (label, index, row))
        for method in meta.methods:
            if method.token >> 24 != 6 or not method.rid:
                raise ValueError('invalid metadata token for MethodDef %d' % method.index)
        parents = {}
        for td in meta.typedefs:
            if td.token >> 24 != 2 or not td.token & 0xffffff:
                raise ValueError('invalid metadata token for TypeDef %d' % td.index)
            if (not 0 <= td.byval < len(types) or types[td.byval] is None or
                    any(i != -1 and (not 0 <= i < len(types) or types[i] is None)
                        for i in (td.parent, td.element))):
                raise ValueError('invalid type index for TypeDef %d' % td.index)
            if td.declaring != -1:
                owner = meta.nested_owners[td.index]
                if (not 0 <= td.declaring < len(types) or types[td.declaring] is None or
                        types[td.declaring][1] & (1 << 29) or
                        td.declaring != meta.typedefs[owner].byval and self.td_of_ty(types[td.declaring]) != owner):
                    raise ValueError('conflicting declaring type for nested TypeDef %d' % td.index)
            if td.parent >= 0:
                parent = self.td_of_ty(types[td.parent])
                if parent is not None:
                    parents[td.index] = parent
        check_acyclic(parents, 'base types')

    def _build_method_address_map(self):
        """addr -> (kind, payload): kind 'method' -> GLOBAL method index; 'generic' -> spec index.
        MSVC folds identical bodies and IL2CPP shares one body across generic
        instantiations, so many addresses carry more than one true owner --
        `addr_to_method` keeps the first (for call sites that don't care which
        one, e.g. icall-cell/thunk checks); `addr_candidates` keeps all of
        them, keyed the same way, for call-site disambiguation in `_call`."""
        from collections import defaultdict
        b = self.bin
        self.addr_to_method: Dict[int, Tuple[str, int]] = {}
        self.addr_candidates: Dict[int, List[Tuple[str, int]]] = defaultdict(list)
        for img in self.meta.images:
            mod = self.modules.get(img.name)
            if not mod or not mod.method_pointers:
                continue
            rid_map = {}
            for ti in range(img.type_start, min(img.type_start + img.type_count, len(self.meta.typedefs))):
                t = self.meta.typedefs[ti]
                for mi in range(t.method_start, t.method_start + t.method_count):
                    if 0 <= mi < len(self.meta.methods):
                        rid = self.meta.methods[mi].rid
                        if rid in rid_map:
                            raise ValueError('duplicate MethodDef RID %d in %s' % (rid, img.name))
                        rid_map[rid] = mi
            ptrs = self.read_module_ptrs(mod)
            for i, p in enumerate(ptrs):
                if p and b.is_exec_va(p):
                    gmi = rid_map.get(i + 1)
                    if gmi is not None:
                        self.addr_to_method.setdefault(p, ('method', gmi))
                        self.addr_candidates[p].append(('method', gmi))
        # adjustor thunks: {u32 token; u32 pad; u64 thunk}
        for mod in self.modules.values():
            for token, thunk in self._registration_rows('adjustor thunks', mod.adjustor_thunks,
                                                        mod.adjustor_thunk_count, '<I4xQ'):
                if thunk and b.is_exec_va(thunk):
                    self.addr_to_method.setdefault(thunk, ('thunk', (mod.name, token)))
        # generic method pointers
        gmp = [p for p, in self._registration_rows('generic method pointers', self.generic_method_pointers,
                                                    self.generic_method_pointers_count, '<Q')]
        for mi, indices in spec_indices(self).items():
            if not 0 <= mi < len(self.meta.methods):
                continue
            for spec_idx, pointer_idx in indices.items():
                if not 0 <= pointer_idx < len(gmp):
                    continue
                p = gmp[pointer_idx]
                if p and b.is_exec_va(p):
                    owner = ('generic', spec_idx)
                    self.addr_to_method.setdefault(p, owner)
                    self.addr_candidates[p].append(owner)

        self.method_starts = sorted(self.addr_to_method)

    def method_pointer(self, image_name: str, m: MethodDef) -> int:
        mod = self.modules.get(image_name)
        if not mod or not mod.method_pointers:
            return 0
        idx = m.rid - 1
        if 0 <= idx < mod.method_pointer_count:
            ptrs = self.read_module_ptrs(mod)
            if idx < len(ptrs):
                ptr = ptrs[idx]
                if ptr and (not self.bin.is_exec_va(ptr) or self.bin.va2off(ptr) is None):
                    raise ValueError('non-executable method pointer %#x for MethodDef %d' % (ptr, m.index))
                return ptr
            raise ValueError('unmapped method pointer table: ' + image_name)
        return 0

    def read_module_ptrs(self, mod: CodeGenModule) -> List[int]:
        key = mod.method_pointers, mod.method_pointer_count
        cache = self.__dict__.setdefault('_mod_ptr_cache', {})
        if key not in cache:
            cache[key] = self.bin.read_qword_array(*key)
        return cache[key]

    def assign_images(self):
        for img_i, img in enumerate(self.meta.images):
            for ti in range(img.type_start, img.type_start + img.type_count):
                if ti >= len(self.meta.typedefs): break
                td = self.meta.typedefs[ti]
                for mi in range(td.method_start, td.method_start + td.method_count):
                    if mi < len(self.meta.methods):
                        self.meta.methods[mi].image = img_i

    def resolve_method_addrs(self):
        for m in self.meta.methods:
            if m.image < 0: continue
            img = self.meta.images[m.image]
            m.addr = self.method_pointer(img.name, m)

    def next_method_start(self, va):
        i = bisect_right(self.method_starts, va)
        return self.method_starts[i] if i < len(self.method_starts) else None

    # ==================================================================
    # name resolution
    # ==================================================================

    PRIM = {
        0x01: 'void', 0x02: 'bool', 0x03: 'char', 0x04: 'sbyte', 0x05: 'byte',
        0x06: 'short', 0x07: 'ushort', 0x08: 'int', 0x09: 'uint', 0x0a: 'long',
        0x0b: 'ulong', 0x0c: 'float', 0x0d: 'double', 0x0e: 'string',
        0x12: 'object', 0x16: 'System.TypedReference', 0x18: 'System.IntPtr', 0x19: 'System.UIntPtr',
    }
