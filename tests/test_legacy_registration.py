"""Older Unity releases reused a metadata version across native ABI changes."""
from struct import pack, pack_into, unpack_from
from types import SimpleNamespace as NS

import pytest

from il2cpp import Binary, Il2Cpp, Metadata, Section, demo
from il2cpp.metadata import HEADER_TABLES, V_TABLES_MIN
from il2cpp.runtime.registration import spec_entry
from test_input_contract import registered_demo


def legacy_metadata(tmp_path, *, usage=None, pairs=None):
    source = demo._metadata()
    tables = {}
    for n, (key, _) in enumerate(HEADER_TABLES):
        off, size = unpack_from('<II', source, 8 + n*8)
        tables[key] = source[off:off+size]
    types, methods = tables['typeDefinitions'], tables['methods']
    tables['typeDefinitions'] = b''.join(types[i:i+12] + pack('<i', -1) + types[i+12:i+88]
                                        for i in range(0, len(types), 88))
    tables['methods'] = b''.join(methods[i:i+12] + methods[i+16:i+36] for i in range(0, len(methods), 36))
    names = [n for n, _ in HEADER_TABLES if V_TABLES_MIN.get(n, 0) <= 24]
    k = names.index('fieldRefs')
    names[k:k] = ['metadataUsageLists', 'metadataUsagePairs']
    k = names.index('unresolvedVirtualCallParameterTypes')
    names[k:k] = ['attributesInfo', 'attributeTypes']
    tables['metadataUsageLists'] = pack('<II', 0, 3) if usage is None else usage
    tables['metadataUsagePairs'] = pack('<6I', 1, 5<<29, 0, (1<<29)|2, 2, (3<<29)|3) if pairs is None else pairs
    head, data = bytearray(pack('<II', 0xfab11baf, 24)), bytearray()
    for name in names:
        blob = tables.get(name, b'')
        head.extend(pack('<II', 8 + len(names)*8 + len(data), len(blob)))
        data.extend(blob)
    path = tmp_path / 'legacy.dat'
    path.write_bytes(head + data)
    return Metadata(path)


@pytest.mark.parametrize('version,adjustors,factories,split', [
    (24, False, False, False),  # Unity 2019.2
    (24, False, True, False),   # 2019.3.7 / 2020.1
    (24, True, True, False),    # 2019.4.21
    (27, False, True, False),   # 2020.2
    (27, True, True, False),    # 2020.3
    (29, True, True, False),    # 2021.3
    (29, True, True, True),     # 2022.1
    (31, True, True, True),
])
def test_native_layout_selected_from_paired_tables(tmp_path, version, adjustors, factories, split):
    check_layout(tmp_path, version, adjustors, factories, split)


def test_generic_invoker_indices_disprove_a_shifted_v24_header(tmp_path):
    check_layout(tmp_path, 24, False, True, False, attributes=2)


def test_indistinguishable_v24_layouts_are_still_ambiguous(tmp_path):
    with pytest.raises(RuntimeError, match='ambiguous codeGenModules'):
        check_layout(tmp_path, 24, False, True, False, attributes=3)


