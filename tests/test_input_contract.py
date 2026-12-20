"""Synthetic metadata/registration and backend boundaries, no licensed fixture."""
import os
from pathlib import Path
import struct
import subprocess
import sys
from types import SimpleNamespace as NS

import pytest
from iced_x86 import Decoder

from il2cpp import Binary, ELF, PE, Emitter, Il2Cpp, Lifter, Metadata, Section, load_binary
from il2cpp import demo
from il2cpp.awaiter import _spec_entry
from il2cpp.cli import _load_runtime, find_game_files, main
from il2cpp.generic_array import object_shared_entry
from il2cpp.metadata import FieldDef, HEADER_TABLES, V_TABLES_MIN
from test_metadata_v39 import _build as build_v39


def demo_section(data, name):
    header = 8 + 8 * [n for n, _ in HEADER_TABLES].index(name)
    return struct.unpack_from('<I', data, header)[0]


def add_demo_rows(data, name, rows):
    header = 8 + 8 * [n for n, _ in HEADER_TABLES].index(name)
    assert not struct.unpack_from('<I', data, header + 4)[0]
    struct.pack_into('<II', data, header, len(data), len(rows))
    data.extend(rows)


@pytest.mark.parametrize('table,start,count,words', [
    ('properties', 44, 66, [0, 0, -1, 0, 0]),
    ('events', 40, 70, [0, 3, 0, 1, -1, 0]),
])
@pytest.mark.parametrize('bad', ['overlap', 'name', 'accessor', None])
def test_metadata_properties_and_events_are_local_to_one_owner(tmp_path, table, start, count, words, bad):
    raw = demo._metadata()
    row = demo_section(raw, 'typeDefinitions')
    for i in range(2 if bad == 'overlap' else 1):
        struct.pack_into('<i', raw, row + 88 * i + start, 0)
        struct.pack_into('<H', raw, row + 88 * i + count, 1)
    words = words.copy()
    if bad == 'name':
        words[0] = 999999
    if bad == 'accessor':
        words[1 if table == 'properties' else 2] = 5
    add_demo_rows(raw, table, struct.pack('<%di' % len(words), *words))
    path = tmp_path / 'metadata'
    path.write_bytes(raw)
    if bad:
        with pytest.raises(ValueError):
            Metadata(path)
    else:
        assert getattr(Metadata(path), table) == [tuple(words)]


@pytest.mark.parametrize('method', [True, False])
@pytest.mark.parametrize('bad', ['owner', 'kind', 'index', 'range', 'duplicate', 'ordinal', None])
def test_generic_container_and_parameter_owners_must_agree(tmp_path, method, bad):
    raw = demo._metadata()
    table = 'methods' if method else 'typeDefinitions'
    row = demo_section(raw, table)
    offset = 20 if method else 24
    struct.pack_into('<i', raw, row + offset, 1 if bad == 'index' else 0)
    if bad == 'duplicate':
        struct.pack_into('<i', raw, row + offset + (36 if method else 88), 0)
    container = struct.pack('<4i', int(bad == 'owner'), 1, int(method != (bad == 'kind')),
                            -1 if bad == 'range' else 0)
    add_demo_rows(raw, 'genericContainers', container)
    add_demo_rows(raw, 'genericParameters', struct.pack('<2ihhHH', 0, 1, -1, 0, int(bad == 'ordinal'), 0))
    path = tmp_path / 'metadata'
    path.write_bytes(raw)
    if bad:
        with pytest.raises(ValueError, match='generic'):
            Metadata(path)
    else:
        assert getattr(Metadata(path), 'methods' if method else 'typedefs')[0].generic_container == 0


@pytest.mark.parametrize('raw,expected', [
    ('00', 0), ('7f', 0x7f), ('8080', 0x80), ('bfff', 0x3fff), ('c0004000', 0x4000),
    ('dfffffff', 0x1fffffff), ('f078563412', 0x12345678), ('fe', 0xfffffffe), ('ff', 0xffffffff),
])
def test_unity_compressed_integer_prefixes_and_lengths(raw, expected):
    from il2cpp import read_compressed_uint
    data = bytes.fromhex(raw)
    assert read_compressed_uint(b'!' + data + b'!', 1) == (expected, len(data))
    for cut in range(len(data)):
        with pytest.raises(ValueError):
            read_compressed_uint(data[:cut], 0)


def test_reserved_compressed_integer_tags_and_negative_offsets_are_invalid():
    from il2cpp import read_compressed_uint
    for tag in [*range(0xe0, 0xf0), *range(0xf1, 0xfe)]:
        with pytest.raises(ValueError):
            read_compressed_uint(bytes([tag, 0, 0, 0, 0]), 0)
    with pytest.raises(ValueError):
        read_compressed_uint(b'\0', -1)


@pytest.mark.parametrize('table,offset,value', [
    ('images', 40+8, 1),             # overlaps the previous image
    ('methods', 4, -1),              # negative owner would select the last type
    ('methods', 4, 1),               # valid type that does not own this method
    ('methods', 36+16, 1 << 30),     # invalid parameter start
    ('typeDefinitions', 88+36, 4),   # valid method range belonging to another owner
    ('typeDefinitions', 176+32, 0),  # shared field row
    ('typeDefinitions', 12, 2),      # nested type with no owner
    ('typeDefinitions', 4, 1 << 30), # namespace outside the string table
])
def test_metadata_rows_cannot_borrow_another_owners_members(tmp_path, table, offset, value):
    raw = demo._metadata()
    struct.pack_into('<i', raw, demo_section(raw, table) + offset, value)
    path = tmp_path / 'meta'
    path.write_bytes(raw)
    with pytest.raises(ValueError):
        Metadata(path)


@pytest.mark.parametrize('children', [(0,), (-1,), (1, 1), (1, 0), (99,)])
def test_nested_ownership_is_acyclic_and_unique(tmp_path, children):
    raw = demo._metadata()
    defs = demo_section(raw, 'typeDefinitions')
    for parent, child in enumerate(children):
        row = defs + 88 * parent
        struct.pack_into('<i', raw, row + 48, parent)
        struct.pack_into('<H', raw, row + 72, 1)
        if 0 <= child < 3:
            struct.pack_into('<i', raw, defs + 88 * child + 12, parent)
    add_demo_rows(raw, 'nestedTypes', struct.pack('<%di' % len(children), *children))
    path = tmp_path / 'meta'
    path.write_bytes(raw)
    with pytest.raises(ValueError, match='nested'):
        Metadata(path)


