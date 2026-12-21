import struct
from copy import copy
from dataclasses import dataclass
from typing import Dict, List, Tuple

from il2cpp.common import compressed_int, i32, read_compressed_uint, u16, u32
from il2cpp.names import safe_ident

HEADER_TABLES = [
    # (name, struct_size or None)
    ('stringLiteral', 8), ('stringLiteralData', 1), ('string', 1),
    ('events', 24), ('properties', 20), ('methods', 32),
    ('parameterDefaultValues', 12), ('fieldDefaultValues', 12),
    ('fieldAndParameterDefaultValueData', 1), ('fieldMarshaledSizes', 12),
    ('parameters', 12), ('fields', 12), ('genericParameters', 16),
    ('genericParameterConstraints', 4),
    ('genericContainers', 16), ('nestedTypes', 4), ('interfaces', 4),
    ('vtableMethods', 4), ('interfaceOffsets', 8),
    ('typeDefinitions', None),  # version dependent
    ('images', 40), ('assemblies', None),
    ('fieldRefs', 8), ('referencedAssemblies', 4),
    ('attributeData', 1), ('attributeDataRange', 8),
    ('unresolvedVirtualCallParameterTypes', 4),
    ('unresolvedVirtualCallParameterRanges', 8),
    ('windowsRuntimeTypeNames', 8), ('windowsRuntimeStrings', 1),
    ('exportedTypeDefinitions', 4),
]
# First metadata version containing each optional header table.
V_TABLES_MIN = {
    'genericParameterConstraints': 0,
    'fieldRefs': 19, 'referencedAssemblies': 20,
    'unresolvedVirtualCallParameterTypes': 22,
    'unresolvedVirtualCallParameterRanges': 22,
    'windowsRuntimeTypeNames': 23, 'windowsRuntimeStrings': 27,
    'exportedTypeDefinitions': 24,
    'attributeData': 29, 'attributeDataRange': 29,
}


@dataclass
class TypeDef:
    index: int
    name: str
    namespace: str
    byval: int
    declaring: int
    parent: int
    element: int
    generic_container: int
    flags: int
    field_start: int
    method_start: int
    event_start: int
    property_start: int
    nested_start: int
    interfaces_start: int
    vtable_start: int
    iface_offsets_start: int
    method_count: int
    property_count: int
    field_count: int
    event_count: int
    nested_count: int
    vtable_count: int
    interfaces_count: int
    iface_offsets_count: int
    bitfield: int
    token: int

    @property
    def is_valuetype(self): return bool(self.bitfield & 1)
    @property
    def is_enum(self): return bool(self.bitfield & 2)
    @property
    def has_cctor(self): return bool(self.bitfield & 8)


@dataclass
class MethodDef:
    index: int
    name: str
    declaring: int
    return_type: int
    parameter_start: int
    generic_container: int
    token: int
    flags: int
    iflags: int
    slot: int
    param_count: int
    image: int = -1
    addr: int = 0

    @property
    def is_static(self): return bool(self.flags & 0x10)
    @property
    def rid(self): return self.token & 0xFFFFFF


@dataclass
class FieldDef:
    name: str
    type: int
    token: int


@dataclass
class ParamDef:
    name: str
    token: int
    type: int


def parameter_modifier(ty):
    """Il2CppType.attrs holds ParamAttributes. Only Out without In means C# out."""
    if not ty or not ty[1] & (1 << 29):
        return ''
    return 'out ' if ty[1] & 3 == 2 else 'ref '


def source_params(meta, method):
    """Parameter rows for C# emission. Preserve raw metadata and ABI order.

    Reserve every original C# spelling before minting names, including later
    parameters. A repeated `_` is a valid lambda discard in source but in
    the recovered ordinary method each slot needs a usable identifier.
    """
    rows = meta.method_params(method)
    if not rows:
        return rows
    names = [safe_ident(p.name) for p in rows]
    reserved = set(names)
    if len(reserved) == len(names) and '__ret' not in reserved:
        return rows
    result = list(rows)
    seen = {'__ret'}
    repeated_discard = names.count('_') > 1
    for i, name in enumerate(names):
        if name in seen or (name == '_' and repeated_discard):
            alias = 'arg%d' % (i + 1)
            while alias in reserved:
                alias += '_'
            reserved.add(alias)
            result[i] = copy(rows[i])
            result[i].name = alias
        seen.add(name)
    return result


