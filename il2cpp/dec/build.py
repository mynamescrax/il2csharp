from il2cpp.prelude import *  # noqa: F401,F403
from il2cpp.cfg import Block, _objop_fold
from il2cpp.lifter import Lifter
from il2cpp.metadata import MethodDef, TypeDef, source_params
from il2cpp.stmt_text import _cond_dewrap
from il2cpp.text import masked_lines, reg_name, sub_code
from il2cpp.initguard import runtime_guards
from il2cpp.byref_zero import entry_ref_zeros
from il2cpp.byref_fields import ref_field_copies
from il2cpp.frame_args import entry_reference_loads
from il2cpp.this_home import saved_this_reloads
from il2cpp.captured_home import captured_receiver
from il2cpp.list_append import fold_terminal_appends
from il2cpp.dictionary_ctor import dictionary_constructor_body
from il2cpp.async_start import async_task_start, async_void_start
from il2cpp.cleanup_box import fold_boxed_cleanup
from il2cpp.parent_lookup import fold_lookup_list_tail
from il2cpp.iterator_ctor import fold_inlined_constructors
from il2cpp.names import safe_ident
from il2cpp.expr import unwrap_accessor_markers
from il2cpp.entrylive import native_tail_entry
import collections

class _BuildMixin:
    def __init__(self, lifter: Lifter):
        self.L = lifter
        self._var_types = {}
        self.phi_copies = {}
        self.phi_names = set()
        self.phi_alias = {}
        self.phi_pre = {}
        self._sw_depth = 0
        self._loop_header = self._loop_exit = None

    @staticmethod
    def _memory_rhs_needs_loop_guard(insns, switches=()):
        """Guard only control flow the native CFG cannot prove.

        Structured direct loops replay their header block inside the loop, so
        memory-derived expressions are recomputed on every native back edge.
        An unresolved or potential indirect branch can still hide an
        unmodelled cycle and therefore keeps the conservative operand fallback.
        """
        for ins in insns or ():
            if ins.flow_control == FlowControl.INDIRECT_BRANCH and ins.ip not in switches:
                return True
            if (ins.flow_control in (
                    FlowControl.CONDITIONAL_BRANCH,
                    FlowControl.UNCONDITIONAL_BRANCH)
                    and ins.op0_kind != OpKind.NEAR_BRANCH64):
                return True
        return False

    @staticmethod
    def _allocation_needs_loop_guard(blocks, once=None):
        """An actual acyclic CFG permits instruction-local allocation temps.

        Backward branches to a shared error/return tail are not loops. Use
        Kahn's topological test on the prewired native CFG, while retaining
        the guard for unresolved indirect dispatch and *any* actual cycle.
        This does not relax the separate register/memory arithmetic guard.
        """
        for block in blocks:
            if any(ins.flow_control == FlowControl.INDIRECT_BRANCH
                   for ins in block.insns) and (not block.term or block.term[0] != 'switch'):
                return True
        edges = [{s for s in b.succs if 0 <= s < len(blocks)} for b in blocks]
        indegree = [0] * len(blocks)
        for successors in edges:
            for s in successors:
                indegree[s] += 1
        pending = [i for i, n in enumerate(indegree) if n == 0]
        visited = 0
        while pending:
            bid = pending.pop()
            visited += 1
            for s in edges[bid]:
                indegree[s] -= 1
                if indegree[s] == 0:
                    pending.append(s)
        if visited == len(blocks):
            return False
        if once is not None:
            # Kahn removed exactly the blocks upstream of every remaining
            # cycle. Conditional allocations there also execute at most once.
            once.update(i.ip for k, n in enumerate(indegree) if not n
                        for i in blocks[k].insns if i.is_call_near)
        return True

    @staticmethod
    def _xor_twin_load_sites(insns, bin):
        """Scalar movsd loads feeding a packed-xor twin stay raw.

        MSVC negates a double3 column as a packed pair (16B load,
        copy, broadcast, two xorps vs the same -0.0 mask, recombine,
        one 16B store) plus a scalar third lane (8B load, xorps vs
        the same mask, 8B store). The packed lanes keep member sugar
        (`val.cN`) while the scalar lane must stay a raw byte deref:
        refining it to `val.cN.z` also mistypes the store `double*`.
        Only scalar 8B loads with a same-mask, same-base packed twin
        at disp - 16 are marked; every unproven shape keeps today's
        spelling, which is at worst cosmetic -- raw is always honest.
        """
        out = set()
        if not insns or bin is None:
            return out
        _NEG0 = b'\x00\x00\x00\x00\x00\x00\x00\x80'
        _XOR = (Mnemonic.XORPS, Mnemonic.XORPD)
        _COPY = (Mnemonic.MOVAPS, Mnemonic.MOVAPD)
        _W16 = (Mnemonic.MOVUPS, Mnemonic.MOVUPD,
                Mnemonic.MOVAPS, Mnemonic.MOVAPD)
        _W8 = (Mnemonic.MOVSD, Mnemonic.MOVQ)
        _W4 = (Mnemonic.MOVSS, Mnemonic.MOVD)
        _NONW = (Mnemonic.CMP, Mnemonic.TEST, Mnemonic.COMISS,
                 Mnemonic.UCOMISS, Mnemonic.COMISD, Mnemonic.UCOMISD)

        def writes(ins, reg):
            return (ins.op0_kind == OpKind.REGISTER
                    and reg_name(ins.op0_register) == reg
                    and ins.mnemonic not in _NONW)

        def trace(reg, before):
            cur = reg
            for pos in range(before - 1, max(-1, before - 201), -1):
                ins = insns[pos]
                if ins.mnemonic == Mnemonic.CALL:
                    return None
                if not writes(ins, cur):
                    continue
                mn = ins.mnemonic
                if mn in _COPY and ins.op1_kind == OpKind.REGISTER:
                    cur = reg_name(ins.op1_register)
                    continue
                if mn in (Mnemonic.UNPCKHPD, Mnemonic.UNPCKLPD) \
                        and ins.op1_kind == OpKind.REGISTER \
                        and reg_name(ins.op1_register) == cur:
                    continue
                if mn in _W16 + _W8 + _W4 \
                        and ins.op1_kind == OpKind.MEMORY:
                    if ins.memory_base == IReg.RIP:
                        return ('const', ins.ip_rel_memory_address)
                    if ins.memory_index != IReg.NONE \
                            or ins.memory_base == IReg.NONE:
                        return None
                    w = 16 if mn in _W16 else (8 if mn in _W8 else 4)
                    return ('mem', reg_name(ins.memory_base),
                            ins.memory_displacement, w, ins.ip)
                return None
            return None

        lanes = []
        for pos, ins in enumerate(insns):
            if ins.mnemonic not in _XOR \
                    or ins.op0_kind != OpKind.REGISTER \
                    or ins.op1_kind != OpKind.REGISTER:
                continue
            dst = reg_name(ins.op0_register)
            src = reg_name(ins.op1_register)
            if dst == src:
                continue
            for lane_reg, mask_reg in ((dst, src), (src, dst)):
                lane = trace(lane_reg, pos)
                mask = trace(mask_reg, pos)
                if lane is None or mask is None or mask[0] != 'const':
                    continue
                try:
                    const = bytes(bin.read(mask[1], 8))
                except Exception:
                    continue
                if const != _NEG0 or lane[0] != 'mem':
                    continue
                lanes.append((mask[1], lane[1], lane[2], lane[3], lane[4]))
        packed = set()
        for (maddr, base, disp, w, _lip) in lanes:
            if w == 16:
                packed.add((maddr, base, disp))
        for (maddr, base, disp, w, lip) in lanes:
            if w == 8 and (maddr, base, disp - 16) in packed:
                out.add(lip)
        return out

    @staticmethod
    def _sqrt_low_lane_sites(insns, helper):
        """Prove packed instructions whose high lane cannot be observable.

        MSVC emits ``ucomisd; ja helper; sqrtpd`` diamonds even for scalar
        source Math.Sqrt.  The alternate helper consumes and returns only
        XMM0's low double, so a high lane used after the join would make the
        two native arms disagree.  Pair the exact branch, helper call and
        normal SQRTPD before allowing Lifter's scalar expression model.
        """
        out = {'root': set(), 'convert': set(), 'narrow': set()}
        if not helper:
            return out
        helpers = (helper,) if isinstance(helper, int) else helper

        non_writers = (Mnemonic.CMP, Mnemonic.TEST, Mnemonic.COMISS,
                       Mnemonic.UCOMISS, Mnemonic.COMISD, Mnemonic.UCOMISD)

        def reads(ins, reg):
            return ((ins.op0_kind == OpKind.REGISTER
                     and reg_name(ins.op0_register) == reg)
                    or (ins.op1_kind == OpKind.REGISTER
                        and reg_name(ins.op1_register) == reg))

        def writes(ins, reg):
            return (ins.op0_kind == OpKind.REGISTER
                    and reg_name(ins.op0_register) == reg
                    and ins.mnemonic not in non_writers)

        def prior_write(reg, before, floor):
            for pos in range(before - 1, floor - 1, -1):
                if writes(insns[pos], reg):
                    return pos
            return None

        moves = (Mnemonic.MOVAPS, Mnemonic.MOVAPD, Mnemonic.MOVSD)
        scalar_ops = (Mnemonic.ADDSD, Mnemonic.SUBSD,
                      Mnemonic.MULSD, Mnemonic.DIVSD)
        conversions = (Mnemonic.CVTPS2PD, Mnemonic.CVTDQ2PD)

        for call_pos, call in enumerate(insns):
            if not (call.mnemonic == Mnemonic.CALL
                    and call.op0_kind == OpKind.NEAR_BRANCH64
                    and call.near_branch_target in helpers):
                continue
            alt_pos = call_pos
            source = 'XMM0'
            if (call_pos and insns[call_pos - 1].mnemonic in moves
                    and insns[call_pos - 1].op0_kind == OpKind.REGISTER
                    and reg_name(insns[call_pos - 1].op0_register) == 'XMM0'
                    and insns[call_pos - 1].op1_kind == OpKind.REGISTER):
                alt_pos -= 1
                source = reg_name(insns[alt_pos].op1_register)

            branch_pos = None
            for pos in range(alt_pos - 1, max(-1, alt_pos - 101), -1):
                branch = insns[pos]
                if (branch.mnemonic == Mnemonic.JA
                        and branch.op0_kind == OpKind.NEAR_BRANCH64
                        and branch.near_branch_target == insns[alt_pos].ip):
                    branch_pos = pos
                    break
            if branch_pos is None:
                continue

            compared = False
            for pos in range(branch_pos - 1, max(-1, branch_pos - 8), -1):
                probe = insns[pos]
                if probe.mnemonic == Mnemonic.UCOMISD and reads(probe, source):
                    compared = True
                    break
                if probe.flow_control != FlowControl.NEXT:
                    break
            if not compared:
                continue

            roots = [pos for pos in range(branch_pos + 1, alt_pos)
                     if insns[pos].mnemonic == Mnemonic.SQRTPD
                     and reads(insns[pos], source)]
            if len(roots) != 1:
                continue
            root_pos = roots[0]
            root = insns[root_pos]
            out['root'].add(root.ip)

            floor = max(0, branch_pos - 40)
            defining = prior_write(source, root_pos, floor)
            if defining is not None:
                definition = insns[defining]
                if definition.mnemonic in conversions:
                    out['convert'].add(definition.ip)
                elif (definition.mnemonic in scalar_ops
                        and definition.op1_kind == OpKind.REGISTER):
                    # One observed form subtracts a just-converted float from
                    # an existing double before the root.  SUBSD reads only
                    # that source's low lane, so the same proof applies.
                    operand = reg_name(definition.op1_register)
                    producer = prior_write(operand, defining,
                                           max(0, branch_pos - 50))
                    if (producer is not None
                            and insns[producer].mnemonic in conversions):
                        out['convert'].add(insns[producer].ip)

            root_dst = reg_name(root.op0_register)
            for pos in range(root_pos + 1, alt_pos):
                probe = insns[pos]
                if (probe.mnemonic == Mnemonic.CVTPD2PS
                        and probe.op1_kind == OpKind.REGISTER
                        and reg_name(probe.op1_register) == root_dst):
                    out['narrow'].add(probe.ip)
        return out

    # ==================================================================
    def lift_method(self, m: MethodDef, td: TypeDef) -> List[str]:
        # the proven EH helper set is evidence about the binary, not about
        # this method, so it is built once and reused. Every field the scan
        # touches is re-initialized for m in the lines below -- fix 91
        self._ensure_eh_helper_set()
        # tokens (vN/tN) repeat in every method; a stale entry from the
        # previous method would type this one's locals at random
        self._var_types = {}
        L = self.L
        # the EH helper VAs are per-method evidence, never program constants:
        # a census of 4,526 pad-bearing methods taught 99 distinct rethrow and
        # 9 distinct raise targets, two of them taught as both. Keeping the
        # previous method's value made a body's rendering depend on what was
        # lifted before it, so a pad-less caller could print `throw;` for an
        # ordinary call -- clear them for every method -- fix 90
        L.rethrow_va = None
        L.raise_va = None
        insns, skip = self._decode(m)
        body = self._lift_decoded(m, td, insns, skip)
        if getattr(L, 'asm_comments', False):
            fmt = Formatter(FormatterSyntax.NASM)
            fmt.digit_separator = ''
            body = ['// 0x%x: %s' % (ins.ip, fmt.format(ins)) for ins in insns] + body
        return body

    def _lift_decoded(self, m, td, insns, skip):
        L = self.L
        from il2cpp.signed_division import signed_div_leaf
        divided=signed_div_leaf(L,m,td,insns,self.eh)
        if divided is not None:return divided
        from il2cpp.packed_projection import packed_projection
        projected=packed_projection(L,m,td,insns,self.eh)
        if projected is not None:return projected
        from il2cpp.byval_forward import byval_forward
        forwarded=byval_forward(L,m,td,insns,self.eh)
        if forwarded is not None:return forwarded
        L._entry_ref_zeros = entry_ref_zeros(L, m, insns, (self.eh or {}).get('pads') or ())
        L._entry_reference_loads = entry_reference_loads(L, m, insns, skip, (self.eh or {}).get('pads') or ())
        L._this_reloads = saved_this_reloads(L, m, td, insns, self.eh)
        self._captured_receiver = captured_receiver(L, m, td, insns, self.eh)
        self._checked_selects = {}
        L._ref_field_copies = ref_field_copies(L, m, insns, (self.eh or {}).get('pads') or (),
                                              cast_sites=self._checked_selects)
        L._sqrt_low_sites = self._sqrt_low_lane_sites(
            insns, getattr(L, '_sqrt_helpers', None) or getattr(L, 'rt_sqrt', None))
        L._xor_twin_loads = self._xor_twin_load_sites(insns, getattr(L, 'bin', None))
        L._memory_rhs_loop_guard = self._memory_rhs_needs_loop_guard(insns, self._switch_info)
        self.skip_ips = skip
        self.entry_ip = insns[0].ip
        self.last_ip = insns[-1].next_ip
        extra_leaders = self._scan_jump_table_leaders()
        blocks, bmap = self._make_blocks(insns, skip, extra_leaders)
        if not blocks:
            return ['/* empty */']
        if len(blocks) > 3000:
            raise IncompleteLift('cfg too large (%d blocks)' % len(blocks))
        self._pad_bids = set()
        if self.eh:
            for p in self.eh.get('pads') or ():
                bi = bmap.get(p)
                if bi is not None:
                    self._pad_bids.add(bi)
            self._seh_helpers(blocks, bmap)
        # fix 139: the inlined interface-table scan joins the resolve
        # helper's miss arm with the same VirtualInvokeData; keep only the
        # helper arm so the join renders one managed interface call
        if HAVE_ICED:
            try:
                from il2cpp.dec.ifaceprune import iface_fast_path_prune
                iface_fast_path_prune(blocks, getattr(L, 'rt_names', None) or {},
                                      skip=skip if isinstance(skip, set) else None)
            except Exception:
                pass
        from il2cpp.double_property import reacquired_after_store
        update=reacquired_after_store(L,m,td,insns,self.eh)
        if update is not None:return update
        from il2cpp.logged_selection import logged_selection
        selection=logged_selection(L,m,td,insns,self.eh)
        if selection is not None:return selection
        from il2cpp.singleton_factory import singleton_factory
        singleton=singleton_factory(L,m,td,insns,self.eh)
        if singleton is not None:return singleton
        from il2cpp.closed_factory import closed_factory
        factory=closed_factory(L,m,td,blocks,insns,self._pad_bids)
        if factory is not None:return factory
        self._once_calls = set()
        L._array_allocation_loop_guard = self._allocation_needs_loop_guard(
            blocks, None if self._pad_bids else self._once_calls)
        self._analyze(m, td, blocks)
        from il2cpp.virtual_forward import virtual_forward
        wrapper=virtual_forward(L,m,td,blocks,insns,self._pad_bids)
        if wrapper is not None:return wrapper
        from il2cpp.affine_return import affine_return
        scaled=affine_return(L,m,td,insns,self.eh)
        if scaled is not None:return scaled
        kickoff = async_void_start(L,m,td,insns,self.eh) or async_task_start(L,m,td,insns,self.eh)
        if kickoff is not None: return kickoff
        dictionary = dictionary_constructor_body(L,m,td,insns,self.eh)
        if dictionary is not None: return dictionary
        fold_boxed_cleanup(L,m,blocks,self._pad_bids)
        fold_lookup_list_tail(L,blocks)
        fold_terminal_appends(L,m,td,blocks,self._pad_bids)
        from il2cpp.reference_append import fold_reference_append
        fold_reference_append(self,m,td,blocks,self._pad_bids)
        fold_inlined_constructors(L,td,blocks,self._pad_bids)
        # The concrete value bound at a definition is more precise than a
        # later parameter type (e.g. passing a new int[] as System.Array).
        for evidence in (L._var_types, L._type_hints):
            for k, v in evidence.items():
                self._var_types.setdefault(k, v)
        lines = self._final_text(self._structure(blocks, bmap, m))
        lines = drop_empty_init_guards(lines)
        lines = drop_gc_cardmarks(lines)
        try:
            params = {safe_ident(p.name) for p in source_params(self.L.meta, m)}
        except Exception:
            params = set()
        params.update(('this', 'value'))
        lines, _ = hoist_escaping_locals(lines, params)
        # fix 137b: accessor markers unwrap after every purity-judging pass
        return [unwrap_accessor_markers(ln) for ln in self._sret_local_decl(lines, m)]

    _SRET_TOK_RX = re.compile(r'(?<![\w.])__ret\b')

    def _sret_local_decl(self, lines, m):
        """Declare the hidden-sret result local (`__ret`, seeded in
        _setup_entry) once at the top of the body when the body uses it.
        `default` mirrors the caller-zeroed buffer IL2CPP passes for a
        struct return; every store then writes one of its fields."""
        if not any('__ret' in ln and self._SRET_TOK_RX.search(ln) for ln in lines):
            return lines
        # an existing declaration (never `return __ret;`, which the
        # first spelling of this guard mistook for one)
        if any(re.match(r'^\s*(?!return\b|throw\b|goto\b)[\w.<>\[\]]+ __ret( =|;)', ln)
               for ln in lines):
            return lines
        try:
            rt = self.L.il.types[m.return_type]
            tn = self.L.il.type_name(rt)
        except Exception:
            return lines
        tn = re.sub(r'`\d+(?=<|$)', '', tn or '')
        if not tn or tn == 'void':
            return lines
        ind = ''
        for ln in lines:
            if ln.strip():
                ind = ln[:len(ln) - len(ln.lstrip())]
                break
        return ['%s%s __ret = default;' % (ind, tn)] + list(lines)

    _TRAIL_LBL_RX = re.compile(r'^L_[0-9a-fA-F]+:$')

    def _final_text(self, raw: List[str]) -> List[str]:
        """Last-pass text cleanup over the fully structured statements:
        `default`-junk arrives from several later passes (select folds,
        `: default` fallbacks), so the de-queue/op rules run once more here
        where they can see the final spellings."""
        out = []
        for ln in raw:
            prev = None
            while prev != ln:
                prev = ln
                if 'default' in ln:
                    ln = sub_code(self._DEFAULT_DEQUE_RX, 'default', ln)
                ln = _objop_fold(ln)
                # objop replacements paren-wrap, stacking redundant wraps
                # in condition heads (`if (!((X == null)))`) -- strip them
                # here, after the fold, where render's _fix_cond_line
                # can no longer see them (fix 44c)
                ln = _cond_dewrap(ln)
            out.append(ln)
        # a label directly before `}` (or EOF) has no statement to
        # attach to -- C# requires one, and 169 of the 193 tree-sitter
        # MISSING rows were exactly this shape. The `;` is appended
        # HERE, the last pass of the pipeline: earlier label consumers
        # (_tidy_gotos, _hoist_shared_tails)
        # match labels by the exact `L_x:` spelling and would starve
        # on a `;`-suffixed label.
        for _i in range(len(out)):
            if not out[_i].endswith(':') or not self._TRAIL_LBL_RX.match(out[_i].strip()):
                continue
            _j = _i + 1
            # fix arm64scaf: // comment lines are transparent here too --
            # a label above only comments before } is equally statement-less
            while _j < len(out) and (not out[_j].strip() or out[_j].strip().startswith('//')):
                _j += 1
            if _j >= len(out) or out[_j].lstrip().startswith('}'):
                out[_i] = out[_i] + ' ;'
        return out

    # ------------------------------------------------------------------
    # A method bigger than this first window is rare -- 52 of Shift At
    # Midnight's 88,976 distinct entry points declare a span over it -- but
    # truncating one is a WRONG-OUTPUT bug, not a missing-detail one:
    # InventoryManager.Update (0x110A0 bytes) lost its whole 60-case jump
    # table, whose entries all sit past 0x10000.  So decode this much first
    # -- it covers everything else at no cost -- and widen only when the
    # trace proves the method continues past it.
    DECODE_WINDOW = 0x10000
    # Absolute safety bound on the widened pass.  `next_method_start` is the
    # method's true upper bound, but for a shared body it can be megabytes
    # away (the neighbour in address order need not be the neighbour in the
    # metadata), so it is never trusted unbounded.
    DECODE_WINDOW_MAX = 0x40000

    def _decode(self, m):
        L = self.L
        va = m.addr
        self.eh = L.il.eh_regions(va) if hasattr(L.il, 'eh_regions') else None
        nxt = L.il.next_method_start(va) if hasattr(L.il, 'next_method_start') else None
        hard = va + self.DECODE_WINDOW_MAX
        bound = min(nxt or hard, hard)
        end = min(bound, va + self.DECODE_WINDOW)
        while True:
            code = L.bin.read(va, end - va)
            if not code:
                raise IncompleteLift('no code at %#x' % va)
            kept, over = self._decode_window(va, code, nxt or bound)
            if not over:
                # Recovery passes consult identity sets before symbolic execution.
                if hasattr(L, '_runtime_checked'):
                    for ins in kept:
                        if ins.is_jmp_short_or_near and not va <= ins.near_branch_target < bound:
                            L._identify_runtime(ins.near_branch_target)
                return kept, self._guards(kept)
            if end >= bound or len(code) < end - va:
                raise IncompleteLift('reachable code truncated at %#x' % (va + len(code)))
            end = bound

    def _decode_window(self, va, code, bound):
        dec = Decoder(64, code, ip=va)

        def fetch(ip):
            if dec.ip != ip:
                dec.position = ip - va
                dec.ip = ip
            return dec.decode()

        return self._trace_reachable(fetch, va, va + len(code), bound)

    def _trace_reachable(self, fetch, va, win_end, bound):
        """Decode from actual entry points. Bytes skipped by a jump may be data."""
        seen = {}
        # The initial helper survey runs before the full classifier exists.
        stops = (self.L._call_stops if hasattr(self.L, '_runtime_checked') else
                 self.L._is_raise_call if getattr(self.L, '_raise_core', None) else None)
        self._terminal_calls = set()
        work = [va]
        work.extend((getattr(self, 'eh', None) or {}).get('pads') or ())
        indirect = set()
        self._switch_info = {}
        while work:
            ip = work.pop()
            while ip not in seen:
                if ip >= win_end:
                    return [], True
                if ip < va:
                    raise IncompleteLift('entry outside method at %#x' % ip)
                ins = fetch(ip)
                if ins is None or ins.is_invalid:
                    if ins is not None and ins.next_ip == win_end:
                        return [], True
                    raise IncompleteLift('invalid instruction at %#x' % ip)
                seen[ip] = ins
                fc = ins.flow_control
                if stops and ins.is_call_near and stops(ins.near_branch_target):
                    # A paired trap is part of several exact native proofs.
                    # Never decode through the call into the next cold arm.
                    trap = fetch(ins.next_ip) if ins.next_ip < win_end else None
                    if trap and trap.mnemonic in (Mnemonic.INT3, Mnemonic.UD2):
                        seen[trap.ip] = trap
                    else:
                        self._terminal_calls.add(ip)
                    break
                if fc in (FlowControl.RETURN, FlowControl.INTERRUPT, FlowControl.EXCEPTION):
                    break
                if fc in (FlowControl.CONDITIONAL_BRANCH, FlowControl.UNCONDITIONAL_BRANCH):
                    target = ins.near_branch_target
                    if ins.op0_kind == OpKind.NEAR_BRANCH64 and va <= target < bound:
                        work.append(target)
                    elif fc == FlowControl.CONDITIONAL_BRANCH:
                        # MSVC can use a conditional tail jump for a two-way
                        # forwarder. Never follow a guessed external target.
                        candidates = getattr(self.L.il, 'addr_candidates', {}).get(target)
                        known = bool(candidates and len(candidates) == 1 and candidates[0][0] == 'method')
                        if (ins.op0_kind != OpKind.NEAR_BRANCH64 or
                                not known and (candidates or not native_tail_entry(self.L.il, target)) or
                                not self.L.bin.is_exec_va(target)):
                            raise IncompleteLift('conditional target outside method at %#x' % ip)
                    if fc == FlowControl.UNCONDITIONAL_BRANCH:
                        break  # a jump to another function is a tail call
                elif fc == FlowControl.INDIRECT_BRANCH:
                    if ins.mnemonic == Mnemonic.JMP and (ins.op0_kind == OpKind.REGISTER or
                                                         ins.memory_index != IReg.NONE):
                        indirect.add(ip)
                    break
                ip = ins.next_ip
            if not work and indirect:
                # The unsigned bounds check often lives in a predecessor block.
                # Use the whole reachable prefix, including earlier case bodies.
                flat = [seen[p] for p in sorted(seen)]
                for j, ins in enumerate(flat):
                    if ins.ip not in indirect:
                        continue
                    info = self._jump_table(flat, j, va, bound)
                    if info[0]:
                        self._switch_info[ins.ip] = info
                        work.extend(dict.fromkeys(info[0]))
                    elif info[2] is not None:
                        raise IncompleteLift('unproved switch at %#x' % ins.ip)
                indirect.clear()
        kept = [seen[ip] for ip in sorted(seen)]
        if any(a.next_ip > b.ip for a, b in zip(kept, kept[1:])):
            raise IncompleteLift('overlapping reachable instructions at %#x' % va)
        # A newly discovered case can introduce a side entrance or a new
        # reaching definition. Recheck each table on the completed graph.
        if self._switch_info:
            for j, ins in enumerate(kept):
                if ins.ip in self._switch_info and self._jump_table(kept, j, va, bound) != self._switch_info[ins.ip]:
                    raise IncompleteLift('unproved switch after tracing cases at %#x' % ins.ip)
        return kept, False

    def _guards(self, raw):
        extra = set((getattr(self, 'eh', None) or {}).get('pads') or ())
        for region in (getattr(self, 'eh', None) or {}).get('regions') or ():
            extra.update((region['start'], region['end'], region['end1']))
        extra.update(self._scan_jump_table_leaders())
        return runtime_guards(self.L, raw, extra)

    # ------------------------------------------------------------------
    def _make_blocks(self, insns, skip_ips, extra_leaders=None):
        entry_ip = self.entry_ip
        last_ip = self.last_ip
        leaders = {entry_ip}
        # EH pads are entered by the exception dispatcher, not by flow: they
        # must be block leaders or their instructions glue onto whatever
        # block precedes them (typically swallowing a trailing ret block)
        for p in (getattr(self, 'eh', None) or {}).get('pads') or ():
            if entry_ip <= p < last_ip:
                leaders.add(p)
        for region in (getattr(self, 'eh', None) or {}).get('regions') or ():
            leaders.update((region['start'], region['end'], region['end1']))
        leaders.update(extra_leaders or ())
        switches = getattr(self, '_switch_info', {})
        terminal = getattr(self, '_terminal_calls', ())
        for ins in insns:
            fc = ins.flow_control
            if fc == FlowControl.CONDITIONAL_BRANCH and ins.op0_kind == OpKind.NEAR_BRANCH64:
                t = ins.near_branch_target
                if entry_ip <= t < last_ip:
                    leaders.add(t)
                if ins.next_ip < last_ip:
                    leaders.add(ins.next_ip)
            elif fc in (FlowControl.UNCONDITIONAL_BRANCH, FlowControl.INDIRECT_BRANCH):
                if ins.op0_kind == OpKind.NEAR_BRANCH64:
                    t = ins.near_branch_target
                    if entry_ip <= t < last_ip:
                        leaders.add(t)
                if ins.next_ip < last_ip:
                    leaders.add(ins.next_ip)   # incl. `jmp reg` jump-table dispatch
        bounds = []
        for ins in insns:
            if ins.ip in leaders:
                bounds.append((ins.ip, []))
            bounds[-1][1].append(ins)
        bmap = {lip: i for i, (lip, _) in enumerate(bounds)}
        blocks = [Block(i, blk) for i, (_, blk) in enumerate(bounds)]
        tails = []
        for i, (lip, blk) in enumerate(bounds):
            b = blocks[i]
            b.is_entry = (lip == entry_ip)
            last = blk[-1]
            fc = last.flow_control
            if last.ip in skip_ips:
                if i + 1 < len(blocks):
                    b.succs.append(i + 1)
                    b.term = ('fall', i + 1)
                else:
                    b.term = ('stop',)
                continue
            if fc == FlowControl.CONDITIONAL_BRANCH and last.op0_kind == OpKind.NEAR_BRANCH64:
                t = last.near_branch_target
                ti = bmap.get(t, -1)
                if ti < 0:
                    # A private terminal block preserves the actual predecessor
                    # register state and gives the edge a real CFG exit.
                    from iced_x86 import Code, Instruction
                    jmp = Instruction.create_branch(Code.JMP_REL32_64, t)
                    jmp.ip = t
                    ti = len(blocks) + len(tails)
                    tail = Block(ti, [jmp])
                    tail.term = ('stop',)
                    tails.append(tail)
                fi = i + 1 if i + 1 < len(blocks) else -1
                b.term = ('jcc', ti, fi)
                if ti >= 0:
                    b.succs.append(ti)
                if fi >= 0:
                    b.succs.append(fi)
            elif fc == FlowControl.UNCONDITIONAL_BRANCH and last.op0_kind == OpKind.NEAR_BRANCH64:
                t = last.near_branch_target
                ti = bmap.get(t, -1)
                if ti >= 0:
                    b.term = ('jmp', ti)
                    b.succs.append(ti)
                else:
                    b.term = ('stop',)  # direct tail call
            elif last.ip in terminal:
                b.term = ('stop',)
            elif last.ip in switches:
                b.switch_targets, b.switch_idx_reg, b.switch_snap_ip = switches[last.ip]
                if any(t not in bmap for t in b.switch_targets):
                    raise IncompleteLift('missing switch target')
                b.term = ('switch',)
                b.succs = list(dict.fromkeys(bmap[t] for t in b.switch_targets))
            elif fc == FlowControl.RETURN:
                b.term = ('ret',)
            elif fc in (FlowControl.INTERRUPT, FlowControl.EXCEPTION):
                b.term = ('abort',)  # int3/ud2: end of a non-returning stub
            elif fc in (FlowControl.UNCONDITIONAL_BRANCH, FlowControl.INDIRECT_BRANCH):
                b.term = ('stop',)  # indirect tail call
            else:
                if i + 1 < len(blocks):
                    b.succs.append(i + 1)
                    b.term = ('fall', i + 1)
                else:
                    b.term = ('stop',)
        blocks.extend(tails)
        for b in blocks:
            for s in b.succs:
                blocks[s].preds.append(b.bid)
        return blocks, bmap

    # ------------------------------------------------------------------
    def _rpo(self, blocks):
        seen = {0}
        order = []
        stack = [(0, iter(blocks[0].succs))]
        while stack:
            node, it = stack[-1]
            adv = False
            for s in it:
                if s >= 0 and s not in seen:
                    seen.add(s)
                    stack.append((s, iter(blocks[s].succs)))
                    adv = True
                    break
            if not adv:
                order.append(node)
                stack.pop()
        order.reverse()
        for b in blocks:
            if b.bid not in seen:
                order.append(b.bid)
        return order

    # ------------------------------------------------------------------
