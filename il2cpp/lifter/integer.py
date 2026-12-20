"""Integer lanes where the width of the native operation changes its value."""
from il2cpp.boolmask import enum_storage
from il2cpp.expr import Expr, _INT_TY
from il2cpp.prelude import HAVE_ICED, IncompleteLift
from il2cpp.text import bit_condition, _BIN_PREC, _int_lit, imm_of, reg_name, sdisp
from il2cpp.x64 import RMW_OPS, _reg_size, compare_text

if HAVE_ICED:
    from iced_x86 import MemorySizeExt, Mnemonic as M, OpKind as K, Register as R
    _HIGH = {R.AH, R.BH, R.CH, R.DH}

_LONG_TY = (0, 10 << 16)
_SIGNED = {1: 'sbyte', 2: 'short', 4: 'int', 8: 'long'}
_UNSIGNED = {1: 'byte', 2: 'ushort', 4: 'uint', 8: 'ulong'}
_INT_NAME = {3: 'char', 4: 'sbyte', 5: 'byte', 6: 'short', 7: 'ushort',
             8: 'int', 9: 'uint', 10: 'long', 11: 'ulong'}


_INT_SIZE = {3: 2, 4: 1, 5: 1, 6: 2, 7: 2, 8: 4, 9: 4, 10: 8, 11: 8}


def repeat_store(lift, ins, asm):
    """REP STOS uses RDI and RCX, leaves RCX zero and advances RDI by bytes."""
    if ins.op0_kind != K.MEMORY_ESRDI or not ins.has_rep_prefix or ins.has_segment_prefix:
        raise IncompleteLift('unsupported string store at %#x' % ins.ip)
    width = MemorySizeExt.size(ins.memory_size)
    lift._kill_stale()
    dest, count, value = (lift.reg(r) for r in ('RDI', 'RCX', 'RAX'))
    if (any(not e or e._unk or not e.text or e.text in ('?', '_', 'unknown') for e in (dest, count, value)) or
            dest.kind not in ('int', 'ptr') or dest.text.startswith('&') or dest._stack_offset is not None or
            count.kind != 'int' or value.kind != 'int'):
        if not lift.dry:
            raise IncompleteLift('unproved repeat store at %#x' % ins.ip)
        lift.regs['RDI'] = lift._unknown_register()
    else:
        n = int_lane(count, 8).text
        pointer = dest.text
        typ = _UNSIGNED[width]
        index = '__fill' + lift.new_var()[1:]
        while index in getattr(lift, '_param_names', ()):
            index += '_'
        lift.emit(ins.ip, f'for (ulong {index} = 0; {index} < unchecked((ulong)({n})); {index}++)', asm)
        lift.emit(ins.ip, '{', None)
        lift.emit(ins.ip, f'(({typ}*)({pointer}))[{index}] = unchecked(({typ})({value.text}));', None)
        lift.emit(ins.ip, '}', None)
        step = f'((long)({n}) * {width})'
        if dest.ty and lift.il._type_enum(dest.ty) == 0x0f:
            text = f'({lift.il.type_name(dest.ty)})((byte*)({pointer}) + {step})'
            updated = lift._mk(text, dest.ty, 'ptr')
        else:
            updated = lift._mk(f'unchecked((long)({pointer}) + {step})', _LONG_TY, 'int')
        lift.set_reg('RDI', updated)
    lift.set_reg('RCX', Expr('0', _LONG_TY, 'int'))


def _storage_code(lift, ty):
    if not ty or ty[1] & (1 << 29):
        return None
    te = (ty[1] >> 16) & 255
    return enum_storage(lift, ty) if te == 17 else te


