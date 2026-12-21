import struct
from typing import Dict, List, Optional

from il2cpp.prelude import HAVE_ICED
from il2cpp.common import u16, u32, u64


class Section:
    def __init__(self, name, addr, size, offset, rawsize, chars):
        self.name, self.addr, self.size = name, addr, size
        self.offset, self.rawsize, self.chars = offset, rawsize, chars

    @property
    def is_exec(self): return bool(self.chars & 0x20000000)
    @property
    def is_data(self): return bool(self.chars & 0x40000000)
    @property
    def is_bss(self): return self.rawsize == 0 and self.size > 0


class Binary:
    """Base: byte access + VA mapping."""
    is64 = True

    def __init__(self, d: bytes):
        self.d = d
        self.sections: List[Section] = []
        self.exports: Dict[int, str] = {}
        self._export_aliases = {}
        self.image_base = 0

    def _span(self, va):
        for s in self.sections:
            delta = va - s.addr
            if 0 <= delta < s.rawsize and (not s.size or delta < s.size):
                return s.offset + delta, min(s.size or s.rawsize, s.rawsize) - delta
        return None, 0

    def va2off(self, va, width=1) -> Optional[int]:
        off, available = self._span(va)
        return off if 0 < width <= available else None

    def valid_va(self, va) -> bool:
        for s in self.sections:
            if s.addr <= va < s.addr + (s.size or s.rawsize):
                return True
        return False

    def sec_of(self, va) -> Optional[str]:
        for s in self.sections:
            if s.addr <= va < s.addr + (s.size or s.rawsize):
                return s.name
        return None

    def is_exec_va(self, va) -> bool:
        return any(s.is_exec and s.addr <= va < s.addr + min(s.size or s.rawsize, s.rawsize)
                   for s in self.sections)

    def read(self, va, n) -> Optional[bytes]:
        o, available = self._span(va)
        return self.d[o:o + min(n, available)] if o is not None and n >= 0 else None

    def qword(self, va) -> Optional[int]:
        o = self.va2off(va, 8)
        return u64(self.d, o) if o is not None else None

    def dword(self, va) -> Optional[int]:
        o = self.va2off(va, 4)
        return u32(self.d, o) if o is not None else None

    def cstr(self, va, maxlen=256) -> Optional[str]:
        o, available = self._span(va)
        if o is None: return None
        e = self.d.find(b'\x00', o, o + min(maxlen, available))
        if e < 0: return None
        try:
            return self.d[o:e].decode('utf-8')
        except UnicodeDecodeError:
            return None

    def _add_export(self, va, name):
        # Preserve one display spelling, but let all symbols identify their entry.
        if self.exports.setdefault(va, name) != name:
            self._export_aliases.setdefault(va, set()).add(name)

    def unique_export(self, name):
        aliases = getattr(self, '_export_aliases', {})
        hits = [va for va, text in self.exports.items() if text == name or name in aliases.get(va, ())]
        return hits[0] if len(hits) == 1 and self.is_exec_va(hits[0]) else None

    def read_qword_array(self, va, count) -> List[int]:
        if not count or va is None:
            return []
        o = self.va2off(va, count * 8)
        if o is None: return []
        return list(struct.unpack_from('<%dQ' % count, self.d, o))


class PE(Binary):
    def __init__(self, d: bytes):
        super().__init__(d)
        if len(d) < 64 or d[:2] != b'MZ':
            raise ValueError('truncated or invalid DOS header')
        pe = u32(d, 0x3c)
        if pe + 26 > len(d):
            raise ValueError('truncated PE header')
        if d[pe:pe + 4] != b'PE\x00\x00':
            raise ValueError('not a PE file')
        self.machine = u16(d, pe + 4)
        self.nsec = u16(d, pe + 6)
        optsz = u16(d, pe + 20)
        magic = u16(d, pe + 24)
        self.is64 = magic == 0x20b
        if not self.is64 or optsz < 112:
            raise ValueError('expected a 64-bit PE optional header')
        self.image_base = u64(d, pe + 48)
        sec_off = pe + 24 + optsz
        if sec_off + 40 * self.nsec > len(d):
            raise ValueError('truncated PE section table')
        for i in range(self.nsec):
            b = sec_off + i * 40
            name = d[b:b + 8].rstrip(b'\x00').decode('ascii', 'replace')
            vsz, va, rsz, ro = struct.unpack_from('<IIII', d, b + 8)
            chars = u32(d, b + 36)
            if rsz and ro + rsz > len(d):
                raise ValueError('truncated PE section: ' + name)
            self.sections.append(Section(name, self.image_base + va, vsz, ro, rsz, chars))
        self._parse_exports(pe + 24, optsz)

    def _parse_exports(self, opt_off, optsz):
        d, base = self.d, self.image_base
        if optsz < 120 or not u32(d, opt_off + 108):
            return
        rva, size = struct.unpack_from('<II', d, opt_off + 112)
        eo = self.va2off(base + rva, 40) if rva and size >= 40 else None
        if eo is None:
            return
        functions, names, addr, name_table, ordinals = struct.unpack_from('<5I', d, eo + 20)
        ao = self.va2off(base + addr, functions * 4)
        no = self.va2off(base + name_table, names * 4)
        oo = self.va2off(base + ordinals, names * 2)
        if ao is None or no is None or oo is None:
            return
        for i in range(names):
            ordinal = u16(d, oo + i * 2)
            if ordinal >= functions:
                continue
            target = u32(d, ao + ordinal * 4)
            # Entries in the export directory are forwarder strings, not code.
            if not target or rva <= target < rva + size or not self.valid_va(base + target):
                continue
            name = self.cstr(base + u32(d, no + i * 4))
            if name:
                self._add_export(base + target, name)


