from il2cpp.prelude import *  # noqa: F401,F403
from il2cpp.cfg import LBL, _abandon_at_region_close, _ends_flow

class _EmitMixin:
    def _edge(self, src: int, dst: int, out: List[str]):
        """Emit the phi copies that belong on the CFG edge src -> dst."""
        cps = self.phi_copies.get((src, dst))
        if cps:
            out.extend(cps)

    def _goto(self, blocks, tgt: int) -> str:
        b = blocks[tgt]
        return 'goto L_%x;' % b.insns[0].ip if b.insns else 'break;'

    def _leave_loop(self, blocks, tgt, out):
        """Only the chosen continuation can be reached by a plain break."""
        if not self._sw_depth and tgt == self._loop_exit:
            out.append('break;')
            return
        if self._seh_regions or self._pad_bids or not self._return_path(blocks, tgt, out):
            out.append(self._goto(blocks, tgt))

    def _return_path(self, blocks, start, out, *, shared_catch=False):
        """Replay an empty path to RET with its own edge assignments."""
        path = []
        cur = start
        while 0 <= cur < len(blocks) and len(path) < 16:
            b = blocks[cur]
            if b.stmts or cur in self.loop_of_hdr:
                return False
            if cur in self._pad_bids and not (shared_catch and cur == start):
                return False
            if any(cur == region['open'] or cur == region['close'] and b.term != ('ret',)
                   for region in self._seh_regions):
                return False
            if b.term == ('ret',):
                if self._seh_regions and (cur not in self.reach or
                                          b.ret and not re.fullmatch(r'[A-Za-z_]\w*|-?\d+', b.ret)):
                    return False
                for a, z in path:
                    self._edge(a, z, out)
                out.append('return %s;' % b.ret if b.ret else 'return;')
                return True
            if not b.term or b.term[0] not in ('fall', 'jmp') or b.succs != [b.term[1]]:
                return False
            dst = b.term[1]
            if self._seh_regions and not shared_catch:
                # Copies crossing a protection boundary cannot introduce a
                # new throwing operation at the source of the transfer.
                if any(not re.fullmatch(r'\w+ = (?:&?\w+|-?\d+);', line)
                       for line in self.phi_copies.get((cur, dst), ())):
                    return False
            path.append((cur, dst))
            cur = dst
        return False

    def _branch(self, blocks, src, tgt, stop, in_loop, out, depth):
        if tgt < 0:
            return
        self._edge(src, tgt, out)
        self._seq(blocks, tgt, stop, in_loop, out, depth)

    def _seq(self, blocks, start, stop: Set[int], in_loop: Set[int],
             out: List[str], depth: int, _enter_stop: bool = False,
             _active_loop_header: Optional[int] = None,
             _suppress_start_label: bool = False):
        if depth > 60:
            raise IncompleteLift('control-flow nesting exceeds 60 levels')
        cur = start
        guard = 0
        entering = True
        while 0 <= cur < len(blocks):
            initial = entering
            if cur in stop and not (_enter_stop and initial):
                # the join is reached; a try whose exact close block IS the
                # join closes here, before the walk abandons it (the ret/
                # stop handlers below never see this block)
                self._seh_close_here(cur, blocks, out, depth)
                self._seh_close_overdue(blocks, out, depth, cur, stop)
                if in_loop and cur == self._loop_header and (len(stop) > 1 or self._sw_depth):
                    out.append('continue;')
                return
            entering = False
            guard += 1
            if guard > len(blocks) + 1:
                raise IncompleteLift('control-flow walk failed to converge')
            b = blocks[cur]
            if in_loop and cur not in in_loop:
                # abandoning the loop: a region opened inside the loop whose
                # close is only reachable through the loop (past the stop set
                # the walk just gave up on) must close HERE, or the fork-
                # arm pops ahead eat its stray `try` frame (LocalPop: rendered
                # `else { try {...} break; }` with the finally after the loop)
                self._seh_close_here(cur, blocks, out, depth)
                self._seh_close_overdue(blocks, out, depth, cur, stop)
                self._leave_loop(blocks, cur, out)
                return
            if in_loop and cur in in_loop and _abandon_at_region_close(blocks, cur, in_loop, stop, self._seh_regions):
                # the walk reached a region's close block that lies INSIDE
                # this loop's body set but whose try opened BEFORE the loop
                # (ScriptableRenderer.InternalStartRendering: try wraps the
                # loop; the close/`finally` block got classified in the loop
                # body). Emitting the try's `}`/clause here would strand it
                # before the loop's own `}`/while -- abandon to the caller
                # and let the parent walk close the region after the loop.
                # BUT when the latch block carries its own statements they
                # belong to this iteration (23762: the navigation store on
                # the non-null path): emit them with the backedge copies
                # and fall off the end -- the structured loop itself is the
                # backedge, so no break/exit may render here. Only an empty
                # latch keeps the old break-out. (`_seh_close_overdue`
                # cannot close this region: its close == cur is already in
                # the reachable set it computes.)
                ab = blocks[cur]
                if ab.stmts:
                    if ab.insns:
                        out.append('%sL_%x:' % (LBL, ab.insns[0].ip))
                    out.extend(ab.stmts)
                    ab.consumed = True
                    self._edge(cur, self._loop_header, out)
                    return
                self._seh_close_overdue(blocks, out, depth, cur, stop)
                self._leave_loop(blocks, cur, out)
                return
            if b.consumed:
                # A guard and a switch hole can share an epilogue. This edge
                # has already emitted its copies; replay only the return.
                if (not getattr(self, '_seh_in_clause', False) and 'try' not in self._bstack and
                        (b.term == ('ret',) or self._seh_regions) and self._return_path(blocks, cur, out)):
                    return
                # A previously rendered sibling can still expose a short
                # linear tail before this branch's own stop/join. Replaying
                # that proven path is exact CFG tail duplication and avoids
                # an illegal goto into the sibling's lexical scope.
                if self._replay_consumed_linear_to_stop(
                        blocks, cur, stop, in_loop, out):
                    return
                # Otherwise a goto into already-rendered territory leaves
                # this list's walk the same way `ret`/`stop` do -- a region
                # opened in `out` that never reached its close block here
                # would otherwise dangle past every cleanup pass that only
                # knows to look at `raw`.
                self._seh_close_sublist(out, blocks, depth)
                out.append(self._goto(blocks, cur))
                return
            # EH ranges are half open. Adjacent tries share a boundary, even
            # when the second protected block is a loop header.
            self._seh_close_here(cur, blocks, out, depth)
            self._seh_open_here(cur, out)
            if (cur != _active_loop_header and cur in self.loop_of_hdr and
                    (len(self.loop_of_hdr[cur][0]) > 1 or not self._seh_regions and not self._pad_bids)):
                from il2cpp.dec.search_loop import terminal_search
                exit_bid = terminal_search(self, blocks, cur, stop, in_loop, out, depth)
                if exit_bid is None:
                    from il2cpp.dec.joined_search import joined_search
                    exit_bid = joined_search(self, blocks, cur, stop, in_loop, out, depth)
                if exit_bid is None:
                    exit_bid = self._emit_loop(blocks, cur, out, in_loop, depth)
                if exit_bid is None or exit_bid in stop:
                    return
                cur = exit_bid
                continue
            b.consumed = True
            if b.insns and not (_suppress_start_label and initial):
                out.append('%sL_%x:' % (LBL, b.insns[0].ip))
            out.extend(b.stmts)
            term = b.term or ('stop',)
            kind = term[0]
            if kind == 'ret':
                self._flush_pclose(blocks, out, depth)
                self._seh_close_all_open(blocks, out, depth)
                out.append('return %s;' % b.ret if b.ret else 'return;')
                return
            if kind == 'switch':
                J = self._emit_switch(blocks, b, stop, in_loop, out, depth)
                if J is None or J < 0:
                    self._flush_pclose(blocks, out, depth)
                    self._seh_close_all_open(blocks, out, depth)
                    return
                if J in stop or blocks[J].consumed:
                    self._seh_close_here(J, blocks, out, depth)
                    self._seh_close_overdue(blocks, out, depth, J)
                    return
                cur = J
                continue
            if kind in ('stop', 'abort'):
                if kind == 'abort' and not (b.stmts and _ends_flow(b.stmts[-1])):
                    out.append('throw new global::System.NotSupportedException("Native trap at %#x");'
                               % b.insns[-1].ip)
                self._flush_pclose(blocks, out, depth)
                self._seh_close_all_open(blocks, out, depth)
                return
            if kind in ('jmp', 'fall'):
                t = term[1]
                if t < 0:
                    return
                self._edge(cur, t, out)
                cur = t
                continue
            if kind == 'jcc':
                _, t, f = term
                cond = b.cond or 'true'
                # loop-exit branch: exactly one edge leaves the current loop
                if in_loop and t >= 0 and f >= 0:
                    # In a multi-latch loop the header can retry itself or
                    # proceed into another in-loop arm. Falling through the
                    # header stop on a retry would also execute that arm.
                    if cur==_active_loop_header and t!=f and cur in (t,f) and t in in_loop and f in in_loop:
                        nxt=f if t==cur else t
                        out.extend(['if (%s)'%(cond if t==cur else '!(%s)'%cond),'{'])
                        self._edge(cur,cur,out);out.extend(['continue;','}'])
                        self._edge(cur,nxt,out);cur=nxt;continue
                    t_in = t in in_loop
                    f_in = f in in_loop
                    if t_in != f_in:
                        ex, nxt = (f, t) if t_in else (t, f)
                        out.append('if (%s)' % (cond if ex == t else '!(%s)' % cond))
                        out.append('{')
                        self._edge(cur, ex, out)
                        self._leave_loop(blocks, ex, out)
                        out.append('}')
                        self._edge(cur, nxt, out)
                        cur = nxt
                        continue
                J = self._ipdom(cur, self.pdom)
                if J<0 and not stop and not in_loop and not self._sw_depth and not self._seh_regions and not self._pad_bids:
                    shared=self._guarded_continuation(blocks,cur,out)
                    if shared is not None:
                        cur=shared;continue
                if J >= 0 and (J in stop or blocks[J].consumed or J == cur or in_loop and J not in in_loop):
                    J = -1
                sub_stop = stop | ({J} if J >= 0 else set())
                if J >= 0 and self._seh_regions:
                    # a try region whose open block lies inside one fork arm
                    # but whose close is beyond the join must open ABOVE the
                    # fork: opening it inside the arm (its `try {` then
                    # precedes the arm's closing `}`) makes the arm's pop
                    # eat the `try` frame and render `try {} else {}` at
                    # 1,026 sites -- the arm can never close it, and
                    # hoisting keeps the fork's own frames on top of it.
                    rt = self._arm_reach(blocks, t, sub_stop) if t >= 0 else set()
                    rf = self._arm_reach(blocks, f, sub_stop) if f >= 0 else set()
                    for seh in self._seh_regions:
                        if seh.get('opened') or seh.get('closed'):
                            continue
                        op = seh.get('open')
                        # Reachability includes the stop itself. A try starting
                        # at a join protects neither of its incoming arms.
                        if op is None or op in sub_stop:
                            continue
                        cl = seh.get('close')
                        if op in rt or op in rf:
                            if cl is not None and (cl in rt or cl in rf):
                                continue  # opens AND closes inside an arm
                            if cl is None:
                                # ret-close region (funclet owns the method
                                # teardown): there IS no close beyond the
                                # join, so there is nothing to hoist FOR --
                                # keep the try inside the arm where it
                                # opened, and _seh_close_top_try fires its
                                # clause when the arm's brace pops
                                # (SocketNativeSource.ReceiveLoop: hoisting
                                # it made _seh_close_top_try skip it, the
                                # frame popped unclosed at the fork, and
                                # the catch landed after the loop's `}`
                                # via the teardown `ret`).
                                continue
                            seh['opened'] = True
                            seh['hoisted'] = True
                            seh['try_idx'] = len(out)
                            seh['try_out'] = out
                            out.append('try')
                            out.append('{')
                            self._bstack.append('try')
                            seh['brace_pos'] = len(self._bstack)
                # Even a direct-to-join edge may carry reads which can throw.
                # Run those copies on that arm only, after evaluating the test.
                if J >= 0 and J in (t, f) and not self.phi_copies.get((cur, J)):
                    out.append('if (%s)' % (cond if f == J else '!(%s)' % cond))
                    out.append('{')
                    self._brace_push('if')
                    self._branch(blocks, cur, t if f == J else f, sub_stop, in_loop, out, depth + 1)
                    self._seh_close_top_try(blocks, out, depth)
                    self._flush_pclose(blocks, out, depth)
                    out.append('}')
                    self._brace_pop(blocks, out, depth)
                else:
                    out.append('if (%s)' % cond)
                    out.append('{')
                    self._brace_push('if')
                    self._branch(blocks, cur, t, sub_stop, in_loop, out, depth + 1)
                    self._seh_close_top_try(blocks, out, depth)
                    out.append('}')
                    # no flush here: the `else` fork is still to come, so a
                    # deferred close must not land between the if's `}` and
                    # the `else` (it would render `try {} else {}`)
                    self._brace_pop_silent()
                    out.append('else')
                    out.append('{')
                    self._brace_push('else')
                    self._branch(blocks, cur, f, sub_stop, in_loop, out, depth + 1)
                    self._seh_close_top_try(blocks, out, depth)
                    self._flush_pclose(blocks, out, depth)
                    out.append('}')
                    self._brace_pop(blocks, out, depth)
                if J >= 0 and J not in stop and not blocks[J].consumed:
                    cur = J
                    continue
                return
            return

    def _guarded_continuation(self,blocks,cur,out):
        """One arm can return before two private linear prefixes meet. The
        shared continuation is not a postdominator. Walk it once at parent
        scope; replay only the constant return, never consume its epilogue.
        """
        b=blocks[cur];reach=getattr(self,'reach',None)
        if (not reach or not b.cond or not b.term or b.term[0]!='jcc' or self.loop_of_hdr or
                len(blocks)>256 or set(b.succs)!=set(b.term[1:])):return None
        t,f=b.term[1:];roots=(t,f)
        if t==f or any(k not in reach or blocks[k].consumed for k in roots):return None
        def incoming(k):return {i for i in blocks[k].preds if i in reach}
        for guarded in roots:
            g=blocks[guarded]
            if (not g.term or g.term[0]!='jcc' or not g.cond or incoming(guarded)!={cur} or
                    len(g.succs)!=2 or set(g.succs)!=set(g.term[1:])):continue
            ends=[i for i in g.succs if i in reach and blocks[i].term==('ret',) and not blocks[i].stmts and
                  not blocks[i].succs and blocks[i].ret in ('','0','1','true','false')]
            if len(ends)!=1 or ends[0] in roots:continue
            ret=ends[0];cont=next(i for i in g.succs if i!=ret)
            def linear(prev,k):
                path=[]
                while k in reach and k!=cur and k!=ret and not blocks[k].consumed and not blocks[k].is_entry:
                    if len(incoming(k))>1:return path,k,prev
                    z=blocks[k];term=z.term or ()
                    if (k==guarded or k in path or len(path)>=24 or incoming(k)!={prev} or not term or
                            term[0] not in ('fall','jmp') or z.succs!=[term[1]]):break
                    path.append(k);prev,k=k,term[1]
                return None
            paths={k:linear(guarded,cont) if k==guarded else linear(cur,k) for k in roots}
            if not all(paths.values()):continue
            a,j,p=paths[t];c,k,q=paths[f]
            if j!=k or p==q or j in (cur,guarded,ret) or incoming(j)!={p,q} or set(a)&set(c):continue
            # No graph or output mutation before the complete proof. Edge
            # copies, including the direct-to-join case, stay in their arm.
            for first,header in ((t,'if (%s)'%b.cond),(f,'else')):
                out.extend([header,'{']);self._edge(cur,first,out)
                if first==guarded:
                    g.consumed=True;out.extend(g.stmts)
                    out.extend(['if (%s)'%(g.cond if ret==g.term[1] else '!(%s)'%g.cond),'{'])
                    self._edge(guarded,ret,out);rv=blocks[ret].ret
                    out.extend(['return %s;'%rv if rv else 'return;','}']);self._edge(guarded,cont,out)
                for n in paths[first][0]:
                    z=blocks[n];z.consumed=True;out.extend(z.stmts);self._edge(n,z.term[1],out)
                out.append('}')
            return j
        return None

    def _emit_switch(self, blocks, b, stop, in_loop, out, depth):
        """Guarded jump tables cover every index which can reach the dispatch."""
        groups = {}
        for cv, tip in enumerate(b.switch_targets):
            groups.setdefault(self.ip2bid[tip], []).append(cv)
        join = self._ipdom(b.bid, self.pdom)
        if join >= 0 and (join in stop or blocks[join].consumed or in_loop and join not in in_loop):
            join = -1
        sub_stop = stop | {join} if join >= 0 else stop
        # A case can enter another case after that case's dispatch-edge copies.
        # Keep overlapping arms at parent scope so both paths can reach them.
        seen = set()
        shared = False
        for target in groups:
            arm = self._arm_reach(blocks, target, sub_stop) - sub_stop
            if not seen.isdisjoint(arm):
                shared = True
                break
            seen.update(arm)
        out.extend(('switch (%s)' % (b.switch_idx or '?'), '{'))
        self._brace_push('switch')
        self._sw_depth += 1
        last = next(reversed(groups))
        for target, cases in groups.items():
            out.extend('case %d:' % cv for cv in cases)
            if target == last:
                out.append('default:')
            out.append('{')
            self._brace_push('case')
            sub = []
            if shared and target not in sub_stop:
                self._edge(b.bid, target, sub)
                sub.append(self._goto(blocks, target))
            else:
                self._branch(blocks, b.bid, target, sub_stop, in_loop, sub, depth + 1)
                self._seh_close_sublist(sub, blocks, depth + 1)
            out.extend(sub)
            if not sub or not _ends_flow(sub[-1]):
                out.append('break;')
            out.append('}')
            self._brace_pop(blocks, out, depth)
        self._sw_depth -= 1
        out.append('}')
        self._brace_pop(blocks, out, depth)
        return join

    def _replay_consumed_linear_to_stop(
            self, blocks, start: int, stop: Set[int],
            in_loop: Set[int], out: List[str]) -> bool:
        """Duplicate a consumed straight-line CFG tail up to this arm's join.

        Structuring one sibling first can leave another sibling reaching the
        same already-consumed native blocks. A textual goto to that first arm
        is illegal C#. If every intervening block is consumed, linear, free of
        SEH boundaries, and ends exactly at this walk's stop set, replaying its
        statements and edge-phi copies is the same native path at the current
        site. Prove the complete path before emitting anything.
        """
        if not stop:
            return False
        path = []
        cur = start
        seen = set()
        for _ in range(128):
            if cur in stop:
                break
            if cur in seen or not (0 <= cur < len(blocks)):
                return False
            seen.add(cur)
            if in_loop and cur not in in_loop:
                return False
            b = blocks[cur]
            if not b.consumed or b.is_entry or cur in self._pad_bids:
                return False
            if any(cur in (seh.get('open'), seh.get('close'))
                   for seh in self._seh_regions):
                return False
            term = b.term or ('stop',)
            if term[0] not in ('jmp', 'fall') or len(b.succs) != 1:
                return False
            nxt = term[1]
            if nxt != b.succs[0] or nxt < 0:
                return False
            path.append((cur, nxt))
            cur = nxt
        else:
            return False
        if not path or cur not in stop:
            return False
        for bid, nxt in path:
            out.extend(blocks[bid].stmts)
            self._edge(bid, nxt, out)
        return True

    def _loop_shared_entry_gate(self, blocks, hdr: int,
                                body_ids: Set[int]):
        """Collapse ``header -> gate-or-shared`` into one short-circuit exit.

        This common native loop shape sends one header arm directly to the
        body and the other through a second, statement-free exit test before
        reaching that same body. Rendering the first arm consumes the shared
        body and leaves the second arm with a goto into its lexical scope.
        With one gate predecessor, no SEH boundary and no edge copies, the two
        tests are exactly ``if (header_to_gate && gate_to_exit) break``.
        """
        h = blocks[hdr]
        term = h.term or ('stop',)
        if term[0] != 'jcc' or not h.cond:
            return None
        for gate, shared in ((term[1], term[2]), (term[2], term[1])):
            if (gate not in body_ids or shared not in body_ids
                    or not (0 <= gate < len(blocks))):
                continue
            g = blocks[gate]
            gt = g.term or ('stop',)
            if (g.stmts or gt[0] != 'jcc' or not g.cond
                    or g.preds != [hdr]):
                continue
            if gate in self._pad_bids or any(
                    gate in (seh.get('open'), seh.get('close'))
                    for seh in self._seh_regions):
                continue
            if gt[1] == shared and gt[2] not in body_ids:
                exit_bid = gt[2]
            elif gt[2] == shared and gt[1] not in body_ids:
                exit_bid = gt[1]
            else:
                continue
            if not (0 <= exit_bid < len(blocks)):
                continue
            edges = ((hdr, gate), (hdr, shared),
                     (gate, shared), (gate, exit_bid))
            if any(self.phi_copies.get(edge) for edge in edges):
                continue
            to_gate = h.cond if term[1] == gate else '!(%s)' % h.cond
            to_exit = g.cond if gt[1] == exit_bid else '!(%s)' % g.cond
            to_gate = self._simplify_cond(to_gate)
            to_exit = self._simplify_cond(to_exit)
            return gate, shared, exit_bid, '(%s) && (%s)' % (to_gate, to_exit)
        return None

    def _linear_search_loop(self,blocks,hdr,latch,body,exits,outer,out,depth):
        """Bottom-tested loop with linear exit arms converging at one join.
        Render each exit's work *inside* its guard; only the common join
        follows the loop. Test the latch before its back-edge copies."""
        if not outer or len(exits)!=2 or hdr==latch or self._seh_regions or self._sw_depth:return None
        chain=[];seen=set();k=hdr
        while k in body and k not in seen:
            b=blocks[k];term=b.term or ();inside=[n for n in b.succs if n in body]
            if (b.consumed or (k!=hdr and (k in self.loop_of_hdr or set(b.preds)!={chain[-1]})) or
                    len(inside)!=1 or not term or term[0] not in ('jmp','fall','jcc') or
                    (term[0]=='jcc')!=(len(b.succs)==2)):return None
            seen.add(k);chain.append(k);k=inside[0]
        if seen!=body or k!=hdr or chain[-1]!=latch or blocks[latch].term[0]!='jcc':return None
        def tail(n):
            path=[]
            while 0<=n<len(blocks) and n not in body and n not in path and len(path)<32:
                path.append(n);b=blocks[n]
                if not b.term or b.term[0] not in ('jmp','fall') or len(b.succs)!=1:break
                n=b.succs[0]
            return path
        paths={n:tail(n) for n in exits};a,z=paths.values();join=next((n for n in a if n in z),None)
        if join is None or blocks[join].consumed or outer and join not in outer:return None
        for start,path in paths.items():
            arm=path[:path.index(join)];prev=body
            for n in arm:
                b=blocks[n]
                if b.consumed or n in self.loop_of_hdr or outer and n not in outer or not set(b.preds)<=prev:return None
                prev={n}
            paths[start]=arm
        # No other entry can land in the middle of a private arm.
        if blocks[hdr].insns:out.append('%sL_%x:'%(LBL,blocks[hdr].insns[0].ip))
        out.extend(('while (true)','{'));self._brace_push('loop')
        for k in chain:
            b=blocks[k];b.consumed=True;out.extend(b.stmts);t=b.term
            if t[0]=='jcc':
                ex,nxt=(t[1],t[2]) if t[1] not in body else (t[2],t[1]);cond=b.cond or 'true'
                out.extend(('if (%s)'%(cond if ex==t[1] else '!(%s)'%cond),'{'));self._edge(k,ex,out)
                for n in paths[ex]:
                    a=blocks[n];a.consumed=True;out.extend(a.stmts);self._edge(n,a.succs[0],out)
                out.extend(('break;','}'));self._edge(k,nxt,out)
            else:self._edge(k,t[1],out)
        out.append('}');self._brace_pop(blocks,out,depth);return join

    def _emit_loop(self, blocks, hdr, out: List[str], outer_loop: Set[int],
                   depth: int) -> Optional[int]:
        body_ids, latch = self.loop_of_hdr[hdr]
        h = blocks[hdr]
        exits = set()
        for bid in body_ids:
            for s in blocks[bid].succs:
                if s >= 0 and s not in body_ids:
                    exits.add(s)
        term = h.term or ('stop',)
        if term[0] in ('jmp', 'fall'):
            join = self._linear_search_loop(blocks, hdr, latch, body_ids, exits, outer_loop, out, depth)
            if join is not None:
                return join

        # Reserve one fallthrough. Each other exit has to return or jump to
        # its own continuation, even if it shares an epilogue with this one.
        header_exit = next((s for s in h.succs if s in exits), None)
        work = [s for s in self.rpo if s in exits and blocks[s].stmts]
        follow = work[0] if len(work) == 1 else header_exit
        if follow is None and exits:
            follow = next(s for s in self.rpo if s in exits)
        saved = self._sw_depth, self._loop_header, self._loop_exit
        self._sw_depth, self._loop_header, self._loop_exit = 0, hdr, follow

        # A compact while would run the header's exit copies after every
        # break. Keep them inside the test if any other edge reaches it.
        compact = (term[0] == 'jcc' and not h.stmts and header_exit is not None and
                   follow == header_exit and (not self.phi_copies.get((hdr, follow)) or
                   not any(n != hdr and follow in blocks[n].succs for n in body_ids)))
        bottom = term[0] in ('jmp', 'fall') and not h.stmts and bool(exits)
        if h.insns:
            out.append('%sL_%x:' % (LBL, h.insns[0].ip))
        if compact:
            cond = h.cond or 'true'
            inside = term[2] if term[1] == follow else term[1]
            out.append('while (%s)' % (cond if term[1] == inside else '!(%s)' % cond))
        else:
            out.append('do' if bottom else 'while (true)')
        out.append('{')
        self._brace_push('loop')
        gate = self._loop_shared_entry_gate(blocks, hdr, body_ids)
        if compact or bottom:
            h.consumed = True
            start = inside if compact else term[1]
            self._edge(hdr, start, out)
            self._seq(blocks, start, {hdr}, body_ids, out, depth + 1)
        elif gate is not None:
            test, shared, exit_bid, condition = gate
            h.consumed = blocks[test].consumed = True
            out.extend(h.stmts)
            out.extend(('if (%s)' % condition, '{'))
            self._brace_push('if')
            self._leave_loop(blocks, exit_bid, out)
            out.append('}')
            self._brace_pop(blocks, out, depth + 1)
            self._seq(blocks, shared, {hdr}, body_ids, out, depth + 1)
        else:
            # Header work, internal forks and switches execute on every trip.
            self._seq(blocks, hdr, {hdr}, body_ids, out, depth + 1,
                      _enter_stop=True, _active_loop_header=hdr, _suppress_start_label=True)
        self._sw_depth, self._loop_header, self._loop_exit = saved
        self._seh_close_top_try(blocks, out, depth)
        out.append('}')
        if bottom:
            # _seq already tested the latch before its edge copies.
            out.append('while (true);')
        self._brace_pop(blocks, out, depth)
        if compact:
            self._edge(hdr, follow, out)
        if follow is not None and blocks[follow].consumed:
            out.append(self._goto(blocks, follow))
            return None
        return follow