def integer_part(lift, ins):
    """A subword operation in a known, nonoverlapping scalar storage location."""
    if ins.memory_index or ins.has_segment_prefix or ins.memory_base in (R.NONE, R.RIP):
        return None
    width = MemorySizeExt.size(ins.memory_size)
    if width not in (1, 2, 4):
        return None
    address = lift._stack_address(ins)
    if address is not None:
        # Do not infer a containing home from a nearby name: that slot can
        # have been reused or its bytes invalidated on another predecessor.
        for shift in range(9 - width):
            start = address - shift
            slot = lift.stack_map.get(start)
            if not slot:
                continue
            ty = lift.slot_types.get(slot)
            size = _INT_SIZE.get(_storage_code(lift, ty))
            if size and width < size and shift + width <= size and f'!mem:{start}:{size}' in lift.regs:
                return Expr(slot, ty, 'int'), shift, width, start
        return None
    base = dict.get(lift.regs, reg_name(ins.memory_base))
    if not base or base._unk or not base.ty:
        return None
    disp = sdisp(ins.memory_displacement)
    if base.kind == 'byref' and base.text.startswith('&') and base.ty[1] & (1 << 29):
        ty = base.ty[0], base.ty[1] & ~(1 << 29)
        size = _INT_SIZE.get(_storage_code(lift, ty))
        if size and width < size and 0 <= disp <= size - width:
            return Expr(base.text[1:], ty, 'int'), disp, width, None
        return None
    if (base.kind != 'obj' or (base.ty[1] >> 16) & 255 != 0x12 or
            not base.text.isidentifier() or not 0 <= base.ty[0] < len(lift.meta.typedefs)):
        return None
    td = lift.meta.typedefs[base.ty[0]]
    if td.is_valuetype or getattr(td, 'flags', 0) & 0x18 == 0x10 or disp < 16:
        return None
    fields = lift.il.instance_field_chain(base.ty[0]) or {}
    for shift in range(9 - width):
        row = fields.get(disp - shift)
        if not row:
            continue
        name, ti = row
        ty = lift.il.types[ti] if 0 <= ti < len(lift.il.types) else None
        size = _INT_SIZE.get(_storage_code(lift, ty))
        if size and width < size and shift + width <= size:
            receiver = lift._field_receiver(base.text, base.ty[0], disp - shift)
            if receiver is not None:
                return Expr(receiver + '.' + name, ty, 'int'), shift, width, None
        break
    return None


def read_part(home, shift, width, _start):
    text = '(ulong)' + home.text if shift and _type(home) == 17 else home.text
    value = text if not shift else f'({text} >> {8 * shift})'
    ty = {1: 5, 2: 7, 4: 8}[width]
    return Expr(f'unchecked(({_INT_NAME[ty]})({value}))', (0, ty << 16), 'int')


def update_with_flags(lift, ins, old, op, src, width, extra):
    """Capture the two values at the native update. Later flag consumers
    must not reload the field, even if the next instruction writes it again.
    """
    signed = _SIGNED[width]
    ty = _LONG_TY if width == 8 else _INT_TY
    left = lift._materialize(Expr(f'unchecked(({signed})({old}))', ty, 'int'), 0)
    n = _int_lit(src)
    if n is not None:
        right = str(n if op in ('<<', '>>') else signed_value(n, width))
    else:
        cast = 'int' if op in ('<<', '>>') else signed
        right = lift._materialize(Expr(f'unchecked(({cast})({src}))', _INT_TY if cast == 'int' else ty, 'int'), 0)
    if ins.mnemonic == M.NEG:
        left, right = '0', left
    operand = f'({_UNSIGNED[width]}){left}' if ins.mnemonic == M.SHR else left
    adjust = f' {op} ({extra[0]} ? 1 : 0)' if ins.mnemonic in (M.ADC, M.SBB) else ''
    rhs = f'unchecked(({signed})({operand} {op} {right}{adjust}))'
    result = lift._materialize(Expr(rhs, ty, 'int'), 0)
    result_flags(lift, Expr(result, ty, 'int'), width, (left, right, *extra))
    return result