# ----------------------------------------------------------------------
# C# scope repair (compile gate, docs/todo.md P1). Structuring places a
# phi/merge local's declaration at its first textual assignment, which
# is often inside one arm of an if/else or one switch section while the
# value is read after the join -- CS0103 at every later read, CS0136
# when another arm declares the same name again, CS0841 when a goto
# loop reads it above its declaration. All 58k such reads in the full
# build are one shape: the SAME minted local, one type, whose uses are
# not all inside a scope that declares it first. The repair hoists one
# bare `T name;` to the top of the lowest block enclosing every
# declaration and use, and turns each inner declaration into a plain
# assignment. Nothing is initialised: a read the native code never
# assigns on some path stays visible as CS0165 instead of being masked
# by an invented `= default`.
_HOIST_KW = frozenset((
    'return', 'goto', 'else', 'case', 'new', 'throw', 'await', 'yield',
    'using', 'var', 'ref', 'out', 'in', 'is', 'as', 'typeof', 'default',
    'checked', 'unchecked', 'lock', 'fixed', 'unsafe', 'const', 'static'))
_HOIST_DECL_RX = re.compile(
    r'^(?P<ind>\s*)(?P<ty>[A-Za-z_][\w.]*(?:<[^=;()]*>)?(?:\[,*\])*\**\??)'
    r' (?P<nm>[A-Za-z_]\w*\d)(?P<rest> = .*|);\s*$')
