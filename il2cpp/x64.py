from il2cpp.prelude import *  # noqa: F401,F403
from il2cpp.text import bit_condition, GPRS, GPR_ALIAS, _int_lit, _outer_parens

if HAVE_ICED:
    from iced_x86 import RegisterExt

GPR_NAMES = {getattr(IReg, n): n for n in GPRS} if HAVE_ICED else {}
# tuple, not set: _fresh_unknowns mints vN names in iteration order, and a
# set of strings iterates hash-seeded, numbering them differently every run
VOLATILE = ('RAX', 'RCX', 'RDX', 'R8', 'R9', 'R10', 'R11')
ARG_REGS = ['RCX', 'RDX', 'R8', 'R9']


def flags_dead(seq, flags, *, start=0, lift=None):
    """Prove a full overwrite before any reader, including zero-count shifts."""
    for n in range(start, len(seq)):
        ins = seq[n]
        if ins.rflags_read & flags:
            return False
        if ins.flow_control == FlowControl.RETURN:
            return True
        if ins.flow_control == FlowControl.UNCONDITIONAL_BRANCH:
            break
        if ins.flow_control != FlowControl.NEXT:
            return False
        if ins.rflags_modified and ins.op1_kind == OpKind.REGISTER and ins.mnemonic in (
                Mnemonic.SHL, Mnemonic.SHR, Mnemonic.SAR, Mnemonic.ROL, Mnemonic.ROR):
            return False
        flags &= ~ins.rflags_modified
        if not flags:
            return True
    block = getattr(getattr(lift, 'out', None), 'block', None)
    if block and block.succs:
        from il2cpp.dec.ifaceprune import _dead_at
        return all(_dead_at(lift._blocks, dst, (), flags=flags, lift=lift) for dst in block.succs)
    return False


def direct_entry(binary, va, *, allowed=None, max_hops=7):
    """Follow direct jumps only. A named entry can invalidate a runtime proof at any hop."""
    seen = set()
    for _ in range(max_hops + 1):
        if not va or va in seen or (allowed and not allowed(va)) or not binary.is_exec_va(va):
            return None
        seen.add(va)
        code = binary.read(va, 5) or binary.read(va, 2) or binary.read(va, 1)
        if not code:
            return None
        if code[0] not in (0xe9, 0xeb):
            return va
        size = 5 if code[0] == 0xe9 else 2
        if len(code) < size:
            return None
        va += size + int.from_bytes(code[1:size], 'little', signed=True)
    return None


def _reg_size(r):
    """Byte width of an iced Register, or 0 when unavailable (fix 61c:
    a zero-extension's mask must match the SOURCE width)."""
    try:
        return RegisterExt.size(r) if HAVE_ICED else 0
    except (ValueError, TypeError, OverflowError):
        return 0


# --- flag-specific branch recovery (fix 60) ---------------------------
# The six jumps CMP_OPS deliberately never mapped -- JS/JNS/JO/JNO/JP/JNP --
# and their CMOV twins read a single flag rather than a comparison, so they
# have no operator to splice. What they mean is decidable from WHICH
# instruction set the flags, which `Lifter.flags`' property setter records
# in `_flags_mn`. Census: work/census_b52_unknown.py.
_SIGN_SETTERS = set()
_FLOAT_SETTERS = set()
_JS_MN = _JNS_MN = _JP_MN = _JNP_MN = _TEST_MN = None
if HAVE_ICED:
    # These handlers record the result of their native-width operation.
    for _n in ('ADD', 'SUB', 'INC', 'DEC', 'AND', 'OR', 'XOR', 'SHL', 'SHR',
               'SAR', 'NEG', 'ADC', 'SBB'):
        _m = getattr(Mnemonic, _n, None)
        if _m is not None:
            _SIGN_SETTERS.add(_m)
    for _n in ('COMISS', 'COMISD', 'UCOMISS', 'UCOMISD'):
        _m = getattr(Mnemonic, _n, None)
        if _m is not None:
            _FLOAT_SETTERS.add(_m)
    _JS_MN = getattr(Mnemonic, 'JS', None)
    _JNS_MN = getattr(Mnemonic, 'JNS', None)
    _JP_MN = getattr(Mnemonic, 'JP', None)
    _JNP_MN = getattr(Mnemonic, 'JNP', None)
    _TEST_MN = getattr(Mnemonic, 'TEST', None)