class ELF(Binary):
    def __init__(self, d: bytes):
        super().__init__(d)
        if d[:4] != b'\x7fELF':
            raise ValueError('not an ELF file')
        if len(d) < 64 or d[5] != 1:
            raise ValueError('expected a little-endian ELF64 header')
        self.is64 = d[4] == 2
        self.e_machine = struct.unpack_from('<H', d, 0x12)[0]
        if self.is64:
            e_phoff = u64(d, 0x20)
            phentsize = u16(d, 0x36)
            phnum = u16(d, 0x38)
            if phnum and (phentsize < 56 or e_phoff + phnum * phentsize > len(d)):
                raise ValueError('truncated ELF program header table')
            for i in range(phnum):
                b = e_phoff + i * phentsize
                p_type, p_flags = struct.unpack_from('<II', d, b)
                p_offset, p_vaddr, _, p_filesz, p_memsz = struct.unpack_from('<QQQQQ', d, b + 8)
                if p_type != 1:  # PT_LOAD
                    continue
                if p_filesz > p_memsz or p_offset + p_filesz > len(d):
                    raise ValueError('invalid ELF load segment')
                chars = 0
                if p_flags & 1: chars |= 0x20000000
                if p_flags & 2: chars |= 0x80000000
                if p_flags & 4: chars |= 0x40000000
                self.sections.append(Section('seg%d' % i, p_vaddr, p_memsz, p_offset, p_filesz, chars))
        else:
            raise ValueError('32-bit ELF not supported')

        # The optional section table supplies symbol names and RELA records.
        self._sh = []
        shoff = u64(d, 0x28)
        stride, count, self._shstrndx = struct.unpack_from('<HHH', d, 0x3a)
        if shoff and count:
            if stride < 64 or shoff + stride * count > len(d):
                raise ValueError('truncated ELF section header table')
            self._sh = [struct.unpack_from('<IIQQQQIIQQ', d, shoff + i * stride) for i in range(count)]

    def _string(self, table, index):
        if not 0 <= table < len(self._sh):
            return None
        header = self._sh[table]
        offset, size = header[4:6]
        if header[1] != 3 or index >= size or offset + size > len(self.d):
            return None
        start = offset + index
        end = self.d.find(b'\0', start, offset + size)
        return self.d[start:end].decode('utf-8', 'replace') if end >= 0 else None

    def _entries(self, header, fmt):
        offset, size = header[4:6]
        stride = struct.calcsize(fmt)
        if header[9] != stride or size % stride or offset + size > len(self.d):
            return ()
        return struct.iter_unpack(fmt, memoryview(self.d)[offset:offset + size])

    def load_symbols(self):
        for header in self._sh:
            if header[1] not in (11, 2):  # SHT_DYNSYM / SHT_SYMTAB
                continue
            for index, info, _, section, va, _ in self._entries(header, '<IBBHQQ'):
                if not 0 < section < len(self._sh) or info & 15 not in (2, 10) or not self.is_exec_va(va):
                    continue
                name = self._string(header[6], index)
                if name:
                    self._add_export(va, name)

    def apply_relocations(self):
        """Apply .rela.dyn relative relocations with zero load bias, in data only."""
        self.reloc_applied = 0
        relative = {183: 1027, 62: 8}.get(self.e_machine)
        if relative is None:
            return 0
        patched = None
        for header in self._sh:
            if header[1] != 4 or self._string(self._shstrndx, header[0]) != '.rela.dyn':
                continue
            for va, info, addend in self._entries(header, '<QQq'):
                if info != relative or self.is_exec_va(va):
                    continue
                off = self.va2off(va, 8)
                if off is None:
                    continue
                if patched is None:
                    patched = bytearray(self.d)
                struct.pack_into('<q', patched, off, addend)
                self.reloc_applied += 1
        if patched is not None:
            self.d = bytes(patched)
        return self.reloc_applied


def u8(d, o): return d[o]


def load_binary(path: str) -> Optional[Binary]:
    with open(path, 'rb') as source:
        d = source.read()
    if d[:2] == b'MZ':
        return PE(d)
    if d[:4] == b'\x7fELF':
        e = ELF(d)
        e.load_symbols()
        e.apply_relocations()
        return e
    return None


def body_backend_error(binary):
    """Only the Windows x64 calling convention has a symbolic lifter."""
    if isinstance(binary, ELF):
        if binary.e_machine == 183:
            return 'ARM64 disassembly is experimental; C# body lifting is unavailable'
        if binary.e_machine == 62:
            return 'ELF x64 (System V ABI) body lifting is unavailable'
        return 'unsupported ELF machine: %d' % binary.e_machine
    if isinstance(binary, PE) and getattr(binary, 'machine', 0x8664) != 0x8664:
        if binary.machine == 0xaa64:
            return 'ARM64 PE body lifting is unavailable'
        return 'unsupported PE machine: %#x' % binary.machine
    if not HAVE_ICED:
        return 'iced-x86 not installed (pip install iced-x86)'
    return None
