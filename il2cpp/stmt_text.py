from il2cpp.prelude import *  # noqa: F401,F403
from il2cpp.text import _outer_parens, mask_literals


def _rsplit_op(text, op):
    """Find a comparison only if it governs the entire condition."""
    if op not in text:
        return None
    depth = 0
    found = None
    code = mask_literals(text, False)[0]
    for i, ch in enumerate(code):
        if ch in '([{':
            depth += 1
        elif ch in ')]}':
            depth -= 1
            if depth < 0:
                return None
        elif not depth:
            if ch in '&|^?:':
                return None
            if i and code[i - 1] == ' ' and code.startswith(op + ' ', i):
                found = i
    return found if not depth else None


def _fix_cond_line(line, dec):
    m = _CONDHEAD_RX.match(line)
    if m and m[2].startswith('!('):
        return '%s (%s)%s' % (m[1], dec._simplify_cond(m[2]), m[3])
    return line


_CONDHEAD_RX = re.compile(r'^(if|while) \((.*)\)(;?)$')
_DOWHILE_RX = re.compile(r'^\} while \((.*)\);$')


def _cond_dewrap(ln):
    """Strip REDUNDANT fully-wrapping parens from an if/while condition
    head -- `if (((X != null)))` -> `if (X != null)`, `if (!((X)))` ->
    `if (!(X))`. The fold family stacks these late: op_Equality/
    op_Inequality replacements always paren-wrap, and they run in
    _final_text AFTER render's condition fixing, so the cleanup has to
    live after them (fix 44c). An outermost wrap is always redundant in
    a condition head; an operand of `!` keeps its one required pair.
    Literal-aware via _paren_wraps_whole; never touches a line that is
    not an exact head shape (indentation-aware -- _final_text sees the
    rendered, indented lines)."""
    stripped = ln.lstrip()
    indent = ln[:len(ln) - len(stripped)]
    m = _CONDHEAD_RX.match(stripped)
    if m:
        return indent + '%s (%s)%s' % (m.group(1),
                                       _dewrap_cond(m.group(2)), m.group(3))
    m = _DOWHILE_RX.match(stripped)
    if m:
        return indent + '} while (%s);' % _dewrap_cond(m.group(1))
    return ln


def _dewrap_cond(c):
    for _ in range(4):
        if c[:1] == '(' and c[-1:] == ')' \
                and _outer_parens(c):
            c = c[1:-1]
        elif c.startswith('!(') and c.endswith(')') \
                and c[2:-1][:1] == '(' and c[2:-1][-1:] == ')' \
                and _outer_parens(c[2:-1]):
            c = '!(%s)' % c[3:-2]
        else:
            break
    return c


def _split_top(text):
    parts = []
    depth = start = 0
    for i, ch in enumerate(mask_literals(text, False)[0]):
        if ch in '([{':
            depth += 1
        elif ch in ')]}':
            depth -= 1
        elif ch == ',' and not depth:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts
