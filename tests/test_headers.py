"""Compile the generated header as C and C++ and check registered x64 offsets."""
from dataclasses import replace
import shutil
import subprocess

import pytest

from il2cpp import Emitter, HeaderEmitter, demo
from il2cpp.cli import _load_runtime, find_game_files
from il2cpp.metadata import FieldDef


def layout(tmp_path):
    demo.write_demo(tmp_path)
    meta, il = _load_runtime(*find_game_files(tmp_path), False)
    host, base, pair = meta.typedefs
    host.parent = 1
    host.vtable_count = 2
    host.field_start = len(meta.fields)
    pair.name = 'Two-Words'
    pair.bitfield |= 1
    il.types[2] = (2, 0x11 << 16)
    il.types.extend([(0, 0x05 << 16), (0, (0x08 << 16) | 0x10)])
    for name, ty in [('end', 6), ('class', 2), ('a-b', demo.INT), ('a b', demo.INT),
                     ('1st', 0), ('other', 7), ('a_b_2', demo.INT)]:
        meta.fields.append(FieldDef(name, ty, 0))
    host.field_count = len(meta.fields) - host.field_start
    il.field_offsets[:] = [[54, 24, 32, 36, 40, 0, 48], [16], [18]]
    il.type_sizes[:] = [40, 8, 8]
    for name in ('Two Words', 'Two_Words_2'):
        meta.typedefs.append(replace(pair, index=len(meta.typedefs), name=name))
        il.field_offsets.append([16])
        il.type_sizes.append(4)
        meta.images[-1].type_count += 1
    return meta, il


def overlay(tmp_path):
    demo.write_demo(tmp_path)
    meta, il = _load_runtime(*find_game_files(tmp_path), False)
    td = meta.typedefs[1]
    td.name = 'Pair'
    td.bitfield, td.flags = 0x11, 0x100111
    td.method_count = td.property_count = td.event_count = 0
    td.field_start, td.field_count = len(meta.fields), 4
    il.types.extend([(0, (te << 16) | flags) for te, flags in [(8, 6), (10, 6), (8, 0x16)]])
    meta.fields.extend(FieldDef(name, len(il.types) + off, 0) for name, off in
                       [('A', -3), ('B', -3), ('Both', -2), ('Count', -1)])
    il.field_offsets[td.index] = [16, 20, 16, 0]
    il.type_sizes[td.index] = 8
    return Emitter(il, str(tmp_path / 'output'), with_bodies=False), td


def test_explicit_layout_preserves_overlap_in_compiled_csharp(tmp_path):
    from dotnet_case import run_case
    em, td = overlay(tmp_path)
    lines = []
    em.emit_type(td, lines, '')
    text = '\n'.join(lines)
    assert 'LayoutKind.Explicit' in text and 'Size = 8' in text
    assert text.count('FieldOffset(0)') == 2 and text.count('FieldOffset(4)') == 1
    runner = tmp_path / 'runner'
    runner.mkdir()
    (runner / 'Program.cs').write_text('''using System;
using System.Runtime.InteropServices;
''' + text + '''
class Program {
    static void Main(){
        var p = new Pair {A=9,B=-7};
        if (Marshal.SizeOf<Pair>() != 8 || p.Both != ((-7L << 32) | 9)) throw new Exception();
        p.Both = 0x10000000a; if (p.A != 10 || p.B != 1) throw new Exception();
    }
}''', encoding='utf8')
    run_case(tmp_path, runner)


@pytest.mark.parametrize('offsets', [None, [16], [12, 20, 16, 0], [16, 20, 17, 0]])
def test_partial_explicit_layout_does_not_stamp_inconsistent_offsets(tmp_path, offsets):
    em, td = overlay(tmp_path)
    em.il.field_offsets[td.index] = offsets
    lines = []
    em.emit_type(td, lines, '')
    text = '\n'.join(lines)
    assert 'FieldOffset(' not in text and 'LayoutKind.Explicit' not in text


def test_fixed_size_empty_blob_keeps_its_declared_packing(tmp_path):
    em, td = overlay(tmp_path)
    td.bitfield, td.flags, td.field_count = 0x1051, 0x100109, 0
    em.il.field_offsets[td.index] = None
    em.il.type_sizes[td.index] = 32
    lines = []
    em.emit_type(td, lines, '')
    assert 'LayoutKind.Sequential, Pack = 1, Size = 32' in '\n'.join(lines)


