from il2cpp.prelude import *  # noqa: F401,F403
from il2cpp.expr import _acc_close
from il2cpp.names import _NONASCII_RX, _escape_unicode
from il2cpp.stmt_text import _fix_cond_line, _rsplit_op
from il2cpp.text import _ATOM_PREC, _fold_bin, _has_top_ternary, _outer_parens, mask_literals as _mask_line_spans, sub_code


_BEFORE_DEREF = re.compile(r'(?:\b(?:return|throw)|\((?:s?byte|u?short|u?int|u?long|char|float|double|[\w.:<>\[\],]+\*+)\))$')
_POINTER_CAST = re.compile(r'\([A-Za-z_][\w.:<>\[\], ?]*\*+\)')


def _unary_star(code, at):
    before = code[:at].rstrip(' \t\0')
    return not before or before[-1] in '=,;:({[!~+-*/%&|^?<>' or _BEFORE_DEREF.search(before)


def _needs_unsafe_block(lines):
    comment = False
    for line in lines:
        if not comment and '*' not in line and '->' not in line:
            continue
        code, comment = _mask_line_spans(line, comment)
        if ('->' in code or 'stackalloc ' in code or _POINTER_CAST.search(code) or
                any(_unary_star(code, m.start()) for m in re.finditer(r'\*\(', code))):
            return True
    return False