@pytest.mark.parametrize('byref', [False, True])
def test_v24_uses_whole_type_and_generic_parameter_rows(tmp_path, byref):
    names = [k for k, _ in HEADER_TABLES if V_TABLES_MIN.get(k, 0) <= 24]
    rows = {
        'string': b'\0One\0Two\0',
        'typeDefinitions': b''.join(
            struct.pack('<3i', name, 0, idx) + (struct.pack('<i', 123) if byref else b'') +
            struct.pack('<4iI8i8HII', -1, -1, idx, -idx, 1, *([-1] * 8), *([0] * 8), 0, idx)
            for name, idx in [(1, 0), (5, 1)]),
        'images': struct.pack('<10i', 1, 0, 0, 2, -1, 0, -1, 1, -1, 0),
        'genericContainers': struct.pack('<4i', 0, 2, 0, 0),
        'genericParameters': b''.join(struct.pack('<iihhHH', 0, name, -1, 0, idx, 7)
                                      for name, idx in [(1, 0), (5, 1)]),
    }
    header = bytearray(struct.pack('<II', 0xFAB11BAF, 24))
    data = bytearray()
    for name in names:
        row = rows.get(name, b'')
        header += struct.pack('<II', 8 + len(names) * 8 + len(data), len(row))
        data += row
    path = tmp_path / 'metadata'
    path.write_bytes(header + data)
    meta = Metadata(path)
    assert [(td.name, td.declaring, td.token) for td in meta.typedefs] == [
        ('One', -1, 0), ('Two', -1, 1)]
    assert meta.generic_parameters == [(0, 'One', -1, 0, 0, 7), (0, 'Two', -1, 0, 1, 7)]


@pytest.mark.parametrize('name,column,value', [
    ('methods', 2, 2), ('parameters', 1, 3), ('fields', 2, -1),
    ('images', 0, 8), ('stringLiteral', 0, 2**30), ('interfaceOffsets', 2, 1),
    ('nestedTypes', 2, 1), ('vtableMethods', 2, 2),
])
def test_v39_rejects_corrupt_section_before_reading_next_table(tmp_path, name, column, value):
    data = bytearray(build_v39())
    index = [key for key, _ in HEADER_TABLES].index(name)
    struct.pack_into('<i', data, 8 + 12 * index + 4 * column, value)
    path = tmp_path / 'metadata'
    path.write_bytes(data)
    with pytest.raises(ValueError):
        Metadata(path)


def with_defaults(tmp_path, data, te, version=31):
    path = tmp_path / 'metadata'
    path.write_bytes(demo._metadata())
    meta = Metadata(path)
    meta.dv_off = len(meta.d)
    meta.d += data + bytes(32)  # a following table is not part of the default
    meta.hdr['fieldAndParameterDefaultValueDataSize'] = len(data)
    meta.version = version
    il = Il2Cpp(meta, None)
    il.types = [(0, te << 16)]
    em = Emitter.__new__(Emitter)
    em.il, em.meta = il, meta
    return em


@pytest.mark.parametrize('te,data', [(2, b''), (3, b'\0'), (8, b'\x80'), (9, b'\xf0\x01'),
                                     (10, bytes(7)), (12, bytes(3)), (13, bytes(6)), (14, b'\x06ab')])
def test_default_data_cannot_borrow_bytes_from_next_table(tmp_path, te, data):
    assert with_defaults(tmp_path, data, te).parse_default(0, 0) is None


@pytest.mark.parametrize('version', [24, 31])
def test_string_default_preserves_long_utf8_and_null(tmp_path, version):
    s = 'é' * 520
    size = len(s.encode('utf-8'))
    prefix = struct.pack('<i', size) if version == 24 else struct.pack('>H', 0x8000 | size * 2)
    null = struct.pack('<i', -1) if version == 24 else b'\x01'
    em = with_defaults(tmp_path, prefix + s.encode('utf-8') + null, 14, version)
    assert em.parse_default(0, 0) == '"' + s + '"'
    assert em.parse_default(0, len(prefix) + size) == 'null'


@pytest.mark.parametrize('char', ["'", '\\', '\n', '\u2028', '\ud800'])
def test_char_defaults_are_escaped_csharp_constants(tmp_path, char):
    em = with_defaults(tmp_path, struct.pack('<H', ord(char)), 3)
    assert em.parse_default(0, 0) == "'\\u%04x'" % ord(char)


def test_enum_lookup_and_default_spelling_share_one_bounded_reader(tmp_path):
    em = with_defaults(tmp_path, b'\x03\x06', 8)
    em.meta.d = em.meta.d[:em.meta.dv_off + 2]
    td = em.meta.typedefs[0]
    td.bitfield |= 3
    td.element, td.field_start, td.field_count = 0, 0, 3
    em.il.types.append((0, (0x11 << 16) | 0x50))
    em.meta.fields = [FieldDef('value__', 0, 0), FieldDef('Negative', 1, 1), FieldDef('class', 1, 2)]
    em.meta.field_default_values = {1: (0, 0), 2: (0, 1)}
    assert em.il.enum_members(0) == {-2: 'Negative', 3: 'class_'}
    assert em.parse_default(0, 1) == '3'
    assert em.enum_body(td)[-1].strip() == 'class_ = 3,'


def test_optional_string_containing_equals_is_removed_as_a_whole():
    params = ['string x = "a = b"', 'int y', 'int z = 0']
    assert Emitter.__new__(Emitter)._strip_mid_defaults(params, [True, False, True]) == [
        'string x', 'int y', 'int z = 0']


@pytest.mark.parametrize('te,blob,expected', [
    (4, b'\x80', '-128'), (5, b'\xff', '255'), (6, b'\x00\x80', '-32768'),
    (7, b'\xff\xff', '65535'), (8, b'\xff', '-2147483648'), (9, b'\xfe', '4294967294'),
    (8, b'\xf0\xfe\xff\xff\xff', '2147483647'), (10, b'\xff' * 8, '-1'),
    (11, b'\xff' * 8, '18446744073709551615'), (14, b'\x00', '""'),
    (14, b'\x03', None), (14, b'\x02\xff', None),
])
def test_default_decoding_preserves_sign_width_and_special_values(tmp_path, te, blob, expected):
    em = with_defaults(tmp_path, blob, te)
    assert em.parse_default(0, 0) == expected
    assert em.parse_default(0, -1) is None
    assert em.parse_default(-1, 0) is None