_HOIST_ID_RX = re.compile(r'(?<![\w.@])([A-Za-z_]\w*)\b')
# declarations the statement regex cannot see (loop/catch/using heads,
# out/pattern variables): their names are never touched
_HOIST_HEADDECL_RX = re.compile(
    r'(?:\b(?:out|is)\s+[\w.<>\[\],]+\s+([A-Za-z_]\w*)'
    r'|^\s*(?:foreach|for|catch|using|fixed)\s*\(\s*[\w.<>\[\],*]+\s+'
    r'([A-Za-z_]\w*))')


def hoist_escaping_locals(lines, params=()):
    """Return (lines, n_hoisted); see the block comment above."""
    n = len(lines)
    parent = {0: None}
    open_line = {0: -1}
    head_line = {0: -1}
    scope_of = [0] * n
    stack = [0]
    nxt = 1
    codes = [s.replace('\0', ' ') for s in masked_lines(lines)]
    for i, ln in enumerate(codes):
        s = ln.strip()
        if s.startswith('}'):
            if len(stack) > 1:
                stack.pop()
            scope_of[i] = stack[-1]
            if s.endswith('{') and s != '}':
                parent[nxt] = stack[-1]
                open_line[nxt] = i
                head_line[nxt] = i
                stack.append(nxt)
                nxt += 1
            continue
        scope_of[i] = stack[-1]
        if s == '{':
            parent[nxt] = stack[-1]
            open_line[nxt] = i
            j = i - 1
            while j >= 0 and not codes[j].strip():
                j -= 1
            head_line[nxt] = j
            stack.append(nxt)
            nxt += 1
    if len(stack) != 1:
        return lines, 0          # unbalanced: not ours to judge

    def anc(a):
        r = []
        while a is not None:
            r.append(a)
            a = parent[a]
        return r
    decls = collections.defaultdict(list)
    uses = collections.defaultdict(list)
    excl = set(params)
    for i, c in enumerate(codes):
        for hm in _HOIST_HEADDECL_RX.finditer(c):
            excl.add(hm.group(1) or hm.group(2))
        if '=>' in c or 'delegate' in c:
            # lambda parameters/captures: scope rules differ, decline
            excl.update(_HOIST_ID_RX.findall(c))
        dm = _HOIST_DECL_RX.match(c)
        body = c
        if dm and dm.group('ty') not in _HOIST_KW:
            decls[dm.group('nm')].append((i, scope_of[i], dm.group('ty')))
            body = dm.group('rest')
        for t in _HOIST_ID_RX.findall(body):
            if t[-1].isdigit():
                uses[t].append((i, scope_of[i]))
    plan = {}
    for nm, ds in decls.items():
        if nm in excl:
            continue
        tys = {d[2] for d in ds}
        if len(tys) != 1:
            continue             # conflicting types: no single honest decl
        bad = len(ds) > 1
        if not bad:
            for (ui, us) in uses.get(nm, ()):
                ua = anc(us)
                if not any(di < ui and dsc in ua for (di, dsc, _) in ds):
                    bad = True
                    break
        if not bad:
            continue
        scs = [d[1] for d in ds] + [u[1] for u in uses.get(nm, ())]
        common = anc(scs[0])
        for sc in scs[1:]:
            a = set(anc(sc))
            common = [x for x in common if x in a]
        tgt = common[0]
        # a switch block has no statement position before its first case
        # label; the declaration goes to the enclosing block instead
        while tgt != 0 and head_line[tgt] >= 0 and \
                re.match(r'^\s*switch\b', lines[head_line[tgt]]):
            tgt = parent[tgt]
        plan[nm] = (tgt, tys.pop(), ds)
    if not plan:
        return lines, 0
    out = list(lines)
    drop = set()
    for nm, (tgt, ty, ds) in plan.items():
        for (di, _, _) in ds:
            dm = _HOIST_DECL_RX.match(codes[di])
            if dm.group('rest') == '':
                drop.add(di)
            else:
                out[di] = out[di][:dm.start('ty')] + out[di][dm.start('nm'):]
    ins = collections.defaultdict(list)
    for nm, (tgt, ty, ds) in sorted(plan.items(),
                                    key=lambda kv: kv[1][2][0][0]):
        ins[open_line[tgt]].append('%s %s;' % (ty, nm))
    res = []
    if -1 in ins:
        ind = ''
        for ln in lines:
            if ln.strip():
                ind = ln[:len(ln) - len(ln.lstrip())]
                break
        res.extend(ind + d for d in ins[-1])
    for i, ln in enumerate(out):
        if i in drop:
            continue
        res.append(ln)
        if i in ins:
            ind = ln[:len(ln) - len(ln.lstrip())] + '    '
            res.extend(ind + d for d in ins[i])
    return res, len(plan)