@dataclass
class ImageDef:
    name: str
    assembly_index: int
    type_start: int
    type_count: int
    entry_point: int
    token: int


def nested_owners(typedefs, nested):
    """Build a single-parent forest before traversing any generated types."""
    owners = {}
    for parent, td in enumerate(typedefs):
        count = getattr(td, 'nested_count', 0)
        if not count:
            continue
        start = td.nested_start
        if not 0 <= start <= len(nested) - count:
            raise ValueError('invalid nested type range')
        for child in nested[start:start + count]:
            if not 0 <= child < len(typedefs) or child in owners:
                raise ValueError('invalid or duplicate nested type index')
            owners[child] = parent
    check_acyclic(owners, 'nested types')
    return owners


def check_acyclic(owners, label):
    """Check a single-parent graph in linear time, including very deep chains."""
    done = set()
    for ti in owners:
        path = set()
        while ti in owners and ti not in done:
            if ti in path:
                raise ValueError('cycle in ' + label)
            path.add(ti)
            ti = owners[ti]
        done.update(path)


class Metadata:
    def __init__(self, path: str):
        self.path = path
        with open(path, 'rb') as source:
            self.d = source.read()
        if len(self.d) < 8:
            raise ValueError('truncated metadata header')
        self.version = i32(self.d, 4)
        if u32(self.d, 0) != 0xFAB11BAF:
            raise ValueError('not a global-metadata.dat file: %s' % path)
        if not (24 <= self.version <= 31 or self.version == 39):
            raise ValueError('unsupported metadata version %d' % self.version)
        self.v31 = self.version >= 31
        # v38+ (Unity 6.3/6.4) is a different on-disk format: 12-byte section
        # descriptors (offset, size, count) and variable-width indices.
        self.v39 = self.version >= 38
        self._parse_header()
        self._parse_tables()

    # -- header -------------------------------------------------------------
    def _parse_header(self):
        d = self.d
        self.hdr = {}
        self.hdr['sanity'] = u32(d, 0)
        self.hdr['version'] = i32(d, 4)
        names = [name for name, _ in HEADER_TABLES if self.version >= V_TABLES_MIN.get(name, 0)]
        width = 12 if self.v39 else 8
        end = 8 + len(names) * width
        if len(d) < end:
            raise ValueError('truncated metadata section table')
        # Older Unity headers can carry usage and attribute tables in place
        # of the v29 attribute data. The first data offset delimits the header.
        if self.version < 29:
            extra = 4 if self.version == 24 else 2
            first = min((i32(d, off) for off in range(8, end, 8) if i32(d, off) > 0), default=0)
            if first == end + extra * width:
                if self.version == 24:
                    k = names.index('fieldRefs')
                    names[k:k] = ['metadataUsageLists', 'metadataUsagePairs']
                k = names.index('unresolvedVirtualCallParameterTypes')
                names[k:k] = ['attributesInfo', 'attributeTypes']
                if first > len(d):
                    raise ValueError('truncated metadata section table')
                end = first
        spans = []
        for i, name in enumerate(names):
            off = 8 + i * width
            start, size = struct.unpack_from('<ii', d, off)
            if size < 0 or start < 0 or (size and (start < end or start + size > len(d))):
                raise ValueError('invalid metadata section: ' + name)
            if size:
                spans.append((start, start + size, name))
            self.hdr[name + 'Offset'] = start
            self.hdr[name + 'Size'] = size
            if self.v39:
                count = i32(d, off + 8)
                if count < 0:
                    raise ValueError('negative row count: ' + name)
                self.hdr[name + 'Count'] = count
        spans.sort()
        for previous, current in zip(spans, spans[1:]):
            if previous[1] > current[0]:
                raise ValueError('overlapping metadata sections: %s, %s' % (previous[2], current[2]))

    def _validate_rows(self):
        if self.v39:
            self._v39_widths()
        else:
            self.typedef_stride = 88
            self.gparam_stride = 16
            self.method_stride = 36 if self.v31 else 32
            self.image_stride = 40
            self.param_stride = self.field_stride = 12
            # The version word has no minor component. Older v24 rows can
            # include a byref type index, immediately after byval.
            size = self.tsize('typeDefinitions')
            if self.version == 24 and size:
                io, length = self.toff('images'), self.tsize('images')
                n = sum(u32(self.d, io + i + 12) for i in range(0, length - 39, 40))
                choices = [s for s in (88, 92) if not size % s and (not n or size == s * n)]
                if len(choices) != 1:
                    raise ValueError('ambiguous or unsupported v24 typeDefinitions layout')
                self.typedef_stride = choices[0]
        widths = dict(typeDefinitions=self.typedef_stride, genericParameters=self.gparam_stride,
                      methods=self.method_stride, images=self.image_stride, parameters=self.param_stride,
                      fields=self.field_stride, stringLiteral=4 if self.v39 else 8)
        self.field_ref_stride = 8
        if 'metadataUsageListsSize' in self.hdr:
            widths.update(metadataUsageLists=8, metadataUsagePairs=8)
        if self.v39:
            if self.tsize('fieldRefs') != 8 * self.hdr['fieldRefsCount']:
                self.field_ref_stride = 4 + self.type_idx
            widths.update(properties=20, events=20 + self.type_idx, fieldRefs=self.field_ref_stride,
                          genericContainers=16, vtableMethods=4,
                          parameterDefaultValues=8 + self.type_idx, fieldDefaultValues=8 + self.type_idx)
            # Index-only arrays may retain 32-bit storage on older producers.
            for name, width in (('nestedTypes', self.td_idx), ('interfaces', self.type_idx),
                                ('genericParameterConstraints', self.type_idx)):
                count = self.hdr[name + 'Count']
                widths[name] = 4 if self.tsize(name) == 4 * count else width
            self.nested_stride = widths['nestedTypes']
            self.interface_stride = widths['interfaces']
            self.constraint_stride = widths['genericParameterConstraints']
        else:
            self.type_idx = self.nested_stride = self.interface_stride = self.constraint_stride = 4
        for name, stride in widths.items():
            size = self.tsize(name)
            if size % stride or (self.v39 and self.hdr[name + 'Count'] != size // stride):
                raise ValueError('invalid row count or size: ' + name)
        if not self.v39:
            for name, stride in HEADER_TABLES:
                if name in widths or name + 'Size' not in self.hdr or not stride or stride == 1:
                    continue
                if self.tsize(name) % stride:
                    raise ValueError('incomplete metadata row: ' + name)

    def toff(self, table): return self.hdr[table + 'Offset']
    def tsize(self, table): return self.hdr[table + 'Size']

    @staticmethod
    def _idx_width(count):
        return 1 if count <= 0xFF else 2 if count <= 0xFFFF else 4

    def _ridx(self, off, width):
        if width not in (1, 2, 4) or off < 0 or off + width > len(self.d):
            raise ValueError('invalid or truncated metadata index')
        if width == 1:
            v = self.d[off]
            return -1 if v == 0xFF else v
        if width == 2:
            v = u16(self.d, off)
            return -1 if v == 0xFFFF else v
        return i32(self.d, off)

    def _v39_widths(self):
        """v39 serializes several table indices at the narrowest width that
        holds the table's row count (1, 2 or 4 bytes), and the row size
        follows from that.  Widths mirror Il2CppDumper's v38+ reader."""
        c = self.hdr
        self.td_idx = self._idx_width(c['typeDefinitionsCount'])
        self.gc_idx = self._idx_width(c['genericContainersCount'])
        self.param_idx = self._idx_width(c['parametersCount'])
        self.method_idx = 4          # widened in v105
        # Empty interfaceOffsets gives no width evidence. Other populated
        # tables must independently agree on the same runtime type index.
        widths = {1, 2, 4}
        for name, base, columns in (('interfaceOffsets', 4, 1),
                                    ('typeDefinitions', 68 + self.gc_idx, 3),
                                    ('methods', 20 + self.td_idx + self.param_idx + self.gc_idx, 1),
                                    ('parameters', 8, 1), ('fields', 8, 1)):
            size, count = self.tsize(name), c[name + 'Count']
            if size or count:
                widths = {w for w in widths if count * (base + columns * w) == size}
                if not widths:
                    raise ValueError('invalid row count or size: ' + name)
        self.type_idx = max(widths)
        self.typedef_stride = 68 + 3 * self.type_idx + self.gc_idx
        self.method_stride = 20 + self.td_idx + self.type_idx + self.param_idx + self.gc_idx
        self.image_stride = 28 + 2 * self.td_idx + self.method_idx
        self.param_stride = 8 + self.type_idx
        self.field_stride = 8 + self.type_idx
        self.gparam_stride = 12 + self.gc_idx

    # -- tables ---------------------------------------------------------------
    def _parse_tables(self):
        d, h = self.d, self.hdr
        self._validate_rows()
        self.string_off = h['stringOffset']
        self.string_size = h['stringSize']
        self._str_cache: Dict[int, str] = {}

        # string literals
        so, sc = h['stringLiteralOffset'], h['stringLiteralSize']
        if self.v39:
            # v35+ dropped the length: it is the distance to the next
            # literal's dataIndex (the last one runs to the data section end).
            raw = [u32(d, so + i * 4) for i in range(h['stringLiteralCount'])]
            data_size = h['stringLiteralDataSize']
            self.string_literals: List[Tuple[int, int]] = []
            for i, do in enumerate(raw):
                end = raw[i + 1] if i + 1 < len(raw) else data_size
                if end < do:
                    raise ValueError('unordered string literal offsets')
                self.string_literals.append((end - do, do))
        else:
            self.string_literals: List[Tuple[int, int]] = [
                (u32(d, so + i * 8), u32(d, so + i * 8 + 4)) for i in range(sc // 8)]

        if any(start + length > h['stringLiteralDataSize'] for length, start in self.string_literals):
            raise ValueError('string literal outside stringLiteralData')

        # images
        io, ic = h['imagesOffset'], h['imagesSize']
        self.images: List[ImageDef] = []
        if self.v39:
            stride = self.image_stride
            for i in range(h['imagesCount']):
                b = io + i * stride
                p = b + 8
                ts = self._ridx(p, self.td_idx); p += self.td_idx
                p += 4                                  # typeCount
                p += self.td_idx                        # exportedTypeStart
                p += 4                                  # exportedTypeCount
                ep = self._ridx(p, self.method_idx); p += self.method_idx
                token = u32(d, p)
                self.images.append(ImageDef(self.getstr(u32(d, b)), i32(d, b + 4), ts,
                                            u32(d, b + 8 + self.td_idx), ep, token))
        else:
            for i in range(ic // 40):
                b = io + i * 40
                self.images.append(ImageDef(
                    self.getstr(u32(d, b)), i32(d, b + 4), i32(d, b + 8),
                    u32(d, b + 12), i32(d, b + 24), u32(d, b + 28)))

        # v24 includes the byref index; later fixed-width rows omit it.
        tdo, tdc = h['typeDefinitionsOffset'], h['typeDefinitionsSize']
        self.typedefs: List[TypeDef] = []
        if self.v39:
            stride = self.typedef_stride
            for i in range(h['typeDefinitionsCount']):
                b = tdo + i * stride
                p = b + 8
                byval = self._ridx(p, self.type_idx); p += self.type_idx
                declaring = self._ridx(p, self.type_idx); p += self.type_idx
                parent = self._ridx(p, self.type_idx); p += self.type_idx
                gc = self._ridx(p, self.gc_idx); p += self.gc_idx
                flags = u32(d, p); p += 4
                field_start = self._ridx(p, 4); p += 4
                method_start = self._ridx(p, self.method_idx); p += self.method_idx
                event_start = self._ridx(p, 4); p += 4
                property_start = self._ridx(p, 4); p += 4
                nested_start = self._ridx(p, 4); p += 4
                interfaces_start = self._ridx(p, 4); p += 4
                vtable_start = i32(d, p); p += 4
                iface_offsets_start = self._ridx(p, 4); p += 4
                counts = struct.unpack_from('<8H', d, p); p += 16
                bitfield = u32(d, p); p += 4
                token = u32(d, p)
                self.typedefs.append(TypeDef(
                    i, self.getstr(u32(d, b)), self.getstr(u32(d, b + 4)), byval, declaring,
                    parent, -1, gc, flags, field_start, method_start, event_start,
                    property_start, nested_start, interfaces_start, vtable_start,
                    iface_offsets_start, counts[0], counts[1], counts[2], counts[3],
                    counts[4], counts[5], counts[6], counts[7], bitfield, token))
        else:
            stride = self.typedef_stride
            n = tdc // stride
            for i in range(n):
                b = tdo + i * stride
                # Skip the optional byref index; all offsets below are
                # relative to the common suffix starting at declaringType.
                name, namespace, byval = struct.unpack_from('<3i', d, b)
                pos = b + stride - 76
                rest = struct.unpack_from('<4iI8i8HII', d, pos)
                self.typedefs.append(TypeDef(i, self.getstr(name), self.getstr(namespace), byval, *rest))

        # methods: v31 adds returnParameterToken
        mo, mc = h['methodsOffset'], h['methodsSize']
        self.methods: List[MethodDef] = []
        if self.v39:
            stride = self.method_stride
            for i in range(h['methodsCount']):
                b = mo + i * stride
                p = b + 4
                declaring = self._ridx(p, self.td_idx); p += self.td_idx
                ret = self._ridx(p, self.type_idx); p += self.type_idx
                p += 4                                  # returnParameterToken
                pstart = self._ridx(p, self.param_idx); p += self.param_idx
                gc = self._ridx(p, self.gc_idx); p += self.gc_idx
                token = u32(d, p); p += 4
                flags, iflags, slot, pcount = struct.unpack_from('<4H', d, p)
                self.methods.append(MethodDef(
                    i, self.getstr(u32(d, b)), declaring, ret, pstart, gc, token,
                    flags, iflags, slot, pcount))
        else:
            mstride = self.method_stride
            nm = mc // mstride
            for i in range(nm):
                b = mo + i * mstride
                if self.v31:
                    nameI, decl, rtok, _rp, pstart, gci, token = struct.unpack_from('<6iI', d, b)
                    tail = struct.unpack_from('<4H', d, b + 28)
                else:
                    nameI, decl, rtok, pstart, gci, token = struct.unpack_from('<5iI', d, b)
                    tail = struct.unpack_from('<4H', d, b + 24)
                self.methods.append(MethodDef(
                    i, self.getstr(nameI), decl, rtok, pstart, gci,
                    token, *tail))

        # parameters / fields / properties / events
        po, pc = h['parametersOffset'], h['parametersSize']
        if self.v39:
            self.params: List[ParamDef] = []
            for i in range(h['parametersCount']):
                b = po + i * self.param_stride
                self.params.append(ParamDef(self.getstr(u32(d, b)), u32(d, b + 4),
                                            self._ridx(b + 8, self.type_idx)))
        else:
            self.params: List[ParamDef] = [
                ParamDef(self.getstr(u32(d, po + i * 12)), u32(d, po + i * 12 + 4), i32(d, po + i * 12 + 8))
                for i in range(pc // 12)]
        fo, fc = h['fieldsOffset'], h['fieldsSize']
        if self.v39:
            self.fields: List[FieldDef] = []
            for i in range(h['fieldsCount']):
                b = fo + i * self.field_stride
                self.fields.append(FieldDef(self.getstr(u32(d, b)),
                                            self._ridx(b + 4, self.type_idx), u32(d, b + 4 + self.type_idx)))
        else:
            self.fields: List[FieldDef] = [
                FieldDef(self.getstr(u32(d, fo + i * 12)), i32(d, fo + i * 12 + 4), u32(d, fo + i * 12 + 8))
                for i in range(fc // 12)]
        pro, prc = h['propertiesOffset'], h['propertiesSize']
        self.properties = [struct.unpack_from('<5i', d, pro + i * 20) for i in range(prc // 20)]
        eo, ec = h['eventsOffset'], h['eventsSize']
        self.events = [(i32(d, pos), self._ridx(pos + 4, self.type_idx),
                        *struct.unpack_from('<4i', d, pos + 4 + self.type_idx))
                       for pos in range(eo, eo + ec, 20 + self.type_idx)]

        # generic containers / parameters
        gco, gcc = h['genericContainersOffset'], h['genericContainersSize']
        self.generic_containers = [struct.unpack_from('<4i', d, gco + i * 16) for i in range(gcc // 16)]
        gpo, gpc = h['genericParametersOffset'], h['genericParametersSize']
        self.generic_parameters = []
        if self.v39:
            for i in range(h['genericParametersCount']):
                b = gpo + i * self.gparam_stride
                owner = self._ridx(b, self.gc_idx)
                name = self.getstr(u32(d, b + self.gc_idx))
                cs, cc, num, flags = struct.unpack_from('<hhHH', d, b + self.gc_idx + 4)
                self.generic_parameters.append((owner, name, cs, cc, num, flags))
        else:
            gp_stride = self.gparam_stride
            for i in range(gpc // gp_stride):
                b = gpo + i * gp_stride
                owner = i32(d, b)
                name = self.getstr(u32(d, b + 4))
                cs, cc, num, flags = struct.unpack_from('<hhHH', d, b + 8)
                self.generic_parameters.append((owner, name, cs, cc, num, flags))

        gpco, gpcc = h['genericParameterConstraintsOffset'], h['genericParameterConstraintsSize']
        self.generic_parameter_constraints = [
            self._ridx(p, self.constraint_stride) for p in range(gpco, gpco + gpcc, self.constraint_stride)]

        # misc index tables
        nto, ntc = h['nestedTypesOffset'], h['nestedTypesSize']
        self.nested_types = [self._ridx(p, self.nested_stride) for p in range(nto, nto + ntc, self.nested_stride)]
        ifo, ifc = h['interfacesOffset'], h['interfacesSize']
        self.interfaces = [self._ridx(p, self.interface_stride) for p in range(ifo, ifo + ifc, self.interface_stride)]
        vto, vtc = h['vtableMethodsOffset'], h['vtableMethodsSize']
        self.vtable_methods = [u32(d, vto + i * 4) for i in range(vtc // 4)]

        # Il2CppFieldRef.fieldIndex is local to its declaring type.
        start, stride = self.toff('fieldRefs'), self.field_ref_stride
        self.field_refs = [(self._ridx(p, stride - 4), i32(d, p + stride - 4))
                           for p in range(start, start + self.tsize('fieldRefs'), stride)]

        # default values
        def defaults(table, owners):
            start = self.toff(table)
            values = {}
            for pos in range(start, start + self.tsize(table), 8 + self.type_idx):
                owner = i32(d, pos)
                value = self._ridx(pos + 4, self.type_idx), i32(d, pos + 4 + self.type_idx)
                if not 0 <= owner < len(owners) or values.setdefault(owner, value) != value:
                    raise ValueError('invalid or conflicting %s row for index %d' % (table, owner))
            return values
        self.field_default_values = defaults('fieldDefaultValues', self.fields)
        self.param_default_values = defaults('parameterDefaultValues', self.params)
        self.dv_off = h['fieldAndParameterDefaultValueDataOffset']

        if 'metadataUsageListsSize' in h:
            self.legacy_usages = self._usage_pairs()
        self._validate_owners()

    def _usage_pairs(self):
        """Pre-v27 code uses lists of destination slots and encoded source rows."""
        pairs = self.toff('metadataUsagePairs')
        total = self.tsize('metadataUsagePairs') // 8
        start = self.toff('metadataUsageLists')
        lists = memoryview(self.d)[start:start + self.tsize('metadataUsageLists')]
        seen, covered = {}, 0
        for first, count in sorted(struct.iter_unpack('<II', lists)):
            end = first + count
            if end > total:
                raise ValueError('metadata usage list exceeds pair table')
            # Overlapping list ranges must not multiply parsing work.
            for k in range(max(first, covered), end):
                slot, source = struct.unpack_from('<II', self.d, pairs + 8*k)
                if seen.setdefault(slot, source) != source:
                    raise ValueError('conflicting metadata usage destination')
            covered = max(covered, end)
        return seen

    def _validate_owners(self):
        self.nested_owners = nested_owners(self.typedefs, self.nested_types)
        if len(self.nested_owners) != len(self.nested_types):
            raise ValueError('unowned nested type')
        self._check_owners('image type', self.typedefs, ((i.type_start, i.type_count) for i in self.images))
        for image in self.images:
            members = range(image.type_start, image.type_start + image.type_count)
            for index in members:
                parent = self.nested_owners.get(index)
                if parent is not None and parent not in members:
                    raise ValueError('nested type and parent belong to different images')
        self._check_owners('field', self.fields, ((t.field_start, t.field_count) for t in self.typedefs))
        self._check_owners('property', self.properties, ((t.property_start, t.property_count) for t in self.typedefs))
        self._check_owners('event', self.events, ((t.event_start, t.event_count) for t in self.typedefs))
        self._check_owners('parameter', self.params, ((m.parameter_start, m.param_count) for m in self.methods))
        if sum(t.method_count for t in self.typedefs) != len(self.methods):
            raise ValueError('inconsistent method ownership')
        for td in self.typedefs:
            if td.declaring < -1 or (td.declaring >= 0) != (td.index in self.nested_owners):
                raise ValueError('inconsistent nested ownership of TypeDef %d' % td.index)
            for rows, start, count, indices in (
                    (self.properties, td.property_start, td.property_count, slice(1, 3)),
                    (self.events, td.event_start, td.event_count, slice(2, 5))):
                for pos in range(start, start + count):
                    self.getstr(rows[pos][0])
                    if any(not -1 <= rel < td.method_count for rel in rows[pos][indices]):
                        raise ValueError('invalid accessor of TypeDef %d' % td.index)
            for start, count, rows in ((td.method_start, td.method_count, self.methods),
                                       (td.interfaces_start, td.interfaces_count, self.interfaces),
                                       (td.vtable_start, td.vtable_count, self.vtable_methods)):
                if count and not 0 <= start <= len(rows) - count:
                    raise ValueError('invalid member range for TypeDef %d' % td.index)
            if self.v39 and td.is_enum:
                # The serialized element column went away; value__ retains it.
                types = [self.fields[i].type for i in self.type_fields(td)
                         if self.fields[i].name == 'value__']
                if len(types) == 1:
                    td.element = types[0]
        for method in self.methods:
            if not 0 <= method.declaring < len(self.typedefs):
                raise ValueError('invalid owner of MethodDef %d' % method.index)
            owner = self.typedefs[method.declaring]
            if not owner.method_start <= method.index < owner.method_start + owner.method_count:
                raise ValueError('conflicting owner of MethodDef %d' % method.index)
        containers, parameters = self.generic_containers, self.generic_parameters
        for is_method, rows in enumerate((self.typedefs, self.methods)):
            for row in rows:
                ci = row.generic_container
                if ci == -1:
                    continue
                if (not 0 <= ci < len(containers) or containers[ci][0] != row.index or
                        containers[ci][2] != is_method):
                    raise ValueError('invalid generic container owner')
        for ci, (owner, count, method, start) in enumerate(containers):
            rows = self.methods if method else self.typedefs
            if (method not in (0, 1) or not 0 <= owner < len(rows) or rows[owner].generic_container != ci or
                    count <= 0 or not 0 <= start <= len(parameters) - count):
                raise ValueError('invalid generic container %d' % ci)
            for number in range(count):
                param = parameters[start + number]
                if param[0] != ci or param[4] != number:
                    raise ValueError('inconsistent generic parameter ownership')
                cstart, ccount = param[2], param[3]
                if ccount < 0 or ccount and not 0 <= cstart <= len(self.generic_parameter_constraints) - ccount:
                    raise ValueError('invalid generic parameter constraints')
        if sum(c[1] for c in containers) != len(parameters):
            raise ValueError('unowned generic parameter')

    @staticmethod
    def _check_owners(label, table, ranges):
        end = 0
        for start, count in sorted((a, n) for a, n in ranges if n):
            if start != end or start + count > len(table):
                raise ValueError('invalid or overlapping %s range' % label)
            end = start + count
        if end != len(table):
            raise ValueError('unowned %s row' % label)

    _DEFAULT_FORMATS = {2: '<?', 3: '<H', 4: '<b', 5: '<B', 6: '<h', 7: '<H',
                        8: '<i', 9: '<I', 10: '<q', 11: '<Q', 12: '<f', 13: '<d',
                        0x18: '<i', 0x19: '<I'}

    def default_value(self, te, index):
        """Decode one metadata constant. None is a valid null string."""
        size = self.tsize('fieldAndParameterDefaultValueData')
        if not 0 <= index < size:
            raise ValueError('default value outside data section')
        data = memoryview(self.d)[self.dv_off:self.dv_off + size]
        if te == 0x0e:
            length, prefix = compressed_int(data, index) if self.version >= 29 else (i32(data, index), 4)
            if length == -1:
                return None
            start = index + prefix
            if length < 0 or start + length > len(data):
                raise ValueError('invalid default string length')
            return bytes(data[start:start + length]).decode('utf-8')
        if self.version >= 29 and te in (8, 9):
            reader = compressed_int if te == 8 else read_compressed_uint
            return reader(data, index)[0]
        fmt = self._DEFAULT_FORMATS.get(te)
        if not fmt:
            raise ValueError('unsupported default value type')
        return struct.unpack_from(fmt, data, index)[0]

    def getstr(self, idx: int) -> str:
        if idx in self._str_cache:
            return self._str_cache[idx]
        if idx in (-1, 0xffffffff):
            return ''
        if not 0 <= idx < self.string_size:
            raise ValueError('name outside metadata string section')
        e = self.d.find(b'\x00', self.string_off + idx, self.string_off + self.string_size)
        if e < 0:
            raise ValueError('unterminated metadata string')
        s = self.d[self.string_off + idx:e].decode('utf-8', 'replace')
        self._str_cache[idx] = s
        return s

    def string_literal(self, idx: int) -> str:
        ln, do = self.string_literals[idx]
        return self.d[self.hdr['stringLiteralDataOffset'] + do:
                      self.hdr['stringLiteralDataOffset'] + do + ln].decode('utf-8', 'replace')

    def method_params(self, m: MethodDef) -> List[ParamDef]:
        return self.params[m.parameter_start:m.parameter_start + m.param_count]

    def type_fields(self, t: TypeDef) -> List[int]:
        return list(range(t.field_start, t.field_start + t.field_count))

    def type_methods(self, t: TypeDef) -> List[int]:
        return list(range(t.method_start, t.method_start + t.method_count))