def test_generic_pointer_index_is_explicit_shared_and_not_row_order():
    binary = Binary(struct.pack('<2Q', 0x2000, 0x2100))
    binary.sections = [Section('pointers', 0x1000, 16, 0, 16, 0x40000000),
                       Section('code', 0x2000, 512, 0, 512, 0x20000000)]
    il = Il2Cpp(NS(images=[], methods=[None] * 4), binary)
    il.modules = {}
    il.method_specs = [(i, -1, -1) for i in range(4)]
    il.generic_method_pointers, il.generic_method_pointers_count = 0x1000, 2
    il.generic_method_table_list = [(0, 1, 0, 0), (1, 0, 0, 0), (2, 1, 0, 0),
                                    (2, 1, 1, 1), (3, -1, 0, 0), (-1, 0, 0, 0)]
    il._build_method_address_map()
    assert il.addr_candidates == {0x2000: [('generic', 1)], 0x2100: [('generic', 0), ('generic', 2)]}


def test_conflicting_or_invalid_method_specs_never_own_native_code():
    il = Il2Cpp(NS(images=[], methods=[None, None]), Binary(struct.pack('<2Q', 0x2000, 0x2001)))
    il.bin.sections = [Section('data', 0x1000, 16, 0, 16, 0x40000000),
                       Section('text', 0x2000, 2, 0, 2, 0x20000000)]
    il.modules = {}
    il.method_specs = [(i, -1, -1) for i in (0, 1, -1, 2)]
    il.generic_method_pointers, il.generic_method_pointers_count = 0x1000, 2
    il.generic_method_table_list = [(i, p, 0, 0) for i, p in ((0, 0), (1, 1), (0, 1), (2, 1), (3, 0))]
    il._build_method_address_map()
    assert il.addr_candidates == {0x2001: [('generic', 1)]}
    assert il.addr_to_method == {0x2001: ('generic', 1)}
    assert _spec_entry(il, 0, 0) is None


def test_only_encoded_string_slots_at_data_addresses():
    values = [(5 << 29) | (i << 1) | 1 for i in range(10)]
    data = struct.pack('<14Q', *values, values[0] - 1, values[-1] + 2, values[1] | 1 << 32, 1)
    binary = Binary(data)
    binary.sections = [Section('data', 0x1000, len(data), 0, len(data), 0x40000000),
                       Section('code', 0x2000, len(data), 0, len(data), 0x60000000)]
    il = Il2Cpp(NS(string_literals=values, string_literal=str), binary)
    assert il.string_slots() == [(0x1000 + i * 8, str(i)) for i in range(10)]


@pytest.mark.parametrize('virtual', [8, 9, 15])
def test_string_slots_must_be_wholly_mapped_not_in_raw_alignment_padding(virtual):
    binary = Binary(struct.pack('<2Q', 0xa0000001, 0xa0000003))
    binary.sections = [Section('data', 0x1000, virtual, 0, 16, 0x40000000)]
    il = Il2Cpp(NS(string_literals=['a', 'b'], string_literal=str), binary)
    assert binary.va2off(0x1008, 8) is None
    assert il.string_slots() == [(0x1000, '0')]


@pytest.mark.parametrize('entry', [0, 1, 2 << 29])
def test_unowned_slot_does_not_alias_method_zero(entry):
    td = NS(vtable_start=0, vtable_count=1, method_start=0, method_count=0, parent=-1)
    meta = NS(vtable_methods=[entry], methods=[NS(slot=0, param_count=2, is_static=False)],
              typedefs=[td])
    il = Il2Cpp(meta, None)
    assert il.vtable_method(0, 0) is None
    assert il.slot_max_arity(0) is None


def test_array_type_points_to_element_and_rank():
    binary = Binary(struct.pack('<QB7xQI', 0x1010, 3, 0, 8 << 16))
    binary.sections = [Section('data', 0x1000, 28, 0, 28, 0x40000000)]
    il = Il2Cpp(NS(), binary)
    il._type_by_ptr = {}
    assert il.type_name((0x1000, 0x14 << 16)) == 'int[,,]'
    assert il.type_name((0x2000, 0x14 << 16)) == 'System.Array'
    lift = Lifter.__new__(Lifter)
    lift.il = il
    assert lift._elem_type((0x1000, 0x14 << 16)) == (0, 8 << 16)


def runtime(data, available=None):
    image = Binary(data)
    length = len(data) if available is None else available
    image.sections = [Section('data', 0x1000, length, 0, length, 0x40000000)]
    meta = NS(typedefs=[NS(name='Box', namespace='Example', field_count=2)])
    il = Il2Cpp(meta, image)
    il._type_by_ptr = {}
    return il


@pytest.mark.parametrize('kind', range(1, 8))
def test_out_of_range_usage_slots_are_unknown(kind):
    il = runtime(struct.pack('<Q', (kind << 29) | 3))
    il.types = il.meta.methods = il.meta.fields = il.meta.string_literals = il.method_specs = []
    assert il.decode_slot(0x1000) is None


def metadata_with_refs(tmp_path, refs, width=4, v39=False):
    data = bytearray(build_v39(width, enum=True) if v39 else demo._metadata())
    index = [key for key, _ in HEADER_TABLES].index('fieldRefs')
    rows = b''.join(t.to_bytes(width, 'little', signed=True) + struct.pack('<i', n)
                    for t, n in refs)
    if v39:
        struct.pack_into('<3i', data, 8 + index * 12, len(data), len(rows), len(refs))
    else:
        struct.pack_into('<2i', data, 8 + index * 8, len(data), len(rows))
    path = tmp_path / 'metadata'
    path.write_bytes(data + rows)
    return Metadata(path)


def test_field_slot_indexes_fieldrefs_then_the_owners_local_fields(tmp_path):
    il = runtime(struct.pack('<4Q', *(0x80000001 + 2 * i for i in range(4))))
    il.meta = metadata_with_refs(tmp_path, [(0, 0), (1, 0), (0, 0), (2, 0)])
    il.types = [(2, 0x12 << 16), (1, 0x12 << 16), (0, 0x12 << 16), (0, 8 << 16)]
    assert il.decode_slot(0x1000)['text'] == 'Demo.RoundTimer.remaining'
    assert il.decode_slot(0x1008)['text'] == 'Demo.ScoreBoard.score'
    slot = il.decode_slot(0x1010)
    assert (slot['idx'], slot['field'], slot['ftype']) == (2, 1, demo.INT)
    assert il.decode_slot(0x1018) is None  # no fields on TypeDef 0


@pytest.mark.parametrize('ref', [(-1, 0), (4, 0), (0, -1), (0, 1), (1, 0)])
def test_bad_field_ref_cannot_borrow_another_types_field(tmp_path, ref):
    il = runtime(struct.pack('<Q', 0x80000001))
    il.meta = metadata_with_refs(tmp_path, [ref])
    il.types = [(1, 0x12 << 16), None]
    assert il.decode_slot(0x1000) is None