def write_part(lift, ins, asm, part, *, source=None, flags=None):
    home, shift, width, start = part
    if ins.has_lock_prefix:
        raise IncompleteLift('partial atomic update at %#x' % ins.ip)
    ty = _storage_code(lift, home.ty)
    cast = lift.il.type_name(home.ty) if _type(home) == 17 else _INT_NAME[ty]
    size = _INT_SIZE[ty]
    if start is not None:
        lift._stack_store(start, size, None)
        lift.stack_values.pop(home.text, None)
    lift._kill_stale(home.text)
    op = RMW_OPS.get(ins.mnemonic)
    if op in ('++', '--'):
        src = '1'
        op = op[0]
    elif ins.mnemonic in (M.NOT, M.NEG):
        src = '0'
    else:
        src = source if source is not None else lift._src_text(ins)
    prior = home
    if not op:
        value = src
    elif flags is not None:
        prior = Expr(lift._materialize(home, 0), home.ty, 'int')
        old = read_part(prior, shift, width, start)
        value = update_with_flags(lift, ins, old.text, op, src, width, flags)
    else:
        old = read_part(*part)
        if ins.mnemonic == M.SAR:
            old = int_lane(old, width)
        if ins.mnemonic == M.SHR and width == 4:
            old = Expr('unchecked((uint)(%s))' % old.text, (0, 9 << 16), 'int')
        if ins.mnemonic in (M.NEG, M.NOT):
            value = f'{op}({old.text})'
        else:
            value = f'{old.text} {op} ({src})'
    bits = 'ulong' if size == 8 else 'uint'
    mask = (1 << (size * 8)) - 1 - (((1 << (width * 8)) - 1) << (shift * 8))
    lane = f'({bits})({_UNSIGNED[width]})({value})'
    if shift:
        lane = f'({lane} << {shift * 8})'
    rhs = f'(({bits}){prior.text} & {mask:#x}) | {lane}'
    lift.emit(ins.ip, f'{home.text} = unchecked(({cast})({rhs}));', asm)
    if start is not None:
        lift._stack_store(start, size, home)
        lift.stack_values[home.text] = home


def _type(e):
    if e and e.kind == 'int' and e.ty and not e.ty[1] & (1 << 29):
        return (e.ty[1] >> 16) & 255
    return None


def result_flags(lift, value, width, inputs=None):
    lift.flags = (int_lane(value, width) if width < 4 else value, Expr('0', None, 'int'))
    lift._flags_width = width
    lift._flags_inputs = inputs


def signed_value(value, width):
    sign = 1 << (8 * width - 1)
    return (value + sign) % (sign * 2) - sign


def address_value(lift, e):
    """A partial register copy cannot carry a Win64 reference or an address proof."""
    if not e or e._unk:
        return False
    if (e.kind in ('byref', 'arr', 'usage', 'klass', 'sfblob', 'str', 'fptr',
                   'methodinfo', 'fieldinfo', 'vtmethod', 'vtinfo', 'delegate_impl') or e._ifm or
            e._stack_offset is not None or e._array_addr or e.text.startswith('&') or
            getattr(e, '_byval_addr', False)):
        return True
    if not e.ty:
        return False
    return bool(e.ty[1] & (1 << 29) or (e.ty[1] >> 16) & 255 in (0xf, 0x10, 0x1b) or
                lift._is_ref_elem(e.ty))


def enum_lane(lift, value):
    """Read enum bits through the declared integer storage before arithmetic."""
    if (not value or value._unk or value.kind not in ('obj', 'local', 'int') or
            not value.ty or (value.ty[1] >> 16) & 255 != 17):
        return value
    code = enum_storage(lift, value.ty)
    if not code:
        return value
    return Expr('unchecked((%s)(%s))' % (_INT_NAME[code], value.text), (0, code << 16), 'int')


