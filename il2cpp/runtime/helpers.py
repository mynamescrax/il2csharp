"""Win64 runtime helper identities derived from the binary's own C API."""
import hashlib
import re

from il2cpp.common import i32
from il2cpp.runtime.meta import meta_lit_repr
from il2cpp.x64 import direct_entry


def relative32(base, code, end):
    """Target of the rel32 or RIP displacement ending at end."""
    return base + end + i32(code, end - 4)


# Win64 libvcruntime memset: the small, AVX, non-temporal and SSE tables.
# Entries are function-relative, in order of the dispatched block count.
_FILL_TABLES = {
    0x37: (0x52, 0x4e, 0x5b, 0x49, 0x84, 0x74, 0x57, 0x45, 0xaa, 0x97, 0xa0, 0x89, 0x80, 0x70, 0x53, 0x41),
    0x18d: (0x1db, 0x1d4, 0x1cd, 0x1c6, 0x1bf, 0x1b5, 0x1ab, 0x1a1, 0x197),
    0x24d: (0x29b, 0x294, 0x28d, 0x286, 0x27f, 0x275, 0x26b, 0x261, 0x257),
    0x341: (0x383, 0x37c, 0x375, 0x36e, 0x367, 0x360, 0x359, 0x352, 0x34b),
}
_FILL_DATA = ((0xc8, 1, 4), (0xd6, 0, 8), (0xdf, 0, 8), (0xe7, 1, 1),
              (0x118, 0, 8), (0x2b3, 0, 8), (0x2bb, 1, 1))
_REP_FILL = bytes.fromhex('4c8bc9 57 8bc2 488bf9 498bc8 f3aa 498bc1 5f c3')


def byte_fill(lift, target):
    """Check the entire implementation, including every indirect destination.
    Only the known v143 layout is normalized. Different code stays a call.
    """
    entry = lift._native_entry(target)
    if not entry:
        return False
    b = lift.bin
    if b.read(entry, len(_REP_FILL)) == _REP_FILL:
        return True
    if (lift.il.function_extent(entry) != (entry, entry + 0x388) or
            not b.is_exec_va(entry - 16) or not b.is_exec_va(entry + 0x387)):
        return False
    raw = bytearray(b.read(entry - 16, 0x398) or b'')
    if len(raw) != 0x398 or relative32(entry - 16, raw, 16 + 13) != b.image_base:
        return False
    raw[25:29] = bytes(4)
    for offset, trailing, width in _FILL_DATA:
        pos = offset + 16
        address = entry + offset + 4 + trailing + i32(raw, pos)
        if not any(s.is_data and not s.is_exec and s.addr <= address and
                   address + width <= s.addr + (s.size or s.rawsize) for s in b.sections):
            return False
        raw[pos:pos+4] = bytes(4)
    for offset, targets in _FILL_TABLES.items():
        pos = offset + 16
        address = b.image_base + i32(raw, pos)
        if not any(s.is_data and not s.is_exec and not s.chars & 0x80000000 and
                   s.addr <= address and address + 4 * len(targets) <= s.addr + s.rawsize for s in b.sections):
            return False
        if any(b.dword(address + 4*j) != entry + delta - b.image_base for j, delta in enumerate(targets)):
            return False
        raw[pos:pos+4] = bytes(4)
    # SHA-256 of the 16-byte REP STOSB path plus the entire 0x388-byte
    # memset.obj function after clearing only the verified address operands.
    return hashlib.sha256(raw).hexdigest() == '253aa12492187d2adc697308753a984c1021a973cf33b0edfea761c52d181568'


def isinst_layout(code):
    """Unity Win64 Object::IsInst, including every branch and both null returns.
    Only the four direct-call displacements and one RIP-relative cell vary.
    """
    if len(code) != 275 or relative32(0, code, 117) != relative32(0, code, 197):
        return False
    raw = bytearray(code)
    for offset in (40, 113, 167, 193, 214):
        raw[offset:offset+4] = bytes(4)
    return hashlib.sha256(raw).hexdigest() == 'bb80bab3fb1b7cf8893b5470c9efdcfd5fcecce5c87ad9b7f6719080c688ede8'