@pytest.mark.parametrize('width', [1, 2, 4])
def test_v39_field_ref_width(tmp_path, width):
    il = runtime(struct.pack('<Q', 0x80000001))
    il.meta = metadata_with_refs(tmp_path, [(1, 1)], width, v39=True)
    il.types = [(0, 9 << 16), (0, 0x11 << 16)]
    assert il.decode_slot(0x1000)['text'] == 'Bar.Foo.High'


def test_field_rva_needs_mapped_field_data(tmp_path):
    il = runtime(struct.pack('<2Q', 0xe0000001, 0xe0000003))
    il.meta = metadata_with_refs(tmp_path, [(0, 0), (1, 0)])
    il.types = [(2, 0x12 << 16), (1, 0x12 << 16), None, (0, (8 << 16) | 0x110)]
    il.meta.field_default_values = {1: (demo.INT, 0), 0: (demo.INT, 4)}
    il.meta.hdr['fieldAndParameterDefaultValueDataSize'] = 4
    il.meta.dv_off = len(il.meta.d)
    il.meta.d += bytes(4)
    assert il.decode_slot(0x1000)['text'] == '&Demo.RoundTimer.remaining'
    assert il.decode_slot(0x1008) is None


def test_class_index_zero_is_a_real_typedef(tmp_path):
    meta = metadata_with_refs(tmp_path, [])
    assert Il2Cpp(meta, None).type_name((0, 0x12 << 16)) == 'Demo.ScoreRules'


@pytest.mark.parametrize('op,usage', [('c605', None), ('488905', {'kind': 3}),
                                     ('488905', {'kind': 3, 'icall': True})])
def test_unguarded_global_write_is_not_metadata_bookkeeping(op, usage):
    code = bytes.fromhex(op) + bytes(4) + (b'\x01' if op == 'c605' else b'')
    ins = Decoder(64, code, ip=0x1000 - len(code)).decode()
    lift = Lifter.__new__(Lifter)
    lift.bin, lift.il = runtime(bytes(8)).bin, NS(decode_slot=lambda _: usage)
    assert lift._mem_lvalue(ins) == 'data_1000'


def test_wide_address_literal_requires_an_in_section_terminator():
    data = 'Demo\0'.encode('utf-16-le')
    lift = Lifter.__new__(Lifter)
    lift.bin = runtime(data).bin
    assert lift._rip_str(0x1000) == '"Demo"'
    for available in (8, 9):
        lift.bin = runtime(data, available).bin
        assert lift._rip_str(0x1000) is None


@pytest.mark.parametrize('op,size', [('8b05', 4), ('488b05', 8), ('f30f1005', 4),
                                     ('f20f1005', 8), ('0f1005', 16)])
def test_pool_load_requires_the_full_instruction_width(op, size):
    code = bytes.fromhex(op) + bytes(4)
    ins = Decoder(64, code, ip=0x1000 - len(code)).decode()
    lift = Lifter.__new__(Lifter)
    lift.bin = runtime(bytes(16), size - 1).bin
    lift.il = NS(decode_slot=lambda _: None)
    assert lift._read_mem_raw(ins, None).text == 'data_1000'


def test_pool_load_does_not_read_a_second_dword_as_part_of_a_pointer():
    lift = Lifter.__new__(Lifter)
    lift.bin = runtime(struct.pack('<Q', 0x100000001)).bin
    lift.il = NS(decode_slot=lambda _: {'kind': 5, 'text': '"wrong"'})
    for code, expected in [('8b05', '1'), ('488b05', '"wrong"')]:
        data = bytes.fromhex(code) + bytes(4)
        ins = Decoder(64, data, ip=0x1000 - len(data)).decode()
        assert lift._read_mem_raw(ins, None).text == expected


def test_writable_global_is_not_folded_to_its_initial_value():
    lift = Lifter.__new__(Lifter)
    lift.bin = runtime(bytes(8)).bin
    lift.bin.sections[0].chars |= 0x80000000
    lift.il = NS(decode_slot=lambda _: None)
    ins = Decoder(64, bytes.fromhex('8b0500000000'), ip=0xffa).decode()
    assert lift._read_mem_raw(ins, None).text == 'data_1000'


def test_generic_arguments_are_complete_for_names_layout_and_calls():
    # type_argc is uint32_t followed by alignment padding, not a pointer-sized count.
    data = struct.pack('<QQIIQQI4xQI4x17Q', 0x1020, 0x1010, 17, 0xdead, 0x1040,
                       0, 0x12 << 16, 0, 8 << 16, *([0x1030] * 17))
    ty = (0x1000, 0x15 << 16)
    il = runtime(data)
    args = ((0, 8 << 16),) * 17
    assert il._generic_inst_args(ty) == args
    lift = Lifter.__new__(Lifter)
    lift.il, lift.bin = il, il.bin
    assert tuple(lift._generic_class_args(ty)) == args
    assert il.type_name(ty) == 'Example.Box<' + ', '.join(['int'] * 17) + '>'
    assert il._argv_names(0x1040, 17, 0) == ['int'] * 17
    syn = il._subst_closed(ty, None, None)
    assert syn and il._subst_closed(syn, None, None) == syn
    assert il._closed_type_key(ty) == il._closed_type_key(syn)
    assert il.type_name(ty) == il.type_name(syn)
    assert runtime(data)._subst_closed(ty, None, None) == syn
    for truncated in (runtime(data, len(data) - 1), runtime(data[:-8] + bytes(8))):
        assert truncated._generic_inst_args(ty) is None
        assert truncated._argv_names(0x1040, 17, 0) is None
        assert truncated._closed_type_key(ty) is None
        assert truncated._subst_closed(ty, None, None) is None
        assert '<' not in truncated.type_name(ty)


def test_runtime_descriptors_cannot_cross_sections():
    data = struct.pack('<QQQI', 0x1010, 0x1011, 0, 8 << 16)
    assert runtime(data, 27).type_from_ptr(0x1010) is None
    assert runtime(data, 8)._array_element_rank(0x1000) == (None, 0)
    il = runtime(data, 15)
    assert il._generic_inst_args((0x1000, 0x15 << 16)) is None
    assert il.td_of_ty((0x1000, 0x15 << 16)) is None
    assert il._sf_field_size((0, 0x1b << 16), 0) == 8
    assert il._sf_field_size((0, 0x1a << 16), 0) is None


@pytest.mark.parametrize('name,size,value', [
    ('TypedReference', 24, True), ('TypedReference', 8, False),
    ('TypedReference', None, False), ('Other', 24, False),
])
def test_typed_reference_uses_the_registered_win64_layout(name, size, value):
    from types import SimpleNamespace
    from il2cpp import Il2Cpp
    td = SimpleNamespace(index=0, namespace='System', name=name, is_valuetype=True)
    il = Il2Cpp(SimpleNamespace(typedefs=[td]), SimpleNamespace())
    il.type_sizes = [size]
    ty = (0, 0x16 << 16)
    assert il._sf_field_size(ty, 0) == (24 if value else None)
    assert il.returns_sret(ty) is value
    assert il._return_abi_is_known(ty) is value
    assert il.td_of_ty(ty) == (0 if value else None)
    assert not il.returns_sret((0, ty[1] | (1 << 29)))