def check_layout(tmp_path, version, adjustors, factories, split, *, attributes=0):
    original = registered_demo(tmp_path)
    meta, b = original.meta, original.bin
    if version == 24:
        meta = legacy_metadata(tmp_path)
    else:
        meta.version = version
    old = bytearray(b.d)
    pack_into('<Q', old, b.va2off(original.code_gen_modules_field - 8), 0)
    addr = demo.BASE + 0x20000
    methods = original.read_module_ptrs(original.modules[demo.IMAGES[0]])
    data = bytearray(0x600)
    # The first two words differentiate the actual start from an earlier table.
    hdr = [1, addr+0x400, 2, addr+0x400]
    if adjustors:
        hdr.append(addr+0x400)
    hdr.extend([3, addr+0x400])
    if version < 27:
        hdr.extend([attributes, addr+0x400 if attributes else 0])
    hdr.extend([1, addr+0x400])
    if split:
        hdr.extend([addr+0x408, addr+0x410])
    hdr.extend([0, 0])  # interop
    if factories:
        hdr.extend([0, 0])
    hdr.extend([2, addr+0x100])
    pack_into('<%dQ' % len(hdr), data, 0, *hdr)
    pack_into('<3Q', data, 0x400, *methods[:3])
    for k, name in enumerate(demo.IMAGES):
        module = original.modules[name]
        loc = 0x140 + 0x88*k
        pack_into('<Q', data, 0x100 + 8*k, addr+loc)
        name_at = 0x300 + 32*k
        data[name_at:name_at+len(name)] = name.encode()
        words = [addr+name_at, module.method_pointer_count, module.method_pointers]
        if adjustors:
            words.extend([1, addr+0x460])
        words.extend([addr+0x380, 0, 0, 1, addr+0x420, 1, addr+0x440])
        pack_into('<%dQ' % len(words), data, loc, *words)
    pack_into('<7i', data, 0x380, *([1 if attributes else 2] * 7))
    pack_into('<I4xQ', data, 0x460, 0x06000001, methods[2])
    pack_into('<6i', data, 0x480, 0, -1, -1, 3, -1, -1)
    for n, row in enumerate(((0, 1, 2), (1, 0, 2))):
        fields = row + ((-1,) if adjustors else ())
        pack_into('<%di' % len(fields), data, 0x4c0 + n*4*len(fields), *fields)
    pack_into('<2Q', old, b.va2off(original.meta_reg_va + 32), 2, addr+0x4c0)
    pack_into('<2Q', old, b.va2off(original.meta_reg_va + 64), 2, addr+0x480)
    if version == 24:
        pack_into('<2Q', old, b.va2off(original.meta_reg_va + 112), 3, addr+0x500)
        pack_into('<3Q', data, 0x500, addr+0x620, addr+0x600, addr+0x610)
        b.sections.append(Section('usage slots', addr+0x600, 0x100, 0, 0, 0xc0000080))
    b.sections.append(Section('registration', addr, len(data), len(old), len(data), 0x40000000))
    b.d = bytes(old + data)
    il = Il2Cpp(meta, b)
    il.find_registrations()
    assert il.code_reg_va == addr
    assert il.generic_method_pointers_count == 2 and il.invoker_pointers_count == 3
    assert il.generic_adjustor_thunks == (addr+0x400 if adjustors else 0)
    assert il.unresolved_virtual_call_ptrs == addr+0x400
    assert il.unresolved_instance_call_ptrs == (addr+0x408 if split else 0)
    assert il.unresolved_static_call_ptrs == (addr+0x410 if split else 0)
    assert il.generic_method_table_list == [(0, 1, 2, -1), (1, 0, 2, -1)]
    assert spec_entry(il, 0, 0) == methods[1] and spec_entry(il, 1, 3) == methods[0]
    for module in il.modules.values():
        assert module.invoker_indices == addr+0x380
        assert module.adjustor_thunk_count == int(adjustors)
        assert module.rgctx_ranges == addr+0x420 and module.rgctxs == addr+0x440
    if version == 24:
        assert il.decode_slot(addr+0x620)['td'] == 2
        assert il.decode_slot(addr+0x610)['method'] == 3
        assert il.decode_slot(addr+0x600)['text'] == '"Round complete!"'
        assert il.string_slots() == [(addr+0x600, 'Round complete!')]


@pytest.mark.parametrize('version,encoded', [(24, 3), (27, 7), (29, 7), (31, 7), (39, 7)])
def test_method_and_methodref_indices_follow_the_metadata_encoding(version, encoded):
    owner = NS(vtable_start=0, vtable_count=2)
    meta = NS(version=version, typedefs=[owner], methods=[None]*8,
              vtable_methods=[(3 << 29) | encoded, (6 << 29) | encoded])
    il = Il2Cpp(meta, None)
    il.method_specs = [(x+1, -1, -1) for x in range(5)]
    assert il.vtable_method(0, 0) == 3
    assert il.vtable_method(0, 1) == 4