@pytest.mark.parametrize('compiler,standard', [('gcc', 'c11'), ('g++', 'c++17')])
@pytest.mark.parametrize('offset', [0xe0, 0xe4])
def test_c_and_cpp_layout(tmp_path, compiler, standard, offset):
    _, il = layout(tmp_path)
    il.cctor_offset = offset
    header = tmp_path / 'il2cpp.h'
    assert HeaderEmitter(il, header).write() == 5
    text = header.read_text(encoding='utf-8')
    assert ' other;' not in text
    assert 'struct Demo_ScoreRules_o*' in text
    if not shutil.which(compiler):
        pytest.skip(f'{compiler} unavailable')
    code = r'''
#include "il2cpp.h"
#ifndef __cplusplus
#define static_assert _Static_assert
#endif
#define CHECK(expr) static_assert((expr), #expr)
CHECK(sizeof(Il2CppObject) == 16);
CHECK(sizeof(Il2CppArray) == 32);
CHECK(sizeof(VirtualInvokeData) == 16);
CHECK(offsetof(struct Demo_ScoreRules_c, _1.element_class) == 0x40);
CHECK(offsetof(struct Demo_ScoreRules_c, _1.interfaceOffsets) == 0xb0);
CHECK(offsetof(struct Demo_ScoreRules_c, static_fields) == 0xb8);
CHECK(offsetof(struct Demo_ScoreRules_c, _2.typeHierarchy) == 0xc8);
CHECK(offsetof(struct Demo_ScoreRules_c, _2.cctor_started) == CCTOR_OFFSET - 4);
CHECK(offsetof(struct Demo_ScoreRules_c, _2.cctor_finished) == CCTOR_OFFSET);
CHECK(offsetof(struct Demo_ScoreRules_c, _2.cctor_thread) == 0xe8);
CHECK(offsetof(struct Demo_ScoreRules_c, _2.interface_offsets_count) == 0x12e);
CHECK(offsetof(struct Demo_ScoreRules_c, _2.typeHierarchyDepth) == 0x130);
CHECK(offsetof(struct Demo_ScoreRules_c, vtable) == 0x138);
CHECK(sizeof(struct Demo_Two_Words_o) == 8);
CHECK(sizeof(struct Demo_Two_Words_2_o) == 4);
CHECK(sizeof(struct Demo_Two_Words_2_2_o) == 4);
CHECK(offsetof(struct Demo_ScoreRules_o, fields.score) == 16);
CHECK(offsetof(struct Demo_ScoreRules_o, fields.class_.fields.remaining) == 26);
CHECK(offsetof(struct Demo_ScoreRules_o, fields.a_b) == 32);
CHECK(offsetof(struct Demo_ScoreRules_o, fields.a_b_2) == 36);
CHECK(offsetof(struct Demo_ScoreRules_o, fields.a_b_2_2) == 48);
CHECK(offsetof(struct Demo_ScoreRules_o, fields.end) == 54);
CHECK(sizeof(struct Demo_ScoreRules_o) == 56);
'''
    src = tmp_path / ('check.c' if compiler == 'gcc' else 'check.cpp')
    src.write_text(code, encoding='ascii')
    result = subprocess.run([compiler, '-std=' + standard, f'-DCCTOR_OFFSET={offset}', '-pedantic-errors', '-Werror',
                             '-fsyntax-only', str(src)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_overlay_and_unknown_layout_do_not_invent_offsets(tmp_path):
    meta, il = layout(tmp_path)
    il.field_offsets[0][3] = 32
    il.field_offsets[1] = None
    header = tmp_path / 'il2cpp.h'
    emitter = HeaderEmitter(il, header)
    emitter.write()
    text = header.read_text(encoding='utf-8')
    assert 'union {' in text
    assert ' score;' not in text
    assert 'uint8_t' in text and 'layout unavailable' in text
    emitter.path = tmp_path / 'repeat.h'
    emitter.write()
    assert emitter.path.read_bytes() == header.read_bytes()


def test_closed_generic_struct_by_value_precedes_owner(tmp_path):
    meta, il = layout(tmp_path)
    meta.typedefs[2].generic_container = 0
    meta.typedefs[2].name = 'Box`1'
    meta.generic_containers = [(2, 1, 0, 0)]
    meta.generic_parameters = [(0, 'T', -1, 0, 0, 0)]
    meta.fields[1].type = len(il.types)
    il.types.append((0, 0x13 << 16))
    il.field_offsets[2] = [0]
    il.type_sizes[2] = None
    box = il._synthetic_inst(il.types[2], (il.types[demo.INT],))
    meta.fields[meta.typedefs[0].field_start + 1].type = len(il.types)
    il.types.extend([box, box])
    header = tmp_path / 'il2cpp.h'
    assert HeaderEmitter(il, header).write() == 5
    text = header.read_text(encoding='utf-8')
    assert text.index('int32_t remaining;') < text.index(' class_;')
    assert text.count('int32_t remaining;') == 1