@pytest.mark.parametrize('slot', [0, 2, 4, 6, 8, 10, 12])
def test_metadata_registration_rejects_overrunning_tables(slot):
    pairs = [0] * 14
    pairs[slot:slot + 2] = 1, 0x1070
    il = runtime(struct.pack('<14Q', *pairs) + bytes(32), 119)
    il.meta_reg_va = 0x1000
    with pytest.raises(ValueError, match='[Rr]egistration'):
        il._load_metadata_registration()


def test_unreadable_registration_rows_preserve_indices_without_spilling():
    pairs = [0, 0, 1, 0x1070, 0, 0, 1, 0x1070, 0, 0, 1, 0x1070, 1, 0x1070]
    il = runtime(struct.pack('<15Q', *pairs, 0x1078) + b'\x30' * 16, 123)
    il.meta_reg_va = 0x1000
    il._load_metadata_registration()
    assert il.types == il.generic_insts_list == il.field_offsets == il.type_sizes == [None]


def test_method_pointer_cache_includes_table_length():
    il = runtime(struct.pack('<QQ', 0x7000, 0x8000))
    assert il.read_module_ptrs(NS(method_pointers=0x1000, method_pointer_count=1)) == [0x7000]
    assert il.read_module_ptrs(NS(method_pointers=0x1000, method_pointer_count=2)) == [0x7000, 0x8000]


def test_generic_registration_index_is_shared_and_conflicts_decline():
    class Once(list):
        reads = 0

        def __iter__(self):
            self.reads += 1
            return super().__iter__()

    il = runtime(struct.pack('<3Q', 0x7000, 0x8000, 0x9000))
    il.method_specs = [(11, -1, 0), (22, -1, 1), (33, -1, 1)]
    il._method_spec_type_args = lambda i: ((0, 0x1c << 16),)
    il.generic_method_pointers, il.generic_method_pointers_count = 0x1000, 3
    il.generic_method_table_list = Once([(0, 2, 0, 0), (1, 1, 0, 0),
                                        (2, 1, 0, 0), (2, 2, 0, 0), (-1, 0, 0, 0)])
    assert _spec_entry(il, 0, 11) == 0x9000
    assert _spec_entry(il, 1, 22) == object_shared_entry(il, 22) == 0x8000
    assert _spec_entry(il, 2, 33) is object_shared_entry(il, 33) is None
    assert _spec_entry(il, 0, 22) is None
    assert il.generic_method_table_list.reads == 1


def test_truncated_adjustor_thunks_cannot_register_unrelated_code():
    il = runtime(struct.pack('<I4xQ', 1, 0x2000), 8)
    il.bin.sections.append(Section('code', 0x2000, 8, 8, 8, 0x20000000))
    il.meta.images = []
    il.modules = {'A': NS(name='A', adjustor_thunks=0x1000, adjustor_thunk_count=1)}
    il.generic_method_pointers = il.generic_method_pointers_count = 0
    il.generic_method_table_list = []
    with pytest.raises(ValueError, match='[Tt]hunk'):
        il._build_method_address_map()


def test_registration_discovery_does_not_require_fields_on_first_types(tmp_path):
    demo.write_demo(tmp_path)
    meta, image = find_game_files(tmp_path)
    il = Il2Cpp(Metadata(meta), load_binary(image))
    il.find_registrations()
    # A fieldless assembly can still prove the registration by its byval rows.
    image = il.bin
    start = image.va2off(il.field_offsets_ptr)
    data = bytearray(image.d)
    data[start:start + il.field_offsets_count * 8] = bytes(il.field_offsets_count * 8)
    image.d = bytes(data)
    second = Il2Cpp(il.meta, image)
    second.find_registrations()
    assert second.meta_reg_va == il.meta_reg_va
    assert second.field_offsets == [None] * il.field_offsets_count


def registered_demo(tmp_path):
    demo.write_demo(tmp_path)
    meta, image = find_game_files(tmp_path)
    il = Il2Cpp(Metadata(meta), load_binary(image))
    il.find_registrations()
    return il


def test_registration_fields_and_counts_ignore_alignment_padding(tmp_path):
    il = registered_demo(tmp_path)
    b = il.bin
    code = il.code_gen_modules_field - 16 * 8
    module = b.qword(b.qword(il.code_gen_modules_field))
    data = bytearray(b.d)
    for base, indices in [(code, [0, 2, 5, 7, 11, 13, 15]), (module, [1, 3, 6, 8, 10]),
                          (il.meta_reg_va, range(0, 14, 2))]:
        for index in indices:
            struct.pack_into('<I', data, b.va2off(base + 8 * index) + 4, 0xdeadbeef)
    for i, ptr in ((7, module), (9, module + 8), (11, module + 16)):
        struct.pack_into('<Q', data, b.va2off(module + 8 * i), ptr)
    b.d = bytes(data)
    fresh = Il2Cpp(il.meta, b)
    fresh.find_registrations()
    assert fresh.code_reg_va == code
    assert fresh.reverse_p_invoke_count == fresh.generic_method_pointers_count == 0
    assert fresh.meta_reg_va == il.meta_reg_va and fresh.types == il.types
    mod = fresh.modules[demo.IMAGES[0]]
    assert mod.rgctx_ranges == module + 8 and mod.rgctxs == module + 16
    assert mod.method_pointer_count == il.modules[mod.name].method_pointer_count


@pytest.mark.parametrize('android', [False, True])
def test_registration_accepts_partial_module_table_without_mscorlib(tmp_path, android):
    il = registered_demo(tmp_path)
    b = il.bin
    data = bytearray(b.d)
    struct.pack_into('<I', data, b.va2off(il.code_gen_modules_field - 8), 1)
    if android:
        elf = ELF.__new__(ELF)
        Binary.__init__(elf, b'')
        elf.sections = b.sections
        b = elf
        data += b'\0Unity 2022.3.62f1\0'
    b.d = bytes(data)
    fresh = Il2Cpp(il.meta, b)
    fresh.find_registrations()
    assert list(fresh.modules) == [demo.IMAGES[0]]
    assert fresh.code_reg_va == il.code_gen_modules_field - 128