def isinst_targets(lift, entry):
    """Verify the assignability call, COM fallback and object-class cell."""
    b = lift.bin
    raw = b.read(entry, 275)
    api = direct_entry(b, b.unique_export('il2cpp_class_is_assignable_from'))
    if not api or not raw or len(raw) != 275:
        return False
    check, query, cache = (lift._native_entry(relative32(entry, raw, n)) for n in (44, 117, 171))
    cell = relative32(entry, raw, 218)
    return (check == api and query and cache and len({check, query, cache, entry}) == 4 and not cell % 8 and
            any(s.is_data and not s.is_exec and s.addr <= cell and cell + 8 <= s.addr + (s.size or s.rawsize)
                for s in b.sections))


def object_new_core(binary):
    """The exported wrapper catches native exceptions; codegen calls its core directly."""
    export = binary.unique_export('il2cpp_object_new')
    if not export:
        return None
    raw = binary.read(export, 18) or b''
    if raw[:1] in (b'\xe9', b'\xeb'):
        return direct_entry(binary, export)
    if (raw[:5] == bytes.fromhex('4883ec28 e8') and
            raw[9:] == bytes.fromhex('eb02 33c0 4883c428 c3')):
        target = relative32(export, raw, 9)
        if not export <= target < export + 18 and binary.is_exec_va(target):
            return direct_entry(binary, target)
    return None


def array_new_wrapper(binary, va, specific, full):
    """SZArrayNew zero-extends EDX. GenArrayNew passes null lower bounds in R8."""
    raw = binary.read(va, 8) or b''
    if (specific and raw[:2] in (b'\x8b\xd2', b'\x89\xd2') and raw[2:3] in (b'\xe9', b'\xeb')
            and direct_entry(binary, va + 2) == specific):
        return 'il2cpp_array_new_specific'
    if (full and raw[:3] in (b'\x45\x33\xc0', b'\x45\x31\xc0') and raw[3:4] in (b'\xe9', b'\xeb')
            and direct_entry(binary, va + 3) == full):
        return 'il2cpp_codegen_array_new'
    return None


# GetCorlib(); Class::FromName(image, ns, name); Object::New(klass);
# Runtime::ObjectInit(obj), with the allocated object preserved in RBX.
_EXCEPTION_CTOR = re.compile(
    rb'\xe8....\x4c\x8d\x05....\x48\x8b\xc8\x48\x8d\x15....'
    rb'\xe8....\x48\x8b\xc8\xe8....\x48\x8b\xc8\x48\x8b\xd8\xe8....', re.DOTALL)


def raise_core(lift):
    """Win64 C API: pass a null MethodInfo to the nonreturning Raise operation."""
    b = lift.bin
    export = direct_entry(b, b.unique_export('il2cpp_raise_exception'))
    api = b.read(export, 12) if export else None
    if not api or api[:7] != bytes.fromhex('4883ec28 33d2 e8') or api[11:] != b'\xcc':
        return None
    return lift._native_entry(relative32(export, api, 11))


def raises_exception(lift, target):
    """The codegen wrapper clears both trace fields then forwards the exception and MethodInfo."""
    entry = lift._native_entry(target)
    if not entry:
        return False
    if entry == lift._raise_core:
        return True
    code = lift.bin.read(entry, 46) or b''
    if (code[:21] != bytes.fromhex('48895c2408 57 4883ec20 488bf9 488bda 4883c138 e8') or
            code[25:30] != bytes.fromhex('488d4f40 e8') or code[34:41] != bytes.fromhex('488bd3 488bcf e8') or
            code[45:] != b'\xcc' or lift._native_entry(relative32(entry, code, 45)) != lift._raise_core):
        return False
    clear = lift._native_entry(relative32(entry, code, 25))
    return (clear is not None and clear == lift._native_entry(relative32(entry, code, 34)) and
            lift.bin.read(clear, 8) == bytes.fromhex('48c70100000000 c3'))