def int_lane(e, width, reg=0):
    """Signed interpretation of the bits read. GPR dword writes zero the upper half."""
    if not e or e._unk:
        return e
    te = _type(e)
    if width in (1, 2):
        high = reg in _HIGH
        if not high and (te == 2 or te == (4 if width == 1 else 6)):
            return e
        if e.kind != 'int' and te is None:
            return e
        n = _int_lit(e.text)
        if n is not None:
            return Expr(str(signed_value(n >> (8 if high else 0), width)), _INT_TY, 'int')
        text = '(%s) >> 8' % e.text if high else e.text
        return Expr('unchecked((%s)(%s))' % (_SIGNED[width], text), _INT_TY, 'int')
    if width == 4 and te in (9, 10, 11):
        return Expr('unchecked((int)(%s))' % e.text, _INT_TY, 'int')
    if width == 8 and te in (3, 4, 5, 6, 7, 8, 9):
        n = _int_lit(e.text)
        text = str(n & 0xffffffff) + 'L' if n is not None else 'unchecked((long)(uint)(%s))' % e.text
        return Expr(text, _LONG_TY, 'int')
    if width == 8 and te == 11:
        return Expr('unchecked((long)(%s))' % e.text, _LONG_TY, 'int')
    return e


def _fits_unsigned(e, width):
    te = _type(e)
    return (te in (2, 5) or width == 2 and te in (3, 7) or
            (getattr(e, '_zero_width', None) or 8) <= width)


def logical_lane(e, width, reg=0):
    """Bitwise operations use the selected bits without sign-extending a partial register."""
    if width >= 4 or not e or e._unk or e.kind != 'int':
        return int_lane(e, width, reg)
    high = reg in _HIGH
    if not high and _fits_unsigned(e, width):
        return e
    n = _int_lit(e.text)
    if n is not None:
        return Expr(str((n >> (8 if high else 0)) & ((1 << (8 * width))-1)), _INT_TY, 'int')
    text = '(%s) >> 8' % e.text if high else e.text
    return Expr('unchecked((%s)(%s))' % (_UNSIGNED[width], text), _INT_TY, 'int')


def write_lane(lift, reg, value):
    """AL/AH/AX writes replace only their own bits of an existing integer."""
    dst = reg_name(reg)
    width = _reg_size(reg)
    if (dst == 'RBP' and value is None) or (width < 8 and address_value(lift, value)):
        value = lift._unknown_register()
    if width not in (1, 2) or not value or value._unk:
        lift.set_reg(dst, value)
        return
    old = dict.get(lift.regs, dst)
    shift = 8 if reg in _HIGH else 0
    mask = ((1 << (8 * width)) - 1) << shift
    n = _int_lit(value.text)
    if n is not None:
        part = str((n << shift) & mask)
    else:
        text = return_lane(value, _INT_TY).text if _type(value) == 2 else value.text
        part = 'unchecked((%s)(%s))' % (_UNSIGNED[width], text)
        if shift:
            part = '(%s << 8)' % part
    no_upper = not shift and _fits_unsigned(old, width)
    if not old or old._unk or old.text == '0' or old.kind != 'int' or no_upper:
        if not shift and (_type(value) == 2 or _type(value) == (5 if width == 1 else 7) or
                          _INT_SIZE.get(enum_storage(lift, value.ty)) == width):
            lift.set_reg(dst, value)
        else:
            result = lift._mk(part, _INT_TY, 'int')
            result._zero_width = width + shift // 8
            lift.set_reg(dst, result)
        return
    old = lift.reg(dst)
    wide = _type(old) in (10, 11)
    old = numeric_lane(old, 8 if wide else 4)
    text = '((%s) & %d)' % (old.text, ~mask)
    if part != '0':
        text = '(%s | %s)' % (text, part)
    result = lift._mk(text, _LONG_TY if wide else _INT_TY, 'int')
    result._prec = _BIN_PREC['&' if part == '0' else '|']
    if width == 1 and not shift and _type(value) == 2:
        result._low_bool = value
    lift.set_reg(dst, result)


def return_lane(e, ty):
    if not ty or ty[1] & (1 << 29) or e is None or e.kind != 'int':
        return e
    te = (ty[1] >> 16) & 255
    if te == 2:
        # Only AL contributes to a Win64 Boolean return. Preserve an exact
        # predicate when available, even if other bits of RAX are live.
        e = getattr(e, '_low_bool', None) or e
        if _type(e) == 2 and (predicate := bit_condition(e.text)):
            return Expr(predicate, ty, 'int')
        n = _int_lit(e.text)
        if n is not None:
            return Expr('true' if n & 255 else 'false', ty, 'int')
        if _type(e) in _INT_NAME:
            return Expr('unchecked((byte)(%s)) != 0' % e.text, ty, 'int')
        return e
    if te not in _INT_NAME:
        return e
    actual = _type(e)
    if actual == 2:
        # A numeric SETcc must stay numeric if a long return is materialized.
        text = e.text if bit_condition(e.text) or _int_lit(e.text) is not None else '(%s ? 1 : 0)' % e.text
        e = Expr(text, _INT_TY, 'int')
        actual = 8
    if actual is None:
        n = _int_lit(e.text)
        if n is None or te == 8 and -(1 << 31) <= n < (1 << 31):
            return e
    elif actual == te or actual not in _INT_NAME:
        return e
    if te in (10, 11):
        e = int_lane(e, 8)
        if _type(e) == te:
            return e
    return Expr('unchecked((%s)(%s))' % (_INT_NAME[te], e.text), ty, 'int')


def numeric_lane(e, width, reg=0):
    """Arithmetic consumes the 0/1 bit even if the preceding instruction produced a predicate."""
    if _type(e) == 2 and not e._unk:
        return return_lane(e, _LONG_TY if width == 8 else _INT_TY)
    return int_lane(e, width, reg)


def extend(lift, ins, e, *, field=False):
    if not e or e._unk:
        return e
    src = ins.op1_register
    width = _reg_size(src) if src else MemorySizeExt.size(ins.memory_size)
    if src and address_value(lift, e):
        return lift._unknown_register()
    signed = ins.mnemonic != M.MOVZX
    high = src in _HIGH and not field
    if width == 1 and not high and not signed:
        e = getattr(e, '_low_bool', e)
    te = _type(e)
    if not src and te not in _INT_NAME:
        return e
    text = e.text
    n = _int_lit(text) if e.kind == 'int' else None
    if n is not None:
        if high:
            n >>= 8
        n = signed_value(n, width) if signed else n & ((1 << (8 * width))-1)
        target = _LONG_TY if _reg_size(ins.op0_register) == 8 else _INT_TY
        return Expr(str(n), target, 'int')
    if high:
        text = '(%s) >> 8' % text
    elif te == 2 and width == 1:
        if not src or text.startswith('!(') or bit_condition(text):
            return e
        bit = lift._mk('(%s & 0xFF/*z*/)' % text, e.ty, e.kind)
        bit._prec = _BIN_PREC['&']
        return bit
    elif te in (5, 7, 3, 4, 6) and _INT_NAME[te] == (_SIGNED if signed else _UNSIGNED)[width]:
        # The promoted type matters at a merge with an integer literal.
        if _reg_size(ins.op0_register) == 4:
            result = Expr(text, _INT_TY, 'int')
            result._prec = e._prec
            if not signed:
                result._zero_width = width
            return result
        if _reg_size(ins.op0_register) == width:
            return e
    elif not src and te == 8 and width == 4 and _reg_size(ins.op0_register) == 4:
        return e
    target = _LONG_TY if _reg_size(ins.op0_register) == 8 else _INT_TY
    cast = (_SIGNED if signed else _UNSIGNED)[width]
    promote = '(long)' if target == _LONG_TY else ''
    result = lift._mk('unchecked(%s(%s)(%s))' % (promote, cast, text), target, 'int')
    if not signed:
        result._zero_width = width
    return result