@pytest.mark.parametrize('slot,value', [(1, 0x7fffffff), (2, 0), (3, 1)])
def test_unmapped_nonempty_module_tables_are_not_silently_accepted(tmp_path, slot, value):
    il = registered_demo(tmp_path)
    b = il.bin
    module = b.qword(b.qword(il.code_gen_modules_field))
    data = bytearray(b.d)
    struct.pack_into('<Q', data, b.va2off(module + 8 * slot), value)
    b.d = bytes(data)
    with pytest.raises((ValueError, RuntimeError)):
        Il2Cpp(il.meta, b).find_registrations()


def test_ambiguous_code_registration_is_not_decided_by_scan_order(tmp_path):
    il = registered_demo(tmp_path)
    b = il.bin
    code = il.code_gen_modules_field - 128
    offset = len(b.d)
    b.d += b.read(code, 136)
    b.sections.insert(0, Section('other', 0x190000000, 136, offset, 136, 0x40000000))
    with pytest.raises(RuntimeError, match='ambiguous'):
        Il2Cpp(il.meta, b).find_registrations()


def test_truncated_codegen_module_cannot_leak_a_python_exception(tmp_path, capsys):
    demo.write_demo(tmp_path)
    _, image = find_game_files(tmp_path)
    binary = load_binary(image)
    data = next(s for s in binary.sections if s.name == '.rdata')
    buf = bytearray(binary.d)
    name = data.addr + buf.index(demo.IMAGES[0].encode() + b'\0') - data.offset
    struct.pack_into('<Q', buf, data.offset + data.rawsize - 8, name)
    Path(image).write_bytes(buf)
    assert main(['app', str(tmp_path), '--probe']) == 0
    assert 'registrations ok' in capsys.readouterr().out


@pytest.mark.parametrize('addr', [demo.BASE + demo.RDATA, demo.BASE + 0xabcdef])
def test_bad_native_pointer_fails_before_output(tmp_path, capsys, addr):
    demo.write_demo(tmp_path)
    binary = tmp_path / 'GameAssembly.dll'
    data = binary.read_bytes()
    old = struct.pack('<Q', demo.BASE + demo.TEXT)
    assert data.count(old) == 1
    binary.write_bytes(data.replace(old, struct.pack('<Q', addr)))
    out = tmp_path / 'out'
    assert main(['app', str(tmp_path), '--strict', '-o', str(out)]) == 1
    assert 'method pointer' in capsys.readouterr().out
    assert not out.exists()


@pytest.mark.parametrize('table,offset,value', [
    ('methods', 8, -1), ('methods', 8, 6),
    ('parameters', 8, -1), ('parameters', 8, 6),
    ('fields', 4, -1), ('fields', 4, 6),
    ('typeDefinitions', 8, 6), ('typeDefinitions', 16, 6),
    ('typeDefinitions', 16, 0),   # parent cycle on the first type
])
def test_metadata_type_references_must_fit_the_selected_registration(tmp_path, table, offset, value):
    game = tmp_path / 'game'
    demo.write_demo(game)
    path = Path(find_game_files(game)[0])
    raw = bytearray(path.read_bytes())
    struct.pack_into('<i', raw, demo_section(raw, table) + offset, value)
    path.write_bytes(raw)
    out = tmp_path / 'out'
    assert main(['app', str(game), '--decls-only', '-o', str(out)]) == 1
    assert not out.exists()


def test_arm64_pe_cannot_use_x64_backend(tmp_path, capsys):
    demo.write_demo(tmp_path)
    binary = tmp_path / 'GameAssembly.dll'
    data = bytearray(binary.read_bytes())
    struct.pack_into('<H', data, 0x84, 0xaa64)
    binary.write_bytes(data)
    args = ['app', str(tmp_path), '-o', str(tmp_path / 'out')]
    assert main(args + ['--strict']) == 1
    assert 'ARM64' in capsys.readouterr().out
    assert main(args + ['--decls-only']) == 0