@pytest.mark.parametrize('value', [False, True])
def test_v24_generic_class_starts_with_a_definition_index_including_zero(value):
    base = 0x1000
    blob = (pack('<iIQ', 0, 0xcccccccc, base+16) + pack('<I4xQ', 1, base+32) +
            pack('<Q', base+40) + pack('<QI', 0, 8 << 16))
    b = Binary(blob)
    b.sections = [Section('data', base, len(blob), 0, len(blob), 0x40000000)]
    td = NS(name='Container`1', namespace='Demo', declaring=-1, is_valuetype=value, byval=0)
    il = Il2Cpp(NS(version=24, typedefs=[td], nested_owners={}), b)
    il.types = [(0, (17 if value else 18) << 16)]
    ty = base, 0x15 << 16
    assert il.td_of_ty(ty) == 0
    assert il.type_name(ty) == 'Demo.Container_1<int>'
    assert il._closed_type_key(ty) == (21, (17 if value else 18, 0, 0), ((8, 0),), 0)
    for invalid in (-1, 1, 0x7fffffff):
        b.d = pack('<i', invalid) + blob[4:]
        other = Il2Cpp(il.meta, b)
        other.types = il.types
        assert other.td_of_ty(ty) is None


def test_legacy_slots_do_not_read_new_style_tags_from_unrelated_data():
    b = Binary(pack('<Q', 0xa0000001))
    b.sections = [Section('data', 0x1000, 8, 0, 8, 0x40000000)]
    il = Il2Cpp(NS(version=24, string_literals=['one'], string_literal=str), b)
    assert il.string_slots() == []
    assert il.decode_slot(0x1000) is None


@pytest.mark.parametrize('usage,pairs', [
    (b'\0', None), (None, bytes(9)), (pack('<II', 2, 2), None),
    (pack('<II', 0xffffffff, 3), None), (None, pack('<6I', 0, 5<<29, 1, 1<<29, 0, (1<<29)|2)),
])
def test_legacy_usage_tables_require_whole_rows_and_consistent_destinations(tmp_path, usage, pairs):
    with pytest.raises(ValueError, match='[Uu]sage'):
        legacy_metadata(tmp_path, usage=usage, pairs=pairs)


@pytest.mark.parametrize('raw,byref,pinned', [
    (1<<30, True, False), (1<<31, False, True), (1<<29, False, False), (3<<30, True, True),
])
def test_old_type_flags_are_normalized_at_the_native_boundary(raw, byref, pinned):
    b = Binary(pack('<QI', 0, (8<<16) | raw | 6))
    b.sections = [Section('data', 0x1000, 12, 0, 12, 0x40000000)]
    ty = Il2Cpp(NS(version=24), b).type_from_ptr(0x1000)
    assert ty == (0, (8<<16) | (byref<<29) | (pinned<<30) | 6)


@pytest.mark.parametrize('legacy', [False, True])
def test_v27_byref_layout_follows_the_registered_type_flags(tmp_path, legacy):
    original = registered_demo(tmp_path)
    meta, b = original.meta, original.bin
    meta.version = 27
    # Unity 2020.3 and 2021.1 have the same registration widths.
    meta.typedefs[2].bitfield |= 1
    data = bytearray(b.d)
    bits = [18<<16, 18<<16, (17<<16) | (0 if legacy else 1<<31),
            (8<<16) | (1<<30 if legacy else 1<<29), 2<<16, 1<<16]
    for i, value in enumerate(bits):
        pack_into('<I', data, b.va2off(original.type_ptrs[i]+8), value)
    b.d = bytes(data)
    il = Il2Cpp(meta, b)
    il.meta_reg_va = original.meta_reg_va
    il._has_adjustors = True
    il._load_metadata_registration()
    assert il._legacy_type_bits == legacy
    assert il.types[3][1] & (3<<29) == (1<<29)
    assert il.type_from_ptr(il.type_ptrs[3]) == il.types[3]


def test_conflicting_v27_registered_value_flags_are_not_resolved_by_one_row(tmp_path):
    original = registered_demo(tmp_path)
    meta, b = original.meta, original.bin
    meta.version = 27
    data = bytearray(b.d)
    for td in meta.typedefs[1:]:
        td.bitfield |= 1
        pack_into('<I', data, b.va2off(original.type_ptrs[td.byval]+8),
                  (17<<16) | (1<<31 if td.index == 1 else 0))
    b.d = bytes(data)
    il = Il2Cpp(meta, b)
    il.meta_reg_va = original.meta_reg_va
    with pytest.raises(ValueError, match='v27.*flags'):
        il._load_metadata_registration()