def _readonly_string(b, va):
    if any(s.is_data and not s.is_exec and not s.chars & 0x80000000 and
           s.addr <= va < s.addr + min(s.size or s.rawsize, s.rawsize) for s in b.sections):
        return b.cstr(va, 512)
    return None


def _exception_class(lift, getter):
    """Prove FromNameMsg(GetCorlib(), "System", className, incomingMessage)."""
    b = lift.bin
    code = b.read(getter, 44) if getter else None
    if (not code or len(code) != 44 or code[:10] != bytes.fromhex('4053 4883ec20 488bd9 e8') or
            code[14:20] != bytes.fromhex('488bc8 4c8d05') or code[24:30] != bytes.fromhex('4c8bcb 488d15') or
            code[34:40] != bytes.fromhex('4883c420 5b e9')):
        return None
    return _factory_class(lift, getter, code, 14, 24, 34)


def _factory_class(lift, getter, code, image_end, name_end, namespace_end):
    b = lift.bin
    corlib = direct_entry(b, b.unique_export('il2cpp_get_corlib'))
    factory = direct_entry(b, b.unique_export('il2cpp_exception_from_name_msg'))
    if (not corlib or not factory or corlib == factory or
            lift._native_entry(relative32(getter, code, image_end)) != corlib or
            lift._native_entry(relative32(getter, code, len(code))) != factory or
            _readonly_string(b, relative32(getter, code, namespace_end)) != 'System'):
        return None
    return _readonly_string(b, relative32(getter, code, name_end))


def array_mismatch(lift, target):
    """FromNameMsg(GetCorlib(), "System", "ArrayTypeMismatchException", NULL)."""
    getter = lift._native_entry(target)
    code = lift.bin.read(getter, 38) if getter else None
    return bool(code and len(code) == 38 and code[:5] == bytes.fromhex('4883ec28 e8') and
                code[9:15] == bytes.fromhex('488bc8 4c8d05') and code[19:25] == bytes.fromhex('4533c9 488d15') and
                code[29:34] == bytes.fromhex('4883c428 e9') and
                _factory_class(lift, getter, code, 9, 19, 29) == 'ArrayTypeMismatchException')


def _exception_expr(il, name, argument):
    rows = [td for td in il.meta.typedefs if td.namespace == 'System' and td.name == name]
    if len(rows) != 1 or not 0 <= rows[0].byval < len(il.types):
        return None
    td = rows[0]
    ty = il.types[td.byval]
    if (td.flags & 0xa0 or td.is_valuetype or td.generic_container != -1 or
            il._closed_type_key(ty) != (0x12, td.index, 0) or
            not any(il.typedef_full(t) == 'System.Exception' for t in il.base_chain_tds(td.index))):
        return None
    return 'new System.%s(%s)' % (name, argument), ty


def exception_factory(lift, entry):
    """An exception getter returns a managed object. The caller decides whether to throw."""
    b = lift.bin
    raw = b.read(entry, 12) or b''
    if raw[:5] == bytes.fromhex('4883ec28 e8') and array_mismatch(lift, entry):
        return _exception_expr(lift.il, 'ArrayTypeMismatchException', '')
    if len(raw) != 12 or raw[:3] != bytes.fromhex('488d0d') or raw[7] != 0xe9:
        return None
    name = _exception_class(lift, lift._native_entry(relative32(entry, raw, 12)))
    if not name or not re.fullmatch(r'[A-Z][A-Za-z0-9]*Exception', name):
        return None
    message = _readonly_string(b, relative32(entry, raw, 7))
    if message is None:
        return None
    # FromNameMsg runs the default constructor and sets message only if nonempty.
    return _exception_expr(lift.il, name, meta_lit_repr(message) if message else '')


def argument_null(lift):
    arg = dict.get(lift.regs, 'RCX')
    if not arg or arg._unk:
        return None
    if arg.kind in ('int', 'null') and arg.text in ('0', 'null'):
        return _exception_expr(lift.il, 'ArgumentNullException', '')
    slot = getattr(arg, '_usage_slot', None)
    if arg.kind != 'ptr' or slot is None:
        return None
    text = _readonly_string(lift.bin, slot)
    if text is not None and arg.text == '&' + meta_lit_repr(text):
        return _exception_expr(lift.il, 'ArgumentNullException', arg.text[1:])
    return None


