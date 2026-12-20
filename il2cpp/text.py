from il2cpp.prelude import *  # noqa: F401,F403

GPRS = ['RAX', 'RCX', 'RDX', 'RBX', 'RSP', 'RBP', 'RSI', 'RDI'] + [f'R{i}' for i in range(8, 16)]


def _gpr_aliases():
    for register in GPRS:
        stem = register[1:]
        if stem.isdigit():
            for suffix in ('D', 'W', 'B', 'L'):
                yield register + suffix, register
        else:
            yield 'E' + stem, register
            yield stem, register
            if stem.endswith('X'):
                yield stem[0] + 'H', register
                stem = stem[0]
            yield stem + 'L', register


GPR_ALIAS = dict(_gpr_aliases())
_SIMD = {f'{prefix}MM{i}': f'XMM{i}' for prefix in 'XYZ' for i in range(32)}


def _build_reg_canon() -> dict:
    if not HAVE_ICED:
        return {}
    names = {r: r for r in GPRS}
    names.update(GPR_ALIAS)
    names.update(_SIMD)
    return {getattr(IReg, name): reg for name, reg in names.items() if hasattr(IReg, name)}


REG_CANON = _build_reg_canon()


def reg_name(r) -> str:
    name = REG_CANON.get(r)
    if name:
        return name
    if not r:
        return '?'
    name = str(r).rpartition('.')[-1]
    if name in ('NONE', '0'):
        return '?'
    return GPR_ALIAS.get(name) or _SIMD.get(name, name)


# identifier tokens that contain IL-only characters (`<>c`, `<Foo>d__13`,
# `<>9__0_0`, `<P>k__BackingField`); C# can express none of them, even as
# verbatim identifiers, so the file writer mangles `<`/`>` to `_`. The
# match requires a word boundary before the `<` and no trailing word char
# after the `>` run, so `a < b` comparisons and generics like
# `Foo<int>` are untouched.
MANGLED_IDENT_RX = re.compile(
    r'(?<![\w`])<?<[\w.`]+(?:`\d+)?>[\w`]*(?:\|[\w`]+)*(?:>[\w`]+)?'
    r'|<>[\w`]*(?:\|[\w`]+)*')


# String/char literals and comments are blanked by one precompiled scanner
# (it replaces two copies of a character loop, dec/highlevel.py and
# dec/textpass.py). Alternation order is load-bearing: comments come
# before quotes, so a quote inside `//` or `/* */` never opens a literal,
# and the closed block comment precedes the one left open. Each quoted
# branch is an unrolled loop with an optional closer, so it takes exactly
# what the old loop took -- up to the matching quote, else to end of line --
# and has no shorter parse to backtrack into (`@"a""` stays one
# unterminated verbatim string, not `@"a"` plus a stray quote).
_MASK_RX = re.compile(
    r'//[^\r\n\x85\u2028\u2029]*'
    r'|/\*.*?\*/'
    r'|(?P<open>/\*.*)'
    r'|@"[^"]*(?:""[^"]*)*"?'
    r'|"[^"\\]*(?:\\.?[^"\\]*)*"?'
    r"|'[^'\\]*(?:\\.?[^'\\]*)*'?",
    re.S)


