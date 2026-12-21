import re
from typing import List

from il2cpp.prelude import HAVE_ICED
from il2cpp.cfg import _match_brace
from il2cpp.common import reachable
from il2cpp.text import mask_literals, sub_code
from il2cpp.terminator import RET, first_terminator

if HAVE_ICED:
    from il2cpp.prelude import FlowControl, Mnemonic, OpKind


class _StructureMixin:
    def _structure(self, blocks, bmap, m) -> List[str]:
        # reachable blocks only (dead chunks after ret/jmp poison dominators);
        self.ip2bid = bmap
        self._forward_empty(blocks)
        reach = reachable({b.bid: b.succs for b in blocks}, [0])
        self.reach = reach
        rrpo = [b for b in self.rpo if b in reach]
        dom = self._dominators(blocks, rrpo, reach)
        effects = getattr(self.L, '_init_effects', None)
        if effects and not self._pad_bids:
            self._dedupe_initializers(blocks, rrpo, dom, effects)
        self.pdom = self._postdominators(blocks, rrpo, reach)
        self.loop_of_hdr = self._loops(blocks, dom, reach)
        self._sw_depth = 0
        self._seh_regions = []
        self._boxed_bool_tmps = set()
        self._bstack = []
        self._pclose = []
        if getattr(self, 'eh', None) and self.eh.get('pads'):
            self._seh_prepare(blocks, bmap, reach)
        raw: List[str] = []
        self._edge(-1, 0, raw)
        self._seq(blocks, 0, set(), set(), raw, 0)
        # An out-of-line target may itself jump to another omitted block.
        # Visit each requested body once and scan only what was appended.
        pending = self._used_labels(raw)
        seen = set()
        while pending:
            seen.update(pending)
            first = len(raw)
            for lab in sorted(pending):
                bid = self.ip2bid.get(int(lab[2:], 16), -1)
                if bid < 0 or blocks[bid].consumed:
                    continue
                sub: List[str] = []
                self._seq(blocks, bid, set(), set(), sub, 0)
                self._seh_close_sublist(sub, blocks, 0)
                if sub:
                    raw.append('')
                    raw.extend(sub)
            pending = self._used_labels(raw[first:]) - seen
        if self._seh_regions:
            # the walk may have abandoned one or more regions without
            # reaching their close point (early returns inside loops/
            # switches); drop each orphaned `try {` rather than ship
            # unbalanced braces. Highest try_idx first, so an earlier
            # region's recorded index isn't shifted by a later removal.
            orphans = sorted((s for s in self._seh_regions
                               if s.get('opened') and not s.get('closed')
                               and s.get('try_idx') is not None and s.get('try_out') is raw),
                              key=lambda s: s['try_idx'], reverse=True)
            for seh in orphans:
                ti = seh['try_idx']
                if ti + 1 < len(raw) and raw[ti] == 'try' and raw[ti + 1] == '{':
                    raw = raw[:ti] + raw[ti + 2:]
                    seh['closed'] = True
                    seh.setdefault('orphaned', True)
            # deferred closes that never got a brace-pop flush: emit into
            # the list where their try-brace lives so the braces stay paired
            while self._pclose:
                seh = self._pclose.pop(0)
                lst = seh.get('try_out') or raw
                if not seh.get('clause_end'):
                    self._seh_emit_clause(blocks, lst, 0, seh)
        if self.phi_alias:
            al = self.phi_alias
            raw = [sub_code(self._TOKRX, lambda m: al.get(m[1], m[1]), s)
                   for s in raw]
        raw = self._resolve_labels(raw)
        raw = self._tidy_gotos(raw)
        raw = self._resolve_labels(raw)
        raw = self._hoist_shared_tails(raw)
        raw = self._resolve_labels(raw)
        raw = self._open_jump_scopes(raw)
        raw = self._drop_dead_copies(raw)
        raw = self._drop_dead_temps(raw)
        raw = [self._fold_consts(x) for x in raw]
        raw = self._for_sugar(raw)
        raw = self._foreach_sugar(raw)
        raw = self._rename_locals(raw, m)
        raw = self._phi_decl_hoist(raw)
        raw = self._bool_sugar(raw, m)
        raw = self._flag_inline(raw)
        raw = self._compound_assign(raw)
        raw = self._ternary(raw)
        raw = self._null_conditional(raw)
        raw = self._null_ternary_sugar(raw)
        raw = self._redundant_else(raw)
        raw = self._resource_blocks(raw)
        raw = self._member_fold(raw)
        raw = self._value_cse(raw)
        raw = self._subexpr_cse(raw)
        raw = self._copy_prop(raw)
        # Copy propagation can create redundant self-assignments, including on back edges.
        raw = self._selfcopy_drop(raw)
        # Recover single-field values before eliminating their unused declarations.
        raw = self._single_field_assign_fold(raw, m)
        raw = self._drop_dead_locals(raw)
        # Removing dead assignments can expose more shared tails.
        raw = self._hoist_shared_tails(raw)
        # Inlining copies can leave an adjacent flag with a single use.
        raw = self._flag_inline(raw)
        raw = self._elseif_flatten(raw)
        raw = self._phi_chain_decl_hoist(raw)
        # Recover string cases before switch synthesis folds the numeric hashes.
        raw = self._hash_string_switch(raw)
        raw = self._switch_synth(raw)
        # Tail hoisting and synthesized switches can leave dead assignments.
        raw = self._drop_dead_lastdef(raw)
        if any('sub_' in line for line in raw):
            raw = self._fence_void_calls(raw, m)
            raw = self._shared_equality_ops(raw, m)
            raw = self._shared_stub_casts(raw, m)
            raw = self._shared_conv_resolve(raw, m)
        raw = self._escape_keywords(raw)
        raw = self._fresh_array_brackets(raw)
        if getattr(self, '_checked_selects', None):
            raw = self._drop_checked_select_scratch(raw)
        rendered = self._name_interface_dispatch(self._render(raw))
        # Rendering can remove an empty conditional and the only use of a temporary.
        rendered = self._drop_dead_locals(rendered)
        # dead `unknown` stores overwritten next: the flow-insensitive
        # drop above keeps any temp read later, so an overwritten
        # first definition survives; this folds exactly those pairs
        # (adjacent overwrite, pure unknown RHS, no use between).
        rendered = self._drop_dead_unknown_store(rendered)
        return self._null_zero_rewrite(
            self._boxed_bool_null_fold(
                self._semantic_local_names(rendered, m)), m)

    # ------------------------------------------------------------------
    @staticmethod
    def _dedupe_initializers(blocks, order, dominators, effects):
        """A completed static initializer is idempotent along every dominated normal path."""
        seen = {}
        for bid in order:
            if bid not in effects:
                continue
            kept = []
            for stmt in blocks[bid].stmts:
                owner = effects[bid].get(stmt)
                if owner is not None:
                    mask = seen.get(owner, 0)
                    if mask & dominators[bid]:
                        continue
                    seen[owner] = mask | (1 << bid)
                kept.append(stmt)
            blocks[bid].stmts = kept

    # Count distinct methods only after excluding named helpers and returning callees.
    _EH_HELPER_MIN_WITNESSES = 25
    # a role decided 13:12 is a coin flip, and the two roles render
    # differently (`throw;` vs `throw x;`), so require a decisive margin
    _EH_HELPER_MIN_DOMINANCE = 4

    @staticmethod
    def _phi_tail_decl(s):
        """(type, tok, rhs) for a `T x = rhs;` tail line, else None. The `=`
        must be lone (no ==/=>/compound); `var` never qualifies."""
        t = s.strip()
        if not t.endswith(';'):
            return None
        eq = -1
        for k, c in enumerate(t):
            if c != '=':
                continue
            prev = t[k - 1] if k > 0 else ''
            nxt = t[k + 1] if k + 1 < len(t) else ''
            if prev in ('=', '!', '<', '>', '+', '-', '*', '/', '%',
                        '&', '|', '^') or nxt in ('=', '>'):
                continue
            eq = k
            break
        if eq < 0:
            return None
        lhs, rhs = t[:eq].rstrip(), t[eq + 1:].strip()
        if rhs.endswith(';'):
            rhs = rhs[:-1].strip()
        if not rhs:
            return None
        m = re.match(r'^(.+?)\s+([A-Za-z_@]\w*)$', lhs)
        if not m:
            return None
        typ = m.group(1)
        if typ == 'var' or typ.startswith(('ref ', 'scoped ref ')) \
                or not _StructureMixin._PHI_TAIL_NAME_RX.fullmatch(typ):
            return None
        return typ, m.group(2), rhs

    _PHI_FLOW_RX = re.compile(r'^(?:return|goto|throw|break|continue)\b')
    _PHI_WORD_RX = re.compile(r'@?\w+')
    _PHI_PRIOR_DECL_RX = re.compile(r'^\s*[A-Za-z_@][\w@.<>,\[\]*? ]+\s+[A-Za-z_@]\w*\s*;$')
    _PHI_TAIL_NAME_RX = re.compile(r'[A-Za-z_@][\w@.<>,\[\]*? ]+')

    def _phi_decl_match(self, lines, i, references, allow_non_tail=False):
        """Full hoist match at i, or None: `if (c) { ..; T x = a; } else
        { ..; T x = b; }` with x read after the join. Returns (indent,
        tok, typ, tc, ec, a1, a2, rhs1, rhs2) with absolute assignment indices.
        Every guard must hold: same token, same declared type word, tails
        last in their arms, no flow-break in either arm, no earlier read
        of x in the arms, no earlier visible decl/assignment of x, no
        address-taken anywhere, a later read of x, and arms longer than
        the lone tail (the pure single-assignment shape belongs to the
        ternary, which folds it with its declaration intact)."""
        n = len(lines)
        s = lines[i].strip()
        if not (s.startswith('if (') and s.endswith(')')):
            return None
        if i + 1 >= n or lines[i + 1].strip() != '{':
            return None
        tc = _match_brace(lines, i + 1)
        if tc < 0 or tc + 2 >= n:
            return None
        if lines[tc].strip() != '}' or lines[tc + 1].strip() != 'else' \
                or lines[tc + 2].strip() != '{':
            return None
        ec = _match_brace(lines, tc + 2)
        if ec < 0:
            return None
        then = lines[i + 2:tc]
        els = lines[tc + 3:ec]
        nn1 = [k for k, b in enumerate(then) if b.strip()]
        nn2 = [k for k, b in enumerate(els) if b.strip()]
        if not nn1 or not nn2:
            return None
        if len(nn1) == 1 and len(nn2) == 1:
            return None
        # Prefer the historical twin-tail proof. A separate phi copy
        # can follow a receiver declaration; admit that only when there
        # is exactly one matching declaration pair in these arms.
        p1 = self._phi_tail_decl(then[nn1[-1]])
        p2 = self._phi_tail_decl(els[nn2[-1]])
        if p1 is not None and p2 is not None and p1[:2] == p2[:2]:
            k1, k2 = nn1[-1], nn2[-1]
        else:
            if not allow_non_tail:
                return None
            d1 = [(k, p) for k, line in enumerate(then)
                  if (p := self._phi_tail_decl(line)) is not None]
            d2 = [(k, p) for k, line in enumerate(els)
                  if (p := self._phi_tail_decl(line)) is not None]
            pairs = [(k1, q1, k2, q2) for k1, q1 in d1 for k2, q2 in d2
                     if q1[:2] == q2[:2]]
            if len(pairs) != 1:
                return None
            k1, p1, k2, p2 = pairs[0]
        typ, tok, rhs1 = p1
        rhs2 = p2[2]
        for body in (then, els):
            for b in body:
                if self._PHI_FLOW_RX.match(b.strip()):
                    return None
        refs = references(tok)
        if not any(k > ec for k, _ in refs):
            return None
        esc = re.escape(tok)
        rx = re.compile(r'(?<![\w.])%s(?![\w])' % esc)
        a1 = i + 2 + k1
        a2 = tc + 3 + k2
        if any(tok in rhs and rx.search(mask_literals(rhs, False)[0]) for rhs in (rhs1, rhs2)):
            return None
        addr = re.compile(r'(?<!&)&(?!&)\s*%s\b|\b(?:ref|out|in)\s+%s\b' % (esc, esc))
        decl = re.compile(r'(?<![\w.])%s(?![\w])\s*(=(?![=>])|;)' % esc)
        tdecl = re.compile(
            r'[A-Za-z_@][\w@.<>,\[\]*?]*\s+%s(?![\w])'
            r'(?=\s*(?:=(?![=])|;|\bin\b|\)))' % esc)
        read = False
        for k, code in refs:
            if addr.search(code):
                return None
            if k < i and (decl.search(code) or tdecl.search(code)):
                return None
            if k > ec:
                if not code.lstrip().startswith(('return ', 'throw ', 'yield return ')) and tdecl.search(code):
                    return None
                read |= bool(rx.search(code))
            elif (i + 2 <= k < tc or tc + 3 <= k < ec) and k not in (a1, a2) and rx.search(code):
                return None
        if not read:
            return None
        indent = lines[i][:len(lines[i]) - len(lines[i].lstrip())]
        return indent, tok, typ, tc, ec, a1, a2, rhs1, rhs2

    def _phi_decl_hoist(self, lines, _round=0):
        """Hoist twin arm declarations above their `if`/`else`.

        `if (c) { ..; T x = a; } else { ..; T x = b; }` with x read after
        the join leaves x scoped to each arm (block-scoped declarations
        from `_rename_locals`): strip both tail decls to bare assignments
        and hoist one `T x;` above the `if`. See `_phi_decl_match` for the
        full guard list. A temp hoisted at two diamonds would redeclare,
        so a temp matching twice declines everywhere. Runs between
        `_rename_locals` (decl spellings exist) and `_bool_sugar` (which
        is flag-only and never sees the hoisted bare decl)."""
        # One index per round, built only if two arms actually share a declaration.
        occurrences = {}
        def references(tok):
            if not occurrences:
                comment = False
                for k, line in enumerate(lines):
                    code, comment = mask_literals(line, comment)
                    for name in set(self._PHI_WORD_RX.findall(code)):
                        occurrences.setdefault(name, []).append((k, code))
            return occurrences.get(tok, ())

        n = len(lines)
        found = []
        for q in range(n):
            if not lines[q].lstrip().startswith('if ('):
                continue
            prior_decl = (_round and q > 0 and self._PHI_PRIOR_DECL_RX.match(lines[q - 1]))
            hit = self._phi_decl_match(lines, q, references, _round > 0 and prior_decl)
            if hit is not None:
                found.append((q, hit))
        counts = {}
        for _, hit in found:
            counts[hit[1]] = counts.get(hit[1], 0) + 1
        at = {q: hit for q, hit in found if counts[hit[1]] == 1}
        if not at:
            return lines
        out = []
        i = 0
        while i < n:
            hit = at.get(i)
            if hit is None:
                out.append(lines[i])
                i += 1
                continue
            indent, tok, typ, tc, ec, a1, a2, rhs1, rhs2 = hit
            l1 = lines[a1]
            ind1 = l1[:len(l1) - len(l1.lstrip())]
            l2 = lines[a2]
            ind2 = l2[:len(l2) - len(l2.lstrip())]
            out.append('%s%s %s;' % (indent, typ, tok))
            out.extend(lines[i:a1])
            out.append('%s%s = %s;' % (ind1, tok, rhs1))
            out.extend(lines[a1 + 1:a2])
            out.append('%s%s = %s;' % (ind2, tok, rhs2))
            out.extend(lines[a2 + 1:ec + 1])
            i = ec + 1
        return self._phi_decl_hoist(out, _round + 1) if _round < 15 else out

    def _phi_chain_decl_hoist(self, lines):
        """Hoist one temp assigned at the tail of every if/else-if/else arm.

        Each arm must reach the join, assign the same concrete declaration
        exactly once, and leave no earlier use. A later read proves the
        declaration is needed outside the arms. Without a final else the
        value is not defined on every path, so that shape always declines.
        """
        matches = []
        n = len(lines)
        for i, line in enumerate(lines):
            if not (line.strip().startswith('if (') and line.strip().endswith(')')):
                continue
            arms, heads = [], []
            head = i
            while head + 1 < n and lines[head + 1].strip() == '{':
                close = _match_brace(lines, head + 1)
                if close < 0:
                    break
                arms.append((head + 2, close))
                heads.append(head)
                nxt = close + 1
                if nxt + 1 >= n:
                    break
                s = lines[nxt].strip()
                if s.startswith('else if (') and s.endswith(')'):
                    head = nxt
                    continue
                if s == 'else' and lines[nxt + 1].strip() == '{':
                    ec = _match_brace(lines, nxt + 1)
                    if ec >= 0:
                        arms.append((nxt + 2, ec))
                    break
                break
            if len(arms) < 3 or len(heads) != len(arms) - 1:
                continue
            tails = []
            for start, end in arms:
                live = [k for k in range(start, end) if lines[k].strip()]
                if not live:
                    break
                hit = self._phi_tail_decl(lines[live[-1]])
                if hit is None:
                    break
                tails.append((live[-1], hit, len(live)))
            if len(tails) != len(arms) or all(t[2] == 1 for t in tails):
                continue
            typ, tok = tails[0][1][:2]
            # `object` is the unresolved-value marker; hoisting its
            # path-local 0/1 aliases would claim a join type we cannot prove.
            if typ in ('object', 'dynamic'):
                continue
            if any(t[1][:2] != (typ, tok) for t in tails):
                continue
            rx = re.compile(r'(?<![\w.])%s(?!\w)' % re.escape(tok))
            if any(rx.search(lines[h]) for h in heads[1:]):
                continue
            if any(rx.search(lines[k]) for (start, _), (tail, _, _) in zip(arms, tails)
                   for k in range(start, tail)):
                continue
            if any(rx.search(t[1][2]) for t in tails):
                continue
            flow = re.compile(r'^(?:return|goto|throw|break|continue)\b')
            if any(flow.match(lines[k].strip()) for start, end in arms
                   for k in range(start, end)):
                continue
            addr = re.compile(r'(?<!&)&(?!&)\s*%s\b|\b(?:ref|out|in)\s+%s\b'
                              % (re.escape(tok), re.escape(tok)))
            if any(addr.search(s) for s in lines):
                continue
            prior = re.compile(r'(?<![\w.])%s(?!\w)\s*(?:=(?!=)|;)' % re.escape(tok))
            if any(prior.search(s) for s in lines[:i]):
                continue
            end = arms[-1][1]
            if not any(rx.search(s) for s in lines[end + 1:]):
                continue
            later_decl = re.compile(
                r'[A-Za-z_@][\w@.<>,\[\]*?]*\s+%s(?!\w)(?=\s*(?:=(?!=)|;))'
                % re.escape(tok))
            if any(later_decl.search(s) for s in lines[end + 1:]):
                continue
            matches.append((i, end, typ, tok, tails))
        chosen = []
        for hit in matches:
            if chosen and hit[0] <= chosen[-1][1]:
                continue
            if sum(x[3] == hit[3] for x in matches) != 1:
                continue
            chosen.append(hit)
        out = list(lines)
        for i, _, typ, tok, tails in reversed(chosen):
            for k, decl, _ in tails:
                indent = out[k][:len(out[k]) - len(out[k].lstrip())]
                out[k] = '%s%s = %s;' % (indent, tok, decl[2])
            indent = out[i][:len(out[i]) - len(out[i].lstrip())]
            out.insert(i, '%s%s %s;' % (indent, typ, tok))
        return out

    def _ensure_eh_helper_set(self):
        """Identify exception helpers once per binary from independent pad-bearing methods.

        Scan real blocks: a linear window can reverse the roles of raise and rethrow. Count one
        vote per native entry and require both a minimum witness count and a decisive role margin.
        Sharing a callee with a helper is insufficient evidence.
        """
        L = self.L
        if getattr(L, 'eh_helper_set', None) is not None:
            return
        # publish the sentinel before scanning: the scan calls straight
        # back into _seh_helpers, and a half-built set must never be
        # observable to a render
        L.eh_helper_set = {}
        il = getattr(L, 'il', None)
        meta = getattr(il, 'meta', None)
        if meta is None or not hasattr(il, 'eh_regions'):
            return
        votes = {'rethrow_va': {}, 'raise_va': {}}
        seen = set()
        for m in getattr(meta, 'methods', ()) or ():
            addr = getattr(m, 'addr', 0)
            if not addr or addr in seen:
                continue
            seen.add(addr)
            try:
                eh = il.eh_regions(addr)
            except Exception:
                continue
            if not eh or not (eh.get('pads') or ()):
                continue
            try:
                insns, skip = self._decode(m)
                if not insns:
                    continue
                self.skip_ips = skip
                self.entry_ip = insns[0].ip
                self.last_ip = insns[-1].next_ip
                blocks, bmap = self._make_blocks(
                    insns, skip, self._scan_jump_table_leaders())
                if not blocks or len(blocks) > 3000:
                    continue
                self._pad_bids = set()
                for p in eh.get('pads') or ():
                    bi = bmap.get(p)
                    if bi is not None:
                        self._pad_bids.add(bi)
                L.rethrow_va = None
                L.raise_va = None
                self._seh_helpers(blocks, bmap)
            except Exception:
                continue
            for role in ('rethrow_va', 'raise_va'):
                va = getattr(L, role, None)
                if va:
                    votes[role][va] = votes[role].get(va, 0) + 1
        proven = {}
        for va in sorted(set(votes['rethrow_va']) | set(votes['raise_va'])):
            nre = votes['rethrow_va'].get(va, 0)
            nra = votes['raise_va'].get(va, 0)
            if max(nre, nra) < self._EH_HELPER_MIN_WITNESSES:
                continue
            # A close vote cannot distinguish throw from rethrow.
            lo = min(nre, nra)
            if lo and max(nre, nra) < lo * self._EH_HELPER_MIN_DOMINANCE:
                continue
            proven[va] = 'rethrow_va' if nre >= nra else 'raise_va'
        L.eh_helper_set = proven
        L.rethrow_va = None
        L.raise_va = None

    def _eh_helper_ok(self, va):
        """Reject managed methods, exports, known runtime helpers and returning functions."""
        if not va:
            return False
        il = getattr(self.L, 'il', None)
        if il is None:
            return True
        if va in (getattr(il, 'addr_to_method', None) or {}):
            return False
        # addr_candidates is a defaultdict; .get keeps this probe side-effect free
        cands = getattr(il, 'addr_candidates', None)
        if cands is not None and cands.get(va):
            return False
        b = getattr(il, 'bin', None)
        if b is not None and va in (getattr(b, 'exports', None) or {}):
            return False
        # Keep existing runtime identities, including a helper that raises a specific exception.
        L = self.L
        if hasattr(L, '_runtime_checked'):
            L._identify_runtime(va)
        names = getattr(L, 'rt_names', None) or {}
        if va in names:
            return False
        for attr in ('rt_init_meta', 'rt_alloc', 'rt_value_box', 'rt_sqrt'):
            if va == getattr(L, attr, None):
                return False
        for attr in ('rt_arrnew', 'rt_wbarrier', '_sqrt_helpers', 'rt_iface', 'rt_isinst', 'rt_interlocked', 'rt_exceptions'):
            if va in (getattr(L, attr, None) or ()):
                return False
        twin = getattr(L, '_is_class_init_twin', None)
        if twin is not None:
            try:
                if twin(va):
                    return False
            except Exception:
                pass
        final = getattr(L, '_thunk_final', None)
        if final is not None:
            try:
                t = final(va)
            except Exception:
                t = None
            # A direct jump to a known runtime helper inherits that identity.
            if t is not None and t != va:
                if t in names or t == getattr(L, 'rt_init_meta', None):
                    return False
                if b is not None and t in (getattr(b, 'exports', None) or {}):
                    return False
        # A throw helper cannot return.
        if self._eh_helper_returns(va):
            return False
        return True

    def _eh_helper_returns(self, va):
        """Cache whether the first observed terminator is a return.

        A return rules out a throw helper. Invalid, unreadable and truncated code provides no such
        evidence.
        """
        cache = getattr(self, '_eh_returns_cache', None)
        if cache is None:
            cache = self._eh_returns_cache = {}
        if va in cache:
            return cache[va]
        il = getattr(self.L, 'il', None)
        b = getattr(il, 'bin', None) if il is not None else None
        res = first_terminator(b, va) == RET
        cache[va] = res
        return res

    def _seh_helpers(self, blocks, bmap):
        """Find per-method exception candidates in handler blocks.

        A wrapper test can identify a rethrow target. The final call before a trap can identify a
        raise target. Both must pass _eh_helper_ok.
        """
        L = self.L
        for p in self.eh.get('pads') or ():
            bi = bmap.get(p)
            if bi is None:
                continue
            comp = []
            seen = set()
            stack = [bi]
            while stack:
                x = stack.pop()
                if x in seen:
                    continue
                seen.add(x)
                comp.append(x)
                for s in blocks[x].succs:
                    if s >= 0 and s not in seen:
                        stack.append(s)
            for cb in comp:
                for ins in blocks[cb].insns:
                    if ins.flow_control == FlowControl.CONDITIONAL_BRANCH                             and ins.op0_kind == OpKind.NEAR_BRANCH64:
                        tb = bmap.get(ins.near_branch_target)
                        if tb is None:
                            continue
                        for w in blocks[tb].insns:
                            if w.mnemonic == Mnemonic.CALL and w.op0_kind == OpKind.NEAR_BRANCH64:
                                if not self._eh_helper_ok(w.near_branch_target):
                                    continue
                                L.rethrow_va = w.near_branch_target
                                return
            for cb in sorted(comp, reverse=True):
                if blocks[cb].term and blocks[cb].term[0] == 'abort':
                    for w in reversed(blocks[cb].insns):
                        if w.mnemonic == Mnemonic.CALL and w.op0_kind == OpKind.NEAR_BRANCH64:
                            if not self._eh_helper_ok(w.near_branch_target):
                                continue
                            L.raise_va = w.near_branch_target
                            return