def test_x64_and_metadata_only_imports_never_load_the_optional_arm_decoder(tmp_path):
    (tmp_path / 'capstone.py').write_text('raise RuntimeError("unexpected ARM decoder import")')
    cli = Path(__file__).resolve().parents[1] / 'il2csharp.py'
    env = dict(os.environ, PYTHONPATH=str(tmp_path), PYTHONHASHSEED='0')
    result = subprocess.run([sys.executable, '-B', cli, '--demo', '--probe'],
                            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert '9/9 methods' in result.stdout


def test_optional_arm_adapter_preserves_reachable_disassembly():
    pytest.importorskip('capstone')
    from il2cpp import Arm64Decompiler, Arm64Lifter
    # cbz x0, +8; mov w0, #1; ret. The trailing instruction is another function.
    code = bytes.fromhex('400000b4 20008052 c0035fd6 40008052')
    il = runtime(code)
    il.bin.sections[0].chars = 0x60000020
    il.next_method_start = lambda va: va + 12
    il.types = [(0, 8 << 16)]
    method = NS(addr=0x1000, return_type=0, name='Test', index=0, param_count=0, is_static=True)
    lift = Arm64Lifter(il)
    lines = lift.lift(method, il.meta.typedefs[0])
    assert len(lines) == 3 and 'cbz' in lines[0] and 'ret' in lines[-1]
    body = '\n'.join(Arm64Decompiler(lift).lift_method(method, il.meta.typedefs[0]))
    assert '0x1000: cbz' in body and '0x1008: ret' in body and '0x100c' not in body


def test_truncated_elf_has_a_parse_error():
    with pytest.raises(ValueError):
        ELF(b'\x7fELF')


def test_pe_exports_respect_directory_and_ordinal_bounds():
    image = demo._pe()
    raw = PE(image).sections[1].offset
    opt = 0x80 + 24
    struct.pack_into('<II', image, opt + 112, demo.RDATA, 128)
    struct.pack_into('<5I', image, raw + 20, 1, 1, demo.RDATA + 40, demo.RDATA + 48, demo.RDATA + 52)
    struct.pack_into('<3IH', image, raw + 40, demo.TEXT, demo.TEXT + 16, demo.RDATA + 64, 0)
    image[raw + 64:raw + 68] = b'Run\0'
    assert PE(image).exports == {demo.BASE + demo.TEXT: 'Run'}
    for offset, value in [(raw + 52, 1), (raw + 40, 0), (raw + 40, demo.RDATA + 64),
                          (raw + 24, 0xffffffff), (opt + 108, 0), (opt + 116, 39)]:
        bad = image.copy()
        struct.pack_into('<I', bad, offset, value)
        assert PE(bad).exports == {}
    # A directory RVA cannot borrow the next section's file bytes.
    struct.pack_into('<I', image, opt + 112, demo.RDATA + PE(image).sections[1].rawsize - 8)
    assert PE(image).exports == {}


def test_native_export_aliases_are_distinct_from_ambiguous_names():
    image = demo._pe()
    raw = PE(image).sections[1].offset
    data = demo.RDATA
    struct.pack_into('<II', image, 0x80 + 24 + 112, data, 128)
    struct.pack_into('<5I', image, raw+20, 2, 3, data+40, data+48, data+60)
    struct.pack_into('<5I3H', image, raw+40, demo.TEXT, demo.TEXT+16,
                     data+72, data+76, data+82, 0, 0, 1)
    image[raw+72:raw+86] = b'Run\0Alias\0End\0'
    parsed = PE(image)
    assert parsed.unique_export('Run') == parsed.unique_export('Alias') == demo.BASE + demo.TEXT
    assert parsed.unique_export('End') == demo.BASE + demo.TEXT + 16
    image[raw+82:raw+86] = b'Run\0'
    parsed = PE(image)
    assert parsed.unique_export('Run') is None
    assert parsed.unique_export('Alias') == demo.BASE + demo.TEXT


def elf_tables(machine, relative):
    image = bytearray(768)
    image[:6] = b'\x7fELF\x02\x01'
    struct.pack_into('<H', image, 18, machine)
    struct.pack_into('<QQ', image, 32, 64, 192)
    struct.pack_into('<5H', image, 54, 56, 2, 64, 5, 1)
    struct.pack_into('<II5Q', image, 64, 1, 5, 704, 0x1000, 0, 16, 16)
    struct.pack_into('<II5Q', image, 120, 1, 6, 720, 0x2000, 0, 16, 32)
    for i, (name, kind, off, size, link, stride) in enumerate([
            (0, 3, 512, 20, 0, 0), (0, 11, 544, 48, 1, 24),
            (1, 4, 592, 96, 0, 24), (0, 1, 704, 16, 0, 0)], 1):
        struct.pack_into('<IIQQQQIIQQ', image, 192 + 64 * i, name, kind, 0, 0, off, size, link, 0, 1, stride)
    image[512:532] = b'\0.rela.dyn\0Run\0Other'
    struct.pack_into('<IBBHQQ', image, 544, 11, 0x12, 0, 4, 0x1000, 1)
    struct.pack_into('<IBBHQQ', image, 568, 15, 0x12, 0, 4, 0x1008, 1)
    for i, (va, info) in enumerate([(0x1000, relative), (0x2000, relative), (0x2008, 42), (0x200c, relative)]):
        struct.pack_into('<QQq', image, 592 + i * 24, va, info, -4)
    return image


@pytest.mark.parametrize('machine,relative', [(183, 1027), (62, 8)])
def test_elf_symbol_strings_and_relocations_are_section_local(machine, relative):
    data = elf_tables(machine, relative)
    binary = ELF(bytes(data))
    binary.load_symbols()
    assert binary.exports == {0x1000: 'Run'}
    assert binary.apply_relocations() == 1
    assert binary.qword(0x2000) == 2**64 - 4
    assert binary.read(0x2008, 16) == bytes(8)
    assert binary.read(0x1000, 8) == bytes(8)
    # The string-table name ends before the terminating NUL.
    struct.pack_into('<Q', data, 192 + 64 + 32, 10)
    bad = ELF(bytes(data))
    bad.load_symbols()
    assert bad.exports == {}
    assert bad.apply_relocations() == 0


def test_elf_segments_preserve_read_write_and_execute_permissions():
    raw = elf_tables(183, 1027)
    text, data = ELF(raw).sections
    assert text.is_exec and not text.chars & 0x80000000
    assert data.is_data and not data.is_exec and data.chars & 0x80000000
    struct.pack_into('<I', raw, 124, 4)
    readonly = ELF(raw).sections[1]
    assert readonly.is_data and not readonly.is_exec and not readonly.chars & 0x80000000


def test_unwind_table_never_uses_an_adjacent_section():
    data = struct.pack('<III', 0x1000, 0x1010, 0x2000) + bytes(12)
    il = runtime(data)
    il.bin.sections = [Section('.pdata', 0x3000, 24, 0, 12, 0x40000000)]
    il.load_function_bounds()
    assert il.func_ranges == [(0x1000, 0x1010)]
    assert il._eh4_entries == [(0x1000, 0x1010, 0x2000)]
    assert il.eh_regions(0x1000) is None


@pytest.mark.parametrize('raw,value', [('fe', 127), ('fdff', 16383), ('fbffff', 2097151),
                                       ('f7ffffff', 268435455), ('0fefbeadde', 0xdeadbeef)])
def test_eh4_decodes_only_the_bytes_of_each_integer(raw, value):
    data = bytes.fromhex(raw)
    assert runtime(data)._eh4_nib(0x1000) == (value, 0x1000 + len(data))
    with pytest.raises(ValueError):
        runtime(data, len(data) - 1)._eh4_nib(0x1000)


def test_eh4_continuations_are_each_relative_to_the_function():
    # One try, two separate handlers and a pair of absolute continuation RVAs.
    image = bytearray(0x200)
    image[:32] = bytes(n & 255 for n in Il2Cpp.EH_TBL1) + bytes(Il2Cpp.EH_TBL2)
    struct.pack_into('<III', image, 0x20, 0x1100, 0x1180, 0x1030)
    struct.pack_into('<4xII', image, 0x30, 0x1180, 0x1040)
    image[0x30] = 9
    struct.pack_into('<BII', image, 0x40, 0x10, 0x1050, 0)
    struct.pack_into('<4BI', image, 0x50, 2, 0, 0, 2, 0x1060)
    image[0x60] = 6
    struct.pack_into('<BIB', image, 0x61, 0x10, 0x1180, 0x20)
    struct.pack_into('<BIB', image, 0x67, 0x10, 0x1190, 0x40)
    struct.pack_into('<BIII', image, 0x6d, 0x28, 0x11a0, 0x1130, 0x1140)
    il = runtime(image)
    il.bin.sections.append(Section('.pdata', 0x2000, 12, 0x20, 12, 0x40000000))
    il.load_function_bounds()
    region = il.eh_regions(0x1100)
    assert region['nhandlers'] == 3
    assert region['pads'] == [0x1110, 0x1120, 0x1130, 0x1140]
    assert region['try_pads'] == [region['pads']]
    assert [(h['address'], h['continuations']) for h in region['handlers']] == [
        (0x1180, [0x1110]), (0x1190, [0x1120]), (0x11a0, [0x1130, 0x1140])]


def test_eh4_keeps_the_filter_and_the_end_of_an_open_state():
    image = bytearray(0x200)
    image[:32] = bytes(n & 255 for n in Il2Cpp.EH_TBL1) + bytes(Il2Cpp.EH_TBL2)
    struct.pack_into('<III', image, 0x20, 0x1100, 0x1180, 0x1030)
    struct.pack_into('<B3xII', image, 0x30, 9, 0x1180, 0x1040)
    struct.pack_into('<BII', image, 0x40, 0x10, 0x1050, 0x1080)
    struct.pack_into('<4BI', image, 0x50, 2, 0, 0, 2, 0x1060)
    struct.pack_into('<3BIBIB', image, 0x60, 2, 0x17, 16, 0x1090, 80, 0x1180, 0x20)
    image[0x80:0x83] = bytes([2, 8, 2])
    il = runtime(image)
    il.bin.sections.append(Section('.pdata', 0x2000, 12, 0x20, 12, 0x40000000))
    il.load_function_bounds()
    region = il.eh_regions(0x1100)
    assert region['handlers'] == [
        dict(try_index=0, address=0x1180, adjectives=8, type_descriptor=0x1090,
             catch_object=40, continuations=[0x1110])]
    assert region['try_ranges'] == [(0, 0, 1, [(0x1104, 0x1180)])]


@pytest.mark.parametrize('arg,code,needle', [
    ('--help', 0, '--strict'), ('--probe', 0, 'registrations ok'),
    ('--strict', 1, 'iced-x86'), ('--decls-only', 0, 'bodies lifted: 0'),
])
def test_no_site_packages(tmp_path, arg, code, needle):
    cli = Path(__file__).resolve().parents[1] / 'il2csharp.py'
    result = subprocess.run([sys.executable, '-B', '-S', str(cli), '--demo', arg],
                            cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert result.returncode == code and needle in result.stdout, result.stdout + result.stderr
    assert 'Traceback' not in result.stderr


@pytest.mark.parametrize('slot', [0, 2, 5, 7, 11, 13])
@pytest.mark.parametrize('reason', ['null', 'truncated'])
def test_fixed_width_code_registration_also_needs_complete_tables(tmp_path, slot, reason):
    il = registered_demo(tmp_path)
    b, data = il.bin, bytearray(il.bin.d)
    end = b.sections[-1].addr + min(b.sections[-1].rawsize, b.sections[-1].size)
    struct.pack_into('<QQ', data, b.va2off(il.code_reg_va+8*slot), 3,
                     0 if reason=='null' else end-8)
    b.d = bytes(data)
    with pytest.raises((ValueError, RuntimeError)):
        Il2Cpp(il.meta, b).find_registrations()


@pytest.mark.parametrize('change', ['index', 'truncated', 'ranges', 'data'])
def test_module_indices_and_context_arrays_are_checked_before_use(tmp_path, change):
    il = registered_demo(tmp_path)
    b, data = il.bin, bytearray(il.bin.d)
    module = b.qword(b.qword(il.code_gen_modules_field))
    if change in ('index', 'truncated'):
        ptr = module if change=='index' else 0x1111
        struct.pack_into('<Q', data, b.va2off(module+8*5), ptr)
    else:
        column = 8 if change=='ranges' else 10
        struct.pack_into('<QQ', data, b.va2off(module+8*column), 1, 0x1111)
    b.d = bytes(data)
    with pytest.raises((ValueError, RuntimeError)):
        Il2Cpp(il.meta, b).find_registrations()


@pytest.mark.parametrize('offset,size,field', [
    (12, 16, 0), (20, 4, 0), (18, 4, 0), (16, 4, -1), (16, 4, 1), (16, 0, 0),
])
def test_nested_static_field_must_fit_inside_the_container(offset, size, field):
    il = Il2Cpp(None, Binary(b''))
    il.types = [(0, 8 << 16), (0, 10 << 16)]
    chain = {offset: ('part', field)}
    assert il._sf_chain_walk(chain, size, offset, 1, set()) is None
    assert il._sf_chain_walk({16: ('ok', 0)}, 4, 16, 1, set()) == ('ok', il.types[0])


@pytest.mark.parametrize('child,declared',[(1,0),(1,1),(1,2),(1,6),(1,-2),(2,0)])
def test_nested_parent_matches_the_registered_type_and_owning_image(tmp_path, child, declared):
    demo.write_demo(tmp_path)
    md, binary = find_game_files(tmp_path)
    path = Path(md)
    buf = bytearray(path.read_bytes())
    defs = demo_section(buf,'typeDefinitions')
    struct.pack_into('<i',buf,defs+48,0)
    struct.pack_into('<H',buf,defs+72,1)
    struct.pack_into('<i',buf,defs+88*child+12,declared)
    add_demo_rows(buf,'nestedTypes',struct.pack('<i',child))
    path.write_bytes(buf)
    if (child,declared)==(1,0):
        md,il = _load_runtime(path,binary,False)
        assert md.nested_owners == {1:0} and il.typedef_full(1)=='Demo.ScoreRules.ScoreBoard'
    else:
        with pytest.raises(ValueError,match='nested|declaring'):
            _load_runtime(path,binary,False)


@pytest.mark.parametrize('table,offset,token',[
    ('methods',24,0), ('methods',24,0x02000001), ('methods',24,0x06000000),
    ('typeDefinitions',84,0), ('typeDefinitions',84,0x06000001),
])
def test_metadata_tokens_cannot_silently_alias_another_table(tmp_path,table,offset,token):
    demo.write_demo(tmp_path)
    md,binary=find_game_files(tmp_path)
    data=bytearray(Path(md).read_bytes())
    struct.pack_into('<I',data,demo_section(data,table)+offset,token)
    Path(md).write_bytes(data)
    with pytest.raises(ValueError,match='token'):
        _load_runtime(md,binary,False)


@pytest.mark.parametrize('bad', ['range', 'negative', 'type', None])
def test_generic_parameter_constraints_validate_bounds_and_type_indices(tmp_path, bad):
    demo.write_demo(tmp_path)
    md, binary = find_game_files(tmp_path)
    raw = bytearray(Path(md).read_bytes())
    struct.pack_into('<i', raw, demo_section(raw, 'typeDefinitions') + 24, 0)
    add_demo_rows(raw, 'genericContainers', struct.pack('<4i', 0, 1, 0, 0))
    cstart, ccount = (1, 1) if bad == 'range' else (0, -1) if bad == 'negative' else (0, 1)
    add_demo_rows(raw, 'genericParameters', struct.pack('<2ihhHH', 0, 1, cstart, ccount, 0, 0))
    add_demo_rows(raw, 'genericParameterConstraints', struct.pack('<i', 999 if bad == 'type' else 0))
    Path(md).write_bytes(raw)
    if bad:
        with pytest.raises(ValueError, match='constraint'):
            _load_runtime(md, binary, False)
    else:
        meta, _ = _load_runtime(md, binary, False)
        assert meta.generic_parameter_constraints == [0]