def mask_literals(line, in_block_comment):
    """Blank string/char literals and comments with NULs, same length.

    Returns `(masked, in_block_comment)`. `masked` is exactly as long as
    `line` and keeps every code character at its original offset, so spans
    found on it index the original line. The flag reports that the line
    ended inside a `/* */` comment; thread it into the next line's call. A
    block comment already open on entry is blanked through its `*/` and the
    scan resumes after it.

    `_rename_locals` collected and substituted vN/tN/s_XX tokens over
    the whole line, so a literal carrying such a token was rewritten
    (the ADO.NET diffgram namespace rendered `...-obj83`) and a
    literal-only token shifted the numbering. Masking keeps token
    spans aligned with the original line while the scanners only
    ever see code.

    A backslash that ends an unterminated literal is consumed with it; the
    old loop skipped two characters there and returned a mask one NUL
    longer than the line (no such line exists in the r11 tree).
    """
    if not in_block_comment and '"' not in line and "'" not in line and '/' not in line:
        return line, False
    start = 0
    if in_block_comment:
        j = line.find('*/')
        if j < 0:
            return '\x00' * len(line), True
        start = j + 2
    out = ['\x00' * start] if start else []
    pos = start
    opened = False
    for m in _MASK_RX.finditer(line, start):
        s, e = m.span()
        if s > pos:
            out.append(line[pos:s])
        out.append('\x00' * (e - s))
        pos = e
        if m.lastgroup == 'open':
            opened = True
    if pos < len(line):
        out.append(line[pos:])
    return ''.join(out), opened


def masked_lines(lines):
    """Keep source offsets and carry block comments across statement boundaries."""
    comment = False
    for line in lines:
        code, comment = mask_literals(line, comment)
        yield code


def sub_code(rx, rep, line, masked=None):
    """Replace matches that start in code, preserving original argument text."""
    if isinstance(rx, str):
        if rx not in line:
            return line
        rx = re.compile(re.escape(rx))
    if masked is None:
        masked = mask_literals(line, False)[0]
    if '\0' not in masked:
        return rx.sub(rep, line)
    def replace(m):
        if masked[m.start()] == '\0':
            return m[0]
        return m.expand(rep) if isinstance(rep, str) else rep(m)
    return rx.sub(replace, line)


_IDENTIFIER = re.compile(r'(?<![\w.])[A-Za-z_]\w*\b')


def qualified(masked, pos):
    """Member names can follow whitespace or comments after their separator."""
    while pos and (masked[pos - 1].isspace() or masked[pos - 1] == '\0'):
        pos -= 1
    return masked.endswith(('.', '->', '::'), 0, pos)


def rename_tokens(line, masked, names, tokens=_IDENTIFIER):
    """Rename local references, keeping comments, literals and qualified members intact."""
    def replace(match):
        new = names.get(match[0])
        if new is None:
            return match[0]
        if qualified(masked, match.start()):
            return match[0]
        return new
    return sub_code(tokens, replace, line, masked)


def _brace_scan(line):
    """(leading_closers, opens, closes) for one line, skipping braces that
    live inside string/char literals or a `//` comment tail. `leading_closers`
    counts `}` that appear before any other non-space token, which is what
    makes `} else {` and `});` dedent to the level of their opener."""
    opens = closes = lead = 0
    seen_other = False
    i = 0
    n = len(line)
    while i < n:
        c = line[i]
        if c == '/' and i + 1 < n and line[i + 1] == '/':
            break
        if c in '"\'':
            q = c
            i += 1
            while i < n:
                if line[i] == '\\':
                    i += 2
                    continue
                if line[i] == q:
                    break
                i += 1
            seen_other = True
        elif c == '{':
            opens += 1
            seen_other = True
        elif c == '}':
            closes += 1
            if not seen_other:
                lead += 1
        elif not c.isspace():
            seen_other = True
        i += 1
    return lead, opens, closes


def reindent(content, unit='    '):
    """Re-lay every line at its true brace depth.

    Emitters that thread an `indent` string through nested calls drift by a
    level whenever one construct forgets to deepen it, and the result reads
    as a body sitting outside its own braces. Depth is a property of the
    text, so recompute it from the text and stop threading it.

    Idempotent on already-correct files. Bails out unchanged if the braces
    do not balance or a string literal spans a line break -- a formatter is
    never worth corrupting output for."""
    lines = content.split('\n')
    for l in lines:
        # an unterminated literal means the naive per-line scan is unsafe
        q = 0
        i = 0
        while i < len(l):
            if l[i] == '\\':
                i += 2
                continue
            if l[i] in '"\'':
                q += 1
            i += 1
        if q % 2:
            return content
    out = []
    depth = 0
    for raw in lines:
        s = raw.strip()
        if not s:
            out.append('')
            continue
        lead, opens, closes = _brace_scan(s)
        depth -= lead
        if depth < 0:
            return content
        out.append(unit * depth + s)
        depth += opens - (closes - lead)
        if depth < 0:
            return content
    if depth != 0:
        return content
    return '\n'.join(out)