_SIGN_JUMPS = {x for x in (_JS_MN, _JNS_MN) if x is not None}
_NEG_JUMPS = {x for x in (_JS_MN,) if x is not None}
_PARITY_JUMPS = {x for x in (_JP_MN, _JNP_MN) if x is not None}
_UNORDERED_JUMPS = {x for x in (_JP_MN,) if x is not None}
_DBL_SETTERS = set()
if HAVE_ICED:
    for _n in ('COMISD', 'UCOMISD'):
        _m = getattr(Mnemonic, _n, None)
        if _m is not None:
            _DBL_SETTERS.add(_m)

# characters that mean the text is a composite expression, so `X < 0` would
# re-associate: C# binds `&`, `|`, `^` and the shifts LOOSER than `<`, so an
# unparenthesised `a & b < 0` silently means `a & (b < 0)`.
_NEEDS_PAREN = set(' +-*/%&|^<>=!?:')


def _paren(t):
    return t if not (set(t) & _NEEDS_PAREN) else '(%s)' % t


def _is_non_nan_literal(t):
    """True when `t` parses as a numeric literal (never NaN). -- fix 106

    No numeric literal spelling denotes NaN (NaN renders as
    `float.NaN`/`double.NaN`), so an `IsNaN(<literal>)` arm is
    provably false and the parity-jump fold drops it. Integer
    spellings reuse `_int_lit` (hex/decimal, fix87 `0f`/`1d`
    identities); anything else must float-parse finite. Names,
    unknowns, member access and exotic spellings keep their arm.
    """
    if not t:
        return False
    try:
        if _int_lit(t) is not None:
            return True
    except Exception:
        pass
    try:
        s = t.strip()
        if s[:1] in ('+', '-'):
            s = s[1:]
        if not s or s[:2].lower() == '0x':
            return False
        if not s[:1].isdigit() and s[:1] != '.':
            return False
        s = s.rstrip('uUlL')
        if s[-1:] in ('f', 'F', 'd', 'D'):
            s = s[:-1]
        v = float(s)
        return v == v
    except (ValueError, OverflowError):
        return False


def flag_cond(setter, br, lt, rt):
    """C# text for a flag-specific branch, or None when it is not derivable.

    `setter` is the mnemonic that last wrote the flags (Lifter._flags_mn),
    `br` the branch/CMOV mnemonic, `lt`/`rt` the rendered flags operands.
    """
    if setter is None or br is None:
        return None
    sign = None
    if br in _SIGN_JUMPS:
        if setter in _SIGN_SETTERS:
            # arithmetic parks its RESULT in the lhs slot with a 0 rhs, so
            # SF is simply the sign of that result
            sign = lt
        elif setter == _TEST_MN:
            # `test a,a` (the overwhelmingly common form) sets SF to the
            # sign of a; `test a,b` to the sign of a & b
            sign = lt if rt in ('null', '0', lt, '?') else '%s & %s' % (lt, rt)
        else:
            # cmp a,b sets SF to sign(a-b), which is NOT `a < b` when the
            # subtraction can overflow -- and the census finds no such site
            # in this corpus, so it stays honest rather than guessed
            return None
        if not sign or sign == '?':
            return None
        return '%s %s 0' % (_paren(sign), '<' if br in _NEG_JUMPS else '>=')
    if br in _PARITY_JUMPS and setter in _FLOAT_SETTERS:
        # PF after an SSE compare means UNORDERED: at least one operand is
        # NaN. This is the `x != x` idiom MSVC emits for float equality.
        if not lt or not rt or lt == '?' or rt in ('?', 'null'):
            return None
        ty = 'double' if setter in _DBL_SETTERS else 'float'
        arms = []
        if not _is_non_nan_literal(lt):
            arms.append('%s.IsNaN(%s)' % (ty, lt))
        if not _is_non_nan_literal(rt):
            arms.append('%s.IsNaN(%s)' % (ty, rt))
        if not arms:
            return None
        c = ' || '.join(arms)
        return c if br in _UNORDERED_JUMPS else '!(%s)' % c
    return None