def _source(lift, ins, asm, index):
    if ins.op_kind(index) == K.REGISTER:
        return lift.reg(reg_name(ins.op_register(index)))
    return lift._read_int_operand(ins, asm)


def prior_flag(lift, jump):
    if lift.flags:
        a, b = lift.flags
        if a and b and not a._unk and not b._unk:
            text = compare_text(lift, jump, lift.CMP_OPS.get(jump), a.text, b.text)
            if len(text) <= 512:
                return text
    return 'unknown'


def with_carry(lift, ins, asm, carry):
    reg = ins.op0_register
    width = _reg_size(reg)
    old = int_lane(lift.reg(reg_name(reg)), width, reg)
    if ins.op1_kind in (K.REGISTER, K.MEMORY):
        source = int_lane(_source(lift, ins, asm, 1), width, ins.op1_register)
    else:
        source = Expr(str(signed_value(imm_of(ins), width)), None, 'int')
    same = ins.mnemonic == M.SBB and reg == ins.op1_register
    if carry == 'unknown' or (not same and (not old or old._unk or not source or source._unk)):
        value = Expr('unknown', None, '?')
        value._unk = True
        lift.set_reg(reg_name(reg), value)
        return
    if same:
        left = right = '0'
        text = f'(({carry}) ? -1 : 0)'
    else:
        left, right = old.text, source.text
        op = '+' if ins.mnemonic == M.ADC else '-'
        text = f'unchecked(({_SIGNED[width]})(({left}) {op} ({right}) {op} (({carry}) ? 1 : 0)))'
    result = lift._mk(text, _LONG_TY if width == 8 else _INT_TY, 'int')
    write_lane(lift, reg, result)
    result_flags(lift, result, width, (left, right, carry))


def rotate(lift, ins, saved):
    dst = reg_name(ins.op0_register)
    width = _reg_size(ins.op0_register)
    value = int_lane(lift.reg(dst), width, ins.op0_register)
    if not value or width not in _SIGNED:
        raise IncompleteLift('unresolved rotate at %#x' % ins.ip)
    bits = width * 8
    if ins.op1_kind == K.REGISTER:
        raw = lift.reg('RCX')
        amount = raw.text if raw and not raw._unk else 'unknown'
        count = '(unchecked((int)(%s)) & %d)' % (amount, bits - 1)
        other = '(%d - %s)' % (bits, count)
    else:
        amount = str(imm_of(ins))
        n = int(amount) % bits
        count, other = str(n), str(bits - n)
    if ins.mnemonic == M.ROR:
        count, other = other, count
    val = '(%s)(%s)' % (_UNSIGNED[width], value.text)
    cast = _SIGNED[width] if width >= 4 else _UNSIGNED[width]
    text = f'unchecked(({cast})(({val} << {count}) | ({val} >> {other})))'
    result = lift._mk(text, _LONG_TY if width == 8 else _INT_TY, 'int')
    write_lane(lift, ins.op0_register, result)
    result_flags(lift, result, width, (value.text, amount, *saved))


def bit_test(lift, ins):
    """Register BT family: select one bit modulo the operand width, then update it."""
    reg = ins.op0_register
    width = _reg_size(reg)
    value = int_lane(lift.reg(reg_name(reg)), width)
    if not value or value._unk:
        raise IncompleteLift('unresolved bit test at %#x' % ins.ip)
    bits = 8 * width
    if ins.op1_kind == K.REGISTER:
        index = lift.reg(reg_name(ins.op1_register))
        if not index or index._unk:
            raise IncompleteLift('unresolved bit index at %#x' % ins.ip)
        count = 'unchecked((int)(%s))' % index.text
        if width == 2:
            count = '(%s & 15)' % count
    else:
        count = str(imm_of(ins) % bits)
    mask = '(1%s << %s)' % ('L' if width == 8 else '', count)
    ty = _LONG_TY if width == 8 else _INT_TY
    result_flags(lift, lift._mk('((%s) & %s)' % (value.text, mask), ty, 'int'), width)
    if ins.mnemonic != M.BT:
        op = {M.BTS: '| ', M.BTR: '& ~', M.BTC: '^ '}[ins.mnemonic]
        write_lane(lift, reg, lift._mk('((%s) %s%s)' % (value.text, op, mask), ty, 'int'))