def va_in(t, ip, end):
    return ip < t <= end


def sign_of(v, ins):
    return v


def rty_has_value(lifter, rty):
    if rty is None:
        return False
    return ((rty[1] >> 16) & 0xFF) != 0x01


def imm_of(ins, opnd=1) -> int:
    try:
        v = ins.immediate(opnd)
    except Exception:
        return 0
    if v > 0x7FFFFFFFFFFFFFFF:
        v -= 1 << 64
    return v


def sdisp(d):
    """Sign-extend a memory displacement from its unsigned 64-bit encoding:
    stack offsets arrive as 0xffffffffffffffe8, meaning -0x18."""
    if d > 0x7FFFFFFFFFFFFFFF:
        d -= 1 << 64
    return d


def disp_add(d):
    """Render a displacement as `+ 0xNN` / `- 0xNN` for `*(base ...)` text."""
    d = sdisp(d)
    if d < 0:
        return '- %#x' % -d
    return '+ %#x' % d


# ---- arithmetic rendering: folding + precedence-aware parentheses --------
_BIN_PREC = {'|': 1, '^': 2, '&': 3, '<<': 4, '>>': 4,
             '+': 5, '-': 5, '*': 6, '/': 6, '%': 6}
_ATOM_PREC = 99


def _term_up(s, mul=False):
    """Guard a text substituted into a `X*N`-style address template
    (`*(%s + %s*%d ...)`): an operator that binds looser than `*`
    must be parenthesized or `v + 2*8` silently means `v + (2*8)`
    instead of `(v + 2)*8`. mul=True also guards `+`/`-`, the
    operators the *index* position sits next to. Atomic tokens and
    already-fully-parenthesized texts pass through untouched."""
    if not s:
        return s
    if _outer_parens(s):
        return s
    loose = '[|^&<>?:+-]' if mul else '[|^&<>?:]'
    if mul and s.startswith("new ") or re.search(loose, s):
        return '(%s)' % s
    return s


def _int_lit(t):
    """Decode simple integer tokens and the integral 0f/1d forms used by the lifter."""
    if not t or t[0] not in '+-0123456789':
        return None
    if t[-1] in 'lLuU':
        t = t[:-2] if t[-2:].lower() in ('ul', 'lu') else t[:-1]
    elif t[-1] in 'dDfF' and not t.lstrip('+-').startswith(('0x', '0X')):
        # D and F are digits in a hexadecimal literal.
        t = t[:-1]
    try:
        return int(t, 0)
    except ValueError:
        return None


def _deref_spans_all(s):
    """True when s is already a deref of its WHOLE self: `*(...)` or
    `*(...)[i]`. Nesting-aware, unlike a `[^)]*` regex."""
    if not s.startswith('*'):
        return False
    rest = s[1:]
    if _paren_spans_all(rest):
        return True
    m = re.match(r'^(.*)(\[[^\[\]]*\])$', rest, re.S)
    return bool(m) and _paren_spans_all(m.group(1))


_WIDE_TWIN_CASTS = frozenset((
    'short', 'int', 'long', 'ushort', 'uint', 'ulong',
    'float', 'double', 'char', 'bool', 'byte', 'sbyte'))