_UNSIGNED_CC = set()
_SET_AS_J = {}
_CMOV_AS_J = {}
if HAVE_ICED:
    for suffix in ('A', 'AE', 'B', 'BE', 'G', 'GE', 'L', 'LE', 'E', 'NE', 'P', 'NP', 'S', 'NS', 'O', 'NO'):
        jump = getattr(Mnemonic, 'J' + suffix)
        _SET_AS_J[getattr(Mnemonic, 'SET' + suffix)] = jump
        _CMOV_AS_J[getattr(Mnemonic, 'CMOV' + suffix)] = jump
        if suffix in ('A', 'AE', 'B', 'BE'):
            _UNSIGNED_CC.add(jump)


def _compare_operand(text):
    # C# groups equality and relational operators before &, | and ^.
    if any(op in text for op in (' & ', ' | ', ' ^ ', ' ? ')) and not _outer_parens(text):
        return '(' + text + ')'
    return text


def _unsigned(text, width):
    n = _int_lit(text)
    if n is not None:
        return str(n % (1 << (8 * width)))
    ty = {1: 'byte', 2: 'ushort', 4: 'uint', 8: 'ulong'}[width]
    return 'unchecked((%s)(%s))' % (ty, text)


def _parity(value, even):
    # PF is even parity of the low byte. Fold two nibbles and look up the
    # resulting four-bit parity in 0x6996 (also works on .NET Standard).
    x = 'unchecked((int)(%s))' % value
    return '((0x6996 >> ((%s ^ (%s >> 4)) & 15)) & 1) %s 0' % (x, x, '==' if even else '!=')


def _carry_test(jump, carry, zero):
    m = Mnemonic
    if carry == 'unknown':
        return carry
    if jump in (m.JBE, m.JA):
        if zero == 'unknown':
            return zero
        carry = '(%s) || (%s)' % (carry, zero)
    return carry if jump in (m.JB, m.JBE) else '!(%s)' % carry


def _shift_test(lift, jump, result, width):
    """Shifts set SF, ZF and PF. Rotates retain them. OF is defined for a one-bit shift."""
    m = Mnemonic
    setter, inputs = lift._flags_mn, lift._flags_inputs
    if not inputs:
        return 'unknown'
    old, amount, *saved = inputs
    count = _int_lit(amount)
    count = None if count is None else count & (63 if width == 8 else 31)
    bits = width * 8
    rotate = setter in (m.ROL, m.ROR)
    if rotate:
        zero, sign, parity = saved[:3]
    elif count == 0:
        return 'unknown'
    else:
        zero, sign = '%s == 0' % result, '%s < 0' % result
        parity = _parity(result, True) if jump in _PARITY_JUMPS else None

    def preserved(previous, current):
        if previous == 'unknown' or current == 'unknown':
            return 'unknown'
        masked = '(unchecked((int)(%s)) & %d)' % (amount, 63 if width == 8 else 31)
        return '(%s == 0 ? (%s) : (%s))' % (masked, previous, current)

    if jump in (m.JE, m.JNE, m.JS, m.JNS, m.JP, m.JNP):
        slot = 2 if jump in _PARITY_JUMPS else 1 if jump in _SIGN_JUMPS else 0
        flag = (zero, sign, parity)[slot]
        if count is None and not rotate:
            flag = preserved(saved[slot], flag) if saved else 'unknown'
        return flag if flag == 'unknown' or jump in (m.JE, m.JS, m.JP) else '!(%s)' % flag
    if count == 0:
        return 'unknown'
    source = _unsigned(old, width)
    if jump in _UNSIGNED_CC:
        if rotate:
            # With byte/word operands, a full turn can still update carry.
            carry = '((%s) & 1) != 0' % result if setter == m.ROL else '(%s) < 0' % result
        elif count is None:
            if width < 4 and not amount.endswith(' & %d' % (bits - 1)):
                return 'unknown'  # CF is undefined for a shift past the operand.
            n = 'unchecked((int)(%s))' % amount
            bit = '(-%s & %d)' % (n, bits - 1) if setter == m.SHL else '((%s - 1) & %d)' % (n, bits - 1)
            carry = '((%s >> %s) & 1) != 0' % (source, bit)
        elif count >= bits:
            return 'unknown'
        else:
            bit = bits - count if setter == m.SHL else count - 1
            carry = '((%s >> %d) & 1) != 0' % (source, bit)
        test = _carry_test(jump, carry, zero)
        if count is None:
            if len(saved) != 4:
                return 'unknown'
            return preserved(_carry_test(jump, saved[3], saved[0]), test)
        return test
    if count != 1:
        return 'unknown'
    if setter == m.SAR:
        overflow = 'false'
    elif setter == m.SHR:
        overflow = '(%s >> %d) != 0' % (source, bits - 1)
    elif setter == m.ROR:
        overflow = '((%s >> %d) ^ (%s & 1)) != 0' % (source, bits - 1, source)
    else:
        overflow = '(((%s ^ (%s << 1)) >> %d) & 1) != 0' % (source, source, bits - 1)
    if jump in (m.JO, m.JNO):
        return overflow if jump == m.JO else '!(%s)' % overflow
    if sign == 'unknown':
        return 'unknown'
    less = '(%s) != (%s)' % (sign, overflow)
    if jump in (m.JLE, m.JG):
        if zero == 'unknown':
            return 'unknown'
        less = '(%s) || (%s)' % (less, zero)
    return less if jump in (m.JL, m.JLE) else '!(%s)' % less


