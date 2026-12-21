import re
import struct
from functools import lru_cache

from il2cpp.common import _SYS_CSHARP, csharp_type_name

_NONASCII_RX = re.compile(r'[^\x00-\x7f]+')


def _escape_unicode(m):
    """Escape each code point separately so distinct Unicode names retain their identity."""
    return ''.join('_u%04x' % ord(ch) for ch in m.group(0))


@lru_cache(maxsize=131072)
def sanitize(n: str) -> str:
    if not n:
        return '_'
    n = n.replace('`', '_').replace('-', '_')
    if not n.isascii():
        n = _NONASCII_RX.sub(_escape_unicode, n)
    n = re.sub(r'[^A-Za-z0-9_.<>-]', '_', n)
    if re.match(r'^\d', n):
        return '_' + n
    return n


def emit_ident(n: str) -> str:
    """Use the declaration’s escaped spelling for non-ASCII references.

    Keep ASCII names intact here. Later passes handle generated names and keyword escaping in
    their syntactic context.
    """
    if n.isascii():
        return n
    return safe_ident(sanitize(n))


CSHARP_KEYWORDS = frozenset("""abstract as async await base bool break byte case catch char checked class
const continue decimal default delegate do double dynamic else enum event explicit extern false
finally fixed float for foreach goto if implicit in int interface internal is lock long
nameof namespace new null object operator out override params private protected public readonly
ref return sbyte sealed short sizeof stackalloc static string struct switch this throw
true try typeof uint ulong unchecked unsafe ushort using virtual void volatile while yield
""".split())


def safe_ident(n: str) -> str:
    s = sanitize(n)
    return s if s not in CSHARP_KEYWORDS else s + '_'


@lru_cache(maxsize=32768)
def source_path(path: str) -> str:
    """Spell raw namespace and TypeDef segments the same way as declarations."""
    if not path:
        return ''
    return '.'.join(safe_ident(part) for part in path.split('.'))


def method_ident(name: str) -> str:
    head, _, member = name.lstrip('.').rpartition('.')
    return (sanitize_qualifier(csharp_type_name(head)) + '.' if head else '') + safe_ident(member)


def type_ident(full: str) -> str:
    return _SYS_CSHARP.get(full) or source_path(full)


def sanitize_qualifier(s: str) -> str:
    """sanitize() for explicit-interface qualifiers (`A.B.IFoo<T, U[]>`):
    generic structure (``<>[],``) survives while every identifier segment
    is sanitized. Plain sanitize() would eat the commas and brackets
    (`KeyValuePair<TKey, TValue>` -> `KeyValuePair<TKey__TValue>`, `T[]`
    -> `T__`), which no longer resolve to the implemented interface."""
    out = []
    cur = []
    def flush():
        if cur:
            out.append(sanitize(''.join(cur)))
            del cur[:]
    skip_spaces = False
    for ch in s:
        if ch == ' ':
            if skip_spaces:
                continue
            flush()
            skip_spaces = True
            continue
        skip_spaces = False
        if ch == ',':
            flush()
            out.append(', ')
            skip_spaces = True
        elif ch in '<>()[].*?&':
            flush()
            out.append(ch)
        else:
            cur.append(ch)
    flush()
    return ''.join(out)


def _repr_special_float(v, ty):
    """inf/nan have no literal form in C# — repr() would emit `inf.0d`/`nanf`,
    neither of which lexes. float/double expose them as const fields."""
    if v != v:
        return ty + '.NaN'
    if v == float('inf'):
        return ty + '.PositiveInfinity'
    if v == float('-inf'):
        return ty + '.NegativeInfinity'
    return None


def repr_f32(v):
    sp = _repr_special_float(v, 'float')
    if sp is not None:
        return sp
    try:
        orig = struct.unpack('<I', struct.pack('<f', v))[0]
    except Exception:
        s = repr(v)
        return s + 'f' if ('.' in s or 'e' in s or 'E' in s) else s + '.0f'
    best = None
    for prec in (1, 2, 3, 4, 5, 6, 7, 8, 9):
        s = format(v, '.' + str(prec) + 'g')
        try:
            bits = struct.unpack('<I', struct.pack('<f', float(s)))[0]
        except (ValueError, OverflowError, struct.error):
            continue
        if bits != orig:
            continue
        # shortest wins; ties prefer fixed point over exponent
        # (`10000` over `1e+04` -- the exponent form is never what
        # source says at equal length), then fewer digits.
        key = (len(s), 'e' in s.lower(), prec)
        if best is None or key < best[0]:
            best = (key, s)
    if best is None:
        s = repr(v)
    else:
        s = best[1]
    return s + 'f' if ('.' in s or 'e' in s or 'E' in s) else s + '.0f'


def repr_f64(v):
    sp = _repr_special_float(v, 'double')
    if sp is not None:
        return sp
    s = repr(v)
    return s + 'd' if ('.' in s or 'e' in s) else s + '.0d'


def reserve_name(used, stem, key=str.casefold):
    """Reserve the actual spelling too: a generated Foo_2 may be a later input."""
    base = key(stem)
    n = used.get(base, 0) + 1
    name = stem if n == 1 else '%s_%d' % (stem, n)
    while key(name) in used:
        n += 1
        name = '%s_%d' % (stem, n)
    used[base] = n
    used[key(name)] = 1
    return name