_INIT_GUARD_RX = re.compile(
    r'^(?P<ind>\s*)if \((?P<neg>!\()?(?P<type>typeof\([^()]+\))\.initialized '
    r'(?P<op>==|!=) (?P<value>\w+)(?(neg)\))\)\s*$')


def drop_empty_init_guards(lines):
    """RunClassConstructor already performs the once-only test. Keep its effect."""
    if not any('.initialized' in line for line in lines):
        return lines
    code = [s.replace('\0', ' ') for s in masked_lines(lines)]
    out = []
    i, n = 0, len(lines)
    while i < n:
        guard = _INIT_GUARD_RX.fullmatch(code[i])
        if guard and lines[i] == code[i] and i + 2 < n and lines[i+1].strip() == '{':
            end = i + 2
            call = ('System.Runtime.CompilerServices.RuntimeHelpers.RunClassConstructor('
                    + guard['type'] + '.TypeHandle);')
            if (lines[end].strip() == call and guard['value'] == '0' and
                    (guard['op'] == '==') != bool(guard['neg'])):
                end += 1
            if end < n and lines[end].strip() == '}':
                next_code = next((code[j].strip() for j in range(end+1, n) if code[j].strip()), '')
                if not next_code.startswith('else'):
                    if end == i + 3:
                        out.append(guard['ind'] + call)
                    i = end + 1
                    continue
        out.append(lines[i])
        i += 1
    return out


# Boehm GC card-mark residue: the write barrier's card-table update, modelled
# as ordinary code. Three exact shapes, each dropped only while nothing reads
# it:
#   while (<pure> >> 12 & 63 [!= 0]) { }          cmpxchg retry, empty body
#   if (data_X != 0) { }                          flag test, no else
#   T x = (<pure> & 8589930496) >> 12 & 63;       card index nothing reads
# 8589930496 is 0x1FFFFF000, the card-table address mask. Any other mask or
# shift is real arithmetic and stays (8589934592 = 0x200000000 is a Uri flag
# and the two `>> 12 & 63` hits in the r11 tree are UTF-8 encoding). This
# fixture's v31 build has no `while`/index shape and 37 empty `if (data_X)`
# blocks; the pass is for builds that carry the rest, and every drop is
# exact text plus a purity check.
_CARD_WHILE_RX = re.compile(r'^\s*while \((?P<c>.*>> 12 & 63.*)\)\s*$')
_CARD_IF_RX = re.compile(r'^\s*if \(!?\(?data_[0-9A-Fa-f]+ (?:==|!=) 0\)?\)\s*$')
_CARD_IDX_RX = re.compile(
    r'^\s*(?:[A-Za-z_][\w.<>\[\]]*\s+)?(?P<v>[A-Za-z_]\w*) = '
    r'(?P<e>\(.*& 8589930496\) >> 12 & 63);\s*$')
# a call/typeof (identifier or `)`/`]` glued to `(`), `++`/`--`, or any
# assignment form: the text is not side-effect free
_CARD_IMPURE_RX = re.compile(
    r'[\w\])]\s*\(|\+\+|--|[<>]{2}=|(?<![=!<>])=(?!=)')


def _card_pure(text):
    return _CARD_IMPURE_RX.search(text) is None


def drop_gc_cardmarks(lines):
    out = []
    i, n = 0, len(lines)
    while i < n:
        ln = lines[i]
        if (i + 2 < n and lines[i + 1].strip() == '{'
                and lines[i + 2].strip() == '}'
                and not (i + 3 < n
                         and lines[i + 3].strip().startswith('else'))):
            m = _CARD_WHILE_RX.match(ln)
            if (m and _card_pure(m.group('c'))) or _CARD_IF_RX.match(ln):
                i += 3
                continue
        m = _CARD_IDX_RX.match(ln)
        if m and _card_pure(m.group('e')):
            use = re.compile(r'(?<![\w.])%s\b' % re.escape(m.group('v')))
            if not any(use.search(o) for k, o in enumerate(lines) if k != i):
                i += 1
                continue
        out.append(ln)
        i += 1
    return out