class _TextPassMixin:
    # Negating an ordered relation also admits NaN. Only equality is invertible.
    NEG = {'==': '!=', '!=': '=='}

    @classmethod
    def _simplify_cond(cls, c: str) -> str:
        c = c.strip()
        if not c.startswith('!(') or not _outer_parens(c[1:]):
            return c
        inner = c[2:-1].strip()
        if inner.startswith('!'):
            operand = inner[1:].strip()
            if _outer_parens(operand):
                return operand[1:-1].strip()
            if re.fullmatch(r'@?\w+(?:\.@?\w+)*', operand):
                return operand
        for op, neg in cls.NEG.items():
            idx = _rsplit_op(inner, op)
            if idx is not None:
                lhs, rhs = inner[:idx].strip(), inner[idx + len(op):].strip()
                if lhs and rhs:
                    return '%s %s %s' % (lhs, neg, rhs)
        return c

    _LIT = r'-?(?:0[xX][0-9a-fA-F]+|\d+)'
    FOLD_RE = re.compile(rf'\(({_LIT}) ([+*/%&|^-]|<<|>>) ({_LIT})\)(?![\w.\[])')
    ZEXT_RE = re.compile(rf'\(({_LIT}) & (0[xX][0-9a-fA-F]+)/\*z\*/\)(?![\w.\[])')
    SUB_CMP_RE = re.compile(
        rf'\b(num\d+)((?: - {_LIT})+) (==|!=) ({_LIT})(?=\s*(?:[);,]|&&|\|\||$))')
    _SUB_CMP_TERM_RE = re.compile(rf' - ({_LIT})')

    @staticmethod
    def _grouping(m):
        # A call, cast, condition head or unary minus needs its own parentheses.
        left = m.string[:m.start()].rstrip()
        return not left or left[-1] in '([,=|&^?:' or left.endswith('return')

    @classmethod
    def _fold_consts(cls, text: str) -> str:
        """Fold signed int expressions only when their width is unambiguous."""
        if '(' not in text and ' - ' not in text:
            return text
        def zrep(m):
            if cls._grouping(m):
                try:
                    return str(int(m[1], 0) & int(m[2], 0))
                except ValueError:
                    pass
            return m[0]

        def rep(m):
            if not cls._grouping(m):
                return m[0]
            try:
                a, b = int(m[1], 0), int(m[3], 0)
            except ValueError:
                return m[0]
            if (min(a, b) < -2147483648 or max(a, b) > 2147483647 or
                    m[2] in ('/', '%') and (not b or (a, b) == (-2147483648, -1))):
                return m[0]
            result = _fold_bin(m[1], _ATOM_PREC, m[2], m[3], _ATOM_PREC, 4)
            return result[0] if result else m[0]

        def sub_cmp_rep(m):
            if not cls._grouping(m):
                return m[0]
            try:
                terms = [int(c, 0) for c in cls._SUB_CMP_TERM_RE.findall(m[2])]
                terms.append(int(m[4], 0))
            except ValueError:
                return m[0]
            target = sum(terms)
            if not all(-2147483648 <= v <= 2147483647 for v in terms + [target]):
                return m[0]
            return '%s %s %d' % (m[1], m[3], target)

        if '/*z*/' in text:
            text = sub_code(cls.ZEXT_RE, zrep, text)
        while '(' in text:
            folded = sub_code(cls.FOLD_RE, rep, text)
            if folded == text:
                break
            text = folded
        if ' - ' in text and (' == ' in text or ' != ' in text):
            text = sub_code(cls.SUB_CMP_RE, sub_cmp_rep, text)
        return text

    _DEREF_OFF = re.compile(r'([+-])\s*(0x[0-9a-fA-F]+|\d+)\s*$')
    _DSTAR_RX = re.compile(
        r'\*((?:(?:obj|s|t|v)\d+|this)(?:\.[A-Za-z_$][\w$]*)*|0x[\da-fA-F]+|\d+)(?![\w.$(\[])')
    _RAW_DEREF_RX = re.compile(r'\*\((?!\(?[A-Za-z_][\w.:<>\[\], ?]*\*+\))')
    # a cast-prefixed constant deref (`(uint*)*16`, from a folded
    # null-base address) is not a multiplication: the paren group is
    # type-shaped (ends in `*`), so the inner `*` is a redundant
    # deref -- the cast already provides pointerhood. `(a+b)*16`
    # (operand, not cast) never matches and stays untouched.
    _CAST_NCONST_RX = re.compile(
        r'\(([A-Za-z_.<>\,\[\]\*? ]+\*)\)\*(0x[0-9a-fA-F]+|\d+)')
    _RCONST_RX = re.compile(r'\breturn\s+\*(0x[0-9a-fA-F]+|\d+)\s*;')
    _TYPEOF_KSTORE_RX = re.compile(
        r'^(\s*)typeof\(([^()]*)\)\s*\.\s*[A-Za-z_][\w$]*\s*=\s*[^=].*;')
    _LVAL_OFF_RX = re.compile(
        r'^(?:[A-Za-z_$][\w$]*|typeof\([^()]*\))(?:\.[A-Za-z_$][\w$]*)*\s*\+(?![+=])\s*')
    _DATA_ADDR_RX = re.compile(r'&(data_[0-9a-fA-F]+)')
    _TYPEOF_STORE_0_RX = re.compile(r'^(\s*)typeof\([^)]*\)\s*=\s*[^=].*;')
    _DEFAULT_OP_RX = re.compile(r'(?<![:\w])\bdefault(?=\s*[><=!&|+*/%]|\s*\.)')
    _DEFAULT_DEQUE_RX = re.compile(r'\bdefault(?:\s+default)+\b|\(\s*\w+\s+default\s*\)')
    _DOLLAR_RX = re.compile(r'\$(?!@?")')
    _UNK_PAIR_RX = re.compile(r'\bunknown\s+unknown\b')
    _UNK_DEFAULT_RX = re.compile(r'\bunknown\.([A-Za-z_]\w*)\s*:\s*default\b')
    _DEFAULT_STORE_RX = re.compile(r'^(\s*)default\s*=.*;$')
    _RAW_BYTE_DISCARD_RX = re.compile(r'^\(\(byte\*\)[^()=]*\)(?:\[0\])?;')
    # Generated fallback arms have a space before the colon; keep `arg: default`.
    _COLON_DEFAULT_RX = re.compile(r'(?<=\s):\s*default(?=[);,]|$)')
    # Null operators and nullable type suffixes cannot open a conditional arm.
    _SELECT_MARK_RX = re.compile(r'(?<!\?)\?(?![?.\[]|\s*(?:[>,);=:\]]|$))')
    _NULLABLE_DECL_RX = re.compile(r'^\s*[\w@.:]+(?:<[^=;()]*>)?(?:\[,*\])*\?\s+@?\w+\s*=(?![=>])')
    _UNK_WORD_RX = re.compile(r'[A-Za-z_]\w*$')
    _UNK_TAIL_RX = re.compile(r'\s*(?:[<>=|+*/%^\[\].&:-]|!(?==))|\s*[.,);}]|\s*$|\s*\?')
    _ASSIGN_SEMI_RX = re.compile(r';|(?<![=!<>])=(?!=)')

    def _select_mask(self, line):
        code, _ = _mask_line_spans(line, False)
        decl = self._NULLABLE_DECL_RX.match(code)
        return '\0' * decl.end() + code[decl.end():] if decl else code

    def _fix_select(self, ln: str) -> str:
        """`(c ? Y)` (lifter select with no false branch) -> `(c ? Y : default)`.
        Only `?` marks inside paren groups that contain no `:` are touched;
        full `? :` ternaries and unknown-value `default`s already passed."""
        if '?' not in ln:
            return ln
        # NOTE: no whole-line `':' in ln` fast-reject here -- a `:` can sit
        # inside an unrelated string literal (`string.IndexOf(";/?:@&=+_,",
        # c)`) or in a real ternary elsewhere on the same line, and either
        # one used to skip this whole line, select mark and all. The loop
        # below already re-checks `:` per paren GROUP (`ln[k:j]`), which is
        # the actually-correct, narrower rule this docstring describes.
        n = len(ln)
        mk = self._select_mask(ln)
        i = 0
        while i < n:
            mark = self._SELECT_MARK_RX.search(mk, i)
            if not mark:
                break
            qi = mark.start()
            k = qi - 1
            depth = 0
            while k >= 0:
                c2 = mk[k]
                if c2 == ')':
                    depth += 1
                elif c2 == '(':
                    if depth == 0:
                        break
                    depth -= 1
                k -= 1
            if k < 0:
                break
            # the select's expression ends at the first statement-level `;`
            # AFTER the mark (for-headers: the `;` between cond and incr), or
            # at the group's `)` when no `;` intervenes (while/if/assignment,
            # including parenthesized selects before a comma/`;`)
            j = qi + 1
            depth = 0
            while j < n:
                c2 = mk[j]
                if c2 == '(':
                    depth += 1
                elif c2 == ')':
                    if depth == 0:
                        break
                    depth -= 1
                elif c2 == ';' and depth == 0:
                    break
                j += 1
            if ':' in mk[k:j]:
                # the group is already a ternary; never re-process this `?`
                # (j can sit BEFORE the `?` inside a `for` header, so a bare
                # `i = j` would re-find the same mark forever). A `:` inside a
                # STRING literal in this span (`string.IndexOf(";/?:@&", c)`)
                # is not a real ternary colon and must not count here.
                i = qi + 1
                continue
            ln = ln[:j] + ' : default' + ln[j:]
            n = len(ln)
            mk = self._select_mask(ln)
            i = j + len(' : default')
        return ln

    def _byte_address(self, inner):
        # A trailing offset can belong to the false arm alone.
        if _has_top_ternary(inner):
            return '((byte*)(%s))' % inner
        offset = self._DEREF_OFF.search(inner)
        if offset:
            inner = '%s %s %s' % (inner[:offset.start()].rstrip(), offset[1], offset[2])
        return '((byte*)%s)' % inner

    def _offset_store(self, code):
        base = self._LVAL_OFF_RX.match(code)
        if not base:
            return None
        op = self._ASSIGN_SEMI_RX.search(code, base.end())
        if not op or op[0] != '=' or op.start() == base.end():
            return None
        # An assignment inside the offset cannot end the address.
        offset = code[base.end():op.start()]
        if any(offset.count(a) != offset.count(b) for a, b in ('()', '[]', '{}')):
            return None
        return op.start()

    def _unsafify(self, text: str) -> str:
        """Rewrite residual native pointer syntax into parseable unsafe C#.
        `*(E + N)` (a deref of a pointer-arithmetic base) becomes
        `((byte*)E + N)[0]`; a bare-pointer deref `*E` becomes
        `((byte*)E)[0]`; a raw-offset STORE lvalue `E + N = v` becomes
        `((byte*)E + N)[0] = v`. Only the outermost offset is peeled per
        pass; nested derefs re-enter through the loop."""
        if '*' not in text and '(__w_' not in text and (' + ' not in text or '=' not in text):
            return text
        for _ in range(16):
            before = text
            if '*)*' in text:
                text = sub_code(self._CAST_NCONST_RX, r'(\1)\2', text)
            code = _mask_line_spans(text, False)[0]
            if '*' in code:
                text = sub_code(self._DSTAR_RX,
                                lambda h: '((byte*)%s)[0]' % h[1] if _unary_star(code, h.start()) else h[0],
                                text, code)
            text = self._widen_marked(text)
            if text != before:
                continue
            store = self._offset_store(code) if '+' in code and '=' in code else None
            if store is not None:
                address = self._byte_address(text[:store].rstrip())
                text = '%s[0] = %s' % (address, text[store + 1:].lstrip())
            elif '*(' in code:
                deref = next((h for h in self._RAW_DEREF_RX.finditer(code)
                              if _unary_star(code, h.start())), None)
                if deref:
                    start = deref.end()
                    end = _acc_close(code, start)
                    if end >= 0 and not self._ASSIGN_SEMI_RX.search(code, start, end):
                        address = self._byte_address(text[start:end])
                        text = text[:deref.start()] + address + '[0]' + text[end + 1:]
            if text == before:
                break
        # fix 134: a marker that never met its deref spells nothing
        if '(__w_' in text:
            masked, _ = _mask_line_spans(text, False)
            text = sub_code(self._WMARK_ANY_RX, '', text, masked)
        return text

    _WMARK_RX = re.compile(r'\(__w_(sbyte|short|ushort|int|long|float|double)\)\*\(')
    _WMARK_ANY_RX = re.compile(r'\(__w_(?:sbyte|short|ushort|int|long|float|double)\)')

    def _widen_marked(self, text: str) -> str:
        """Fix 134: `(__w_T)*(E + N)` -> `((T*)((byte*)E + N))[0]`: the
        native load width (lifter `_width_mark`), byte-addressed
        displacement first, then the width cast (as fix 124 stores).
        Outermost marker first; nested derefs re-enter via the loop."""
        if '(__w_' not in text:
            return text
        for _ in range(32):
            masked, _ = _mask_line_spans(text, False)
            mm = self._WMARK_RX.search(masked)
            if not mm:
                break
            ty = mm.group(1)
            start = mm.end()
            end = _acc_close(masked, start)
            if end < 0:
                text = text[:mm.start()] + text[mm.end() - 2:]
                continue
            repl = '((%s*)%s)[0]' % (ty, self._byte_address(text[start:end]))
            text = text[:mm.start()] + repl + text[end + 1:]
        return text

    @staticmethod
    def _sanitize_unicode(ln: str) -> str:
        return ln if ln.isascii() else sub_code(_NONASCII_RX, _escape_unicode, ln)

    @classmethod
    def _sanitize_dollar(cls, ln: str) -> str:
        return ln if '$' not in ln else sub_code(cls._DOLLAR_RX, '_', ln)

    def _render(self, raw: List[str]) -> List[str]:
        # residual pointer syntax: `*(E + N)` -> `((byte*)E + N)[0]`,
        # `&objN` args -> `ref objN`; files with any of it get wrapped
        # in an unsafe block below (C# permits pointer ops only there)
        raw = [self._sanitize_dollar(ln) for ln in raw]
        raw = [self._sanitize_unicode(ln) for ln in raw]
        raw = [sub_code(self._DATA_ADDR_RX, r'\1', ln) if '&data_' in ln else ln for ln in raw]
        # `typeof(X) = 0;` (a static-field blob store whose offset 0 has no
        # field name to attach) cannot be an lvalue; keep the fact as a
        # comment. A bare `default` that got rewritten into an operator
        # context (`default > x`) is an unknown value, not the keyword.
        # Trailing `;` on the replacement keeps the line a real (if empty)
        # statement -- a bare `/* comment */` with nothing after it is not
        # a statement, so a label with no other tail collapsed to just one
        # of these (e.g. after `case`/`else` funneled into a single elided
        # store) left a MISSING-node parse error: `L_x: /* ... */` needs a
        # statement after the label, and a comment alone doesn't count.
        raw = [sub_code(self._TYPEOF_STORE_0_RX, r'\1/* typeof(X) blob store at offset 0 */;', ln)
               if 'typeof(' in ln else ln for ln in raw]
        raw = [self._TYPEOF_KSTORE_RX.sub(
            lambda m: m.group(0).replace('typeof(' + m.group(2) + ')', m.group(2), 1),
            ln) if 'typeof(' in ln else ln for ln in raw]
        raw = [sub_code(self._RCONST_RX, r'return ((byte*)\1)[0];', ln)
               if '*' in ln and 'return' in ln else ln for ln in raw]
        raw = [sub_code(self._DEFAULT_OP_RX, '0', ln) if 'default' in ln else ln for ln in raw]
        for _ in range(3):
            raw = [sub_code(self._DEFAULT_DEQUE_RX, 'default', ln) if 'default' in ln else ln for ln in raw]
        # fix 54b: the `&X` -> `ref X` rewrite that used to wrap this
        # call is gone. Its lookbehind (`(?<=[(,])`) could only ever
        # reach the argument immediately after `(`, because args join
        # with ', ' -- so it spelled `ref` by comma position, not by
        # signature. fix 54 (il2csharp.py `_hint_arg_types`) now does it
        # from the callee's declared parameter type; anything it cannot
        # resolve keeps the honest raw `&`.
        # lone `?` marks an undecodable native value; the lifter's ternary
        # renders are protected: a `?` followed by a real operand
        # (`(c ? X)` no-colon select form and the full `? :` form) stays
        raw = [sub_code('?addr', 'default', ln) if '?addr' in ln else ln for ln in raw]
        # lone `?` marks an undecodable native value. Rewrite ONLY operand
        # positions into the parseable `unknown` name: a `?` preceded by an
        # expression (`(c ? Y)` no-false-arm select, `? 1 : 0` ternary,
        # `int?` nullable) is the lifter's select mark and stays for
        # _fix_select; `??` coalesces are already valid C#. The `?`-as-
        # unknown-op vs operand ambiguity resolves textually: select marks
        # sit AFTER a value (letter/digit/)/]/>) and unknown operands sit
        # after whitespace/opening chars.
        # keywords that OPEN an expression: a `?` after one is an unknown
        # operand, never a select mark (`return ? - x;`). `this`/`base`/
        # `true`/`false`/`null`/`default`/`unknown` END a value and are
        # deliberately absent.
        _OPENS_EXPR = frozenset((
            'return', 'case', 'goto', 'new', 'throw', 'ref', 'out', 'in',
            'is', 'as', 'yield', 'await', 'else', 'do', 'while', 'if',
            'stackalloc', 'checked', 'unchecked',
        ))

        def _rewrite_unknowns(ln: str) -> str:
            if '?' not in ln:
                return ln
            out = []
            n = len(ln)
            i = 0
            s = ln
            mk, _ = _mask_line_spans(s, False)
            while i < n:
                c = s[i]
                if mk[i] == '\x00':
                    out.append(s[i])
                    i += 1
                    continue
                if c == '?':
                    if i + 1 < n and s[i + 1] == '?':
                        out.append('??')
                        i += 2
                        continue
                    # a select mark sits after a VALUE, an unknown operand
                    # after an operator/opening char. Look PAST whitespace
                    # for that value: `0 ? &obj5` and `real1 ? -inff` are
                    # selects whose adjacent char is a space. `>` counts
                    # only when adjacent (a generic close, `Foo<T>?`) --
                    # separated by a space it is the comparison operator
                    # (`? > ?`). With the head test whitespace-aware, the
                    # tail set can carry a bare `-`.
                    prev = s[i - 1] if i else ''
                    k = i - 1
                    while k >= 0 and s[k] in ' \t':
                        k -= 1
                    back = s[k] if k >= 0 else ''
                    if back.isalnum() or back == '_':
                        w = self._UNK_WORD_RX.search(s, 0, k + 1)
                        if w and w.group(0) in _OPENS_EXPR:
                            back = ''
                    # `?` is deliberately NOT a back-value: a `? ?` chain
                    # must rewrite BOTH marks so the `unknown unknown`
                    # collapse below folds it to one `unknown`.
                    if not (re.match(r'[A-Za-z0-9_)\]>]', prev)
                            or re.match(r'[A-Za-z0-9_)\]]', back)):
                        tail = s[i + 1:]
                        if self._UNK_TAIL_RX.match(tail):
                            out.append('unknown')
                            i += 1
                            continue
                out.append(c)
                i += 1
            return ''.join(out)

        # Repair unknown operands before pointer casts can turn their
        # closing ')' into false evidence of a ternary condition.
        raw = [_rewrite_unknowns(ln) for ln in raw]
        raw = [self._unsafify(ln) for ln in raw]
        raw = [_rewrite_unknowns(ln) for ln in raw]
        # a chain of two unknown operands with an unknown operator between
        # them (`? ? ?` -> `unknown unknown unknown`) collapses to one.
        for _ in range(3):
            raw = [sub_code(self._UNK_PAIR_RX, 'unknown', ln) if 'unknown' in ln else ln for ln in raw]
        # An unknown receiver can itself be the true arm of a real conditional.
        raw = [sub_code(self._UNK_DEFAULT_RX, 'unknown.\\1', ln)
               if 'unknown.' in ln and 'default' in ln and '?' not in ln else ln for ln in raw]

        def _strip_dangling_default(ln: str) -> str:
            if 'default' not in ln or ':' not in ln:
                return ln
            mk = self._select_mask(ln)
            # Pair each colon with one question mark in its own group. Commas
            # can be part of a generic type or a multidimensional index.
            pending = [0]
            out, start = [], 0
            for i, c in enumerate(mk):
                if c in '([{':
                    pending.append(0)
                elif c in ')]}' and len(pending) > 1:
                    pending.pop()
                elif c == '?' and self._SELECT_MARK_RX.match(mk, i):
                    pending[-1] += 1
                elif c == ';':
                    pending[-1] = 0
                elif c == ':' and mk[i - 1:i] != ':' and mk[i + 1:i + 2] != ':':
                    if pending[-1]:
                        pending[-1] -= 1
                    elif tail := self._COLON_DEFAULT_RX.match(mk, i):
                        out.append(ln[start:i])
                        start = tail.end()
            return ''.join(out) + ln[start:] if out else ln

        raw = [_strip_dangling_default(ln) for ln in raw]
        # the lifter's select form `(c ? Y)` carries no false branch; the
        # grammar needs one, and C# needs a real value: unknown -> default
        raw = [self._fix_select(ln) for ln in raw]
        # a store INTO an untracked address (`?addr = v;`) cannot be
        # re-expressed; keep the fact as a comment, drop the impossible line
        raw = [self._DEFAULT_STORE_RX.sub(
                      r'\1/* store into untracked ?addr elided */', ln) if 'default' in ln else ln for ln in raw]
        needs_unsafe = _needs_unsafe_block(raw)
        # drop pure value-discard statements: a line that IS only a
        # pointer cast/index with no assignment or call has no effect
        cleaned = []
        for ln in raw:
            if '((byte*)' in ln and self._RAW_BYTE_DISCARD_RX.match(ln):
                continue
            cleaned.append(ln)
        out = []
        depth = 0
        j = 0
        # simplify conditions
        while j < len(cleaned):
            line = cleaned[j].strip()
            if line.startswith('if (') or line.startswith('while (') or line.startswith('} while'):
                line = _fix_cond_line(line, self)
            if line == '{':
                out.append('    ' * depth + '{')
                depth += 1
                j += 1
                continue
            if line == '}' or line.startswith('} while'):
                if line == '}':
                    depth = max(0, depth - 1)
                    out.append('    ' * depth + '}')
                    j += 1
                    # drop empty if/else blocks: pattern 'if (...)' '{' '}' -> drop all three
                    if len(out) >= 2 and out[-1].strip() == '}' and out[-2].strip() == '{':
                        k = len(out) - 3
                        head = out[k].strip() if k >= 0 else ''
                        if head == 'else':
                            out = out[:k]
                            continue
                        if head.startswith('if ('):
                            # empty then-branch: if an else follows, invert the test and
                            # keep that branch -- purely structural, the condition still
                            # evaluates exactly once, so an IMPURE (call) cond inverts
                            # just as soundly as a bare token (fix 44b; _flag_inline's
                            # inlined call conds relied on the old guard refusing them).
                            # The no-else DROP arm is the one that must stay pure-guarded:
                            # dropping `if (call()) { }` would erase the side effect.
                            if j < len(cleaned) and cleaned[j].strip() == 'else':
                                j += 1
                                out = out[:k]
                                inner = head[4:-1]
                                for _ in range(4):
                                    if inner[:1] == '(' and inner[-1:] == ')' and self._paren_wraps_whole(inner):
                                        inner = inner[1:-1]
                                    else:
                                        break
                                out.append('    ' * depth
                                           + _fix_cond_line('if (!(%s))' % inner, self))
                            elif self._discardable(_mask_line_spans(head[4:-1], False)[0]):
                                out = out[:k]
                            continue
                    continue
                else:
                    depth = max(0, depth - 1)
                    out.append('    ' * depth + line)
                    j += 1
                    continue
            if line == 'else':
                out.append('    ' * depth + 'else')
                j += 1
                continue
            if line:
                # String.Format and Concat must retain overload choice, argument
                # evaluation order and count, even for repeated format holes.
                if '(' in line:
                    line = self._fold_consts(line)
                out.append('    ' * depth + line)
            j += 1
        if needs_unsafe:
            # the writer owns the method's outer braces, so the unsafe
            # block must be self-contained: `unsafe { ... }` pairs inside.
            out = ['unsafe', '{'] + out + ['}']
        return out
