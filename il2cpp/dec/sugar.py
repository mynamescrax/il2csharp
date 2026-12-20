from il2cpp.prelude import *  # noqa: F401,F403
from il2cpp.cfg import _in_string
from il2cpp.metadata import source_params
from il2cpp.names import emit_ident
from il2cpp.text import bit_condition, _outer_parens, mask_literals, qualified, sub_code


class _SugarMixin:
    # fix 61c: a 16-bit zero-extension now spells its own mask, so the
    # identity strip has to know both widths. fix 68: the strip itself
    # moved off a character-class regex onto _bzext_strip's balanced-
    # paren walk -- see its docstring, and work/patch_b68_bzext.py.
    _BZEXT_ANCHOR_RX = re.compile(r' & 0xFF(?:FF)?/\*z\*/')
    _BZEXT_KW = frozenset(('if', 'while', 'switch', 'for', 'foreach',
                          'using', 'lock', 'catch', 'fixed'))

    @classmethod
    def _bzext_strip(cls, s, comment=False):
        """Zero-extension of a byte is the identity (`b & 0xFF == b`
        for both byte and bool in C#); strip the `/*z*/`-marked mask
        wherever it survives. Two shapes (batch 58 sizing, work/
        census_b68_bzext.py): WRAPPED -- il2csharp.py's `_mk` always
        builds the mask as `(%s & %s/*z*/)`, so a close paren
        immediately follows the marker by construction whenever that
        wrapper is still there -- and BARE -- no wrapper at all,
        because the renderer's own precedence logic (fix 61a) already
        knew none was needed (`x = ok & 0xFF/*z*/;`).
        For the wrapped shape, walk backward from the close paren to
        its TRUE match (nesting-aware, so a call/cast/indexer inside
        the masked expression is transparent to it) rather than
        assuming the first close paren after the marker belongs to
        the mask, then refuse to touch that pair (falling back to
        deleting the marker text alone) whenever it is NOT actually
        the mask's own droppable wrapper: (1) the span between the
        parens holds a top-level comma, or goes negative-depth on a
        stray literal paren -- an enclosing call/group with sibling
        arguments whose own wrapper was already dropped, e.g.
        `Resize(a, b, x & 0xFF/*z*/)` (fix 68); or (2) -- fix 68b,
        found by a unit test, not a build -- what immediately
        PRECEDES the open paren is itself a required delimiter: an
        identifier/`)`/`]`/`>` touching it with no space is call/
        indexer/generic-close syntax, and whitespace then one of
        if/while/switch/for/foreach/using/lock/catch/fixed is a
        statement condition -- both grammatically MANDATORY parens
        that a single-content mask (no comma to catch it under (1))
        can leave looking exactly like a droppable wrapper, e.g.
        `while (canceled & 0xFF/*z*/)`. `return (`/`throw (` end in
        a keyword too but are checked by name and left OPTIONAL --
        C# never requires those parens. String/char literals are
        blanked (length-preserving) before any of this -- a real
        corpus line has a literal `(` inside a string argument that
        would otherwise miscount the walk. Every deletion removes
        only the marker text itself or, when the wrapper is confirmed
        mask-owned, that plus its own matching parens -- never a
        paren belonging to anything else."""
        pos = 0
        while True:
            am = cls._BZEXT_ANCHOR_RX.search(s, pos)
            if am is None:
                return s
            blank = mask_literals(s, comment)[0]
            if blank[am.start()] == '\0':
                pos = am.end()
                continue
            end = am.end()
            if end < len(blank) and blank[end] == ')':
                depth = 1
                j = end - 1
                open_idx = None
                while j >= 0:
                    c = blank[j]
                    if c == ')':
                        depth += 1
                    elif c == '(':
                        depth -= 1
                        if depth == 0:
                            open_idx = j
                            break
                    j -= 1
                if open_idx is not None:
                    span = blank[open_idx + 1:am.start()]
                    d = 0
                    reject = False
                    for c in span:
                        if c in '([':
                            d += 1
                        elif c in ')]':
                            d -= 1
                            if d < 0:
                                reject = True
                                break
                        elif c == ',' and d == 0:
                            reject = True
                            break
                    if not reject:
                        before = blank[open_idx - 1] if open_idx > 0 else ''
                        if before and before in '=+-*/%&|^!~?:,([{;':
                            pass
                        elif before.isspace():
                            wm = re.search(r'([A-Za-z_]\w*)\s*$', blank[:open_idx])
                            if wm and wm.group(1) in cls._BZEXT_KW:
                                reject = True
                        elif before != '':
                            reject = True
                    if not reject:
                        s = s[:open_idx] + s[open_idx + 1:am.start()] + s[end + 1:]
                        pos = open_idx
                        continue
            s = s[:am.start()] + s[end:]
            pos = am.start()

    _MEMBER_RX = re.compile(
        r'typeof\((?P<owner>[A-Za-z_][\w.]*(?:<[^()]*>)?)\)\.__static_fields\b'
        r'(?: \+ (?P<offset>0x[0-9a-fA-F]+|\d+)\b)?'
        r'|<(?P<backing>[A-Za-z_]\w*|[^<>\x00-\x7f][^<>]*)>k__BackingField'
        r'|(?<![\w.>)\]])\((?P<receiver>[\w.]+)\)\.')

    def _member_fold(self, lines: List[str]) -> List[str]:
        """Resolve named storage without consuming the surrounding call's parentheses."""
        def replace(m):
            if '\0' in code[m.start():m.end()]:
                return m[0]
            if m['receiver']:
                return m['receiver'] + '.'
            if m['backing']:
                return emit_ident(m['backing'])
            after = code[m.end():].lstrip(' \t\0')
            if after.startswith(('+', '-', '*', '/', '.')):
                return m[0]
            field = self._static_field_name(m['owner'], m['offset'])
            return m['owner'] + '.' + field if field else m[0]

        out, comment = [], False
        for line in lines:
            if comment or '/*' in line or ').' in line or '>k__BackingField' in line:
                code, comment = mask_literals(line, comment)
                line = sub_code(self._MEMBER_RX, replace, line, code)
            out.append(line)
        return out

    _SF_DECL_RX = re.compile(r'^([\w.<>\[\], ]+)\s+([A-Za-z_]\w*)\s*=\s*(.+);$')
    _SF_RHS_RX = re.compile(r'^([A-Za-z_]\w*)\.([A-Za-z_]\w*)$')
    _SF_KW = frozenset(
        'this typeof null true false default sizeof nameof checked unchecked'.split())

    def _decl_types(self, lines, masked):
        """Temp/param name -> set of declared type texts (masked scan)."""
        out = {}
        for st, mm in zip(lines, masked):
            m = self._SF_DECL_RX.match(mm)
            if not m:
                continue
            ty, nm = m.group(1).strip(), m.group(2)
            if not nm or nm in self._SF_KW:
                continue
            a, b = m.span(1)
            if st[a:b] != mm[a:b]:
                continue
            out.setdefault(nm, set()).add(ty)
        return out

    _SF_ASSIGN_RX = re.compile(r'^([A-Za-z_]\w*)\s*=\s*(.+);$')

    def _single_field_assign_fold(self, lines, m):
        """`T t = X.f` -> `T t = X` for single-field structs (F2-C1).

        The lifter renders whole-struct value flows through field-lane
        spellings (`offset._ticks`); when the destination is that same
        single-field struct type, the field hop is provably the whole
        value and the fold removes an uncompilable mismatch. Requires:
        exact one-field typedef (non-enum), the field name matches, the
        base is a bare temp with exactly one declared type equal to T
        (lifeter maps, body decls, or method params), and T is also
        X's recorded type. Mismatched consumers (int/ulong lanes, enums,
        object decls, unknown types, calls, complex bases) keep today's
        spelling. Masked matching keeps literals/comments honest.
        """
        try:
            L = getattr(self, 'L', None)
            il = getattr(L, 'il', None)
            if L is None or il is None:
                return lines
            masked = []
            in_bc = False
            for st in lines:
                mm, in_bc = self._mask_literals(st, in_bc)
                masked.append(mm)
            decls = self._decl_types(lines, masked)
            params = {}
            try:
                if m is not None:
                    for p in source_params(L.meta, m):
                        pn = getattr(p, 'name', None)
                        if pn and pn not in self._SF_KW:
                            params[pn] = p.type
            except Exception:
                params = {}
            out = list(lines)
            for i, (st, mm) in enumerate(zip(lines, masked)):
                m2 = self._SF_DECL_RX.match(mm)
                if m2 is not None:
                    a, b = m2.span(3)
                    if st[a:b] != mm[a:b]:
                        continue
                    t, rhs = m2.group(2), m2.group(3).strip()
                    tds0 = decls.get(t, set())
                    if len(tds0) != 1:
                        continue
                    ttn = next(iter(tds0))
                else:
                    m3 = self._SF_ASSIGN_RX.match(mm)
                    if not m3:
                        continue
                    t, rhs = m3.group(1), m3.group(2).strip()
                    a, b = m3.span(2)
                    if st[a:b] != mm[a:b]:
                        continue
                    tds0 = decls.get(t, set())
                    if len(tds0) != 1:
                        continue
                    ttn = next(iter(tds0))
                mr = self._SF_RHS_RX.match(rhs)
                if not mr:
                    continue
                x, f = mr.group(1), mr.group(2)
                if x in self._SF_KW:
                    continue
                tdi = self._td_idx_by_name(ttn)
                if tdi is None:
                    continue
                try:
                    tdo = L.meta.typedefs[tdi]
                    chain = il.instance_field_chain(tdi) or {}
                except Exception:
                    continue
                if getattr(tdo, 'is_enum', False) or not getattr(tdo, 'is_valuetype', False) or len(chain) != 1:
                    continue
                try:
                    (foff, (fname, _fti)), = chain.items()
                except Exception:
                    continue
                if fname != f:
                    continue
                xty = self._sf_temp_type(L, decls, params, x)
                if xty is None:
                    continue
                try:
                    xtd = L._td_of(xty) if hasattr(L, '_td_of') else None
                except Exception:
                    xtd = None
                if xtd != tdi:
                    continue
                s0, s1 = mm.find(rhs), mm.find(rhs) + len(rhs)
                out[i] = st[:s0] + x + st[s1:]
            return out
        except Exception:
            return lines

    def _sf_temp_type(self, L, decls, params, x):
        """Il2CppType tuple for temp X, else None (maps, decls, params)."""
        try:
            for mp in ('_var_types', '_type_hints', 'slot_types'):
                try:
                    mm = getattr(L, mp, None)
                    v = mm.get(x) if mm else None
                except Exception:
                    v = None
                if isinstance(v, tuple):
                    return v
            tds = decls.get(x, set())
            if len(tds) == 1:
                tdi = self._td_idx_by_name(next(iter(tds)))
                if tdi is not None:
                    return (tdi, 0x11 << 16)
            if x in params:
                try:
                    pt = L.il.types[params[x]] \
                        if 0 <= params[x] < len(L.il.types) else None
                except Exception:
                    pt = None
                if isinstance(pt, tuple):
                    return pt
        except Exception:
            pass
        return None

    def _td_idx_by_name(self, full):
        if '_tdname_cache' not in self.__dict__:
            mapping = {}
            for i, td in enumerate(self.L.meta.typedefs):
                key = td.namespace, td.name
                mapping[key] = None if key in mapping else i
            self._tdname_cache = mapping
        namespace, _, name = full.rpartition('.')
        return self._tdname_cache.get((namespace, name))

    def _static_field_name(self, full, off):
        td = self._td_idx_by_name(full)
        if td is None:
            return None
        try:
            sm = self.L.il.static_off_names(td)
        except Exception:
            return None
        if not sm:
            return None
        if off:
            try:
                k = int(off, 16) if off.startswith('0x') else int(off)
            except ValueError:
                return None
        else:
            k = 0
        # fix 72b: static_off_path is the lifter's own resolution
        # authority now -- a direct hit is the field's name, a miss
        # can resolve an inner component through the owning static
        # field's value type (`+ zeroVector_off + 8` -> zeroVector.z).
        ent = self.L.il.static_off_path(td, k)
        return ent[0] if ent is not None else None

    _BOOL_SET_RX = re.compile(r'^(\s*(?:bool )?)(flag\d+) = (.+);$')
    _BOOL_TEST_RX = re.compile(r'(?<![\w.])(flag\d+) (!=|==) 0\b')

    def _bool_sugar(self, lines, m=None):
        """Zero-extension of a byte is the identity in C# (`b & 0xFF` == b
        for byte and bool alike), so the MOVZX noise strips safely; flagN
        locals then read as real booleans. When the current method's return
        type is bool, `return (cond ? 1 : 0);` folds to `return cond;`."""
        if m is not None:
            try:
                rt = self.L.il.types[m.return_type]
                ret_is_bool = bool(rt) and not rt[1] & (1 << 29) and self.L.il._type_enum(rt) == 0x02
            except Exception:
                ret_is_bool = False
        else:
            ret_is_bool = False
        params = getattr(getattr(self, 'L', None), '_param_names', ())
        out = []
        comment = False
        for s in lines:
            if '/*z*/' in s:
                s = self._bzext_strip(s, comment)
            start_comment = comment
            code, comment = mask_literals(s, comment)
            if ret_is_bool and code.startswith('return '):
                if s in ('return 0;', 'return 1;'):
                    s = 'return true;' if s == 'return 1;' else 'return false;'
                else:
                    pred = bit_condition(code[7:-1]) if code.endswith(';') else None
                    if pred and (re.search(r'[<>!=]|(?:float|double)\.IsNaN\(', pred) or
                                 re.fullmatch(r'flag\d+', pred.strip())):
                        s = 'return %s;' % s[8:8+len(pred)]
            if 'flag' in code:
                assignment = self._BOOL_SET_RX.fullmatch(code)
                if assignment and assignment[2] not in params:
                    rhs = assignment[3]
                    if rhs in ('0', '1'):
                        s = s[:assignment.start(3)] + ('true;' if rhs == '1' else 'false;')
                    else:
                        start = assignment.start(3)
                        value = s[start:assignment.end(3)]
                        pred = bit_condition('(' + value + ')' if rhs.endswith(' ? 1 : 0') else value)
                        if pred:
                            s = s[:start] + pred + ';'
                if '!= 0' in s or '== 0' in s:
                    if len(s) != len(code):
                        code = mask_literals(s, start_comment)[0]
                    def test(hit):
                        if hit[1] in params or qualified(code, hit.start()):
                            return hit[0]
                        return ('!' if hit[2] == '==' else '') + hit[1]
                    s = sub_code(self._BOOL_TEST_RX, test, s, code)
            out.append(s)
        return out

    _FLAG_DECL_RX = re.compile(r'^bool (flag\d+) = (.*);$')

    def _flag_inline(self, lines: List[str]) -> List[str]:
        """`bool flagN = <cond>; if (flagN)` -> `if (<cond>)`: the branch
        machinery hoists a condition result into a single-use temp
        immediately before its only consumer, the if head (150 decls in
        InventoryManager.cs at b38: 104 `if (flagN)`, 32 `if (!flagN)`,
        14 `if (!(flagN))`; 2,343 AC sites). Fires only when the decl and
        the if are the ONLY literal-aware mentions of the token in the
        body -- any other mention (reassignment, a ternary or later-if
        read, a shadowing redecl, an arm-body read) keeps the temp, which
        also guarantees an impure cond is never evaluated twice. Strict
        adjacency, exact-shape heads only. Loop heads are deliberately
        NOT inlined: the temp holds a value set once that the loop head
        re-reads each iteration, so inlining the condition would
        re-evaluate it -- a semantic change. fix 44; unit mirror
        work/flag_test.py."""
        out = []
        i = 0
        n = len(lines)
        while i < n:
            s = lines[i].strip()
            m = self._FLAG_DECL_RX.match(s)
            if m is None:
                out.append(lines[i])
                i += 1
                continue
            flag = m.group(1)
            j = i + 1
            while j < n and not lines[j].strip():
                j += 1
            neg = None
            if j < n:
                t = lines[j].strip()
                if t == 'if (%s)' % flag:
                    neg = False
                elif t in ('if (!(%s))' % flag, 'if (!%s)' % flag):
                    neg = True
                # 45b: the pre-render head is often the double
                # negation (the branch machinery's setcc feed);
                # _render normalizes it only after every pass
                elif t in ('if (!(!(%s)))' % flag, 'if (!(!%s))' % flag):
                    neg = False
            if neg is None:
                out.append(lines[i])
                i += 1
                continue
            rx = re.compile(r'\b%s\b' % re.escape(flag))
            extra = False
            for k, s2 in enumerate(lines):
                if k in (i, j):
                    continue
                for mm in rx.finditer(s2):
                    if not _in_string(s2, mm.start()):
                        extra = True
                        break
                if extra:
                    break
            if extra:
                out.append(lines[i])
                i += 1
                continue
            cond = m.group(2)
            for _ in range(4):
                if cond[:1] == '(' and cond[-1:] == ')' \
                        and self._paren_wraps_whole(cond):
                    cond = cond[1:-1]
                else:
                    break
            head = 'if (%s)' % (('!(%s)' % cond) if neg else cond)
            indent = lines[j][:len(lines[j]) - len(lines[j].lstrip())]
            out.append(indent + head)
            i = j + 1
        return out

    _paren_wraps_whole = staticmethod(_outer_parens)