def _canon_wide_cast(s):
    """`((T*)inner)[0]` -> `*(inner)` for primitive pointer casts.

    Fix 102 renders raw native-width stores width-preserving while the
    write-barrier twin still renders raw, so the twin comparison meets
    on the raw spelling. Recursive: a width cast can wrap a byte-cast
    read (`((uint*)((byte*)b + 0x10)[0] + N)[0]`). Anything unparseable
    passes through unchanged; non-cast parens never match (the `*`
    before `)` is required).
    """
    out = []
    i, n = 0, len(s)
    while i < n:
        m = None
        if s.startswith('((', i):
            m = re.match(r'\(\(([A-Za-z_][\w$]*)\*\)', s[i:])
            if m is not None and m.group(1) not in _WIDE_TWIN_CASTS:
                m = None
        if m is not None:
            k = i + m.end()
            depth, j = 0, k
            while j < n:
                if s[j] == '(':
                    depth += 1
                elif s[j] == ')':
                    if depth == 0:
                        break
                    depth -= 1
                j += 1
            if j < n and s.startswith('[0]', j + 1):
                inner = s[k:j]
                # fix 124: the wide spelling byte-addresses its offset,
                # `((T*)((byte*)E + N))[0]`; the raw twin is `*(E + N)`.
                if inner.startswith('((byte*)') and _paren_spans_all(inner):
                    inner = inner[len('((byte*)'):-1]
                out.append('*(' + _canon_wide_cast(inner) + ')')
                i = j + 4
                continue
        out.append(s[i])
        i += 1
    return ''.join(out)

def _norm_twin(s):
    """Whitespace/radix-normalized statement text for plain-store vs
    write-barrier twin comparison: the same native write renders once as
    `*(v + i*8 + 0x20) = x;` (memory operand) and once as `*(v + i * 8 +
    32) = x;` (lea/add-chain address) -- same target, two spellings."""
    if not s:
        return s
    s = re.sub(r'\s+', '', s)
    s = _canon_wide_cast(s)

    def hexlit(m):
        s = m.group(0).lstrip('0') or '0'
        v = int(s, 0)
        return '%#x' % v if v > 9 else str(v)

    return re.sub(r'(?<![\w.])\d+(?![\w.])', hexlit, s)


def _outer_parens(t):
    """True when t's first '(' matches its last ')' -- the whole text is one
    parenthesised group (string literals respected, so casts and call
    arguments like `(int)(x)` / `Foo(a, b)` never qualify)."""
    if len(t) < 2 or t[0] != '(' or t[-1] != ')':
        return False
    depth = 0
    for i, ch in enumerate(mask_literals(t, False)[0]):
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
            if not depth:
                return i == len(t) - 1
    return False


_paren_spans_all = _outer_parens  # public compatibility name


def _has_top_ternary(t):
    if '?' not in t or ':' not in t:
        return False
    depth = 0
    seen_q = False
    for i, ch in enumerate(mask_literals(t, False)[0]):
        if ch in '([{':
            depth += 1
        elif ch in ')]}':
            depth -= 1
        elif not depth and ch == '?' and t[i + 1:i + 2] not in ('.', '?', '[') and t[i-1:i] != '?':
            seen_q = True
        elif not depth and ch == ':' and seen_q:
            return True
    return False


def bit_condition(text):
    """Extract the one predicate materialized as an integer by SETcc."""
    suffix = ' ? 1 : 0)'
    if not text or not text.endswith(suffix) or not _outer_parens(text):
        return None
    predicate = text[1:-len(suffix)]
    if predicate and not _has_top_ternary(predicate):
        return predicate
    return None


def strip_outer(t):
    """Remove one redundant outermost paren layer (statement-level RHS).
    Never strips a layer that's protecting a top-level ternary: `?:` binds
    looser than everything else, so once this text is embedded as an
    OPERAND elsewhere (not every caller is statement-level -- the
    conditional-branch builder composes `lt OP rhs` from it), `(cond ? a :
    b) OP c` and `cond ? a : b OP c` are different expressions. Found
    live: a CMOV-derived ternary losing its parens there and reading as
    `if (cond ? a : b <= null)` -- parses as `cond ? a : (b <= null)`, not
    `(cond ? a : b) <= null` -- batch 27."""
    while _outer_parens(t) and not _has_top_ternary(t[1:-1]):
        t = t[1:-1].strip()
    return t


