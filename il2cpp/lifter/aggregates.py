"""Byte-range provenance for stack copies of metadata-proven value types."""
import re
import struct

from il2cpp.prelude import HAVE_ICED
from il2cpp.csharp import FA_INITONLY
from il2cpp.expr import Expr, _recv_fold, acc_get
from il2cpp.text import sdisp, reg_name, _int_lit
from il2cpp.names import repr_f32, repr_f64, safe_ident
from il2cpp.metadata import parameter_modifier, source_params
from il2cpp.runtime.meta import IMM_OPS

if HAVE_ICED:
    from il2cpp.prelude import IReg, MemorySizeExt, Mnemonic, OpKind
    from iced_x86 import RegisterExt
    _VECTOR_MOVES = (Mnemonic.MOVAPS, Mnemonic.MOVUPS, Mnemonic.MOVAPD,
                     Mnemonic.MOVUPD, Mnemonic.MOVDQU, Mnemonic.MOVDQA)
    _COPY_MOVES = (*_VECTOR_MOVES, Mnemonic.MOVSD, Mnemonic.MOVSS)


_COLOR_NAMES = {
    (1.0, 0.0, 0.0, 1.0): 'UnityEngine.Color.red',
    (0.0, 1.0, 0.0, 1.0): 'UnityEngine.Color.green',
    (0.0, 0.0, 1.0, 1.0): 'UnityEngine.Color.blue',
    (0.0, 1.0, 1.0, 1.0): 'UnityEngine.Color.cyan',
    (1.0, 1.0, 1.0, 1.0): 'UnityEngine.Color.white',
    (0.0, 0.0, 0.0, 1.0): 'UnityEngine.Color.black',
}


def _color_text(raw16, type_name='UnityEngine.Color'):
    if len(raw16) != 16:
        return None
    vals = struct.unpack('<4f', raw16)
    if type_name == 'UnityEngine.Color':
        name = _COLOR_NAMES.get(vals)
        if name is not None and 0x80000000 not in struct.unpack('<4I', raw16):
            return name
    return 'new %s(%s, %s, %s, %s)' % ((type_name,) + tuple(repr_f32(v) for v in vals))