def invalid_cast_raise(lift, entry):
    """Format the two classes, construct System.InvalidCastException, then raise it."""
    b = lift.bin
    code = b.read(entry, 54) or b''
    if (code[:20] != bytes.fromhex('4883ec48 4c8bc2 488b11 488b5240 488d4c2420 e8') or
            code[24:31] != bytes.fromhex('90 488d4c2420 e8') or code[35:39] != bytes.fromhex('488bc8 e8') or
            code[43:49] != bytes.fromhex('33d2 488bc8 e8') or code[53:] != b'\xcc'):
        return False
    fmt, chars, getter, raise_fn = (relative32(entry, code, end) for end in (24, 35, 43, 53))
    getter = lift._native_entry(getter)
    if (not getter or not lift._native_entry(fmt) or not lift._native_entry(chars) or
            not raises_exception(lift, raise_fn)):
        return False
    return _exception_class(lift, getter) == 'InvalidCastException'


def named_raise(lift, wrapper):
    """Prove a parameterless System exception is constructed and passed to Raise."""
    b = lift.bin
    wrapper = lift._native_entry(wrapper)
    if not wrapper:
        return None
    raw = b.read(wrapper, 23) or b''
    # One overload supplies a StringView. Both length and data must be zero.
    message = raw.startswith(bytes.fromhex('4883ec38 488d4c2420 e8'))
    if message:
        if raw[14:18] != bytes.fromhex('488bc8 e8') or raw[22:] != b'\xcc':
            return None
        empty = lift._native_entry(relative32(wrapper, raw, 14))
        if not empty or b.read(empty, 13) != bytes.fromhex('33c0 488901 48894108 488bc1 c3'):
            return None
        wrapper = lift._native_entry(relative32(wrapper, raw, 22))
        if not wrapper:
            return None
        raw = b.read(wrapper, 20) or b''
    # The wrapper raises exactly the getter result with a null MethodInfo.
    if (raw[:5] != bytes.fromhex('4883ec28 e8') or raw[9:15] != bytes.fromhex('488bc8 33d2 e8')
            or raw[19:20] != b'\xcc'):
        return None
    if not lift._raise_core or lift._native_entry(relative32(wrapper, raw, 19)) != lift._raise_core:
        return None
    getter = lift._native_entry(relative32(wrapper, raw, 9))
    if not getter:
        return None
    if message:
        start = bytes.fromhex('48895c2408 57 4883ec20 488bf9')
        check = bytes.fromhex('48837f0800 76')
        end = bytes.fromhex('488bc3 488b5c2430 4883c420 5f c3')
    else:
        start = bytes.fromhex('4053 4883ec30 33c0 4889442420 4889442428')
        check = bytes.fromhex('48837c242800 76')
        end = bytes.fromhex('488bc3 4883c430 5b c3')
    raw = b.read(getter, 224) or b''
    ctor = _EXCEPTION_CTOR.match(raw, len(start))
    if not raw.startswith(start) or not ctor or not raw.startswith(check, ctor.end()):
        return None
    # jbe on a known-zero length skips the entire message-writing arm.
    offset = ctor.end() + len(check)
    if offset >= len(raw) or raw[offset] >= 128 or not raw.startswith(end, offset + 1 + raw[offset]):
        return None
    def ref(pos):
        return relative32(getter, raw, len(start) + pos)

    expected = (direct_entry(b, b.unique_export('il2cpp_get_corlib')),
                direct_entry(b, b.unique_export('il2cpp_class_from_name')),
                lift._allocator, direct_entry(b, b.unique_export('il2cpp_runtime_object_init')))
    if (not all(expected) or len(set(expected)) != 4 or
            tuple(lift._native_entry(ref(pos)) for pos in (5, 27, 35, 46)) != expected):
        return None
    if _readonly_string(b, ref(22)) == 'System':
        name = _readonly_string(b, ref(12))
        if name in ('NullReferenceException', 'IndexOutOfRangeException'):
            return 'raise_' + name
    return None