def _arithmetic_test(lift, jump, op, result, width):
    """Carry and signed overflow cannot be reconstructed from the sign alone."""
    m = Mnemonic
    setter = lift._flags_mn
    inputs = getattr(lift, '_flags_inputs', None)
    unsigned = jump in _UNSIGNED_CC
    overflow = jump in (m.JO, m.JNO)
    multiply = setter in (m.IMUL, m.MUL)
    if multiply and jump not in (m.JO, m.JNO, m.JB, m.JAE):
        return 'unknown'  # the other status flags are undefined
    if not inputs or '?' in inputs:
        return 'unknown'
    left, right = inputs[:2]
    carry = inputs[2] if len(inputs) == 3 else 'unknown'
    if unsigned and not multiply:
        zero = '%s == 0' % result
        if setter in (m.INC, m.DEC):
            return _carry_test(jump, carry, zero)
        a = _unsigned(left, width)
        if setter in (m.ADD, m.ADC):
            s = _unsigned(result, width)
            cf = '%s < %s' % (s, a)
            if setter == m.ADC:
                cf += ' || ((%s) && %s == %s)' % (carry, s, a)
            return _carry_test(jump, cf, zero)
        b = _unsigned(right, width)
        if setter == m.SBB:
            return _carry_test(jump, '%s < %s || ((%s) && %s == %s)' % (a, b, carry, a, b), zero)
        return '%s %s %s' % (a, op, b)
    if setter == m.SUB and not overflow:
        return '%s %s %s' % (_compare_operand(left), op, _compare_operand(right))
    # Widen before evaluating to preserve OF (signed comparisons use SF xor OF).
    cast = {1: 'sbyte', 2: 'short', 4: 'int', 8: 'long'}[width]
    wide = 'long' if width <= 4 else 'System.Numerics.BigInteger'
    if setter == m.MUL:
        cast = 'uint' if width == 4 else 'ulong'
        if width == 4:
            wide = 'ulong'
    operator = '*' if multiply else '+' if setter in (m.ADD, m.INC, m.ADC) else '-'
    extra = f' {operator} (({carry}) ? 1 : 0)' if setter in (m.ADC, m.SBB) else ''
    full = f'unchecked(({wide})({cast})({left}) {operator} ({cast})({right}){extra})'
    if overflow or multiply:
        test = '!=' if jump in (m.JO, m.JB) else '=='
        return f'{full} {test} unchecked(({cast})({result}))'
    return '%s %s 0' % (full, op)