def _bin_txt(a_txt, ap, op, b_txt, bp):
    """Compose `a op b` with precedence-aware grouping: a left operand
    groups only below the operator's precedence (left associativity lets
    equal precedence shed), a right operand groups at or below it
    (`a - (b - c)` is not `a - b - c`). ap/bp are the operands' own
    operator precedences (_ATOM_PREC for anything not built here)."""
    p = _BIN_PREC[op]
    if ap < p:
        if not _outer_parens(a_txt):
            a_txt = '(' + a_txt + ')'
    elif _outer_parens(a_txt) and not _has_top_ternary(a_txt[1:-1]):
        a_txt = a_txt[1:-1].strip()
    if bp <= p:
        if not _outer_parens(b_txt):
            b_txt = '(' + b_txt + ')'
    elif _outer_parens(b_txt) and not _has_top_ternary(b_txt[1:-1]):
        b_txt = b_txt[1:-1].strip()
    return '%s %s %s' % (a_txt, op, b_txt)


def _fold_bin(a_txt, ap, op, b_txt, bp, width=8):
    """Fold what composition-time constant arithmetic allows: negative
    immediates normalise to a flipped operator (`x + -1` -> `x - 1`),
    literal-literal pairs evaluate, and the algebraic identities against
    0/1 drop out. Returns (text, prec) or None to keep the general path."""
    va, vb = _int_lit(a_txt), _int_lit(b_txt)
    flipped = op in ('+', '-') and vb is not None and -(1 << (width * 8 - 1)) < vb < 0
    if flipped:
        op = '-' if op == '+' else '+'
        vb = -vb
        b_txt = str(vb)
    if va is not None and vb is not None:
        try:
            if op == '+':
                r = va + vb
            elif op == '-':
                r = va - vb
            elif op == '*':
                r = va * vb
            elif op == '&':
                r = va & vb
            elif op == '|':
                r = va | vb
            elif op == '^':
                r = va ^ vb
            elif op == '<<':
                r = va << (vb & (63 if width == 8 else 31))
            elif op == '>>':
                r = va >> (vb & (63 if width == 8 else 31))
            elif op in ('/', '%'):
                if not vb:
                    return None
                q = (abs(va) // abs(vb)) * (-1 if (va < 0) != (vb < 0) else 1)
                r = q if op == '/' else va - q * vb
            else:
                r = None
        except Exception:
            r = None
        if r is not None:
            sign = 1 << (width * 8 - 1)
            r = (r + sign) % (sign * 2) - sign
            return str(r), _ATOM_PREC
    # identities: x op 0 / x op 1 / x * 0 ...
    if a_txt != b_txt:
        if op in ('+', '-', '|') and b_txt in ('0', '0f', '0d'):
            return a_txt, ap
        if op in ('^', '<<', '>>') and b_txt == '0':
            return a_txt, ap
        if op == '&' and b_txt in ('0', '-1'):
            return ('0', _ATOM_PREC) if b_txt == '0' else (a_txt, ap)
        if op == '*' and b_txt in ('1', '1f', '1d'):
            return a_txt, ap
        if op == '*' and b_txt in ('0', '0f', '0d'):
            return '0', _ATOM_PREC
        if op == '/' and b_txt in ('1', '1f', '1d'):
            return a_txt, ap
        if op in ('+', '|') and a_txt in ('0', '0f', '0d'):
            return b_txt, bp
        if op == '*' and a_txt in ('0', '0f', '0d'):
            return '0', _ATOM_PREC
        if op == '*' and a_txt in ('1', '1f', '1d'):
            return b_txt, bp
        if op == '-' and a_txt == '0' and vb is not None:
            return str(-vb), _ATOM_PREC
    if flipped:
        return _bin_txt(a_txt, ap, op, b_txt, bp), _BIN_PREC[op]
    return None


# ----------------------------------------------------------------------------
# C# emitter
# ----------------------------------------------------------------------------

# CLI member accessibility (MethodAttributes/FieldAttributes low 3 bits)