def wide_math(lift, ins, asm):
    """One-operand MUL/IMUL and DIV/IDIV read the accumulator and write both halves."""
    width = (_reg_size(ins.op0_register) if ins.op0_kind == K.REGISTER
             else MemorySizeExt.size(ins.memory_size))
    lo = lift.reg('RAX')
    operand = _source(lift, ins, asm, 0)
    if width not in (4, 8) or not lo or not operand or lo._unk or operand._unk:
        raise IncompleteLift('unresolved accumulator operation at %#x' % ins.ip)
    original = lo
    lo = numeric_lane(lo, width)
    operand = numeric_lane(operand, width, ins.op0_register)
    signed = ins.mnemonic in (M.IDIV, M.IMUL)
    cast = (_SIGNED if signed else _UNSIGNED)[width]
    lane = _SIGNED[width]
    ty = _INT_TY if width == 4 else _LONG_TY
    a = f'({cast})({lo.text})'
    b = f'({cast})({operand.text})'
    if ins.mnemonic in (M.MUL, M.IMUL):
        if width == 4:
            wide = 'long' if signed else 'ulong'
            product = f'({wide}){a} * {b}'
            low = f'unchecked((int)({product}))'
            high = f'unchecked((int)(({product}) >> 32))'
        else:
            low = f'unchecked((long)({a} * {b}))'
            product = f'(System.Numerics.BigInteger){a} * {b}'
            high = f'unchecked((long)({cast})(({product}) >> 64))'
    else:
        hi = lift.reg('RDX')
        if not hi or hi._unk:
            raise IncompleteLift('unknown dividend high half at %#x' % ins.ip)
        if signed and getattr(hi, '_sign_of', None) == (original, width) or not signed and hi.text == '0':
            dividend = a
        elif width == 4:
            wide = 'long' if signed else 'ulong'
            dividend = f'((({wide})({cast})({hi.text}) << 32) | (uint)({lo.text}))'
        else:
            raise IncompleteLift('unproved 128-bit dividend at %#x' % ins.ip)
        # Bind the quotient even when only the remainder is used. Division
        # faults (including quotient overflow) belong at this instruction.
        quotient = f'checked(({cast})(unchecked({dividend}) / unchecked({b})))'
        if not signed:
            quotient = f'unchecked(({lane})({quotient}))'
        low = lift._materialize(Expr(quotient, ty, 'int'), limit=0)
        high = f'unchecked(({lane})({lo.text}) - {low} * ({lane})({operand.text}))'
    result = lift._mk(low, ty, 'int')
    if ins.mnemonic in (M.MUL, M.IMUL):
        result_flags(lift, result, width, (lo.text, operand.text))
    lift.set_reg('RAX', result)
    lift.set_reg('RDX', lift._mk(high, ty, 'int'))


def sign_high(lift, width):
    a = lift.reg('RAX')
    if not a or a._unk:
        lift.set_reg('RDX', None)
        return
    value = numeric_lane(a, width)
    high = lift._mk('unchecked((%s)(%s)) >> %d' % (_SIGNED[width], value.text, width * 8 - 1),
                    _LONG_TY if width == 8 else _INT_TY, 'int')
    high._prec = _BIN_PREC['>>']
    high._sign_of = a, width
    lift.set_reg('RDX', high)