def compare_text(lift, mn, op, lt, rt):
    """Render the same EFLAGS predicate for jumps, SETcc and CMOVcc."""
    m = Mnemonic
    jump = _SET_AS_J.get(mn, _CMOV_AS_J.get(mn, mn))
    setter = getattr(lift, '_flags_mn', None)
    width = getattr(lift, '_flags_width', None) or 4
    if lt == '?' or rt == '?':
        return 'unknown'
    lhs = (getattr(lift, 'flags', None) or (None, None))[0]
    if lhs and lhs.ty and not lhs.ty[1] & (1 << 29) and setter in (m.CMP, m.TEST):
        te = (lhs.ty[1] >> 16) & 255
        if te == 2 and rt in ('0', '1', 'null') and op in ('==', '!='):
            value = bit_condition(lt) or lt
            return _paren(value) if (op == '==') == (rt == '1') else '!' + _paren(value)
        if te == 0x11 and _int_lit(rt) is not None:
            from il2cpp.boolmask import enum_storage
            member = lift._fimm(rt, lhs.ty) if op in ('==', '!=') else rt
            if member != rt:
                rt = member
            elif enum_storage(lift, lhs.ty) and (rt != '0' or op not in ('==', '!=')):
                cast = {1: 'sbyte', 2: 'short', 4: 'int', 8: 'long'}[width]
                lt = f'unchecked(({cast})({lt}))'
    lt, rt = _compare_operand(lt), _compare_operand(rt)
    if setter in _FLOAT_SETTERS:
        # COMIS sets CF, ZF and PF together on unordered inputs. Keep the
        # ordered comparison explicit when the structurer inverts the edge.
        if jump in (m.JA, m.JAE, m.JB, m.JBE):
            inverse = {'<': '>=', '<=': '>'}
            return '(%s %s %s) == %s' % (lt, inverse.get(op, op), rt, 'false' if op in inverse else 'true')
        if jump in (m.JO, m.JS, m.JL, m.JNO, m.JNS, m.JGE):
            return 'true' if jump in (m.JNO, m.JNS, m.JGE) else 'false'
        if jump in (m.JG, m.JLE):
            op = '!=' if jump == m.JG else '=='
        parity = flag_cond(setter, _JP_MN, lt, rt)
        if parity and op in ('==', '!='):
            eq = '(%s == %s || %s)' % (lt, rt, parity)
            return eq if op == '==' else '!' + eq
    if setter in (m.SHL, m.SHR, m.SAR, m.ROL, m.ROR):
        return _shift_test(lift, jump, lt, width)
    if setter == m.CMP and (jump in _SIGN_JUMPS or jump in _PARITY_JUMPS or jump in (m.JO, m.JNO)):
        if rt == 'null':
            return 'unknown'
        ty = {1: 'sbyte', 2: 'short', 4: 'int', 8: 'long'}[width]
        diff = f'unchecked(({ty})(({lt}) - ({rt})))'
        if jump in _SIGN_JUMPS:
            return '%s %s 0' % (diff, '<' if jump == m.JS else '>=')
        if jump in _PARITY_JUMPS:
            return _parity(diff, jump == m.JP)
        # Signed subtraction overflows iff the operand signs differ and
        # the sign of the wrapped difference differs from the minuend's.
        return '(((%s) ^ (%s)) & ((%s) ^ %s)) %s 0' % (lt, rt, lt, diff, '<' if jump == m.JO else '>=')
    if jump in _PARITY_JUMPS and (setter in _SIGN_SETTERS or setter == m.TEST):
        return _parity(lt, jump == m.JP)
    if (setter in (m.IMUL, m.MUL) or
            setter in (m.ADD, m.SUB, m.INC, m.DEC, m.NEG, m.ADC, m.SBB) and
            (jump in (m.JO, m.JNO) or op in ('<', '<=', '>', '>='))):
        return _arithmetic_test(lift, jump, op, lt, width)
    if setter in (m.BT, m.BTR, m.BTS, m.BTC):
        if jump not in (m.JB, m.JAE):
            return 'unknown'
        return '%s %s 0' % (lt, '!=' if jump == m.JB else '==')
    if setter in (m.BSF, m.BSR) and op not in ('==', '!='):
        return 'unknown'
    if setter in (m.TEST, m.AND, m.OR, m.XOR, m.POPCNT):
        if jump in (m.JO, m.JNO):
            return 'true' if jump == m.JNO else 'false'
        if setter == m.POPCNT:
            if jump in (m.JS, m.JP, m.JL, m.JNS, m.JNP, m.JGE):
                return 'true' if jump in (m.JNS, m.JNP, m.JGE) else 'false'
            if jump in (m.JG, m.JLE):
                op = '!=' if jump == m.JG else '=='
        if jump in _UNSIGNED_CC:
            if op in ('<', '>='):
                return 'false' if op == '<' else 'true'
            op = '!=' if op == '>' else '=='
    elif jump in _UNSIGNED_CC:
        if setter != m.CMP:
            return 'unknown'
        lt, rt = _unsigned(lt, width), _unsigned(rt, width)
    if op is None:
        return flag_cond(setter, jump, lt, rt) or 'unknown'
    return '%s %s %s' % (lt, op, rt)