class _AggregatesMixin:
    def _stack_address(self, ins):
        if ins.memory_index != IReg.NONE:
            return None
        base = reg_name(ins.memory_base)
        if base == 'RSP':
            return self.rsp_delta + sdisp(ins.memory_displacement)
        if base == 'RBP' and getattr(self, '_rbp_delta', None) is not None:
            return self._rbp_delta + sdisp(ins.memory_displacement)
        value = dict.get(self.regs, base)
        offset = getattr(value, '_stack_offset', None)
        return None if offset is None else offset + sdisp(ins.memory_displacement)

    def _fragment(self, origin, offset, width):
        # Preserve all bytes of a SIMD copy even when its display text names
        # the first scalar field. Only exact scalar consumers may use that text.
        # A saved address is a single pointer, even when its pointee is
        # a large value type. Preserve the address and its frame provenance.
        if not offset and width == 8 and (origin.kind in ('ptr', 'byref') or getattr(origin, '_byval_addr', False)):
            scalar = origin
        else:
            scalar = self._piece_value(origin, offset, width, None)
        result = self._copy_expr(scalar) if scalar is not None else Expr(origin.text, origin.ty, 'bits')
        result._slice = (origin, offset, width)
        return result

    def _is_rgba_struct(self, td):
        try:
            chain = self.il.instance_field_chain(td)
        except Exception:
            return False
        if not chain or len(chain) != 4:
            return False
        for off, want in ((0x10, 'r'), (0x14, 'g'), (0x18, 'b'), (0x1C, 'a')):
            hit = chain.get(off)
            if hit is None or hit[0] != want:
                return False
            try:
                ft = self.il.types[hit[1]]
            except Exception:
                return False
            if self.il._type_enum(ft) != 0x0c:
                return False
            try:
                w = self.il._sf_field_size(ft, 0)
            except Exception:
                w = None
            if w is not None and w != 4:
                return False
        return True

    def _piece_value(self, origin, offset, width, expected, depth=0):
        if depth > 8 or offset < 0 or width <= 0:
            return None
        sl = getattr(origin, '_slice', None)
        if sl is not None and offset + width > sl[2]:
            return None
        sources = getattr(self, '_aggregate_phi_sources', {}).get(origin.text)
        if expected is not None and sources:
            if not all(v and not v._unk for v in sources):
                return None
            # A full constant may resolve at the merge, before edge copies
            # are emitted. A partial tile or one agreeing lane is insufficient.
            if offset == 0 and width == 16 and self.il._type_enum(expected) == 0x11:
                data = [getattr(v._slice[0] if v._slice and v._slice[1:] == (0, 16) else v, '_bytes', None)
                        for v in sources]
                if any(data):
                    if not data[0] or len(data[0]) != 16 or any(raw != data[0] for raw in data[1:]):
                        return None
                    return self._piece_value(sources[0], offset, width, expected, depth + 1)
            values = [self._piece_value(v, offset, width, expected, depth + 1)
                      for v in sources]
            if all(v is not None for v in values):
                if offset == 0:
                    self._aggregate_phi_types[origin.text] = expected
                    self._type_hints[origin.text] = expected
                    return Expr(origin.text, expected, self._ty_kind(expected))
                # A scalar phi names lane zero only, but class-init and
                # similar diamonds preserve the other XMM lanes verbatim.
                # Recover an offset lane only when every predecessor proves
                # the same typed value; disagreement remains unknown.
                key = getattr(self.il, '_closed_type_key', lambda t: t)
                if len({(v.text, key(v.ty)) for v in values}) == 1:
                    return values[0]
        if (sl is not None and offset == 0 and sl[1:] == (0, width) and
                origin.kind == 'float' and sl[0].kind == 'int' and expected is not None and
                self.il._type_enum(expected) == (8 if width == 4 else 10)):
            return sl[0]
        if sl is not None and (sl[1] != 0 or getattr(sl[0], '_bytes', None) is not None):
            return self._piece_value(sl[0], sl[1] + offset, width, expected, depth + 1)
        data = getattr(origin, '_bytes', None)
        if data is not None:
            if offset + width > len(data) or expected is None:
                return None
            raw = data[offset:offset + width]
            te = self.il._type_enum(expected)
            if te == 0x11:
                td = self._td_of(expected)
                if td is not None and self.meta.typedefs[td].is_valuetype:
                    tn = self.il.type_name(expected)
                    if tn == 'UnityEngine.Color' or self._is_rgba_struct(td):
                        if offset == 0 and width == 16:
                            return Expr(_color_text(raw, tn), expected, self._ty_kind(expected))
                        return None
                    return None
            if te == 0x0c and width == 4:
                text = repr_f32(struct.unpack('<f', raw)[0])
            elif te == 0x0d and width == 8:
                text = repr_f64(struct.unpack('<d', raw)[0])
            else:
                text = self._fimm(str(int.from_bytes(raw, 'little')), expected)
            return Expr(text, expected, self._ty_kind(expected))
        parts = getattr(origin, '_parts', None)
        if parts is not None:
            for tlo, po, poff, pw in parts:
                if tlo <= offset and offset + width <= tlo + pw:
                    return self._piece_value(po, poff + (offset - tlo), width, expected, depth + 1)
            return None
        ty = origin.ty
        if ty is None:
            if offset == 0 and expected is not None and _int_lit(origin.text) is not None:
                return Expr(self._fimm(origin.text, expected), expected, self._ty_kind(expected))
            return None
        size = self.il._sf_field_size(ty, 0)
        if offset == 0 and size == width:
            if expected is None or self.il._closed_type_key(ty) == self.il._closed_type_key(expected):
                return origin
            if _int_lit(origin.text) is not None:
                return Expr(self._fimm(origin.text, expected), expected, self._ty_kind(expected))
        td = self._td_of(ty)
        if (td is None or not self.meta.typedefs[td].is_valuetype or
                getattr(self.meta.typedefs[td], 'is_enum', False)):
            return None
        chain = self.il.instance_field_chain(td) or {}
        for field_offset, (name, ti) in sorted(chain.items()):
            start = field_offset - 0x10
            ft = self.il.types[ti]
            size = self.il._sf_field_size(ft, 0)
            if size is not None and start <= offset and offset + width <= start + size:
                value = Expr(origin.text + '.' + name, ft, self._ty_kind(ft))
                return self._piece_value(value, offset - start, width, expected, depth + 1)
        return None

    def _scalar_parts(self, origin, offset, width, depth=0):
        """Split a copied value at metadata field boundaries before CFG merging."""
        if depth > 8:
            return [(0, origin, offset, width)]
        if (origin.kind in ('ptr', 'byref') or origin.ty and origin.ty[1] & (1 << 29)
                or getattr(origin, '_byval_addr', False)):
            return [(0, origin, offset, width)]
        if offset == 0 and origin.ty is not None \
                and self.il._sf_field_size(origin.ty, 0) == width \
                and self.il._type_enum(origin.ty) not in (0x11, 0x15):
            return [(0, origin, 0, width)]
        sl = getattr(origin, '_slice', None)
        if sl is not None:
            if offset >= sl[2]:
                return []
            return self._scalar_parts(sl[0], sl[1] + offset, min(width, sl[2] - offset), depth + 1)
        parts = getattr(origin, '_parts', None)
        if parts is not None:
            result = []
            for lo, po, off, size in parts:
                begin, end = max(offset, lo), min(offset + width, lo + size)
                if begin < end:
                    for sub, val, voff, count in self._scalar_parts(
                            po, off + begin - lo, end - begin, depth + 1):
                        result.append((begin - offset + sub, val, voff, count))
            return result
        td = self._td_of(origin.ty) if origin.ty is not None else None
        # Enums are scalar values. Their CLI storage field is not a C# member.
        if (td is None or not self.meta.typedefs[td].is_valuetype or
                getattr(self.meta.typedefs[td], 'is_enum', False)):
            return [(0, origin, offset, width)]
        result = []
        chain = getattr(self.il, 'instance_field_chain', lambda _: {})(td) or {}
        for off, (name, ti) in chain.items():
            ft = self.il.types[ti]
            size = self.il._sf_field_size(ft, 0)
            lo = off - 0x10
            if size is None or lo < 0:
                continue
            begin, end = max(offset, lo), min(offset + width, lo + size)
            if begin < end:
                field = Expr(origin.text + '.' + name, ft, self._ty_kind(ft))
                for sub, val, voff, count in self._scalar_parts(
                        field, begin - lo, end - begin, depth + 1):
                    result.append((begin - offset + sub, val, voff, count))
        return result or [(0, origin, offset, width)]

    def _stack_store(self, start, width, value):
        # Memory facts live with register facts, so CFG merges cannot reuse
        # another path's packed bytes. Overlapping stores retain only the
        # unaffected ranges of the previous value.
        for key, old in list(self.regs.items()):
            if not key.startswith('!mem:'):
                continue
            _, lo, n = key.split(':'); lo, n = int(lo), int(n)
            hi = lo + n
            if lo >= start + width or hi <= start:
                continue
            del self.regs[key]
            if lo != start:
                slot = getattr(self, 'stack_map', {}).get(lo)
                if slot:
                    # The original scalar and address caches cannot outlive
                    # a partial overwrite, even though some bytes survive.
                    getattr(self, 'stack_values', {}).pop(slot, None)
                    getattr(self, 'addr_of', {}).pop(slot, None)
                    getattr(self, '_ctor_slots', set()).discard(slot)
            part = getattr(old, '_slice', None)
            if part is None:
                continue
            origin, offset, _ = part
            if lo < start:
                self.regs[f'!mem:{lo}:{start-lo}'] = self._fragment(origin, offset, start-lo)
            if hi > start + width:
                cut = start + width - lo
                self.regs[f'!mem:{start+width}:{hi-start-width}'] = self._fragment(origin, offset+cut, hi-start-width)
        if value is not None:
            # A typed local holds a complete snapshot. Retain the whole tile
            # so nested by-value arguments can reuse it without re-reading fields.
            if (value.ty and value.kind in ('obj', 'local') and
                    value.text == getattr(self, 'stack_map', {}).get(start) and
                    not value._slice and not getattr(value, '_parts', None) and
                    self.il._type_enum(value.ty) == 0x11 and not value.ty[1] & (1 << 29) and
                    self.il._sf_field_size(value.ty, 0) == width):
                self.regs[f'!mem:{start}:{width}'] = self._fragment(value, 0, width)
                return
            part = getattr(value, '_slice', None)
            if part is None:
                part = (value, 0, width)
            take = part[2] if part[2] < width else width
            if take > 0:
                for delta, origin, offset, count in self._scalar_parts(value, 0, take):
                    self.regs[f'!mem:{start+delta}:{count}'] = self._fragment(origin, offset, count)

    def _stack_piece(self, start, width, expected=None, allow_gaps=False):
        # Clip both ends. A partial overwrite can leave the requested low
        # bytes in the *middle* of a surviving tile.
        tiles = []
        end = start + width
        for key, value in self.regs.items():
            if not key.startswith('!mem:'):
                continue
            _, lo, n = key.split(':')
            lo, n = int(lo), int(n)
            part = getattr(value, '_slice', None)
            if not part or n <= 0 or lo >= end or lo + n <= start:
                continue
            origin, offset, _ = part
            if lo <= start and end <= lo+n:
                if expected is not None:
                    return self._piece_value(origin, offset + start - lo, width, expected)
                return self._fragment(origin, offset + start - lo, width)
            first = max(start, lo)
            tiles.append((first-start, origin, offset + first-lo, min(end, lo+n) - first))
        if not tiles:
            return None
        tiles.sort(key=lambda t: t[0])
        if not allow_gaps:
            cursor = 0
            for j, (lo, _, _, count) in enumerate(tiles):
                if lo != cursor:
                    del tiles[j:]
                    break
                cursor += count
            if not tiles:
                return None
        result = Expr('', None, 'bits')
        result._parts = tiles
        return result

    @staticmethod
    def _constant_piece(value, width):
        """Exact low-to-high byte coverage of a literal spill or its fragments."""
        if not value or value._unk or width not in (1, 2, 4, 8):
            return None
        if value._slice:
            origin, off, count = value._slice
            if not off and getattr(origin, '_bytes', None) is None:
                return None
            parts = [(0, origin, off, count)]
        else:
            parts = getattr(value, '_parts', None) or ()
        bits = cursor = 0
        for lo, origin, off, n in parts:
            if lo != cursor or n <= 0 or lo+n > width or off < 0 or origin._unk:
                return None
            data = getattr(origin, '_bytes', None)
            if data is not None and off+n <= len(data):
                part = int.from_bytes(data[off:off+n], 'little')
            elif origin.kind == 'int' and off+n <= 8 and (v := _int_lit(origin.text)) is not None:
                part = (v >> (off*8)) & ((1 << (n*8)) - 1)
            else:
                return None
            bits |= part << (lo*8)
            cursor += n
        return bits if cursor == width else None

    def _register_layout(self, ty):
        """Win64 passes a complete 2/4/8-byte aggregate in a GPR. Require
        distinct scalar fields covering the word, without padding or aliases."""
        if (not ty or ty[1] & (1 << 29) or (ty[1] >> 16) & 255 != 0x11 or
                not 0 <= ty[0] < len(self.meta.typedefs)):
            return None
        td = self.meta.typedefs[ty[0]]
        if (not td.is_valuetype or getattr(td, 'is_enum', False) or getattr(td, 'field_count', 0) < 2 or
                td.generic_container != -1 or td.flags & 0x18 == 0x10):
            return None
        size = self.il._sf_field_size(ty, 0)
        if size not in (2, 4, 8):
            return None
        chain = self.il.instance_field_chain(td.index) or {}
        if len(chain) < 2 or len(chain) != len(self.il._inst_field_ks(td)):
            return None
        fields = {}
        pos = 0
        for off, (name, ti) in sorted(chain.items()):
            if off != 16 + pos or not 0 <= ti < len(self.il.types) or not name.isidentifier():
                return None
            ft = self.il.types[ti]
            if (not ft or ft[1] & (1 << 29) or self.il._type_enum(ft) not in range(4, 12) or
                    (ft[1] & 7) != 6 and getattr(getattr(self, '_current_td', None), 'index', None) != td.index):
                return None
            width = self.il._sf_field_size(ft, 0)
            if not width:
                return None
            fields[pos, width] = name, ft
            pos += width
        return fields if pos == size else None

    def _register_field(self, value, width, offset=0):
        if not value or value._unk or value.kind not in ('obj', 'local') or not value.ty:
            return None
        row = (self._register_layout(value.ty) or {}).get((offset, width))
        if row:
            return Expr(_recv_fold(value.text) + '.' + row[0], row[1], 'int')
        return None

    def _implicit_default(self, td):
        # Object initializers invoke a parameterless constructor when present.
        return not getattr(td, 'method_count', 0) or not any(
            self.meta.methods[i].name == '.ctor' and self.meta.methods[i].param_count == 0
            for i in self.meta.type_methods(td))

    def _assembled_value(self, value, ty):
        """Recover independent scalar spills only at an exact by-value consumer."""
        if not value or value._unk or not getattr(value, '_parts', None):
            return None
        fields = self._register_layout(ty)
        if not fields or any(ft[1] & FA_INITONLY for _, ft in fields.values()):
            return None
        if not self._implicit_default(self.meta.typedefs[ty[0]]):
            return None
        values = []
        for (off, width), (name, ft) in fields.items():
            part = self._piece_value(value, off, width, ft)
            if not part or part._unk or part.kind != 'int' or part.text in ('?', 'unknown', '_', ''):
                return None
            values.append('%s = %s' % (name, part.text))
        return 'new %s { %s }' % (self.il.type_name(ty), ', '.join(values))

    def _field_copy_ctor(self, td, size, fields):
        """Use an accessible constructor only if its entire body copies the
        reference arguments directly to those same fields, in order.
        """
        n = len(fields)
        if (n not in (2, 3) or size != 8*n or not getattr(td, 'method_count', 0) or
                td.has_cctor or td.declaring != -1 or not all(self._is_ref_elem(ft) for _, ft, _ in fields)):
            return False
        ctors = [self.meta.methods[i] for i in self.meta.type_methods(td)
                 if self.meta.methods[i].name == '.ctor' and self.meta.methods[i].param_count == n]
        if len(ctors) != 1:
            return False
        ctor = ctors[0]
        caller = getattr(self, '_current_method', None)
        internal = caller and ctor.image >= 0 and ctor.image == caller.image
        key = self.il._closed_type_key
        if (ctor.declaring != td.index or ctor.is_static or ctor.generic_container != -1 or not ctor.addr or
                not (ctor.flags & 7 == 6 or internal and ctor.flags & 7 == 3) or
                (not internal and td.flags & 7 != 1) or key(self.il.types[ctor.return_type]) != (1, 0) or
                ('method', ctor.index) not in self.il.addr_candidates.get(ctor.addr, ())):
            return False
        params = self.meta.method_params(ctor)
        if len(params) != n or any(not key(ft) or key(self.il.types[p.type]) != key(ft)
                                   for p, (_, ft, _) in zip(params, fields)):
            return False
        # Win64: [rcx] = rdx; [rcx+8] = r8; optionally [rcx+16] = r9; ret.
        stores = bytes.fromhex('488911 4c894108 4c894910')[:4*n-1] + b'\xc3'
        return self.bin.is_exec_va(ctor.addr) and self.bin.read(ctor.addr, len(stores)) == stores

    def _stack_struct(self, address, ty):
        if not self._byval_struct(ty):
            return None
        size = self.il._sf_field_size(ty, 0)
        if not size:
            return None
        whole = self._stack_piece(address, size, ty)
        if whole is not None and whole.text:
            return None if whole._unk else whole.text
        index = self._td_of(ty)
        if index is None or self.il._type_enum(ty) != 0x11:
            return None
        td = self.meta.typedefs[index]
        if (not td.is_valuetype or getattr(td, 'is_enum', False) or getattr(td, 'flags', 0) & 0x18 == 0x10 or
                getattr(td, 'generic_container', -1) != -1 or not self._implicit_default(td)):
            return None
        chain = self.il.instance_field_chain(index) or {}
        if not chain or hasattr(td, 'field_count') and len(chain) != len(self.il._inst_field_ks(td)):
            return None
        fields = []
        writable = True
        end = 16
        for off, (name, ti) in sorted(chain.items()):
            ft = self.il.types[ti] if 0 <= ti < len(self.il.types) else None
            if off < end or not name.isidentifier() or not ft or ft[1] & (1 << 29):
                return None
            if (ft[1] & FA_INITONLY or
                    ft[1] & 7 not in (0, 6) and getattr(self, '_current_td', None) is not td):
                writable = False
            width = self.il._sf_field_size(ft, 0)
            if not width or off + width > 16 + size:
                return None
            end = off + width
            value = self._stack_piece(address + off - 16, width, ft)
            if value is not None and not value.text and getattr(value, '_parts', None):
                value = self._piece_value(value, 0, width, ft)
            if not value or value._unk or value.text in ('', '?', 'unknown', '_'):
                return None
            fields.append((name, ft, value.text))
        # Every field copied verbatim from one unmutated value of the exact same
        # struct type is a copy of that value; no constructor or private access.
        if all(text.endswith('.' + name) for name, _, text in fields):
            owners = {text[:-len(name) - 1] for name, _, text in fields}
            if len(owners) == 1:
                owner = next(iter(owners))
                if owner.isidentifier() and owner not in getattr(self, '_ref_params', ()):
                    owner_ty = self.slot_types.get(owner) or getattr(self, '_var_types', {}).get(owner)
                    if owner_ty is None and getattr(self, '_current_method', None) is not None:
                        for param in source_params(self.meta, self._current_method):
                            if safe_ident(param.name) == owner and 0 <= param.type < len(self.il.types):
                                owner_ty = self.il.types[param.type]
                                break
                    if (owner_ty and not owner_ty[1] & (1 << 29) and
                            self.il._closed_type_key(owner_ty) == self.il._closed_type_key(ty)):
                        return owner
        if writable:
            members = ', '.join(name + ' = ' + text for name, _, text in fields)
            return 'new ' + self.il.type_name(ty) + ' { ' + members + ' }'
        if self._field_copy_ctor(td, size, fields):
            args = ', '.join(text for _, _, text in fields)
            return 'new %s(%s)' % (self.il.type_name(ty), args)
        return None

    def _array_span_arg(self, callee, pointer, ty):
        """A span over a full array points at its payload and carries its
        length. Preserve the native null fault before evaluating the call.
        """
        from il2cpp.metadata import source_params
        from il2cpp.names import safe_ident
        from il2cpp.stack_local_frame import _slot_move
        block = getattr(getattr(self, 'out', None), 'block', None)
        start = pointer._stack_offset
        if (not block or block.term != ('ret',) or self.dry or self._dynamic_rsp or
                start is None or start < self.rsp_delta + 32 or start + 16 > 0 or
                self.stack_map.get(start) != pointer.text[1:] or getattr(self, '_ref_array_pads', None) or
                callee.generic_container != -1 or self.il.addr_candidates.get(callee.addr) != [('method', callee.index)]):
            return None
        elem = self.il.span_element(ty)
        if not elem or not 3 <= self.il._type_enum(elem) <= 13:
            return None
        span = self.meta.typedefs[self.il.td_of_ty(ty)]
        first = self.meta.generic_containers[span.generic_container][3]
        for mi in self.meta.type_methods(span):
            ctor = self.meta.methods[mi]
            if (ctor.name != '.ctor' or ctor.is_static or ctor.param_count != 1 or
                    ctor.flags & 7 != 6 or ctor.generic_container != -1 or
                    self.il._closed_type_key(self.il.types[ctor.return_type]) != (1, 0)):
                continue
            arg = self.il.types[self.meta.method_params(ctor)[0].type]
            item = self.il.type_from_ptr(arg[0]) if self.il._type_enum(arg) == 29 else None
            if (item and item[0] == first and self.il._type_enum(item) == 19 and
                    not (item[1] | arg[1]) & (1 << 29)):
                break
        else:
            return None
        data, length = self._stack_piece(start, 8), self._stack_piece(start+8, 4)
        key = self.il._closed_type_key
        if (not data or data._unk or data.kind != 'ptr' or key(data.ty) != key(elem) or
                not length or length._unk or not length._slice or length._slice[1:] != (0, 4) or
                key(length.ty) != (8, 0)):
            return None
        match = re.fullmatch(r'\((\w+) \+ 0x20\)', data.text)
        if not match or not any(safe_ident(p.name) == match[1] and
                key(self.il.types[p.type]) == (29, key(elem), 0)
                for p in source_params(self.meta, self._current_method)):
            return None
        source, home = match[1], pointer.text[1:]
        slot = self.stack_map.get(start+8)
        if not slot:
            return None
        stores = [f'{home} = {source} + 0x20;', f'{slot} = {source}.Length;', f'{home} = {home};']
        if length.text != slot:
            # A sampled length must be the exact temporary written into
            # this span, immediately before its terminal by-value call.
            if not re.fullmatch(r't\d+', length.text):
                return None
            stores[1:2] = [f'var {length.text} = {acc_get(source + ".Length")};', f'{slot} = {length.text};']
        tail = block.stmts[-len(stores):]
        if tail != stores and length.text != slot:
            stores[1] = f'var {length.text} = {source}.Length;'
        if tail != stores:
            return None
        # Only the by-value argument consumes this private copy. An epilogue
        # reload of either half would still need the original statements.
        seq = block.insns
        site = next((i for i, ins in enumerate(seq) if ins.ip == self._cur_ip), None)
        if site is None or not seq[site].is_call_near or seq[site].near_branch_target != callee.addr:
            return None
        depth = self.rsp_delta
        for ins in seq[site+1:-1]:
            if ins.mnemonic == Mnemonic.ADD and ins.op0_register == IReg.RSP and ins.op1_kind in IMM_OPS:
                depth += sdisp(ins.immediate(1))
            elif ins.mnemonic == Mnemonic.POP and ins.op0_kind == OpKind.REGISTER and depth >= start + 16:
                depth += 8
            else:
                saved = _slot_move(ins, load=True)
                if not saved or depth + saved[1] < start + 16:
                    return None
        if depth or seq[-1].mnemonic != Mnemonic.RET:
            return None
        del block.stmts[-len(stores):]
        return f'new {self.il.type_name(ty)}({source} ?? throw new System.NullReferenceException())'

    def _copied_struct_arg(self, text, ty):
        if not text.startswith('&') or not self._byval_struct(ty):
            return None
        addresses = [key for key, name in self.stack_map.items() if name == text[1:]]
        return self._stack_struct(addresses[0], ty) if len(addresses) == 1 else None

    def _value_root(self, base, disp):
        """Resolve the containing unboxed struct and offset, including class fields."""
        if (not base or base._unk or not base.ty or disp < 0 or
                base.kind not in ('obj', 'local', 'byref', 'ptr') or self.il._type_enum(base.ty) not in (17, 18)):
            return None
        ty, text = base.ty, base.text
        if base.kind == 'byref' and ty[1] & (1 << 29):
            ty, text = (ty[0], ty[1] & ~(1 << 29)), text.removeprefix('&')
        elif base.kind == 'ptr':
            if text == '&__ret' and self.slot_types.get('__ret') == ty:
                text = '__ret'
            elif (self.il._type_enum(ty) == 17 and re.fullmatch(r'&this\.\w+', text) and
                  any(name == text[6:] and 0 <= ti < len(self.il.types) and self.il.types[ti] == ty
                      for name, ti in (self.il.instance_field_chain(self._current_td.index) or {}).values())):
                text = text[1:]
            else:
                return None
        if (not text.isidentifier() and base.kind != 'ptr' or ty[1] & (1 << 29) or
                not 0 <= ty[0] < len(self.meta.typedefs)):
            return None
        td = self.meta.typedefs[ty[0]]
        if not hasattr(td, 'field_count') or td.generic_container != -1 or td.flags & 0x18 == 0x10:
            return None
        if self.il._type_enum(ty) == 18:
            if td.is_valuetype:
                current = getattr(self, '_current_method', None)
                if not current or current.is_static or current.declaring != td.index or text != 'this':
                    return None
                ty = td.index, 17 << 16
            else:
                fields = self.il.instance_field_chain(td.index)
                if not fields or disp < 16:
                    return None
                pos = disp if disp in fields else max((p for p in fields if p < disp), default=None)
                if pos is None:
                    return None
                name, ti = fields[pos]
                ty = self.il.types[ti] if 0 <= ti < len(self.il.types) else None
                if (not ty or ty[1] & (1 << 29) or self.il._type_enum(ty) != 17 or
                        not 0 <= ty[0] < len(self.meta.typedefs)):
                    return None
                receiver = self._field_receiver(text, td.index, pos)
                if not receiver:
                    return None
                text, td, disp = receiver + '.' + name, self.meta.typedefs[ty[0]], disp - pos
        if (not td.is_valuetype or td.is_enum or td.field_count < 2 or td.generic_container != -1 or
                td.flags & 0x18 == 0x10):
            return None
        size = self.il._sf_field_size(ty, 0)
        if not size or size <= 8 or disp >= size:
            return None
        return Expr(text, ty, 'obj'), disp, size

    def _value_region(self, base, disp, width):
        """Require a whole value, a complete field or consecutive 32-bit fields."""
        root = self._value_root(base, disp) if width in (4, 8, 16) else None
        if not root or root[1] + width > root[2]:
            return None
        origin, disp, _ = root
        piece = self._fragment(origin, disp, width)
        if piece.kind != 'bits':
            return piece
        if width < 8:
            return None
        parts = self._scalar_parts(origin, disp, width)
        if len(parts) * 4 != width or any(
                start != k*4 or offset or n != 4 or not v.ty or v.ty[1] & ((1 << 29) | FA_INITONLY) or
                self.il._type_enum(v.ty) not in (8, 9, 12) or self.il._sf_field_size(v.ty, 0) != 4
                for k, (start, v, offset, n) in enumerate(parts)):
            return piece if width == 16 else None
        piece = Expr('*(%s + %#x)' % (origin.text, disp), None, 'bits')
        piece._parts = parts
        piece._slice = (origin, disp, width)
        return piece

    @staticmethod
    def _zero_bits(value, width):
        if not value or value._unk:
            return False
        if value.kind == 'bits' and value._slice and value._slice[1:] == (0, width):
            value = value._slice[0]
        raw = getattr(value, '_bytes', None)
        if raw is not None:
            return raw[:width] == bytes(width)
        return (width <= 8 and value.kind == 'int' and value.text in ('0', '0L') and
                not value._unk and not getattr(value, '_parts', None))

    def _copy_root(self, ins):
        """The struct and byte offset underneath a SIMD load or store."""
        base = dict.get(self.regs, reg_name(ins.memory_base))
        if ins.memory_index:
            if (not base or base._unk or base.kind != 'arr' or not base.text.isidentifier() or
                    not base.ty or self.il._type_enum(base.ty) != 0x1d or
                    not RegisterExt.is_gpr64(ins.memory_index)):
                return None
            elem = self._elem_type(base.ty)
            if not elem or self.il._type_enum(elem) != 17:
                return None
            stride = self.il._sf_field_size(elem, 0)
            if not stride or stride <= 16:
                return None
            index = dict.get(self.regs, reg_name(ins.memory_index))
            index, scale, disp = self._array_index(index, ins.memory_index_scale, sdisp(ins.memory_displacement))
            inner = (disp - 32) % stride
            item = self._arr_elem_expr(base, index, scale, disp - inner, None)
            return (item, inner, stride) if item else None
        home = self._stack_address(ins)
        if home is None:
            return self._value_root(base, sdisp(ins.memory_displacement))
        value = self._stack_piece(home, MemorySizeExt.size(ins.memory_size))
        if value and not value._unk and value._slice:
            return self._value_root(*value._slice[:2])
        return None

    def _copy_window(self, block, pos, excluded, source, size, destination):
        """Check every byte and register before replacing any instruction.
        Loads still execute: other consumers can use the same XMM value.
        """
        seq = block.insns
        first = seq[pos]
        base, idx, scale = first.memory_base, first.memory_index, first.memory_index_scale
        start = sdisp(first.memory_displacement)
        stores, loads, changed = [], {}, {}
        frame_written = False
        home = self._stack_address(first)
        covered, full = 0, (1 << size) - 1
        for j in range(pos, min(len(seq), pos + 80)):
            i = seq[j]
            if (i.ip in self.skip_ips or i.ip == block.switch_snap_ip or i.has_segment_prefix or
                    i.has_lock_prefix or j > pos and seq[j-1].next_ip != i.ip):
                return None
            # Leave independent address calculations, saves and restores to
            # the ordinary lifter. Never look through a redefined register.
            r = RegisterExt.full_register(i.op0_register)
            if (RegisterExt.is_gpr(r) and r not in (IReg.RSP, base, idx) and
                    (i.mnemonic == Mnemonic.LEA or
                     i.mnemonic == Mnemonic.MOV and (i.op1_kind == OpKind.REGISTER or i.op1_kind in IMM_OPS) or
                     i.mnemonic == Mnemonic.XOR and i.op0_register == i.op1_register)):
                changed[r] = (self._stack_address(i) if i.mnemonic == Mnemonic.LEA and
                              RegisterExt.is_gpr64(i.op0_register) and i.memory_base not in changed else None)
                continue
            if not RegisterExt.is_gpr64(i.memory_base):
                return None
            n = MemorySizeExt.size(i.memory_size)
            off = sdisp(i.memory_displacement)
            stale = i.memory_base in changed or i.memory_index in changed
            address = changed.get(i.memory_base)
            frame = self._stack_address(i) if not stale else (
                address + off if address is not None and not i.memory_index else None)
            disjoint = frame is not None and (home is None or frame + n <= home or frame >= home + size)
            if i.mnemonic == Mnemonic.MOV and i.op1_kind == OpKind.MEMORY and disjoint:
                if r in (IReg.RSP, base, idx) or not RegisterExt.is_gpr64(i.op0_register):
                    return None
                changed[r] = None
                continue
            if i.mnemonic not in _COPY_MOVES and not (not source and i.mnemonic == Mnemonic.MOV):
                return None
            if i.op1_kind == OpKind.MEMORY and RegisterExt.is_xmm(i.op0_register):
                # A load from the destination might need its old upper bytes.
                # Only the source, disjoint frame loads and private inputs are safe.
                root = None if stale else self._copy_root(i)
                if not disjoint:
                    if frame is not None or not root or i.memory_base == base:
                        return None
                    value = root[0]
                    if not (source and value.text == source[0].text and value.ty == source[0].ty or
                            value.text in self._param_names and (home is not None or
                                value.text not in self._ref_params and value.text != destination)):
                        return None
                if source:
                    loads[i.op0_register] = (*root[:2], n) if root else None
                else:
                    loads[i.op0_register] = self._stack_piece(frame, n) if disjoint and not frame_written else None
                continue
            if i.op0_kind != OpKind.MEMORY or not n:
                return None
            if not source and disjoint and home is None:
                frame_written = True
                continue
            if i.memory_base != base or i.memory_index != idx or i.memory_index_scale != scale:
                return None
            lo = off - start
            if not source and (lo >= size or lo + n <= 0):
                continue
            if i.ip in excluded or lo < 0 or lo + n > size:
                return None
            r = i.op1_register
            value = dict.get(self.regs, reg_name(r))
            if source:
                sl = loads.get(r, value._slice if value and not value._unk else None)
                root, at, _ = source
                if (not sl or sl[1:] != (at + lo, n) or sl[0].text != root.text or sl[0].ty != root.ty or
                        sl[0]._unk or not RegisterExt.is_xmm(r)):
                    return None
            elif not (i.op1_kind in IMM_OPS and i.immediate(1) == 0 or
                      i.op1_kind == OpKind.REGISTER and RegisterExt.full_register(r) not in changed and
                      self._zero_bits(loads.get(r, value), n)):
                return None
            mask = ((1 << n) - 1) << lo
            if covered & mask:
                return None
            stores.append(i.ip)
            covered |= mask
            if covered == full:
                return stores
        return None

    def _copy_group(self, block, pos, excluded):
        """A complete native transfer may span fields, padding and many XMM registers."""
        first = block.insns[pos]
        if (first.has_segment_prefix or not RegisterExt.is_gpr64(first.memory_base) or
                pos + 1 >= len(block.insns)):
            return False
        src = dict.get(self.regs, reg_name(first.op1_register))
        if not src or src._unk:
            return False
        clear = self._zero_bits(src, 16)
        source = None if clear else src._slice
        if not clear:
            if not source or source[2] != 16 or source[0].kind not in ('obj', 'local'):
                return False
            ty = source[0].ty
            if (not ty or self.il._type_enum(ty) != 17 or ty[1] & (1 << 29) or
                    not 0 <= ty[0] < len(self.meta.typedefs)):
                return False
            td = self.meta.typedefs[ty[0]]
            if not td.is_valuetype or td.generic_container != -1 or td.flags & 0x18 == 0x10:
                return False
        home = self._stack_address(first)
        if home is not None and source:
            origin, off, _ = source
            size = self.il._sf_field_size(origin.ty, 0)
            if (off or not size or self._dynamic_rsp or home < self.rsp_delta or home + size > 0 or
                    any(home < key < home + size for key in self.stack_map)):
                return False
            prior = self.slot_types.get(self.stack_map.get(home))
            if prior and self.il._closed_type_key(prior) != self.il._closed_type_key(origin.ty):
                return False
        else:
            dst = self._copy_root(first)
            if not dst:
                return False
            target, disp, size = dst
            if clear:
                if disp:
                    return False
            else:
                root, off, _ = source
                n = self.il._sf_field_size(root.ty, 0)
                if not n:
                    return False
                size = min(size, n)
                if off + size > n or disp + size > dst[2]:
                    return False
                origin = self._piece_value(root, off, size, None)
                if not origin or not origin.ty or self.il._type_enum(origin.ty) != 17:
                    return False
                target = self._piece_value(target, disp, size, origin.ty)
                if not target or target._unk or target.ty[1] & FA_INITONLY:
                    return False
        if not 16 < size <= 512:
            return False
        stores = self._copy_window(block, pos, excluded, source, size, None if home is not None else dst[0].text)
        if not stores:
            return False
        if home is not None and source:
            target = Expr(self.slot_var(home - self.rsp_delta), origin.ty, 'obj')
            self.slot_types[target.text] = self._type_hints[target.text] = target.ty
        self._kill_stale(target.text)
        rhs = 'default'
        if source:
            # An aliasing write can have saved the original register value.
            current = dict.get(self.regs, reg_name(first.op1_register))
            if current is not src and current._slice:
                origin = self._piece_value(current._slice[0], source[1], size, origin.ty)
            rhs = origin.text
        self.emit(first.ip, f'{target.text} = {rhs};', None)
        if home is not None:
            self.addr_of.pop(target.text, None)
            self._stack_store(home, size, target)
            self.stack_values[target.text] = target
        excluded.update(stores)
        return True

    def _filled_argument(self, seq, home, size):
        """Match an exact Win64 out parameter or a private struct constructor
        immediately after a complete memset. The constructor may borrow one
        disjoint local. Neither call may otherwise observe the fill result.
        """
        if len(seq) < 3 or seq[0].mnemonic != Mnemonic.XOR or seq[0].op0_register != seq[0].op1_register:
            return None
        ctor = seq[0].op0_register == IReg.R8D
        if (not ctor and seq[0].op0_register != IReg.EDX) or len(seq) < 3 + ctor:
            return None
        seq = seq[:3 + ctor]
        dest, call = seq[-2:]
        if (any(i.ip in self.skip_ips or i.has_segment_prefix or i.has_lock_prefix or i.memory_index for i in seq)
                or any(a.next_ip != b.ip for a,b in zip(seq,seq[1:])) or not call.is_call_near
                or dest.mnemonic != Mnemonic.LEA or dest.op0_register != IReg.RCX
                or dest.memory_base not in (IReg.RSP, IReg.RBP) or self._stack_address(dest) != home):
            return None
        target = call.near_branch_target
        rows = self.il.addr_candidates.get(target)
        if not rows or len(rows) != 1 or rows[0][0] != 'method' or not 0 <= rows[0][1] < len(self.meta.methods):
            return None
        method = self.meta.methods[rows[0][1]]
        if (method.addr != target or method.param_count != 1 or method.is_static == ctor or
                method.generic_container != -1 or not 0 <= method.return_type < len(self.il.types)):
            return None
        rt = self.il.types[method.return_type]
        params = self.meta.method_params(method)
        if (not self.il._return_abi_is_known(rt) or self.il.returns_sret(rt) or
                len(params) != 1 or not 0 <= params[0].type < len(self.il.types)):
            return None
        param = self.il.types[params[0].type]
        if not param or not param[1] & (1 << 29):
            return None
        pointee = param[0], param[1] & ~(1 << 29)
        ty = (method.declaring, 17 << 16) if ctor else pointee
        if self.il._type_enum(ty) != 17 or not 0 <= ty[0] < len(self.meta.typedefs):
            return None
        td = self.meta.typedefs[ty[0]]
        if (not td.is_valuetype or td.is_enum or td.generic_container != -1 or
                self.il._sf_field_size(ty, 0) != size):
            return None
        if not ctor:
            return ty if parameter_modifier(param) == 'out ' else None
        arg = seq[1]
        if (method.name != '.ctor' or self.il._closed_type_key(rt) != (1, 0) or
                arg.mnemonic != Mnemonic.LEA or arg.op0_register != IReg.RDX or
                arg.memory_base not in (IReg.RSP, IReg.RBP) or parameter_modifier(param) != 'ref '):
            return None
        src = self._stack_address(arg)
        n = self.il._sf_field_size(pointee, 0)
        if (src is None or not n or n < 0 or src < self.rsp_delta + 32 or src+n > 0 or
                src < home+size and home < src+n):
            return None
        self._cleared_ctor = call.ip, method.index, home, src
        return ty

    def _fill_type(self, call, home, size):
        """A fresh cleared home needs an immediate typed use or complete copy out."""
        block = getattr(self.out, 'block', None)
        if not block or self._dynamic_rsp or home < self.rsp_delta + 32 or home + size > 0:
            return None
        seq = block.insns
        start = next((k for k, i in enumerate(seq) if i.ip == call.next_ip), None)
        if start is None or any(home < off < home + size for off in self.stack_map):
            return None
        address = seq[start]
        if address.mnemonic == Mnemonic.XOR:
            return self._filled_argument(seq[start:start+4], home, size)
        if size % 16:
            return None
        src = address.op0_register
        if (address.mnemonic != Mnemonic.LEA or address.memory_base not in (IReg.RSP, IReg.RBP) or
                src != IReg.RAX or address.has_segment_prefix or address.ip in self.skip_ips or
                self._stack_address(address) != home):
            return None
        saved = (IReg.RBX, IReg.RDI, IReg.RSI, IReg.R12, IReg.R13, IReg.R14, IReg.R15)
        dst = root = None
        lanes, written = {}, set()
        for j in range(start + 1, min(len(seq), start + 3 + size // 8)):
            i = seq[j]
            if (seq[j-1].next_ip != i.ip or i.ip in self.skip_ips or i.memory_index or
                    i.has_segment_prefix or i.has_lock_prefix or i.ip == block.switch_snap_ip):
                return None
            off = sdisp(i.memory_displacement)
            if (dst is None and i.mnemonic == Mnemonic.LEA and i.memory_base in saved and
                    i.op0_register == IReg.RCX):
                dst = i.op0_register
                root = self._value_root(dict.get(self.regs, reg_name(i.memory_base)), off)
                continue
            if i.mnemonic not in _VECTOR_MOVES or off < 0 or off % 16 or off >= size:
                return None
            if i.op1_kind == OpKind.MEMORY and i.memory_base == src and i.op0_register not in lanes:
                lanes[i.op0_register] = off
                continue
            if dst is None and i.memory_base in saved:
                dst = i.memory_base
                root = self._value_root(dict.get(self.regs, reg_name(dst)), 0)
            if (not root or root[1:] != (0, size) or i.op0_kind != OpKind.MEMORY or
                    i.memory_base != dst or lanes.pop(i.op1_register, None) != off or off in written):
                return None
            written.add(off)
            if not lanes and len(written) * 16 == size:
                return root[0].ty
        return None

    def _clear_struct(self, ins, target, asm):
        pointer, fill, count = (dict.get(self.regs, r) for r in ('RCX', 'RDX', 'R8'))
        if (not pointer or pointer._unk or pointer.kind not in ('ptr', 'byref') or
                not self._zero_bits(fill, 1) or not count or count._unk or count.kind != 'int'):
            return False
        size = _int_lit(count.text)
        if not size or not 8 < size <= 512:
            return False
        cache = self.__dict__.setdefault('_fill_cache', {})
        if target not in cache:
            from il2cpp.runtime.helpers import byte_fill
            cache[target] = byte_fill(self, target)
        if not cache[target]:
            return False
        home = pointer._stack_offset
        if home is not None:
            name = self.stack_map.get(home)
            if not name or pointer.text != '&' + name:
                return False
            self._cleared_ctor = None
            ty = self._fill_type(ins, home, size)
            if not ty or self.il._closed_type_key(self.slot_types.get(name, ty)) != self.il._closed_type_key(ty):
                return False
            self.slot_types[name] = self._type_hints[name] = ty
            value = Expr(name, ty, 'obj')
            if self._cleared_ctor and self._cleared_ctor[2] == home:
                value._bytes = bytes(size)
        else:
            root = self._value_root(pointer, 0)
            if not root or root[1:] != (0, size):
                return False
            value = root[0]
        self._clobber_call()
        self._kill_stale(value.text)
        self.emit(ins.ip, value.text + ' = default;', asm)
        if home is not None:
            self.addr_of.pop(value.text, None)
            self._stack_store(home, size, value)
            self.stack_values[value.text] = value
        self.regs['RAX'] = pointer
        return True

    def _aggregate_load(self, ins):
        width = MemorySizeExt.size(ins.memory_size)
        if width == 8 and getattr(self, '_xor_twin_loads', None) \
                and ins.ip in self._xor_twin_loads:
            # proved packed-xor twin lane: decline the container
            # fragment so the load falls through to the raw deref.
            return None
        address = self._stack_address(ins)
        if address is not None:
            frag = self._stack_piece(address, width, allow_gaps=width >= 16)
            if (frag and ins.mnemonic in (Mnemonic.MOV, Mnemonic.MOVSX, Mnemonic.MOVZX, Mnemonic.MOVSXD)
                    and (bits := self._constant_piece(frag, width)) is not None):
                from il2cpp.lifter.integer import signed_value
                frag.text = str(signed_value(bits, width) if width >= 4 else bits)
                frag.ty, frag.kind = (0, {1: 5, 2: 7, 4: 8, 8: 10}[width] << 16), 'int'
                return frag
            if frag is not None and not frag.text:
                slot = self.slot_var(address - self.rsp_delta)
                frag.text = slot
                sty = self.slot_types.get(slot)
                if sty is not None and frag.ty is None:
                    frag.ty = sty
            if frag is not None and frag.text:
                # side-effect-free slot lookup: slot_var CREATES a
                # stack_map entry, so it must not run eagerly here.
                # No entry -> decline, today's spelling.
                slot = getattr(self, 'stack_map', {}).get(address)
                if slot is not None and frag.text != slot:
                    # a whole-struct reload of a ctor-constructed home
                    # is the home itself, not a stale scalar or
                    # first-field slice: `mov eax,[rsp+48h]` moves all
                    # 4 bytes of FourCC (34279 `return s_48.m_Code`
                    # changed the return type), and a default-init tile
                    # survives under the ctor writes (18054 `return 0`
                    # dropped the constructed value). Gated on the
                    # _ctor_slots proof plus a proved struct size equal
                    # to the load width; anything else keeps today's
                    # spelling.
                    sty = self.slot_types.get(slot)
                    try:
                        size = self.il._sf_field_size(sty, 0) if isinstance(sty, tuple) else None
                    except Exception:
                        size = None
                    if size == width and size:
                        td = self._td_of(sty)
                        if td is not None and self.meta.typedefs[td].is_valuetype:
                            if slot in getattr(self, '_ctor_slots', set()):
                                return Expr(slot, sty, 'obj')
            return frag
        if ins.memory_base == IReg.RIP:
            return None
        if ins.memory_index:
            if width in (8, 16) and RegisterExt.is_gpr64(ins.memory_base) and not ins.has_segment_prefix:
                root = self._copy_root(ins)
                if root and root[1] + width <= root[2]:
                    return self._fragment(root[0], root[1], width)
            return None
        base = dict.get(self.regs, reg_name(ins.memory_base))
        if base is None:
            return None
        if base.kind in ('sfblob', 'klass', 'usage'):
            return None
        if getattr(base, '_byval_addr', False):
            base = Expr(base.text, base.ty, base.kind)
        offset = sdisp(ins.memory_displacement)
        region = self._value_region(base, offset, width)
        if region is not None:
            return region
        td = self._td_of(base.ty)
        if td is None:
            return None
        _te0 = (base.ty[1] >> 16) & 0xFF if isinstance(base.ty, tuple) else None
        if base.kind == 'byref':
            # Slice the struct itself, not the pointer in the argument register.
            if not base.ty[1] & (1 << 29) or not self.meta.typedefs[td].is_valuetype:
                return None
            base = Expr(base.text.removeprefix('&'), (base.ty[0], base.ty[1] & ~(1 << 29)), 'local')
        if self.meta.typedefs[td].is_valuetype and _te0 in (0x11, 0x15):
            frag = self._fragment(base, offset, width)
            if frag.text != base.text:
                return frag
            # A load that covers EXACTLY the whole value type is the value:
            # returning the fragment stops the fall-through to `_field_expr`,
            # which resolves the first field and renders a narrower access
            # than the instruction (audit F2). An `&x` base is an ADDRESS,
            # not a value; a single field covering the whole load keeps its
            # own precise spelling; and a typedef marked valuetype under a
            # CLASS tuple is a type-confusion, not a value load.
            try:
                size = self.il._sf_field_size(base.ty, 0)
            except Exception:
                size = None
            if size is not None and width == size and offset == 0 \
                    and not str(base.text).startswith('&'):
                fsize = None
                try:
                    td0 = self._td_of(base.ty)
                    chain0 = self.il.instance_field_chain(td0) if td0 is not None else None
                    first = (chain0 or {}).get(0x10)
                    if first is not None:
                        fsize = self.il._sf_field_size(self.il.types[first[1]], 0)
                except Exception:
                    fsize = None
                if fsize != width:
                    return frag
            return None
        # An instance method's `this` is seeded as CLASS even when its
        # declaring type is a struct. The pointer addresses unboxed data,
        # but instance_field_chain keys include the 0x10 object header.
        # Use the same coordinates as _field_expr for both the exact-field
        # check and the nested-container walk. Applying the raw displacement
        # here can select an unrelated reference inside the preceding struct.
        current = getattr(self, '_current_method', None)
        if (_te0 == 0x12 and base.kind == 'obj' and base.text == 'this' and not base._unk
                and current is not None and not current.is_static and td == current.declaring
                and self.meta.typedefs[td].is_valuetype):
            offset += 0x10
        chain = self.il.instance_field_chain(td) or {}
        if offset in chain:
            return None
        for off, (name, ti) in chain.items():
            ft = self.il.types[ti]
            ftd = self._td_of(ft)
            if ftd is None or not self.meta.typedefs[ftd].is_valuetype:
                continue
            size = self.il._sf_field_size(ft, 0)
            if size is not None and off <= offset and offset + width <= off + size:
                receiver = self._field_receiver(base.text, td, off)
                if receiver is None:
                    return None
                container = Expr(receiver + '.' + name, ft, 'obj')
                frag = self._fragment(container, offset - off, width)
                if frag.text != container.text or frag.ty is not None:
                    return frag
        return None