@pytest.mark.parametrize('legacy', [False, True])
def test_v27_without_a_valuetype_definition_uses_parameter_flags(tmp_path, legacy):
    original = registered_demo(tmp_path)
    meta, b = original.meta, original.bin
    meta.version = 27
    assert not any(td.is_valuetype for td in meta.typedefs)
    data = bytearray(b.d)
    p = original.type_ptrs[demo.INT]
    bits = 8 << 16 | (1 << 30 if legacy else (1 << 31) | (1 << 29))
    pack_into('<I', data, b.va2off(p + 8), bits)
    b.d = bytes(data)
    il = Il2Cpp(meta, b)
    il.meta_reg_va = original.meta_reg_va
    il.type_from_ptr(p)  # A prior read must not pin the provisional layout.
    argv = original.types_ptr + demo.INT*8
    addr = demo.BASE + 0x20000
    data = pack('<QQI4xQ', original.type_ptrs[0], addr+16, 1, argv)
    b.sections.append(Section('generic', addr, len(data), len(b.d), len(data), 0x40000000))
    b.d += data
    generic = addr, 21 << 16
    il._closed_type_key(generic)
    il._load_metadata_registration()
    assert il._legacy_type_bits == legacy
    assert (il.types[demo.INT][1] >> 29) & 3 == 1
    assert il._argv_type_tuples(1, argv) == (il.types[demo.INT],)
    assert il._generic_parts(addr)[1] == (il.types[demo.INT],)
    assert il._closed_type_key(generic)[2] == ((8, 1),)


@pytest.mark.parametrize('kind', ['ambiguous reference', 'contradictory parameter'])
def test_unproved_v27_parameter_flags_decline(tmp_path, kind):
    original = registered_demo(tmp_path)
    meta, b = original.meta, original.bin
    meta.version = 27
    data = bytearray(b.d)
    bits = (18 << 16) | (1 << 29)
    if kind == 'contradictory parameter':
        meta.typedefs[2].bitfield |= 1
        pack_into('<I', data, b.va2off(original.type_ptrs[2] + 8), 17<<16)
        bits = (8<<16) | (1<<31)
    pack_into('<I', data, b.va2off(original.type_ptrs[demo.INT] + 8), bits)
    b.d = bytes(data)
    il = Il2Cpp(meta, b)
    il.meta_reg_va = original.meta_reg_va
    with pytest.raises(ValueError, match='v27.*flags'):
        il._load_metadata_registration()


def test_one_matching_byval_does_not_validate_an_inconsistent_metadata_table(tmp_path):
    original = registered_demo(tmp_path)
    meta, b = original.meta, original.bin
    addr = demo.BASE + 0x20000
    data = bytearray(b.read(original.meta_reg_va, 14*8))
    pack_into('<Q', data, 7*8, addr + len(data))
    data.extend(pack('<Q', original.type_ptrs[0]) * len(original.type_ptrs))
    b.sections.append(Section('decoy', addr, len(data), len(b.d), len(data), 0x40000040))
    b.d += bytes(data)
    il = Il2Cpp(meta, b)
    il.find_registrations()
    assert il.meta_reg_va == original.meta_reg_va


@pytest.mark.parametrize('table', ['fieldDefaultValues', 'parameterDefaultValues'])
@pytest.mark.parametrize('change', ['identical', 'type', 'offset', 'owner'])
def test_default_values_have_one_owner_and_no_conflicting_rows(tmp_path, table, change):
    data = bytearray(demo._metadata())
    pos = 8 + 8 * [name for name, _ in HEADER_TABLES].index(table)
    pack_into('<II', data, pos, len(data), 24)
    data.extend(pack('<iii', 0, demo.INT, -1))
    data.extend(pack('<iii', -1 if change == 'owner' else 0,
                     demo.BOOL if change == 'type' else demo.INT, 0 if change == 'offset' else -1))
    path = tmp_path / 'defaults.dat'
    path.write_bytes(data)
    if change == 'identical':
        meta = Metadata(path)
        rows = meta.field_default_values if table.startswith('field') else meta.param_default_values
        assert rows == {0: (demo.INT, -1)}
    else:
        with pytest.raises(ValueError, match=table):
            Metadata(path)