ARG_XMM = ['XMM0', 'XMM1', 'XMM2', 'XMM3']

# Il2CppClass field offsets for this Unity generation (6000.0 / metadata v31, x64).
# KLASS_VTABLE is the trailing VirtualInvokeData[] -- NOT the same as
# KLASS_STATIC_FIELDS; treating them as one offset shifts every virtual call by
# 8 slots. Verified two ways on Unity 6000.0.69f1: TextMeshProUGUI.set_text is
# vtable slot 66 and is called through [klass+0x558] (0x558 - 66*16 = 0x138),
# and 0x138 keeps 343/349 observed call sites inside the receiver's
# vtable_count where 0xB8 keeps only 247.
KLASS_STATIC_FIELDS = 0xB8
KLASS_INITIALIZED = 0xE4
KLASS_VTABLE = 0x138
# Il2CppClass_1.element_class: image@0, gc_desc@8, name@16, namespaze@24,
# byval_arg@32 (16 bytes: pointer + bits + padding), this_arg@48 (16
# bytes), element_class@64. For an array klass this is the element type's
# klass; for any other klass it is NULL, which is why the fold in
# `_elem_klass_name` requires an array-typed base. Same Unity 6000.0/v31
# calibration as the offsets above.
KLASS_ELEMENT_CLASS = 0x40

# instructions that store to a memory destination, and the C# operator for the
# read-modify-write forms (`add [this+0x20], 11`)
if HAVE_ICED:
    STORE_MNEMONICS = {
        Mnemonic.MOV, Mnemonic.MOVSS, Mnemonic.MOVSD, Mnemonic.MOVUPS,
        Mnemonic.MOVAPS, Mnemonic.MOVUPD, Mnemonic.MOVAPD, Mnemonic.MOVQ,
        Mnemonic.MOVD, Mnemonic.MOVDQA, Mnemonic.MOVDQU,
    }
    RMW_OPS = {
        Mnemonic.ADD: '+', Mnemonic.SUB: '-',
        Mnemonic.AND: '&', Mnemonic.OR: '|', Mnemonic.XOR: '^',
        Mnemonic.SHL: '<<', Mnemonic.SHR: '>>', Mnemonic.SAR: '>>',
        Mnemonic.ADDSS: '+', Mnemonic.ADDSD: '+', Mnemonic.SUBSS: '-',
        Mnemonic.SUBSD: '-', Mnemonic.MULSS: '*', Mnemonic.MULSD: '*',
        Mnemonic.DIVSS: '/', Mnemonic.DIVSD: '/',
        Mnemonic.INC: '++', Mnemonic.DEC: '--',
        Mnemonic.ADC: '+', Mnemonic.SBB: '-', Mnemonic.NEG: '-', Mnemonic.NOT: '~',
    }
else:
    STORE_MNEMONICS = set()
    RMW_OPS = {}

