import re
from collections import Counter
from typing import List

from il2cpp.cfg import LBL, _LOOP_HDR_RX
from il2cpp.common import reachable
from il2cpp.text import mask_literals, masked_lines, qualified, rename_tokens


class _DataflowMixin:
    @property
    def _param_names(self):
        return getattr(getattr(self, 'L', None), '_param_names', ())

    _PHI_DEF_RX = re.compile(r'^(v\d+) = (.*);$')
    _TDEF_RX = re.compile(r'^(?:var )?(t\d+) = (.*);$')
    _ASSIGN_RX = re.compile(r'(?:<<|>>|(?<![=<>!]))=(?![=>])')
    _EFFECT_RX = re.compile(r'[\w\]\)]\s*\(|>\(|\bnew\s|\+\+|--|' + _ASSIGN_RX.pattern)

    # Even a discarded result can throw on a member/index read or integer division.
    _MAY_THROW_RX = re.compile(r'\.[A-Za-z_<>]|\[|[%/]|\*\(|\(\s*@?\w+(?:<[^;]+>)?\??\s*\)\s*[\w@(~!\0]')

    @classmethod
    def _impure(cls, rhs: str) -> bool:
        # Keep shared calls with an intervening /*...*/ and generic M<T>(...).
        code = mask_literals(rhs, False)[0].replace('\0', '')
        return bool(cls._EFFECT_RX.search(code))

    # Native sign/zero extensions and the unused high lane of IDIV. Restrict
    # the operands to locals: an indexed, checked or nested call can throw.
    _UNUSED_LANE_RX = re.compile(
        r'unchecked\((?:\(long\))?\((?:int|uint|long|ulong)\)\(\w+\)'
        r'(?: - \w+ \* \((?:int|long)\)\(\w+\))?\)')

    _PLAIN_IS_RX = re.compile(r'(!\()?[A-Za-z_]\w* is [A-Za-z_]\w*(?:\.\w+)*(?(1)\))')

    def _discardable(self, code):
        """`code` has already had its comments and literals masked."""
        return bool(self._PURE_LOAD_RX.fullmatch(code) or self._UNUSED_LANE_RX.fullmatch(code) or
                    ' is ' in code and self._PLAIN_IS_RX.fullmatch(code) or
                    not (self._MAY_THROW_RX.search(code) or self._EFFECT_RX.search(code.replace('\0', ''))))

    def _local_refs(self, code):
        if '->' in code or '::' in code or '.' in code and ('\0' in code or '. ' in code or '.\t' in code):
            return [m[1] for m in self._LOC_RX.finditer(code) if not qualified(code, m.start())]
        return self._LOC_RX.findall(code)

    def _drop_unused(self, lines, pattern, candidates=None):
        """Mark visible uses, then walk the definitions they need, including cycles."""
        # Even a metadata parameter called t0 or num1 may be a ref/out destination.
        roots = set(self._param_names)
        inputs, dests = {}, []
        for masked in masked_lines(lines):
            code = masked.strip()
            m = pattern.match(code) if ' = ' in code else None
            if (m and (candidates is None or m[1] in candidates) and 'goto' not in m[2]
                    and not code.startswith('ref ') and self._discardable(m[2])):
                inputs.setdefault(m[1], set()).update(self._local_refs(m[2]))
                dests.append(m[1])
            else:
                # Keep the execution, but a write to a phi does not read its
                # previous value. Only its RHS can keep other copies live.
                reads = m[2] if m and pattern is self._PHI_DEF_RX else code
                roots.update(self._local_refs(reads))
                dests.append(None)
        if not inputs:
            return lines
        live = reachable(inputs, roots)
        return [line for line, dest in zip(lines, dests) if dest is None or dest in live]

    def _drop_dead_copies(self, lines: List[str]) -> List[str]:
        return self._drop_unused(lines, self._PHI_DEF_RX, self.phi_names) if self.phi_names else lines

    def _drop_dead_temps(self, lines: List[str]) -> List[str]:
        lines = self._drop_unused(lines, self._TDEF_RX)
        hidden = getattr(getattr(self, 'L', None), '_hidden_arguments', None)
        if hidden:
            # A MethodInfo is compiler plumbing only at its verified hidden
            # position. A separate use of the home must retain its definition.
            used = set()
            for line, code in zip(lines, masked_lines(lines)):
                if line.strip() not in hidden:
                    used.update(re.findall(r'(?<![\w.])\w+', code))
            lines = [s for s in lines if s.strip() not in hidden or hidden[s.strip()] in used]
        return lines

    _LOC_RX = re.compile(r'(?<![\w.])(obj\d+|num\d+|flag\d+|real\d+|v\d+|t\d+)(?![\w])')
    # optional declaration prefix: `var `, a (possibly generic/qualified)
    # type name, or nothing -- a plain assignment. The grammar cannot
    # swallow `this.field =` (no space before the local token).
    _LDEF_RX = re.compile(r'^(?!return\b|throw\b|yield\b)(?:(?:var|(?:ref )?[A-Za-z_][\w.]*(?:<[^=]*?>)?(?:\[\d*\])*(?:\*+)?) )?'
                          r'(obj\d+|num\d+|flag\d+|real\d+|v\d+|t\d+) = (.*);$')

    _REF_CALL_DECL_RX = re.compile(r'^(\s*)(?:scoped\s+)?ref\s+[^=;]+?\s+([A-Za-z_]\w*)\s*=\s*ref\s+(.+);$')

    def _drop_dead_locals(self, lines: List[str]) -> List[str]:
        lines = self._drop_unused(lines, self._LDEF_RX)
        clean = [s.strip() for s in masked_lines(lines)]
        uses = {}
        for i, code in enumerate(clean):
            for tok in self._local_refs(code):
                uses.setdefault(tok, set()).add(i)
        out = []
        for i, line in enumerate(lines):
            m = self._REF_CALL_DECL_RX.match(line)
            if (m and uses.get(m[2]) == {i} and m[3].rstrip().endswith(')') and
                    not m[3].lstrip().startswith('(')):
                out.append(m[1] + m[3].rstrip() + ';')
            else:
                out.append(line)
        return out

    _LD_GOTO_RX = re.compile(r'\bgoto\s+([A-Za-z_]\w*)\s*;')
    _LD_LBL_RX = re.compile(r'^([A-Za-z_]\w*):')

    def _loop_lines(self, clean):
        """Lines inside loops or crossed by a backward goto."""
        labels, ends, frames, result = {}, {}, [], []
        previous = ''
        for i, code in enumerate(clean):
            if code == '{':
                frames.append(bool(_LOOP_HDR_RX.match(previous)) or bool(frames and frames[-1]))
            result.append(bool(frames and frames[-1]))
            if code.startswith('}') and frames:
                frames.pop()
            if code:
                previous = code
            if ':' in code:
                label = self._LD_LBL_RX.match(code)
                if label:
                    labels.setdefault(label[1], i)
            if 'goto' in code:
                for target in self._LD_GOTO_RX.findall(code):
                    if target in labels:
                        ends[labels[target]] = i
        if ends:
            last = -1
            for i in range(len(clean)):
                last = max(last, ends.get(i, -1))
                if i <= last:
                    result[i] = True
        return result

    def _drop_dead_lastdef(self, lines: List[str]) -> List[str]:
        """A last write can feed a prior read through a loop or escaped address.
        Count later writes too: their local declaration must stay in scope."""
        clean = [s.strip() for s in masked_lines(lines)]
        unsafe = self._loop_lines(clean)
        live = {name for code in clean
                if '&' in code or 'ref' in code or 'out' in code or 'in' in code
                for name in self._CP_REFOUT_RX.findall(code)}
        live.update(self._param_names)
        out = []
        for line, code, cyclic in zip(reversed(lines), reversed(clean), reversed(unsafe)):
            m = self._LDEF_RX.match(code) if ' = ' in code else None
            if (not cyclic and m and m[1] not in live and not code.startswith('ref ')
                    and 'goto' not in m[2] and self._discardable(m[2])):
                continue
            live.update(self._local_refs(code))
            out.append(line)
        out.reverse()
        return out

    _DU_KEYWORDS = frozenset((
        'var', 'ref', 'in', 'out', 'scoped', 'readonly', 'const',
        'fixed', 'volatile', 'else', 'if', 'for', 'foreach', 'while',
        'do', 'switch', 'using', 'lock', 'try', 'return', 'throw',
        'goto', 'case', 'default', 'new'))

    def _dead_unknown_head(self, l1, l2):
        """Remove an overwritten unknown only for a stable address and a plain value."""
        m1 = re.match(r'^(\s*)(.+?)(?:(?<![\w=!<>])=(?!=))(.+?);\s*$', l1)
        if m1 is None:
            return None
        ind, lhs, rhs = m1.group(1), m1.group(2).strip(), m1.group(3).strip()
        if rhs != 'unknown' or ':' in lhs or lhs in self._param_names:
            return None
        if re.search(r'\w\s*\(', lhs) or re.search(r'\bnew\b', lhs):
            return None
        if re.fullmatch(r'[A-Za-z_]\w*', lhs):
            mode, key, head = 'drop', lhs, None
        elif re.fullmatch(r'\(\(byte\*\)\w+ [+-] 0x[\da-fA-F]+\)\[0\]', lhs):
            mode, key, head = 'drop', lhs, None
        else:
            dm = re.match(r'^(.+?)\s+([A-Za-z_]\w*)$', lhs)
            if dm is None:
                return None
            if not dm.group(1).strip() or dm.group(1).strip().split()[0] in self._DU_KEYWORDS:
                return None
            mode, key = 'strip', dm.group(2)
            head = ind + dm.group(1).strip() + ' ' + dm.group(2) + ';'
        m2 = re.match(r'^(\s*)(.+?)(?:(?<![\w=!<>])=(?!=))(.+?);\s*$', l2)
        if m2 is None:
            return None
        lhs2, rhs2 = m2.group(2).strip(), m2.group(3).strip()
        if lhs2 != key or not re.fullmatch(r'-?\w+(?:\.\d+)?', rhs2):
            return None
        toks_lhs = set(re.findall(r'[A-Za-z_]\w*', lhs))
        toks_rhs = set(re.findall(r'[A-Za-z_]\w*', rhs2))
        if toks_lhs & toks_rhs:
            return None
        if mode == 'drop':
            return ('drop',)
        return ('strip', head)

    def _drop_dead_unknown_store(self, lines: List[str]) -> List[str]:
        """Drop `LHS = unknown;` overwritten by the next statement.

        Runs on rendered lines just before `_semantic_local_names`,
        after every restructuring pass, so the adjacency it sees is
        final; the flow-insensitive `_drop_dead_locals` cannot drop
        these (the destination is read later), and this pass cannot
        disturb it (one deleted pure line, zero uses between).
        """
        if not any('unknown;' in line for line in lines):
            return lines
        code = list(masked_lines(lines))
        out = []
        i, n = 0, len(lines)
        while i < n:
            if i + 1 < n and 'unknown;' in code[i] and code[i+1] == lines[i+1]:
                r = self._dead_unknown_head(lines[i], lines[i + 1])
                if r is not None:
                    if r[0] == 'strip':
                        out.append(r[1])
                    i += 1
                    continue
            out.append(lines[i])
            i += 1
        return out

    # ------------------------------------------------------------------
    _CP_REFOUT_RX = re.compile(
        r'(?:\b(?:ref|out|in)\s+(?:(?:readonly\s+)?[\w.]+(?:<[^;=]+>)?(?:\[\])?\s+)?|&\s*)'
        r'(obj\d+|num\d+|flag\d+|real\d+|v\d+|t\d+)\b')
    _CP_KILLDEF_RX = re.compile(
        r'(?<![\w.])(obj\d+|num\d+|flag\d+|real\d+|v\d+|t\d+)'
        r'\s*(?:(?:\+\+|--)|(?:\+=|-=|\*=|/=|%=|&=|\|=|\^=|<<=|>>=)|=(?![=]))')
    _CP_BARE_RX = re.compile(r'^(?:obj\d+|num\d+|flag\d+|real\d+|v\d+|t\d+|this)$')
    _CP_PREFIX_RX = re.compile(r'(?:\+\+|--)\s*(obj\d+|num\d+|flag\d+|real\d+|v\d+|t\d+)\b')
    _CP_MEMBER_RX = re.compile(r'(?<![\w.])(obj\d+|num\d+|flag\d+|real\d+|v\d+|t\d+)\s*\.')
    _CP_BREAK_RX = re.compile(r'^(?:return\b|throw\b|goto\b|break;|continue;)')

    _CP_DECL_RX = re.compile(r'^\s*(?!return\b)([A-Za-z_@][^=;(){}]*?)\s+'
                             r'(obj\d+|num\d+|flag\d+|real\d+|t\d+)\s*=(?![=])')

    def _copy_prop(self, lines: List[str]) -> List[str]:
        """Forward stable local copies within their lexical scopes."""
        out = []
        active = {}
        decl_ty = {}
        # The first textual read in a loop can be a *later* read at runtime.
        # A preheader copy of the induction variable is not an invariant if
        # either endpoint can be rebound by the latch (or a ref/out call).
        # A write after the loop also blocks propagation; conservative and
        # independent of matching nested braces in the rendered C#.
        params = set(self._param_names)
        last_write, scan = {}, []
        for pos, masked in enumerate(masked_lines(lines)):
            code = masked.strip()
            has_eq = '=' in code
            has_inc = '++' in code or '--' in code
            decl = self._CP_DECL_RX.match(code) if has_eq else None
            if decl:
                decl_ty.setdefault(decl[2], decl[1].strip())
                if decl[1].startswith(('ref ', 'scoped ref ')):
                    params.add(decl[2])
            # Without a value-vs-reference proof even an instance call can
            # mutate a struct receiver in place.
            kills = set()
            if has_eq or has_inc:
                kills.update(self._CP_KILLDEF_RX.findall(code))
            if '&' in code or 'ref' in code or 'out' in code or 'in' in code:
                kills.update(self._CP_REFOUT_RX.findall(code))
            if has_inc:
                kills.update(self._CP_PREFIX_RX.findall(code))
            if '.' in code:
                kills.update(self._CP_MEMBER_RX.findall(code))
            for name in kills:
                last_write[name] = pos
            scan.append((code, kills))
        frames = []
        for pos, (st, (code, kills)) in enumerate(zip(lines, scan)):
            ind = st[:len(st) - len(st.lstrip())]
            s = st.strip()
            if active and _LOOP_HDR_RX.match(code):
                active = {a: b for a, b in active.items() if max(last_write.get(a, -1), last_write.get(b, -1)) < pos}
            if code == '{':
                frames.append([])
            elif code == '}' and frames:
                for key in frames.pop():
                    active.pop(key, None)
            if (code.endswith(':') and (self._LBLDEF_RX.fullmatch(code) or code.startswith((LBL, 'case '))
                                        or code == 'default:')) or code.startswith(('catch', 'finally')):
                active.clear()
                out.append(st)
                continue
            for tok in kills:
                active.pop(tok, None)
                for k in [k for k, v in active.items() if v == tok]:
                    del active[k]
            s2 = rename_tokens(s, code, active, self._LOC_RX) if active else s
            m = self._LDEF_RX.match(code) if ' = ' in code else None
            if (m and self._CP_BARE_RX.fullmatch(m[2]) and m[1] != m[2] and
                    m[1] not in params and m[2] not in params):
                src = active.get(m.group(2), m.group(2))
                dt = decl_ty.get(m.group(1))
                source_type = decl_ty.get(src)
                # Even object <- int creates a new box, with observable identity.
                if dt is None or source_type is None or dt == source_type:
                    active[m[1]] = src
                    if frames:
                        frames[-1].append(m[1])
            if self._CP_BREAK_RX.match(code):
                active.clear()
            out.append(ind + s2)
        return self._drop_dead_lastdef(out)

    _SELFCOPY_RX = re.compile(
        r'^(obj\d+|num\d+|flag\d+|real\d+|v\d+|t\d+) = \1;(?:\s*/\*[^*]*\*/)?$')

    def _selfcopy_drop(self, lines: List[str]) -> List[str]:
        """Local self-copies are redundant even inside loop latches."""
        params = self._param_names
        return [line for line, code in zip(lines, masked_lines(lines))
                if ' = ' not in line or not (m := self._SELFCOPY_RX.match(line.strip())) or m[1] in params or m[1] not in code]

    _VAL_DECL_RX = re.compile(
        r'^(?:(var|[A-Za-z_][\w.<>]*(?:\[\])?) )?(obj\d+|t\d+) = (.+);$')
    _VAL_PURETYOF_RX = re.compile(r'typeof\([\w.]+\)')
    _VAL_KILL_ASSIGN_RX = re.compile(
        r'([A-Za-z_]\w*)\s*(?:(?:[-+*/%&|^]|<<|>>)?=(?![=>])|\+\+|--)')
    _VAL_KILL_BYREF_RX = re.compile(r'(?:&|\b(?:ref|out|in)\b)\s*([A-Za-z_]\w*)')
    _VAL_LOAD_RX = re.compile(r'(?:[A-Za-z_]\w*|typeof\([\w.]+\))(?:\.\w+|\[\w+\])+')
    _VAL_MEMBER_WRITE_RX = re.compile(
        r'(?<![\w.])(obj\d+|t\d+)(?:\.\w+|\[\w+\])+\s*'
        r'(?:(?:[-+*/%&|^]|<<|>>)?=(?![=>])|\+\+|--)')

    def _value_cse(self, lines: List[str]) -> List[str]:
        """Reuse consecutive, identical field loads. Calls and stores end a run."""
        assigned = Counter()
        unsafe = set(self._param_names)
        clean = list(masked_lines(lines))
        for code in clean:
            has_eq = '=' in code
            has_inc = '++' in code or '--' in code
            if has_eq or has_inc:
                assigned.update(self._VAL_KILL_ASSIGN_RX.findall(code))
                if '.' in code or '[' in code:
                    unsafe.update(self._VAL_MEMBER_WRITE_RX.findall(code))
            if '&' in code or 'ref' in code or 'out' in code or 'in' in code:
                unsafe.update(self._VAL_KILL_BYREF_RX.findall(code))
            if has_inc:
                unsafe.update(self._CP_PREFIX_RX.findall(code))
        available, alias, out = {}, {}, []
        for line, code in zip(lines, clean):
            m = self._VAL_DECL_RX.match(code.strip()) if ' = ' in code else None
            if (m and assigned[m[2]] == 1 and m[2] not in unsafe and
                    self._VAL_LOAD_RX.fullmatch(m[3])):
                key = m[1], m[3]
                first = available.setdefault(key, m[2])
                if first != m[2]:
                    alias[m[2]] = first
                    continue
            else:
                available.clear()
            if alias:
                line = rename_tokens(line, code, alias, self._LOC_RX)
            out.append(line)
        return out

    _SUB_DECL_TOK_RX = re.compile(r'^(num\d+|obj\d+|t\d+)$')
    _SUB_OP_RX = re.compile(r'[.\[?+\-*/%&|^><]')
    _SUB_NEW_RX = re.compile(r'(?<![\w.])new\s')
    _SUB_UNSTABLE_RX = re.compile(r'(?<![\w.])(?:flag\d+|real\d+|v\d+|s_[0-9a-fA-F]+)(?![\w])')

    def _sub_split_ternary(self, frag):
        """Split the first `cond ? a : b` at its own nesting depth, or
        None when the shape is not exactly that (nested/missing colons
        decline; `??`, `?.` and quoted text never reach here -- the caller
        filters them first). Depth is relative: real ternaries sit inside
        grouping parens (`(T) - 1`), so absolute depth-0 matching would
        miss every one. Parts may carry unbalanced parens; purity checks
        do not care, and rewrites are literal text swaps."""
        n = len(frag)
        depth = 0
        q = -1
        dq = 0
        i = 0
        while i < n:
            c = frag[i]
            if c in '([{':
                depth += 1
            elif c in ')]}':
                depth -= 1
            elif c == '?':
                q = i
                dq = depth
                break
            i += 1
        if q < 0:
            return None
        depth = dq
        for j in range(q + 1, n):
            c = frag[j]
            if c in '([{':
                depth += 1
            elif c in ')]}':
                depth -= 1
            elif c == ':' and depth == dq and frag[j + 1:j + 2] != ':':
                return (frag[:q], frag[q + 1:j], frag[j + 1:])
        return None

    def _sub_pure(self, frag):
        """Admit only pure computations over stable locals and field reads."""
        if not frag:
            return False
        if '"' in frag or "'" in frag or '=>' in frag:
            return False
        if '??' in frag or '?.' in frag:
            return False
        if self._SUB_NEW_RX.search(frag):
            return False
        if self._impure(self._VAL_PURETYOF_RX.sub('', frag)):
            return False
        if self._SUB_UNSTABLE_RX.search(frag):
            return False
        if '?' in frag and self._sub_split_ternary(frag) is None:
            return False
        if not self._SUB_OP_RX.search(frag):
            return False
        return True

    def _sub_replace(self, rhs, frag, tok):
        """Replace a complete operand, never part of a larger operator tree."""
        code = mask_literals(rhs, False)[0]
        start = code.find(frag)
        if start < 0:
            return rhs
        end = start + len(frag)
        left, right = code[:start], code[end:]
        if re.search(r'[\w.>$]$|(?:\b(?:ref|out|in)|&)\s*$', left) or re.match(r'\w', right):
            return rhs
        if ')' in left and self._impure(left):
            return rhs  # an earlier argument may have mutated a captured field
        if not self._VAL_LOAD_RX.fullmatch(frag):
            # Grouping establishes both boundaries. In the power-of-two fill
            # idiom, subtraction binds tighter than both OR and right shift.
            grouped = (not left or left.endswith('(')) and (not right or right.startswith(')'))
            fill = (left.endswith(' | ') and right.startswith(' >> ') and
                    re.fullmatch(r'\([^()]*\([^()]*\)[^()]*\) - \d+|\w+ - \d+', frag))
            if not grouped and not fill:
                return rhs
        if left.endswith('(') and right.startswith(')') and (
                len(left) == 1 or left[-2] in ' (|&^+-*/%~!'):
            start -= 1
            end += 1
        return rhs[:start] + tok + rhs[end:]

    def _subexpr_cse(self, lines: List[str]) -> List[str]:
        """Reuse pure subexpressions only within a sequence of local definitions."""
        clean = [s.strip() for s in masked_lines(lines)]
        writes = Counter(tok for code in clean if '=' in code or '++' in code or '--' in code
                         for tok in self._VAL_KILL_ASSIGN_RX.findall(code))
        taken = {tok for code in clean if '&' in code or 'ref' in code or 'out' in code or 'in' in code
                 for tok in self._VAL_KILL_BYREF_RX.findall(code)}
        taken.update(self._param_names)
        unsafe = self._loop_lines(clean)
        available = []
        for i, line in enumerate(lines):
            m = self._LDEF_RX.match(clean[i]) if ' = ' in clean[i] else None
            if not m or unsafe[i] or not self._SUB_DECL_TOK_RX.match(m[1]):
                available.clear()
                continue
            start = len(line) - len(line.lstrip()) + m.start(2)
            tok, rhs = m[1], line[start:start + len(m[2])]
            if self._ASSIGN_RX.search(m[2]) or any(op in rhs for op in ('__accget(', '++', '--', 'new ', '=>')):
                available.clear()
                continue
            # Shorter expressions can expose a previously computed larger one.
            for _ in range(4):
                for frag, name in reversed(available):
                    if frag not in rhs:
                        continue
                    updated = self._sub_replace(rhs, frag, name)
                    if updated != rhs:
                        rhs = updated
                        break
                else:
                    break
            if rhs != line[start:start + len(m[2])]:
                lines[i] = line[:start] + rhs + line[start + len(m[2]):]
            if writes[tok] != 1 or tok in taken or not self._sub_pure(rhs):
                available.clear()
            else:
                available.append((rhs, tok))
        return lines

    _LBLDEF_RX = re.compile(r'^L_[0-9a-fA-F]+:$')
