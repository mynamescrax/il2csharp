from il2cpp.prelude import *  # noqa: F401,F403
from il2cpp.common import csharp_type_name
from il2cpp.boolmask import enum_storage
from il2cpp.initguard import is_class_initializer
from il2cpp.names import method_ident, type_ident
from il2cpp.expr import _mentions, acc_get, acc_lhs, acc_set
from il2cpp.expr import Expr, _BARE_TOKEN_RX, _R4_TY, _R8_TY, _REFARG_RX, _is_unresolved_gp, _recv_fold, _recv_shaped
from il2cpp.runtime.meta import scalar_literal
from il2cpp.runtime.helpers import argument_null
from il2cpp.runtime.registration import shared_spec_entry
from il2cpp.metadata import Metadata, parameter_modifier
from il2cpp.runtime.types import array_name
from il2cpp.text import _int_lit, _deref_spans_all, _paren_spans_all, _term_up, disp_add, reg_name, rty_has_value, strip_outer
from il2cpp.x64 import ARG_REGS, ARG_XMM, VOLATILE, _reg_size, direct_entry
from il2cpp.entrylive import entry_live_args, xmm0_result_width
from il2cpp.shared_icall import shared_icall
from il2cpp.shared_getter import shared_getter
from il2cpp.module_getter import module_getter
from il2cpp.material_setter import material_read
from il2cpp.decrement_getter import decrement_read
from il2cpp.copied_getter import copied_struct_getter
from il2cpp.indexed_particle import indexed_particle
from il2cpp.reparent import reparent_call
from il2cpp.sret_copy import copied_product
from il2cpp.generic_array import ref_array_call
from il2cpp.shared_coroutine import shared_coroutine
from il2cpp.static_getter import static_getter
from il2cpp.awaiter import awaiter_completion, yield_producer, yield_result
from il2cpp.shared_field import nested_field_tail, shared_field_read, shared_struct_read
from il2cpp.shared_action import shared_action_tail, shared_base_action, shared_void_action

def _fp32_arg_ok(text):
    """True when an argument text is spellable enough to print.

    A bare `?` never parses, so an argument containing one is not a
    proven argument and the call keeps today's spelling. Null-conditional
    `?.`, coalescing `??`, and the honest `unknown` marker all parse and
    pass; declining a valid text (a ternary, a quoted `?`) only keeps an
    old spelling, never invents a wrong one.
    """
    try:
        t = text or ''
        if '?' not in t:
            return True
        return re.search(r'(?<![\w?])\?(?![?])', t) is None
    except Exception:
        return False


class _CallsMixin:
    def _info_name(self, info):
        """info tuple -> C# name for a resolved call target, or None."""
        if info is None:
            return None
        kind, payload = info
        if kind == 'method':
            m = self.meta.methods[payload]
            td = self.meta.typedefs[m.declaring] if 0 <= m.declaring < len(self.meta.typedefs) else None
            if td is None:
                return None
            full = (self.il.typedef_full(m.declaring) if getattr(td, 'declaring', -1) >= 0 else
                    (td.namespace + '.' if td.namespace else '') + td.name)
            return '%s.%s' % (type_ident(full), method_ident(m.name))
        if kind == 'generic':
            return self.il.generic_method_name(payload)
        if kind == 'thunk':
            mod_name, token = payload
            mod = re.sub(r'[^A-Za-z0-9]', '', mod_name or '') or 'dll'
            return 'adjustor%s_%06x' % (mod, token & 0xFFFFFF)
        return None

    def _thunk_final(self, va):
        """Resolve only direct jumps. A call wrapper has its own ABI and effects."""
        if va not in self._thunk_cache:
            core = direct_entry(self.bin, va)
            self._thunk_cache[va] = core if core != va else None
        return self._thunk_cache[va]

    def _fp32_scalar_next(self, ins):
        """Width of the scalar XMM0 consume after `ins`, if any.

        Walks forward from the next instruction (at most 16) to a scalar
        FP consume of XMM0 (`mulss/addss/subss/divss xmm0, ...`, or a
        `movss` spill/copy from XMM0): the caller expects the call's float
        result there. Skipped instructions must not touch the value
        channel -- no XMM0/YMM0 mention (reg_name folds YMM into XMM),
        no calls (volatile clobber), no returns, unconditional jumps,
        indirect flow, or kernel transitions; flag tests, conditional
        branches, NOPs, constant loads, and unrelated moves all skip
        (memory effects between call and consume do not disturb XMM0,
        and the bind stays pinned at the call). A conditional branch
        whose target lands between the call and the consume declines
        (the consume would read a merge, not the call's value), as does
        any revisit (loops), decode failure, or running past the cap.
        Anything else declines and the call keeps today's spelling.
        """
        if not HAVE_ICED:
            return None
        try:
            call_ip = ins.ip
            ip = ins.next_ip
        except Exception:
            return False
        targets = []
        seen = set()
        for _ in range(16):
            if ip in seen:
                return False
            seen.add(ip)
            try:
                code = self.bin.read(ip, 16)
                if not code:
                    return None
                dec = Decoder(64, code, DecoderOptions.NONE)
                dec.ip = ip
                nx = next(iter(dec))
            except Exception:
                return False
            try:
                m = nx.mnemonic
                width = None
                if m in (Mnemonic.MULSS, Mnemonic.ADDSS,
                         Mnemonic.SUBSS, Mnemonic.DIVSS) \
                        and nx.op0_kind == OpKind.REGISTER \
                        and reg_name(nx.op0_register) == 'XMM0':
                    width = 'f'
                elif m == Mnemonic.MOVSS and nx.op_count == 2 \
                        and nx.op1_kind == OpKind.REGISTER \
                        and reg_name(nx.op1_register) == 'XMM0':
                    width = 'f'
                elif m in (Mnemonic.CVTSS2SD, Mnemonic.CVTSS2SI,
                            Mnemonic.CVTTSS2SI) and nx.op_count == 2 \
                        and nx.op1_kind == OpKind.REGISTER \
                        and reg_name(nx.op1_register) == 'XMM0':
                    width = 'f'
                elif m == Mnemonic.MOVAPS and nx.op_count == 2 \
                        and nx.op0_kind == OpKind.REGISTER \
                        and nx.op1_kind == OpKind.REGISTER \
                        and reg_name(nx.op1_register) == 'XMM0':
                    width = 'f'
                elif m in (Mnemonic.CVTSD2SI, Mnemonic.CVTTSD2SI) \
                        and nx.op_count == 2 \
                        and nx.op1_kind == OpKind.REGISTER \
                        and reg_name(nx.op1_register) == 'XMM0':
                    width = 'd'
            except Exception:
                return None
            if width is not None:
                for t in targets:
                    if call_ip < t <= ip:
                        return None
                return width
            if not self._fp32_skip_next(nx):
                return None
            if nx.flow_control == FlowControl.CONDITIONAL_BRANCH:
                try:
                    targets.append(nx.near_branch_target)
                except Exception:
                    return False
            ip = nx.next_ip
        return None

    @staticmethod
    def _fp32_skip_next(nx):
        """True when walking past `nx` cannot disturb an XMM0 value."""
        try:
            m = nx.mnemonic
            if m == Mnemonic.CALL or m == Mnemonic.RET:
                return False
            if m in (Mnemonic.SYSCALL, Mnemonic.SYSENTER, Mnemonic.INT,
                      Mnemonic.HLT) or nx.has_lock_prefix:
                return False
            if m == Mnemonic.CPUID:
                return False
            if nx.flow_control == FlowControl.INDIRECT_BRANCH:
                return False
            if nx.flow_control == FlowControl.UNCONDITIONAL_BRANCH:
                return False
            for i in range(nx.op_count):
                if getattr(nx, 'op%d_kind' % i) != OpKind.REGISTER:
                    continue
                if reg_name(getattr(nx, 'op%d_register' % i)) == 'XMM0':
                    return False
            return True
        except Exception:
            return False

    def _dead_shared_forwarder(self, target, ins):
        """True when a pending bare-statement must be declined: the caller
        address has several metadata owners (a shared body), the call
        target has exactly one, and the instruction after the call is
        an abort (int3/ud2) -- the result is dead by construction and
        naming one sibling for all arms repeats the batch-11
        confidently-wrong-name fault. Every gate declines to the old
        flush behavior."""
        if target is None:
            return False
        il = getattr(self, 'il', None)
        m = getattr(self, '_current_method', None)
        if il is None or m is None:
            return False
        try:
            cands = getattr(il, 'addr_candidates', None) or {}
            own = cands.get(m.addr)
            if not own or len(own) < 2:
                return False
            tgt = cands.get(target)
            if tgt is None or len(tgt) != 1:
                return False
        except Exception:
            return False
        try:
            b = getattr(self, 'bin', None)
            nx_ip = ins.next_ip
            if b is None or not b.is_exec_va(nx_ip):
                return False
            code = b.read(nx_ip, 16)
            if not code:
                return False
            dec = Decoder(64, code, DecoderOptions.NONE)
            dec.ip = nx_ip
            nx = next(iter(dec))
            if nx.mnemonic not in (Mnemonic.INT3, Mnemonic.UD2):
                return False
        except Exception:
            return False
        return True

    def _dead_shared_forwarder_return(self, target, ins, call, rty):
        """`return <call>;` for a noreturn-shared forwarder, else None.

        Same shape `_dead_shared_forwarder` declines (shared caller body,
        exactly one target owner, abort right after the call): the call is
        the whole reachable behavior and MSVC's own `call; int3/ud2` is
        the noreturn evidence, so spelling it as a tail `return` compiles
        and names only proven identities. Fires only when the target is
        one readable MethodDef whose exact return tuple equals the
        caller's (so `return` type-checks), both non-void, and the call
        text carries no honesty marker. Everything else declines to the
        old drop."""
        if not call or '/*' in call or rty is None:
            return None
        if not self._dead_shared_forwarder(target, ins):
            return None
        try:
            cands = (getattr(self.il, 'addr_candidates', None) or {}).get(target) or []
            if len(cands) != 1 or cands[0][0] != 'method':
                return None
            tmi = cands[0][1]
            m = getattr(self, '_current_method', None)
            if m is None or not 0 <= tmi < len(self.meta.methods):
                return None
            if self.il._type_enum(rty) == 0x01:
                return None
            crt = self.il.types[m.return_type] \
                if 0 <= m.return_type < len(self.il.types) else None
            if crt is None or crt != rty:
                return None
            return 'return %s;' % call
        except Exception:
            return None

    # fix 93: the noreturn raisers the discovery pass names from the
    # exception-class string their wrapper chain lea's
    # (`raise_IndexOutOfRangeException`,
    # `raise_NullReferenceException`). Each raises one specific new
    # exception, so the honest render is `throw new <Exc>();` -- not a
    # bare `throw;` (which loses which exception is thrown) and not a
    # named call with a fabricated `object` result (they never return).
    _NAMED_RAISE_THROW = {
        'raise_IndexOutOfRangeException': 'System.IndexOutOfRangeException',
        'raise_NullReferenceException': 'System.NullReferenceException',
        'raise_InvalidCastException': 'System.InvalidCastException',
    }

    def _noreturn_forwarder(self, target):
        """sub rsp,28h; call T; int3/ud2. No argument changes, no epilogue."""
        if not target or not self.bin.is_exec_va(target) or target in self.bin.exports \
                or target in self.il.addr_to_method or self.il.addr_candidates.get(target):
            return None
        raw = self.bin.read(target, 11) or b''
        if (raw[:5] == bytes.fromhex('4883ec28e8') and
                raw[9:].startswith((b'\xcc', b'\x0f\x0b'))):
            return target + 9 + int.from_bytes(raw[5:9], 'little', signed=True)
        return None

    def _named_raise_throw(self, target, name):
        exc = self._NAMED_RAISE_THROW.get(name)
        if (exc and not self.RT_ARITY.get(name, 0) and self.rt_names.get(target) == name
                and (name == 'raise_InvalidCastException' or
                     self._noreturn_forwarder(self._thunk_cache.get(target) or target))):
            return exc
        return None

    def _caller_is_void(self):
        """True when the method being lifted returns void.

        A tail call in a void method is `<call>; return;`: `return
        <call>;` has nowhere to put the value and is not C#. Only an
        exact metadata void proves it; anything unreadable keeps the
        old rendering. -- fix 95
        """
        m = getattr(self, '_current_method', None)
        il = getattr(self, 'il', None)
        if m is None or il is None:
            return False
        try:
            rti = m.return_type
            types = il.types
            rt = types[rti] if 0 <= rti < len(types) else None
            enum = il._type_enum(rt) if rt is not None else None
        except Exception:
            return False
        return enum == 0x01

    def _accessor_prop(self, mi):
        """fix 137: the property row a MethodDef accessor belongs to.

        Returns ``(kind, name, n_index)`` -- kind 'get'/'set', the
        property's emitted member name and its index-parameter count --
        when MethodDef ``mi`` is the getter or setter of a property row
        on its own declaring type, else None. The emitter declares exactly
        these rows as properties (index parameters -> ``this[...]``), so
        a call naming one can use the member syntax the declaration
        provides: ``s.get_Chars(i)`` -> ``s[i]`` (String's indexer row is
        named Chars), ``Gizmos.set_color(c)`` -> ``Gizmos.color = c``.
        Explicit (dotted) rows, a row whose accessor name disagrees, and
        unreadable metadata decline. Per instance: MethodDef indices are
        binary-local.
        """
        cache = self.__dict__.setdefault('_acc_prop_cache', {})
        if mi in cache:
            return cache[mi]
        res = None
        try:
            m = self.meta.methods[mi]
            if m.declaring >= 0:
                td = self.meta.typedefs[m.declaring]
                rel = mi - td.method_start
                for k in range(td.property_count):
                    pr = self.meta.properties[td.property_start + k]
                    if rel == pr[1]:
                        kind, nidx = 'get', m.param_count
                    elif rel == pr[2]:
                        kind, nidx = 'set', m.param_count - 1
                    else:
                        continue
                    raw = self.meta.getstr(pr[0])
                    if raw and '.' not in raw and nidx >= 0 \
                            and m.name == kind + '_' + raw:
                        from il2cpp.names import safe_ident, sanitize
                        res = (kind, safe_ident(sanitize(csharp_type_name(raw))), nidx)
                    break
        except Exception:
            res = None
        cache[mi] = res
        return res

    def _accessor_sugar(self, mi, recv, rest):
        """fix 137: member spelling of a proved accessor call.

        ``recv`` is the receiver text of an instance accessor (a leading
        ``&`` already stripped by the caller) or the owner type text of a
        static one; ``rest`` is the declared argument list without the
        receiver. Returns ``('expr', text)`` for a getter, ``('stmt',
        text)`` (no ``;``) for a setter, or None: not an accessor row,
        arity disagreeing with the row, a placeholder argument, a static
        indexer, or a receiver text that is not receiver-shaped.
        """
        ap = self._accessor_prop(mi) if mi is not None else None
        if ap is None or not recv:
            return None
        kind, pname, nidx = ap
        if self.meta.methods[mi].is_static:
            if nidx:
                return None
            head = recv
        else:
            if not _recv_shaped(recv):
                return None
            head = _recv_fold(recv)
        if any(a in ('?', '', '_') for a in rest):
            return None
        if kind == 'get':
            if len(rest) != nidx:
                return None
            if nidx == 0:
                return ('expr', acc_get('%s.%s' % (head, pname)))
            return ('expr', acc_get('%s[%s]' % (head, ', '.join(rest))))
        if len(rest) != nidx + 1:
            return None
        if nidx == 0:
            return ('stmt', acc_set('%s.%s' % (head, pname), rest[-1]))
        return ('stmt', acc_set('%s[%s]' % (head, ', '.join(rest[:-1])), rest[-1]))

    def _static_owner(self, name, mi):
        """fix 137: the owner text of a resolved static call `Owner.method`."""
        try:
            suf = '.' + self.meta.methods[mi].name
        except Exception:
            return None
        if name and name.endswith(suf) and len(name) > len(suf):
            return name[:-len(suf)]
        return None

    def _tail_accessor(self, mi, args):
        """fix 137: accessor spelling of a resolved tail call's printed
        argument list (receiver first for instance accessors). A getter
        tail in a void caller declines: `R.X; return;` is not a statement.
        """
        try:
            m = self.meta.methods[mi]
        except Exception:
            return None
        if '.' in m.name:
            return None
        if m.is_static:
            own = self._static_owner(self._info_name(('method', mi)), mi)
            sg = self._accessor_sugar(mi, own, list(args)) if own else None
        elif args:
            r = args[0]
            if r.startswith('&') and _REFARG_RX.match(r[1:]):
                r = r[1:]
            sg = self._accessor_sugar(mi, r, list(args[1:]))
        else:
            sg = None
        if sg is None or (sg[0] == 'expr' and self._caller_is_void()):
            return None
        return sg[1]

    def _emit_tail(self, ip, call, asm, void=False, marker=True, ref_return=False):
        """Emit a tail call, honoring a void caller. -- fix 95

        `void` is the callee-side proof the existing tails already
        carry; the caller side is new: a value-returning tail in a void
        method renders `<call>; return;`. Each site keeps its own
        `/* tail */` marker habit.
        """
        if void or self._caller_is_void():
            self.emit(ip, '%s; return;' % call, asm)
        elif ref_return:
            self.emit(ip, 'return ref %s;%s' % (call, ' /* tail */' if marker else ''), asm)
        elif marker:
            self.emit(ip, 'return %s; /* tail */' % call, asm)
        else:
            self.emit(ip, 'return %s;' % call, asm)

    def _spec_md(self, si):
        specs = getattr(self.il, 'method_specs', ())
        if isinstance(si, int) and 0 <= si < len(specs):
            md = specs[si][0]
            if 0 <= md < len(self.meta.methods):
                return md
        return None

    def _methodref_slot(self, target, exprs, *, tail=False):
        """The hidden MethodInfo follows the complete native argument list."""
        if not target:
            return None
        match = None
        for index, e in enumerate(exprs):
            if e is None or e._unk or getattr(e, '_usg_idx', None) is None:
                continue
            if match is not None:
                return None
            match = index, e._usg_idx
        hidden = None
        if getattr(self, '_methodref_stores', None) and not self._dynamic_rsp:
            for index, si, slot, stmt in self._stack_methodrefs(tail):
                if not isinstance(si, int):
                    continue
                if match is not None:
                    return None
                match, hidden = (index, si), (slot, stmt)
        if match is None:
            return None
        index, si = match
        mi = self._spec_md(si)
        if mi is None or shared_spec_entry(self.il, si) != target:
            return None
        m = self.meta.methods[mi]
        rt = self.il.candidate_return_type(('generic', si))
        if rt is None or index != m.param_count + int(not m.is_static) + int(self.il.returns_sret(rt)):
            return None
        if hidden and not self.dry:
            self._hide_methodref(*hidden)
        return si

    def _hide_methodref(self, slot, stmt):
        if stmt is not None:
            self._hidden_arguments[stmt] = slot
        else:
            # A terminal store may overwrite an incoming parameter after
            # its last read. Only this particular write is bookkeeping.
            statements = self.out.block.stmts
            # Binding an indexed receiver can rewrite the right-hand side.
            if statements and statements[-1].startswith(slot + ' = '):
                statements.pop()

    def _stack_methodrefs(self, tail):
        from il2cpp.null_argument import stack_argument_store
        block = getattr(self.out, 'block', None)
        for address, (owner, ip, si, slot, stmt) in self._methodref_stores.items():
            delta = address - self.rsp_delta
            index = delta // 8 - int(tail)
            if owner is not block or index < 4 or delta % 8 or not tail and address + 8 > 0:
                continue
            seq = block.insns
            j = next((k for k, ins in enumerate(seq) if ins.ip == self._cur_ip), None)
            if tail and self.rsp_delta == 0 and j == len(seq)-1 and slot not in self.addr_of.values():
                k = j
                while k > 0:
                    i = seq[k-1]
                    if (i.next_ip != seq[k].ip or i.ip in self.skip_ips or
                            not (i.mnemonic == Mnemonic.POP and i.op0_kind == OpKind.REGISTER and
                                 i.stack_pointer_increment == 8 or i.mnemonic == Mnemonic.ADD and
                                 i.op0_register == IReg.RSP and i.op1_kind in
                                 (OpKind.IMMEDIATE8TO64, OpKind.IMMEDIATE32TO64) and 0 < i.immediate(1) <= 0x100000)):
                        break
                    k -= 1
                if k and seq[k-1].ip == ip and seq[k-1].next_ip == seq[k].ip:
                    yield index, si, slot, None
                    continue
            n = stack_argument_store(seq, j, delta) if j is not None else None
            if n is not None and seq[n].ip == ip:
                yield index, si, slot, stmt

    def _tail_hidden_generic(self, cands, args, arg_exprs):
        """Resolve a shared tail through its hidden instantiation argument.

        Mirrors the `_call` generic-identity proof -- IL2CPP passes the
        exact instantiation as an argument whose text is exactly what
        `generic_method_name()` renders for it -- with two tightenings
        tails need. First, the match must be trailing: the instantiation
        travels last, so an identity with a real (written,
        non-placeholder) argument after it is a stale leftover, not this
        call's callee. Ground-truthed at AudioVolumeSliders.Start, whose
        `mov r8,[slot]` sits immediately before the tail jmp. Second,
        every identity in play must name one spec: conflicting
        identities decline. Candidate MEMBERSHIP is deliberately not
        required: the same method proves the registry can miss a true
        sharer (eight listed candidates are all zero-arg TypeTraits
        getters while R8 selects UnityEvent<float>.AddListener, which the
        body dispatches through). Returns (display_name, md_row_or_None,
        drop_index) or None. The row is set only for one distinct spec,
        so a shared rendering never trims to the wrong signature. --
        fix 94
        """
        if not cands or len(cands) < 2:
            return None
        try:
            generics = [c for c in cands if c[0] == 'generic']
        except Exception:
            return None
        gname = getattr(self.il, 'generic_method_name', None)
        if gname is None:
            return None
        exprs = arg_exprs or []
        argv = args or []

        def _written(j):
            if j < 0 or j >= len(exprs):
                return False
            if j < len(argv) and (not argv[j] or not argv[j].strip()
                                 or argv[j] == '_'):
                return False
            ae = exprs[j]
            return ae is not None and not getattr(ae, '_unk', False)

        matches = []  # (index, spec_slot, name)
        for i, ae in enumerate(exprs):
            if ae is None or not ae.text:
                continue
            si = getattr(ae, '_usg_idx', None)
            if si is not None:
                try:
                    nm6 = gname(si)
                except Exception:
                    nm6 = None
                if nm6 is not None and ae.text == nm6:
                    matches.append((i, si, nm6))
                    continue
            for c in generics:
                try:
                    nm = gname(c[1])
                except Exception:
                    continue
                if ae.text == nm:
                    matches.append((i, c[1], nm))
                    break
        if not matches:
            return None
        if len({mm[1] for mm in matches}) != 1:
            return None
        valid = [mm for mm in matches
                 if not any(_written(j) for j in range(mm[0] + 1, len(exprs)))]
        if not valid:
            return None
        return (valid[0][2], self._spec_md(valid[0][1]), valid[0][0])

    def _tail_trim_stale(self, args, arg_exprs):
        """Drop trailing placeholder/stale tail arguments (fix-58 mirror).

        A tail call's argument registers must be written at the jump: a
        trailing slot still holding its entry-seed/clobber unknown (or
        never written at all) carries no argument. `_call` trims exactly
        these; tails never did. Both lists stay parallel (tails carry no
        appended XMM tail, unlike `_call`). -- fix 94
        """
        while args and (args[-1] == '_' or len(args) <= len(arg_exprs) and
                        getattr(arg_exprs[len(args) - 1], '_unk', False)):
            args.pop()
            if len(arg_exprs) > len(args):
                arg_exprs.pop()

    def _shared_arity_cap(self, cands, rty=None):
        """Largest declared argument-slot count across shared-body candidates.

        Batch 21j's proof, factored out of `_call` so tails can trim with
        it too: every candidate names a call into the same compiled
        machine code, so they all consume the same argument registers,
        and the largest declared arity among them -- receiver included,
        plus the hidden sret buffer whenever `rty` is the all-candidates
        consensus return -- bounds the slots the call can use. A
        candidate the registry cannot read is skipped (the inline loop
        this came from bounded only the generic row's index and let a
        malformed method row propagate); `None` means nothing was
        readable and the caller keeps its legacy spelling.
        """
        if not cands:
            return None
        wants = []
        for c in cands:
            m3 = None
            try:
                if c[0] == 'method':
                    if 0 <= c[1] < len(self.meta.methods):
                        m3 = self.meta.methods[c[1]]
                elif c[0] == 'generic':
                    md3 = self.il.method_specs[c[1]][0]
                    if 0 <= md3 < len(self.meta.methods):
                        m3 = self.meta.methods[md3]
            except Exception:
                continue
            if m3 is None:
                continue
            rt3 = self.il.types[m3.return_type] \
                if 0 <= m3.return_type < len(self.il.types) else None
            abi_rt3 = rty if rty is not None else rt3
            wants.append(m3.param_count + (0 if m3.is_static else 1)
                         + int(self.il.returns_sret(abi_rt3)))
        return max(wants) if wants else None

    def _shared_slot_classes(self, cands, rty=None):
        """All-candidate agreement on each argument slot's register class.

        Every candidate names a call into the same compiled machine code,
        so they consume the same argument registers.  `_shared_arity_cap`
        bounds HOW MANY slots that is; this bounds WHICH LANE each slot
        uses -- but only when every candidate is a readable non-generic
        MethodDef that agrees on the class of every slot: 'g' for the
        receiver, the hidden sret buffer, integers, pointers and byrefs,
        'x' for a by-value float/double parameter (R4/R8).  A generic
        spec, an unreadable row, or any disagreement returns None and the
        caller keeps the raw GPR-first spelling.  The hidden sret buffer
        is classified exactly like `_shared_arity_cap` does when `rty` is
        the consensus return, so the two agree on the slot count.
        """
        if not cands:
            return None
        sigs = []
        for c in cands:
            if c[0] != 'method' or not 0 <= c[1] < len(self.meta.methods):
                return None
            m3 = self.meta.methods[c[1]]
            rt3 = self.il.types[m3.return_type] \
                if 0 <= m3.return_type < len(self.il.types) else None
            abi_rt3 = rty if rty is not None else rt3
            cls = []
            if not m3.is_static:
                cls.append('g')          # receiver in the first free GPR
            if self.il.returns_sret(abi_rt3):
                cls.append('g')          # hidden return buffer in RCX
            params = self.meta.method_params(m3) if m3.param_count else ()
            if len(params) != m3.param_count:
                return None
            for p in params:
                if not 0 <= p.type < len(self.il.types) or self.il.types[p.type] is None:
                    return None
                bits = self.il.types[p.type][1]
                te = (bits >> 16) & 0xFF
                is_float = te in (0x0c, 0x0d) and not ((bits >> 29) & 1)
                cls.append('x' if is_float else 'g')
            sigs.append(''.join(cls))
        if len(set(sigs)) != 1:
            return None
        return sigs[0]

    def _shared_positional_args(self, args, classes):
        """Rebuild a shared body's printed arguments by ABI position.

        `args` is the raw GPR-first spray with any tracked XMM values
        appended, so truncating it to the all-candidates arity cap prints
        the stale RCX value where a float parameter lives and drops the
        real XMM argument (mi 20081: the `op_Implicit` triple at
        0x182da54f0 takes one float; the `mulss xmm0,xmm0` square leaf
        0x1826e1660 likewise).  With `_shared_slot_classes` proving every
        candidate agrees on the class sequence, position k is XMMk when
        classes[k] == 'x' and the k-th GPR slot otherwise.  An untracked
        slot prints the same `_` placeholder the raw path uses.
        """
        xmm = getattr(self, '_xmm_pending', None) or []
        out = []
        for k, cls in enumerate(classes):
            if cls == 'x':
                xe = None
                for kk, e in xmm:
                    if kk == k:
                        xe = e
                        break
                out.append(xe.text if xe is not None and xe.text else '_')
            else:
                out.append(args[k] if k < len(args) else '_')
        return out

    def _shared_tail_keep(self, target, args):
        """How many arguments an unresolved shared-body tail may print.

        `_call` bounds every ambiguous shared body's list by the largest
        declared arity among its candidates (batch 21j); tails printed the
        whole register spray instead, so one VA rendered `(x)` when called
        and `(x, 0)` when tail-jumped, though both name the same compiled
        code. Reuse that proof here, narrowly: only a trailing run of
        literal zeros is dropped -- the plumbing value a shared forwarder
        wrote into a register no candidate declares (`xor edx,edx` / `mov
        r8d,0` right ahead of the jmp), which is never something the
        source wrote. A non-zero trailing argument keeps today's spelling,
        so a registry-missed sharer whose extra register really is read
        (probed: List`1.CopyTo's R8 at 0x180df9c30) is untouched.
        Returns the keep count, or None to leave the list alone.
        """
        cands = self.il.addr_candidates.get(target) if target else None
        if not cands or len(cands) < 2 or len(args) <= 1:
            return None
        cap = self._shared_arity_cap(cands)
        if cap is None or not 0 < cap < len(args):
            return None
        for i in range(cap, min(len(args), len(ARG_REGS))):
            if args[i] != '0':
                return None
        return cap

    def _shared_receiver_method(self, cands, recv):
        """Only instance methods have receivers. A possible sret buffer is never one."""
        if recv is None or recv._unk or not recv.ty:
            return None
        owner = self._td_of(recv.ty)
        if owner is None:
            owner = self._array_receiver_td(recv.ty)
        chain = self._legacy_shared_receiver_chain(owner)
        hits = []
        for kind, index in cands:
            if kind != 'method':
                continue
            if not 0 <= index < len(self.meta.methods):
                return None
            m = self.meta.methods[index]
            if (not 0 <= m.return_type < len(self.il.types) or
                    self.il.returns_sret(self.il.types[m.return_type])):
                return None
            if not m.is_static and m.declaring in chain and m.name != '.ctor':
                hits.append((kind, index))
        return hits[0] if len(hits) == 1 else None

    def _tail_generic_call(self, name, mi, args, exprs, *, direct_target=None, spec=None):
        """Render a resolved tail, including generic and constructor forwarders."""
        m = self.meta.methods[mi]
        values = self._tail_method_args(mi, args, exprs, direct_target=direct_target, spec=spec)
        init = self._constructor_initializer_kind(m, exprs[0] if exprs else None)
        if init:
            return '%s..ctor(%s)' % (init, ', '.join(values[1:])), m
        rc = values[0] if values else '?'
        if rc.startswith('&') and ('.' in rc or _REFARG_RX.fullmatch(rc[1:])):
            rc = rc[1:]
        if direct_target is not None:
            if m.name == 'CreateString':
                created = self._string_factory(direct_target, m, values)
                if created:
                    return created, m
            if m.name in ('op_Equality', 'op_Inequality'):
                comparison = self._string_operator(direct_target, m, values, exprs)
                if comparison:
                    return comparison, m
            accessor = self._tail_accessor(mi, values)
            if accessor is not None:
                if not getattr(self, 'dry', False) and exprs and len(values) == 1 and not self._caller_is_void():
                    for ip, sample in getattr(self, '_element_samples', {}).items():
                        if sample is exprs[0] and rc == sample.text:
                            self._element_tail_returns[self._cur_ip] = (ip, mi, sample, accessor)
                            break
                return accessor, m
        if (not m.is_static and rc not in ('?', '_') and
                (rc == 'this' or '.' in rc or _BARE_TOKEN_RX.match(rc) or
                 _recv_shaped(rc) and not m.name.startswith('.'))):
            member = m.name.lstrip('.') if direct_target is not None else m.name.rpartition('.')[2]
            member = method_ident(member)
            if direct_target is None and name.endswith('>') and '.' + member + '<' in name:
                member = name[name.rfind('.' + member + '<') + 1:]
            return '%s.%s(%s)' % (_recv_fold(rc), member, ', '.join(values[1:])), m
        return '%s(%s)' % (name, ', '.join(values)), m

    def _class_init_call(self, klass):
        arg = klass.text if klass and not klass._unk else '_'
        if klass and klass.kind == 'klass' and self._bare_typeof_target(arg):
            return 'System.Runtime.CompilerServices.RuntimeHelpers.RunClassConstructor(%s.TypeHandle)' % arg
        return 'il2cpp_runtime_class_init(%s)' % arg

    @staticmethod
    def _isinst_value(exprs):
        if len(exprs) >= 2:
            value, klass = exprs[:2]
            if value and not value._unk and klass and not klass._unk and klass.kind == 'klass':
                target = _CallsMixin._bare_typeof_target(klass.text)
                if target:
                    return '(%s as %s)' % (value.text, target)
        return None

    def _boxed_scalar(self, start, size, ty, slot):
        """A scalar spill can be narrower than its register. Require all of its
        bytes from one known lane before converting to the boxing class.
        """
        raw = self._stack_piece(start, size)
        if not raw or not raw._slice or raw._slice[1:] != (0, size):
            return None
        origin = raw._slice[0]
        if (not origin or origin._unk or not origin.ty or origin.ty[1] & (1 << 29) or
                origin.kind not in ('int', 'local', 'obj') or not origin.text or
                origin.text in ('unknown', '?', '_') or self._reads_storage(origin, None)):
            return None
        key = self.il._closed_type_key
        if origin.text == slot and key(origin.ty) != key(self.slot_types.get(slot)):
            return None
        src = enum_storage(self, origin.ty) or self.il._type_enum(origin.ty)
        dst = enum_storage(self, ty) or self.il._type_enum(ty)
        if not (2 <= src <= 11 and 2 <= dst <= 11) or (self.il._sf_field_size(origin.ty, 0) or 0) < size:
            return None
        text = origin.text
        if src == 2:
            from il2cpp.lifter.integer import return_lane
            text = return_lane(origin, (0, 8 << 16)).text
        if dst == 2:
            return 'unchecked((byte)(%s)) != 0' % text
        return 'unchecked((%s)(%s))' % (self.il.type_name(ty), text)

    def _boxed_value(self, args):
        """Box one snapshot of the exact type requested by il2cpp_value_box."""
        klass, pointer = args[:2]
        if (not klass or klass._unk or klass.kind != 'klass' or not klass.ty or klass.ty[1] & (1 << 29) or
                not pointer or pointer._unk or not self.il._closed_type_key(klass.ty)):
            return None
        ty = klass.ty
        te = self.il._type_enum(ty)
        name = self.il.type_name(ty)
        if (klass.text != 'typeof(%s)' % name or te not in range(2, 14) and not self._byval_struct(ty)):
            return None
        size = self.il._sf_field_size(ty, 0)
        if not size:
            return None
        start = pointer._stack_offset
        if start is None:
            if not pointer.ty or not pointer.text.startswith('&') or pointer.kind not in ('byref', 'ptr'):
                return None
            actual = pointer.ty[0], pointer.ty[1] & ~(1 << 29)
            if self.il._closed_type_key(actual) != self.il._closed_type_key(ty):
                return None
            source = pointer.text[1:]
        else:
            slot = self.stack_map.get(start)
            if not slot or pointer.text != '&' + slot:
                return None
            stored = self._stack_piece(start, size, ty)
            actual = self.slot_types.get(slot)
            if (stored and not stored._unk and stored.text and actual and
                    self.il._closed_type_key(actual) == self.il._closed_type_key(ty)):
                source = slot
            elif self._byval_struct(ty) and not enum_storage(self, ty):
                source = self._stack_struct(start, ty)
            else:
                source = self._boxed_scalar(start, size, ty, slot)
            if not source:
                return None
        return Expr('(object)(%s)' % source, (0, 0x1c << 16), 'obj')

    def _exception_call(self, target):
        if target and target == getattr(self, '_arg_null_api', None):
            return argument_null(self)
        return getattr(self, 'rt_exceptions', {}).get(target)

    def _direct_tail(self, ins, insns, asm):
        """Both renderers use the same target, hidden arguments and Win64 lanes."""
        target, ip = ins.near_branch_target, ins.ip
        flat = getattr(self.out, 'block', None) is None
        factory = self._exception_call(target)
        if factory:
            self._emit_tail(ip, factory[0], asm, marker=flat)
            return
        if self._is_sqrt_target(target):
            value = self.reg('XMM0')
            self._hint_tok(value, _R8_TY)
            text = value.text if value and not value._unk else '?'
            self._emit_tail(ip, 'Math.Sqrt(%s)' % text, asm, marker=flat)
            return
        cands = self.il.addr_candidates.get(target)
        info = cands[0] if cands and len(cands) == 1 else None
        if not cands:
            info = self.il.addr_to_method.get(target)
        if not info and not self.bin.is_exec_va(target):
            raise IncompleteLift('unmapped tail target %#x at %#x' % (target, ip))
        exprs = [self.regs.get(r) for r in ARG_REGS]
        args = [e.text if e and e.text and not e._unk else '_' for e in exprs]
        self._tail_trim_stale(args, exprs)
        if cands and len(cands) > 1:
            comparison = self._shared_reference_test(target, cands, exprs, [dict.get(self.regs, r) for r in ARG_XMM])
            if comparison is not None and (not self._caller_is_void() or not comparison.text.startswith('!')):
                self._emit_tail(ip, comparison.text, asm, marker=flat)
                return
        if not info and not cands and target in getattr(self, 'rt_iface', ()):
            dispatch = self._interface_dispatch(target, exprs, tail=True)
            if dispatch:
                mi, recv, rt, *params = dispatch
                managed = [recv, *params]
                call, _ = self._tail_generic_call(self.il.method_simple_name(mi), mi,
                                                  [v.text for v in managed], managed, direct_target=target)
                self._emit_tail(ip, call, asm, void=self.il._type_enum(rt) == 1, marker=flat)
                return
        hidden = fallback = None
        context = self._methodref_slot(target, exprs, tail=True)
        if context is not None:
            info = ('generic', context)
        elif cands and len(cands) > 1:
            receiver = exprs[0] if exprs else None
            if not any(e and e._usg_idx is not None for e in exprs):
                hidden = self._tail_hidden_generic(cands, args, exprs)
            if hidden:
                del args[hidden[2]]
                del exprs[hidden[2]]
                self._tail_trim_stale(args, exprs)
            else:
                info = (self._shared_sret_receiver_target(cands, exprs) or
                        self._shared_parameterless_ctor_target(cands, receiver) or
                        self._shared_base_ctor_target(cands, exprs) or
                        self._shared_receiver_method(cands, receiver) or
                        self._shared_same_render_target(cands))
                if not info:
                    fallback = self._shared_tail_return_target(cands)
                    if fallback and fallback[0] == 'method':
                        info = fallback
        if info and info[0] == 'method':
            call, method = self._tail_generic_call(self._info_name(info), info[1], args, exprs, direct_target=target)
            rt = self.il.types[method.return_type] if 0 <= method.return_type < len(self.il.types) else None
            cm = getattr(self, '_current_method', None)
            crt = self.il.types[cm.return_type] if cm and 0 <= cm.return_type < len(self.il.types) else None
            closed = getattr(self.il, '_closed_type_key', None)
            ref_ret = bool(closed and crt and crt[1] & (1 << 29) and rt and rt[1] & (1 << 29) and
                           (k := closed((crt[0], crt[1] & ~(1 << 29)))) and
                           k == closed((rt[0], rt[1] & ~(1 << 29))))
            self._emit_tail(ip, call, asm, void=self.il._type_enum(rt) == 1, ref_return=ref_ret)
            return
        name = hidden[0] if hidden else self._call_name(target)
        if name == 'il2cpp_runtime_class_init' and target not in getattr(self, 'rt_class_result', ()):
            if is_class_initializer(self, target):
                self._emit_tail(ip, self._class_init_call(exprs[0] if exprs else None), asm, void=True)
                return
            name = 'sub_%x' % target
        generic = None
        if hidden and hidden[1] is not None:
            generic = hidden[:2]
        elif fallback and fallback[0] == 'generic':
            generic = fallback[1:]
        elif info and info[0] == 'generic':
            md = self._spec_md(info[1])
            if md is not None:
                if context is not None:
                    name = self.il.generic_method_name(info[1])
                generic = name, md
        if generic:
            # A failed signature probe must not leak type/slot evidence.
            saved = (list(getattr(self, '_xmm_pending', ()) or ()), getattr(self, '_call_class_args', None),
                     getattr(self, '_call_method_args', None), getattr(self, '_call_class_refs', {}),
                     dict(getattr(self, 'slot_types', {})), dict(getattr(self, '_type_hints', {})))
            try:
                spec = info[1] if info and info[0] == 'generic' else None
                call, method = self._tail_generic_call(*generic, args, exprs, spec=spec)
            except (AttributeError, IndexError, KeyError, TypeError, ValueError):
                (self._xmm_pending, self._call_class_args, self._call_method_args,
                 self._call_class_refs, self.slot_types, self._type_hints) = saved
            else:
                rt = self.il.types[method.return_type] if 0 <= method.return_type < len(self.il.types) else None
                self._emit_tail(ip, call, asm, void=self.il._type_enum(rt) == 1, marker=flat)
                return
        if self.rt_names.get(target) == 'il2cpp_codegen_rethrow_exception':
            self.emit(ip, 'throw;', asm)
            return
        if getattr(self, '_raise_core', None) and self._is_raise_call(target):
            self.emit(ip, 'throw %s;' % (args[0] if args else '?'), asm)
            return
        exception = self._named_raise_throw(target, name)
        if exception:
            self.emit(ip, 'throw new %s();' % exception, asm)
            return
        if target in getattr(self, 'rt_wbarrier', ()):
            self._write_barrier(ins, args, exprs, asm, tail=True)
            return
        call = self._array_creation(target, exprs)
        if target in getattr(self, 'rt_isinst', ()):
            call = self._isinst_value(exprs)
        if not hidden and '/*shared body,' in name:
            keep = self._shared_tail_keep(target, args)
            if keep is not None:
                args, exprs = args[:keep], exprs[:keep]
            classes = self._shared_slot_classes(cands)
            if classes and 'x' in classes and len(args) <= len(classes) <= len(ARG_REGS):
                self._xmm_pending = [(i, e) for i, r in enumerate(ARG_XMM)
                                     if (e := self.regs.get(r)) is not None and not e._unk]
                args = self._shared_positional_args(args, classes)
            else:
                call = (nested_field_tail(self, ins, args) or shared_coroutine(self, target, args, exprs)
                        or shared_action_tail(self, ins, insns, args, exprs))
        arity = getattr(self, '_api_arities', {}).get(target, self.RT_ARITY.get(name))
        if arity is not None:
            args = args[:arity]
        elif not cands and name == 'sub_%x' % target:
            live = self._entry_live_call_args(target, exprs, args, [dict.get(self.regs, x) for x in ARG_XMM])
            if live is not None:
                args = live
        self._emit_tail(ip, call or '%s(%s)' % (name, ', '.join(args)), asm, marker=flat)

    def _tail_subst_closed(self, ty, spec):
        """Closed type tuple for one signature type under a MethodSpec.

        Single-level VAR/MVAR substitution through the spec's class
        (0x13) or method (0x1e) instantiation, mirroring
        `candidate_return_type` including byref preservation; anything
        else passes through for `_closed_type_key` gating (nested-open
        and unreadable rows gate to None there). Any failure declines
        with None. -- fix 100
        """
        try:
            if spec is not None and ty is not None and isinstance(ty, tuple) and len(ty) == 2:
                te = (ty[1] >> 16) & 0xFF
                if te in (0x13, 0x1e) and 0 <= ty[0] < len(self.meta.generic_parameters):
                    ordinal = self.meta.generic_parameters[ty[0]][4]
                    inst = spec[1] if te == 0x13 else spec[2]
                    args = self.il._method_spec_type_args(inst)
                    actual = args[ordinal] if args is not None and 0 <= ordinal < len(args) else None
                    if actual is None:
                        return None
                    return (actual[0], (actual[1] & ~(1 << 29)) | (ty[1] & (1 << 29)))
            return ty
        except Exception:
            return None

    def _tail_sig_key(self, cand):
        """Canonical rendering key for one shared-tail candidate.

        Two candidates share a key only if the resolved-tail renderer
        prints them identically from the same call-site state (same
        name text, staticness, closed parameter types, callee
        voidness). Anything unrenderable -- unreadable rows, unbound
        VARs (open generic definitions need receiver instantiation, a
        separate proof), unknown names, generic owners on static
        method candidates (the bare owner spelling would drop `<T>`) --
        declines with None, so it can only ever block a resolution,
        never join one. -- fix 100
        """
        try:
            kind = cand[0]
        except Exception:
            return None
        try:
            if kind == 'method':
                mi = cand[1]
                m = self.meta.methods[mi]
                owner = self.meta.typedefs[m.declaring] if 0 <= m.declaring < len(self.meta.typedefs) else None
                if owner is None or m.generic_container != -1 or owner.generic_container != -1:
                    return None
                nm = self._info_name(('method', mi))
                if nm is None:
                    return None
                pkeys = []
                for p in self.meta.method_params(m):
                    if not (0 <= p.type < len(self.il.types)):
                        return None
                    k = self.il._closed_type_key(self.il.types[p.type])
                    if k is None:
                        return None
                    pkeys.append(k)
                rti = m.return_type
                rty = self.il.types[rti] if 0 <= rti < len(self.il.types) else None
                void = rty is not None and ((rty[1] >> 16) & 0xFF) == 0x01
                return (('m', nm, bool(m.is_static), tuple(pkeys), bool(void)), ('method', mi))
            if kind == 'generic':
                si = cand[1]
                spec = self.il.method_specs[si]
                md = self._spec_md(si)
                if md is None:
                    return None
                m = self.meta.methods[md]
                nm = self.il.generic_method_name(si)
                if nm is None:
                    return None
                pkeys = []
                for p in self.meta.method_params(m):
                    if not (0 <= p.type < len(self.il.types)):
                        return None
                    ty = self._tail_subst_closed(self.il.types[p.type], spec)
                    if ty is None:
                        return None
                    k = self.il._closed_type_key(ty)
                    if k is None:
                        return None
                    pkeys.append(k)
                rti = m.return_type
                rty = self.il.types[rti] if 0 <= rti < len(self.il.types) else None
                void = rty is not None and ((rty[1] >> 16) & 0xFF) == 0x01
                return (('g', nm, md, bool(m.is_static), tuple(pkeys), bool(void)), ('generic', nm, md))
            return None
        except Exception:
            return None

    def _shared_tail_return_target(self, cands):
        """Resolve an ambiguous shared tail by the caller's return type.

        A `return <call>` tail delivers the callee's value as the
        caller's own, so the true callee's closed, spec-inflated return
        must equal the caller's exact metadata return. Keep nothing on
        speculation: open or unreadable candidate returns decline the
        whole resolution (a fully-closed-or-decline rule -- an unbound
        row might be the true callee), closed mismatches drop, and only
        one distinct rendering (`_tail_sig_key`) across every survivor
        resolves, in the render form the existing resolved-tail
        emitters consume (`('method', mi)` for the `info` path,
        `('generic', name, md)` for `_tail_generic_call`). Decline on
        void callers (fix 95 owns voids, where a value filter is both
        vacuous and unsound), on open or unknown caller returns, on
        empty or split survivors, and on any non-method/generic row.
        Never invents a name: winners always come from the listed set,
        and identical renderings make the pick unobservable. -- fix 100
        """
        try:
            m = getattr(self, '_current_method', None)
            if m is None or self._caller_is_void():
                return None
            il = self.il
            crt = il.types[m.return_type] if 0 <= m.return_type < len(il.types) else None
            ckey = il._closed_type_key(crt)
            if ckey is None:
                return None
            keys = []
            for c in cands:
                try:
                    kind = c[0]
                except Exception:
                    return None
                if kind == 'method':
                    cm = self.meta.methods[c[1]]
                    rt = il.types[cm.return_type] if 0 <= cm.return_type < len(il.types) else None
                elif kind == 'generic':
                    si = c[1]
                    spec = il.method_specs[si]
                    md = self._spec_md(si)
                    if md is None:
                        return None
                    cm = self.meta.methods[md]
                    rt = self._tail_subst_closed(
                        il.types[cm.return_type] if 0 <= cm.return_type < len(il.types) else None, spec)
                    if rt is None:
                        return None
                else:
                    return None
                if rt is None:
                    return None
                try:
                    rkey = il._closed_type_key(rt)
                except Exception:
                    return None
                if rkey is None:
                    return None
                if rkey != ckey:
                    continue
                built = self._tail_sig_key(c)
                if built is None:
                    return None
                keys.append(built)
            if not keys:
                return None
            first = keys[0][0]
            if any(k != first for k, _r in keys):
                return None
            return keys[0][1]
        except Exception:
            return None

    def _is_class_init_twin(self, va):
        return va in getattr(self.il, 'class_init_twins', ())

    # Win64 __chkstk saves R10/R11, bounds RSP-RAX by GS:[0x10], touches
    # one byte per page and restores both scratch registers, preserving RAX.
    _STACK_PROBE = bytes.fromhex(
        '4883ec10 4c891424 4c895c2408 4d33db 4c8d542418 4c2bd0 4d0f42d3 '
        '654c8b1c2510000000 4d3bd3 7316 664181e200f0 4d8d9b00f0ffff '
        '41c60300 4d3bd3 75f0 4c8b1424 4c8b5c2408 4883c410 c3')

    def _is_stack_probe(self, va):
        cache = self.__dict__.setdefault('_probe_va_cache', {})
        if va not in cache:
            cache[va] = bool(va and not self.il.addr_to_method.get(va) and not self.il.addr_candidates.get(va)
                             and self.bin.is_exec_va(va) and self.bin.read(va, len(self._STACK_PROBE)) == self._STACK_PROBE)
        return cache[va]

    def _shared_static_arg_target(self, cands, arg_exprs):
        """Resolve only the identical-ABI, one-struct-argument static case.

        A LayerMask argument distinguishes op_Implicit(LayerMask) from the
        folded int/uint/other-struct identity functions. All candidates must
        consume exactly one GPR value and return one GPR value: otherwise a
        typed RCX may just be stale beside a float argument or a hidden sret
        buffer. Generic, pointer, receiver and stack-argument cases stay
        unresolved. Match metadata identity, never a printed name or arity.
        """
        if not cands or not arg_exprs:
            return None
        actual = arg_exprs[0]
        ty = actual.ty if actual is not None else None
        if ty is None or actual._unk or actual.kind in ('ptr', 'klass', 'usage') \
                or (actual.text or '').startswith('&'):
            return None
        if self.il._type_enum(ty) != 0x11 or (ty[1] >> 29) & 1:
            return None
        ti = self._td_of(ty)
        if ti is None or not self.meta.typedefs[ti].is_valuetype:
            return None
        scalar = {0x02, 0x03, 0x04, 0x05, 0x06, 0x07,
                  0x08, 0x09, 0x0a, 0x0b, 0x11}
        hits = []
        for kind, mi in cands:
            if kind != 'method' or not 0 <= mi < len(self.meta.methods):
                return None
            method = self.meta.methods[mi]
            if not method.is_static or method.param_count != 1:
                return None
            params = list(self.meta.method_params(method))
            if len(params) != 1 or not 0 <= params[0].type < len(self.il.types) \
                    or not 0 <= method.return_type < len(self.il.types):
                return None
            pt, rt = self.il.types[params[0].type], self.il.types[method.return_type]
            for candidate_ty in (pt, rt):
                if self.il._type_enum(candidate_ty) not in scalar \
                        or (candidate_ty[1] >> 29) & 1 \
                        or self.il.returns_sret(candidate_ty):
                    return None
            # Field/parameter attributes live in the low 16 bits; they
            # differ without changing the underlying Il2CppType identity.
            if pt[0] == ty[0] and self.il._type_enum(pt) == 0x11:
                hits.append(('method', mi))
        return hits[0] if len(hits) == 1 else None

    def _shared_static_signature_target(self, cands, arg_exprs):
        """Select one static owner from exact typed GPR arguments.

        Only a common, non-sret, non-generic ABI is considered. Unknown
        operands give no evidence; known operands must all fit a candidate's
        declared parameter types. Class arguments may match ancestors, so a
        derived operand cannot silently prefer an overload on that class.
        """
        if not cands or not arg_exprs:
            return None
        evidence = []
        strong = False
        for i, expr in enumerate(arg_exprs[:4]):
            if expr is None or expr._unk or expr.ty is None \
                    or not expr.text or expr.text in ('0', 'null', '_'):
                continue
            if expr.kind in ('ptr', 'klass', 'usage') \
                    or expr.text.startswith('&') or (expr.ty[1] >> 29) & 1:
                return None
            te = self.il._type_enum(expr.ty)
            if te not in (0x02, 0x03, 0x04, 0x05, 0x06, 0x07,
                          0x08, 0x09, 0x0a, 0x0b, 0x0e, 0x11, 0x12,
                          0x18, 0x19):
                return None
            evidence.append((i, expr.ty))
            strong |= te in (0x0e, 0x11, 0x12)
        if not strong:
            return None
        methods = []
        arity = None
        for kind, mi in cands:
            if kind != 'method' or not 0 <= mi < len(self.meta.methods):
                return None
            method = self.meta.methods[mi]
            if not method.is_static or method.generic_container != -1 \
                    or not 1 <= method.param_count <= 4 \
                    or not 0 <= method.return_type < len(self.il.types) \
                    or self.il.returns_sret(self.il.types[method.return_type]):
                return None
            if arity is None:
                arity = method.param_count
            elif arity != method.param_count:
                return None
            params = list(self.meta.method_params(method))
            if len(params) != arity:
                return None
            ptys = []
            for p in params:
                if not 0 <= p.type < len(self.il.types):
                    return None
                pt = self.il.types[p.type]
                pte = self.il._type_enum(pt)
                if (pt[1] >> 29) & 1 or pte in (
                        0x0f, 0x10, 0x0c, 0x0d, 0x13, 0x15, 0x1c):
                    return None
                # Object accepts any reference (and boxed values), while
                # interface compatibility needs the implemented-interface
                # table. Neither may be excluded by an exact argument type.
                if pte == 0x12:
                    tds = getattr(self.meta, 'typedefs', ())
                    find_object = getattr(self.il, '_system_object_td', None)
                    object_td = find_object() if find_object is not None else None
                    if not 0 <= pt[0] < len(tds) \
                            or getattr(tds[pt[0]], 'flags', 0) & 0x20 \
                            or pt[0] == object_td:
                        return None
                ptys.append(pt)
            methods.append((kind, mi, ptys))
        if any(i >= arity for i, _ in evidence):
            return None
        hits = []
        for kind, mi, ptys in methods:
            matches = True
            for i, actual in evidence:
                expected = ptys[i]
                ate, pte = self.il._type_enum(actual), self.il._type_enum(expected)
                if ate == pte and actual[0] == expected[0]:
                    continue
                if ate == 0x12 and pte == 0x12:
                    chain = self.il.base_chain_tds(actual[0])
                    if expected[0] in chain:
                        continue
                matches = False
                break
            if matches:
                hits.append((kind, mi))
        return hits[0] if len(hits) == 1 else None

    def _shared_same_render_target(self, cands):
        """Collapse method-only twins that render identically.

        When every candidate is a non-generic MethodDef with the same
        rendered owner-qualified name, the same static/instance shape,
        the same exact parameter types and the same return, the emitted
        call text, arity trim and result type are identical no matter
        which row is picked -- choosing the first is unobservable, not
        a guess at identity. Constructors, generic methods, sret
        returns and mixed generic specs all decline; anything else
        keeps today's honest shared-body marker.
        """
        if not cands or len(cands) < 2:
            return None
        names = set()
        sigs = set()
        first = None
        for kind, mi in cands:
            if kind != 'method' or not 0 <= mi < len(self.meta.methods):
                return None
            m = self.meta.methods[mi]
            if m.name in ('.ctor', '.cctor') or m.generic_container != -1:
                return None
            if not 0 <= m.declaring < len(self.meta.typedefs):
                return None
            if not 0 <= m.return_type < len(self.il.types):
                return None
            if self.il.returns_sret(self.il.types[m.return_type]):
                return None
            nm = self._info_name(('method', mi))
            if nm is None:
                return None
            names.add(nm)
            if len(names) > 1:
                return None
            try:
                ptypes = tuple(p.type for p in self.meta.method_params(m))
            except Exception:
                return None
            sigs.add((m.name, m.is_static, ptypes, m.return_type))
            if len(sigs) > 1:
                return None
            if first is None:
                first = ('method', mi)
        if len(names) != 1 or len(sigs) != 1:
            return None
        return first

    def _shared_sret_receiver_target(self, cands, arg_exprs):
        """Prove the two-pointer Win64 shared-body family, never from RCX.

        RCX is the return buffer, RDX the receiver (or a static pointer
        parameter). Every owner must return a *known*, equally-sized sret
        value and consume exactly that one source pointer. A unique exact
        pointee identity then selects the owner. Unknown/generic layouts,
        by-value statics and duplicate matches keep the shared marker.
        Stack LEAs carry their type in slot_types, not in Expr.ty.
        """
        if not cands or len(arg_exprs) < 2:
            return None
        buf, source = arg_exprs[:2]
        for arg in (buf, source):
            if arg is None or arg._unk or arg.kind in ('klass', 'usage') \
                    or not (arg.text or '').startswith('&') \
                    or not _REFARG_RX.fullmatch(arg.text[1:]):
                return None
        tok = source.text[1:]
        evidence = [source.ty, getattr(self, 'slot_types', {}).get(tok),
                    getattr(self, '_type_hints', {}).get(tok)]
        keys = {(ty[0], self.il._type_enum(ty)) for ty in evidence if ty is not None}
        if len(keys) != 1:
            return None
        actual = next(iter(keys))
        if actual[1] not in (0x02, 0x03, 0x04, 0x05, 0x06, 0x07,
                             0x08, 0x09, 0x0a, 0x0b, 0x0c, 0x0d, 0x11):
            return None
        hits, sizes = [], set()
        for kind, mi in cands:
            if kind != 'method' or not 0 <= mi < len(self.meta.methods):
                return None
            method = self.meta.methods[mi]
            if method.generic_container != -1 \
                    or not 0 <= method.declaring < len(self.meta.typedefs) \
                    or not 0 <= method.return_type < len(self.il.types):
                return None
            owner = self.meta.typedefs[method.declaring]
            if owner.generic_container != -1:
                return None
            rt = self.il.types[method.return_type]
            if self.il._type_enum(rt) != 0x11 or not self.il.returns_sret(rt):
                return None
            size = self.il.value_type_size(rt[0])
            if size is None or size <= 0:
                return None
            sizes.add(size)
            if len(sizes) != 1:
                return None
            params = list(self.meta.method_params(method))
            if method.is_static:
                if method.param_count != 1 or len(params) != 1 \
                        or not 0 <= params[0].type < len(self.il.types):
                    return None
                pt = self.il.types[params[0].type]
                if (pt[1] >> 29) & 1:
                    pointee = (pt[0], pt[1] & ~(1 << 29))
                elif self.il._type_enum(pt) in (0x0f, 0x10):
                    pointee = self.il.type_from_ptr(pt[0])
                else:
                    return None
                if pointee is None or self.il._type_enum(pointee) not in (
                        0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08,
                        0x09, 0x0a, 0x0b, 0x0c, 0x0d, 0x11):
                    return None
                expected = (pointee[0], self.il._type_enum(pointee))
            else:
                if method.param_count != 0 or params or not owner.is_valuetype:
                    return None
                expected = (method.declaring, 0x11)
            if expected == actual:
                hits.append((kind, mi))
        return hits[0] if len(hits) == 1 else None

    def _legacy_shared_receiver_chain(self, recv_td):
        """The pre-Review-84 chain used by the broad shared-call heuristic.

        IL2CPP_TYPE_OBJECT support completes base_chain_tds, but System.Object
        was absent from derived receivers when that heuristic was designed.
        Keep that old specificity here; constructor proof uses the complete
        chain separately. An actual System.Object receiver still retains it.
        """
        if recv_td is None:
            return set()
        chain = set(self.il.base_chain_tds(recv_td))
        find_object = getattr(self.il, '_system_object_td', None)
        object_td = find_object() if find_object is not None else None
        if object_td is not None and recv_td != object_td:
            chain.discard(object_td)
        return chain

    def _shared_object_receiver_target(self, cands, recv):
        """Resolve Object's method only when every other owner is excluded.

        The broad receiver heuristic omits Object because it would make an
        unrelated typed receiver look like a match. Here the full candidate
        set is checked: each owner has the same parameterless instance ABI,
        and exactly one belongs to the receiver's complete base chain.
        """
        if recv is None or recv._unk or recv.ty is None or not cands:
            return None
        if (recv.ty[1] >> 29) & 1 or self.il._type_enum(recv.ty) != 0x12:
            return None
        td = self._td_of(recv.ty)
        find_object = getattr(self.il, '_system_object_td', None)
        object_td = find_object() if find_object is not None else None
        if td is None or object_td is None or td == object_td:
            return None
        chain = set(self.il.base_chain_tds(td))
        if object_td not in chain:
            return None
        hits = []
        for kind, mi in cands:
            if kind != 'method' or not 0 <= mi < len(self.meta.methods):
                return None
            method = self.meta.methods[mi]
            if method.is_static or method.param_count != 0 or (
                    method.generic_container != -1):
                return None
            if not 0 <= method.return_type < len(self.il.types):
                return None
            if self.il.returns_sret(self.il.types[method.return_type]):
                return None
            if method.declaring in chain:
                hits.append((kind, mi))
        if len(hits) == 1 and self.meta.methods[hits[0][1]].declaring == object_td:
            return hits[0]
        return None

    def _shared_value_receiver_target(self, cands, recv):
        """Use an exact stack pointee to distinguish folded value-type getters.

        A stack LEA has no Expr.ty; its slot retains the value type. Every
        candidate must use RCX as an instance receiver (never a static
        argument or sret buffer). A MethodSpec with the same declaring
        TypeDef blocks selection until its instantiation is proved.
        """
        if recv is None or recv._unk or recv.kind != 'ptr' \
                or not (recv.text or '').startswith('&') \
                or not _REFARG_RX.fullmatch(recv.text[1:]):
            return None
        tok = recv.text[1:]
        evidence = (recv.ty, getattr(self, 'slot_types', {}).get(tok),
                    getattr(self, '_type_hints', {}).get(tok))
        keys = {(ty[0], self.il._type_enum(ty))
                for ty in evidence if ty is not None}
        if len(keys) != 1:
            return None
        td, enum = next(iter(keys))
        if enum != 0x11 or not 0 <= td < len(self.meta.typedefs) \
                or not self.meta.typedefs[td].is_valuetype \
                or self.meta.typedefs[td].generic_container != -1:
            return None
        hits = []
        for candidate in cands:
            kind, index = candidate
            if kind == 'method':
                mi = index
            elif kind == 'generic':
                specs = getattr(self.il, 'method_specs', ())
                if not 0 <= index < len(specs):
                    return None
                mi = specs[index][0]
            else:
                return None
            if not 0 <= mi < len(self.meta.methods):
                return None
            method = self.meta.methods[mi]
            if method.is_static or not 0 <= method.return_type < len(self.il.types):
                return None
            rty = (self.il.candidate_return_type(candidate)
                   if kind == 'generic' else self.il.types[method.return_type])
            if rty is None or self.il.returns_sret(rty):
                return None
            if method.declaring == td:
                if kind != 'method' or method.generic_container != -1 \
                        or method.param_count != 0:
                    return None
                hits.append(candidate)
        return hits[0] if len(hits) == 1 else None

    def _array_receiver_td(self, ty):
        """System.Array typedef for an SZARRAY/ARRAY receiver type.

        `_td_of` maps only CLASS/VALUETYPE/OBJECT/GENERICINST, so an
        array-typed receiver (e.g. a `byte[]` field home) never reaches
        the chain filter. Arrays have no subclasses and Array owns
        their instance dispatch, so the Array typedef roots the chain;
        rank and element openness cannot change which Clone/CopyTo body
        runs. Byref markers, non-array types, and a missing/ambiguous
        Array row decline to None.
        """
        if ty is None or (ty[1] >> 29) & 1:
            return None
        if self.il._type_enum(ty) not in (0x1d, 0x14):
            return None
        find = getattr(self.il, '_system_array_td', None)
        return find() if find is not None else None

    def _shared_parameterless_ctor_target(self, cands, recv):
        """Resolve a folded zero-argument constructor from exact identity.

        A typed `this` is accepted only while lifting that type's constructor,
        and only ancestor owners are eligible. A fresh allocation must be the
        exact Expr minted by il2cpp_object_new. Candidate methods and generic
        specs are both examined: any constructor on the eligible chain with a
        different ABI blocks the proof, and a generic match blocks false
        uniqueness. Only one concrete, closed MethodDef can win.
        """
        if not cands or recv is None or recv._unk or recv.kind != 'obj' \
                or recv.ty is None or ((recv.ty[1] >> 29) & 1):
            return None
        is_this = recv.text == 'this'
        allocation = getattr(recv, '_alloc', None)
        is_fresh = bool(allocation and re.fullmatch(r'new .+\(\)', allocation))
        if not is_this and not is_fresh:
            return None
        te = self.il._type_enum(recv.ty)
        if te not in (0x12, 0x15, 0x1c):
            return None
        recv_td = self._td_of(recv.ty)
        if recv_td is None or not 0 <= recv_td < len(self.meta.typedefs) \
                or self.meta.typedefs[recv_td].is_valuetype:
            return None
        chain = self.il.base_chain_tds(recv_td)
        if not chain or chain[0] != recv_td:
            return None
        if is_this:
            caller = getattr(self, '_current_method', None)
            current_td = getattr(self, '_current_td', None)
            if caller is None or caller.name != '.ctor' or caller.is_static \
                    or caller.declaring != recv_td \
                    or current_td is None or current_td.index != recv_td:
                return None
            allowed = set(chain[1:])
        else:
            allowed = set(chain)
        if not allowed:
            return None

        matches = []
        for candidate in cands:
            kind, index = candidate
            if kind == 'method':
                mi = index
            elif kind == 'generic':
                specs = getattr(self.il, 'method_specs', ())
                if not 0 <= index < len(specs):
                    return None
                mi = specs[index][0]
            else:
                return None
            if not 0 <= mi < len(self.meta.methods):
                return None
            method = self.meta.methods[mi]
            if method.name != '.ctor' or method.declaring not in allowed:
                continue
            if method.is_static or method.param_count != 0 \
                    or not 0 <= method.return_type < len(self.il.types) \
                    or self.il._type_enum(self.il.types[method.return_type]) != 0x01:
                return None
            matches.append((candidate, method))
        if len(matches) != 1 or matches[0][0][0] != 'method':
            return None
        candidate, method = matches[0]
        owner = self.meta.typedefs[method.declaring]
        if method.generic_container != -1 or owner.generic_container != -1:
            return None
        return candidate

    def _shared_base_ctor_target(self, cands, exprs):
        """Folded constructors can share a complete, closed signature. Require
        a typed current receiver, one direct parent, all arguments and a null
        MethodInfo in the next register. A shared return alone is insufficient.
        """
        caller = getattr(self, '_current_method', None)
        recv = exprs[0] if exprs else None
        if (not recv or recv._unk or recv.kind != 'obj' or recv.text != 'this' or
                getattr(caller, 'name', None) != '.ctor' or caller.is_static or caller.generic_container != -1 or
                not 1 <= caller.param_count <= 2 or len(exprs) < caller.param_count + 2 or
                not recv.ty or recv.ty[0] != caller.declaring or recv.ty[1] & (1 << 29) or
                self.il._type_enum(recv.ty) != 0x12 or not 0 <= caller.declaring < len(self.meta.typedefs)):
            return None
        owner = self.meta.typedefs[caller.declaring]
        hidden = exprs[caller.param_count + 1]
        if (getattr(self, '_current_td', None) is not owner or owner.is_valuetype or
                owner.generic_container != -1 or not hidden or hidden._unk or hidden.kind != 'int' or
                hidden.text not in ('0', '0L') or not hasattr(self.il, '_closed_type_key')):
            return None
        chain = self.il.base_chain_tds(owner.index)
        if len(chain) < 2:
            return None
        key = self.il._closed_type_key
        signature = []
        params = self.meta.method_params(caller)
        if len(params) != caller.param_count:
            return None
        for p, value in zip(params, exprs[1:]):
            ty = self.il.types[p.type] if 0 <= p.type < len(self.il.types) else None
            expected = key(ty)
            if (not value or value._unk or not expected or expected[-1] or
                    expected[0] not in (2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 14, 17, 18, 28, 29)):
                return None
            if value.kind == 'ptr':
                off = value._stack_offset
                size = self.il._sf_field_size(ty, 0)
                if (off is None or expected[0] != 17 or not size or size <= 8 or
                        off < self.rsp_delta + 32 or off + size > 0 or
                        value.text != '&' + self.stack_map.get(off, '')):
                    return None
                value = self._stack_piece(off, size, ty)
                if not value or value._unk or value.text != self.stack_map[off]:
                    return None
            if value.kind not in ('int', 'obj', 'str', 'arr', 'local') or key(value.ty) != expected:
                return None
            signature.append(expected)
        match = None
        for kind, mi in cands:
            if kind != 'method' or not 0 <= mi < len(self.meta.methods):
                return None
            m = self.meta.methods[mi]
            if (m.is_static or m.name != '.ctor' or m.generic_container != -1 or
                    m.param_count != len(signature) or not 0 <= m.declaring < len(self.meta.typedefs) or
                    not 0 <= m.return_type < len(self.il.types) or key(self.il.types[m.return_type]) != (1, 0)):
                return None
            td = self.meta.typedefs[m.declaring]
            if (td.is_valuetype or td.flags & 0x180 == 0x180 or td.generic_container != -1 or
                    [key(self.il.types[p.type]) if 0 <= p.type < len(self.il.types) else None
                     for p in self.meta.method_params(m)] != signature):
                return None
            if m.declaring in chain:
                if match or m.declaring != chain[1]:
                    return None
                match = kind, mi
        return match

    def _constructor_initializer_kind(self, callee, recv):
        """Return `this`/`base` only for a proved current-constructor call."""
        caller = getattr(self, '_current_method', None)
        current_td = getattr(self, '_current_td', None)
        if caller is None or current_td is None or caller.name != '.ctor' \
                or caller.is_static or callee.name != '.ctor' or callee.is_static \
                or recv is None or recv._unk or recv.text != 'this':
            return None
        recv_td = self._td_of(recv.ty)
        if recv_td is None or recv_td != caller.declaring \
                or current_td.index != caller.declaring:
            return None
        if callee.declaring not in self.il.base_chain_tds(recv_td):
            return None
        targets = getattr(self, '_initializer_targets', None)
        if targets is not None and not self.dry:
            targets.append(callee.index)
        return 'this' if callee.declaring == caller.declaring else 'base'

    def _construct_local(self, m, recv, args):
        """A full zero followed by a struct .ctor on a private stack home."""
        off = getattr(recv, '_stack_offset', None)
        if (off is None or off >= 0 or recv.kind != 'ptr' or recv._unk or getattr(self, '_dynamic_rsp', True) or
                off < self.rsp_delta + 32 or m.generic_container != -1 or m.param_count != len(args) or
                not 0 <= m.declaring < len(self.meta.typedefs) or not 0 <= m.return_type < len(self.il.types) or
                self.il._closed_type_key(self.il.types[m.return_type]) != (1, 0)):
            return None
        td = self.meta.typedefs[m.declaring]
        slot = self.stack_map.get(off)
        witness = getattr(self, '_cleared_ctor', None)
        separate = (witness and witness[:3] == (self._cur_ip, m.index, off)
                    and witness[3] in self.stack_map and args == ['ref ' + self.stack_map[witness[3]]])
        if (not td.is_valuetype or td.is_enum or td.generic_container != -1 or
                not slot or not re.fullmatch('s_[0-9a-f]+', slot) or recv.text != '&' + slot or
                slot in self.addr_of.values() or any(_mentions(a, slot) or not separate and a.startswith(('ref ', 'out ', 'in ', '&'))
                                                    for a in args)):
            return None
        ty = td.index, 0x11 << 16
        size = self.il._sf_field_size(ty, 0)
        # Removing a wider clear would lose the neighboring initialization.
        zero = dict.get(self.regs, f'!mem:{off}:{size}')
        if (not size or off + size > 0 or not self._zero_bits(zero, size) or
                self.il.eh_regions(self._current_method.addr)):
            return None
        block = getattr(self.out, 'block', None)
        if not self.dry:
            if (not block or not block.stmts or
                    block.stmts[-1] not in (slot + ' = 0f;', slot + ' = 0;', slot + ' = 0L;') and
                    not (separate and block.stmts[-1] == slot + ' = default;')):
                return None
            block.stmts.pop()
        return '%s = new %s(%s)' % (slot, self.il.type_name(ty), ', '.join(args))

    def _complete_fresh_constructor(self, recv, ctor_args):
        """Turn this allocation Expr's `new T()` into `new T(args)` once."""
        if recv is None or recv._unk or recv.kind != 'obj':
            return False
        allocation = getattr(recv, '_alloc', None)
        if not allocation or not re.fullmatch(r'new .+\(\)', allocation):
            return False
        completed = allocation[:-1] + ', '.join(ctor_args) + ')'
        current = recv.text
        if current != allocation and any(_mentions(arg, current) for arg in ctor_args):
            return False
        if getattr(self, 'dry', False):
            if current == allocation:
                recv.text = self.new_var()
            recv._prec = None
            recv._alloc = None
            return True
        if current == allocation:
            recv.text = completed
            recv._prec = None
            recv._alloc = None
            self._bind(recv)
            return True
        if not _BARE_TOKEN_RX.fullmatch(current):
            return False

        old_line = 'var %s = %s;' % (current, strip_outer(allocation))
        new_line = 'var %s = %s;' % (current, strip_outer(completed))
        dp = recv._defpos
        block = getattr(self.out, 'block', None)
        if dp is not None and dp[0] is not block:
            return False
        sink = self._stmt_sink(block)
        found = []
        for i, statement in enumerate(sink):
            text = statement if type(statement) is str \
                else (statement[1] if type(statement) is tuple else None)
            if text == old_line:
                found.append(i)
        if len(found) != 1:
            return False
        i = found[0]
        statement = sink[i]
        if i + 1 < len(sink):
            # The constructor executes here. Its arguments can be temporaries
            # defined, or values changed, after allocation in this block.
            between = [s if isinstance(s, str) else s[1] for s in sink[i + 1:]]
            if any(_mentions(s, current) for s in between):
                return False
            del sink[i]
            self.emit(self._cur_ip, new_line, None if isinstance(statement, str) else statement[2])
            recv._alloc = None
            return True
        sink[i] = new_line if type(statement) is str \
            else (statement[0], new_line, statement[2])
        recv._alloc = None
        return True

    def _array_creation(self, target, values):
        """Recognize only the specific-array and zero-based full-array codegen ABIs."""
        if target not in getattr(self, 'rt_arrnew', ()) and target not in getattr(self, 'rt_multidim', ()):
            return None
        if len(values) < 2:
            return None
        klass, length = values[:2]
        if (not klass or klass._unk or klass.kind != 'klass' or not klass.ty or klass.ty[1] & (1 << 29)
                or not length or length._unk or not length.text or length.text in ('?', '_')):
            return None
        te = self.il._type_enum(klass.ty)
        if te == 0x1d and target in self.rt_arrnew:
            if length.kind not in ('int', 'local', 'bits'):
                return None
            inner = self.il.type_from_ptr(klass.ty[0])
            dims = [length.text]
        elif te == 0x14 and target in self.rt_multidim:
            inner, rank = self.il._array_element_rank(klass.ty[0])
            start = getattr(length, '_stack_offset', None)
            if length.kind != 'ptr' or start is None or rank < 2:
                return None
            dims = []
            for address in range(start, start + 8 * rank, 8):
                value = dict.get(self.regs, f'!mem:{address}:8')
                if not value or value._unk or value.kind not in ('int', 'bits', 'local'):
                    return None
                # A field read here could have changed since the stack store.
                text = value.text
                ext = re.fullmatch(r'unchecked\(\(long\)\(int\)\((\w+)\)\)', text)
                if ext:
                    text = ext[1]
                if not re.fullmatch(r'[A-Za-z_]\w*|\d+|0x[0-9a-fA-F]+', text) or text in ('_', 'unknown'):
                    return None
                dims.append(text)
        else:
            return None
        if not inner or klass.text != 'typeof(%s)' % self.il.type_name(klass.ty):
            return None
        return 'new ' + array_name(self.il.type_name(inner), ', '.join(dims))

    def _inline_array_data(self, target):
        """Inline only an immediately preceding, unobserved primitive SZArray allocation."""
        block = getattr(self.out, 'block', None)
        if not block or not block.stmts:
            return False
        il = self.il
        candidates = il.addr_candidates.get(target)
        if not candidates or len(candidates) != 1 or candidates[0][0] != 'method':
            return False
        m = self.meta.methods[candidates[0][1]]
        if (m.addr != target or not m.is_static or m.generic_container != -1 or m.param_count != 2 or
                not 0 <= m.image < len(self.meta.images) or self.meta.images[m.image].name not in
                ('mscorlib.dll', 'System.Private.CoreLib.dll') or m.name != 'InitializeArray' or
                il.typedef_full(m.declaring) != 'System.Runtime.CompilerServices.RuntimeHelpers' or
                il._closed_type_key(il._sf_ty_of(m.return_type)) != (1, 0)):
            return False
        types = [il._sf_ty_of(p.type) for p in self.meta.method_params(m)]
        if ([il.type_name(t) for t in types] != ['System.Array', 'System.RuntimeFieldHandle'] or
                any(not t or t[1] & (1 << 29) for t in types)):
            return False
        array, field = dict.get(self.regs, 'RCX'), dict.get(self.regs, 'RDX')
        if (not array or not array._newarr or array._unk or il._type_enum(array.ty) != 0x1d or
                array.ty[1] & (1 << 29) or not field or field._unk or field.kind != 'fieldinfo' or
                getattr(field, '_field', None) is None):
            return False
        inner = il.type_from_ptr(array.ty[0])
        te = il._type_enum(inner)
        if not 2 <= te <= 13 or inner[1] & (1 << 29):
            return False
        data = il.field_rva_data(field._field)
        fmt = Metadata._DEFAULT_FORMATS[te]
        if not data or len(data) % struct.calcsize(fmt) or te == 2 and any(n > 1 for n in data):
            return False
        count = len(data) // struct.calcsize(fmt)
        # Keep very large initializers out of the statement-rewrite pipeline.
        if count > 1024 or block.stmts[-1] != f'var {array.text} = new {il.type_name(inner)}[{count}];':
            return False
        values = []
        for value, in struct.iter_unpack(fmt, data):
            if te in (12, 13) and math.isnan(value):
                return False  # a NaN literal cannot preserve an arbitrary payload
            values.append(scalar_literal(te, value))
        block.stmts[-1] = block.stmts[-1][:-1] + ' { ' + ', '.join(values) + ' };'
        return True

    def _array_allocation(self, text, ty, ip, asm):
        """Give one native allocation one identity, even for short new T[n].

        The generic use-binder deliberately skips short/non-call text; it
        must not duplicate an allocation at every element store or Concat.
        Emit at the allocation instruction, not at a later text-matched use.
        A natural loop header owns one allocation per visit. Keep the guard
        on arbitrary cycles and indirect control flow.
        """
        if (getattr(self, '_array_allocation_loop_guard', getattr(self, '_memory_rhs_loop_guard', False))
                and ip not in getattr(self, '_single_array_allocs', ())):
            from il2cpp.array_origin import allocation_in_header
            if not allocation_in_header(self):
                ge = Expr(text, ty, 'arr')
                ge._newarr = True
                return ge
        name = self.new_var()
        if ty is not None and not getattr(self, 'dry', False):
            self._var_types[name] = ty
        self.emit(ip, 'var %s = %s;' % (name, text), asm)
        e = Expr(name, ty, 'arr')
        # exactness proof for the element-class fold (`_elem_klass_name`):
        # a same-method newarr fixes the array's runtime klass to exactly
        # E[], so [klass+0x40] is provably E's klass. Array covariance lets
        # a param/field/static/`as`-refined E[] hold a D[] at runtime, so
        # only an allocation carries this flag. `_copy_expr`/`_kill_one`
        # preserve it because both freeze the identical value under a new
        # name; any other value drops it and the site keeps today's marker.
        e._newarr = True
        return e

    def _call_name(self, target) -> str:
        # MSVC folds identical bodies, and IL2CPP shares one body across
        # generic instantiations, so an address can carry more than one true
        # owner (measured on the real target: 6.3% of direct-method addrs,
        # 18% of generic addrs). Picking one and printing it as fact is how
        # `Guid.cs` ends up calling `ReadOnlySpan<Obi.BurstCollisionMaterial>`
        # -- receiver-blind here, so stay honest instead of guessing; `_call`
        # tries harder once it knows the receiver's type (see below).
        cands = self.il.addr_candidates.get(target)
        info = cands[0] if cands and len(cands) == 1 else None
        ambiguous = bool(cands) and len(cands) > 1
        if info is None and not ambiguous:
            info = self.il.addr_to_method.get(target)
        if info:
            nm = self._info_name(info)
            if nm is not None:
                return nm
        if ambiguous:
            return 'sub_%x/*shared body, %d candidates*/' % (target, len(cands))
        if target in self.il.bin.exports:
            return self.il.bin.exports[target]
        nm = self.rt_names.get(target)
        if nm is not None:
            return nm
        if target and hasattr(self, '_runtime_checked'):
            self._identify_runtime(target)
            if target in self.rt_names:
                return self.rt_names[target]
        if self.rt_init_meta and target == self.rt_init_meta:
            return 'il2cpp_codegen_initialize_runtime_metadata'
        tgt = self._thunk_final(target) if target else None
        if tgt is not None and tgt != target:
            if tgt in self.il.bin.exports:
                return self.il.bin.exports[tgt]
            nm = self.rt_names.get(tgt)
            if nm is not None:
                return nm
            cf = self.il.addr_candidates.get(tgt)
            if cf and len(cf) == 1:
                nf = self._info_name(cf[0])
                if nf is not None:
                    return nf
        return 'sub_%x' % target

    _SUB_NAME_RX = re.compile(r'sub_[0-9a-f]+')
    _IDENTITY_PURE_ARG = re.compile(
        r'(?:&)?[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*|-?(?:0x[0-9a-fA-F]+|[0-9]+)')

    def _shared_reference_test(self, target, cands, args, xmm):
        """CMP RCX,RDX; SETE/SETNE AL; RET compares identities for two managed references."""
        if (not cands or len(cands) < 2 or len(args) < 2 or
                not all(e and not e._unk and e.kind in ('obj', 'str', 'arr') and e.text.isidentifier()
                        and self._is_ref_elem(e.ty) for e in args[:2])):
            return None
        if any(e and not e._unk and not self._IDENTITY_PURE_ARG.fullmatch(e.text) for e in (*args[2:], *xmm)):
            return None
        if not getattr(self.bin, 'is_exec_va', lambda _: False)(target):
            return None
        code = self.bin.read(target, 7) or b''
        if not re.fullmatch(rb'\x48[\x39\x3b][\xca\xd1]\x0f[\x94\x95]\xc0\xc3', code):
            return None
        ty = self.il.shared_return_type(target)
        if not ty or ty[1] & (1 << 29) or self.il._type_enum(ty) != 2:
            return None
        op = '!' if code[4] == 0x95 else ''
        return Expr('%sobject.ReferenceEquals(%s, %s)' % (op, args[0].text, args[1].text), ty, 'int')

    def _shared_identity_value(self, target, cands, arg_exprs, xmm):
        """Prove a shared native leaf copies RCX to RAX without effects.

        Dropped register values must be pure because their expressions may
        not have been materialized yet. The result itself is bound at the
        call instruction, preserving the copied value across later writes.
        This proves machine semantics only; it never selects a MethodDef.
        """
        if target is None or not cands or len(cands) < 2 \
                or not getattr(self.bin, 'is_exec_va', lambda _va: False)(target):
            return None
        cache = getattr(self, '_shared_identity_cache', None)
        if cache is None:
            cache = self._shared_identity_cache = {}
        if target not in cache:
            cache[target] = self.bin.read(target, 4) == b'\x48\x8b\xc1\xc3'
        if not cache[target] or not arg_exprs:
            return None
        value = arg_exprs[0]
        if value is None or value._unk or not value.text:
            return None
        if value.kind == 'byref':
            if not (value.text.startswith('&') and value.text[1:] in getattr(self, '_ref_params', ())):
                return None
        elif (value.kind not in ('obj', 'int', 'str', 'arr', 'local', '?') or
              value.text.startswith('&') or not self._IDENTITY_PURE_ARG.fullmatch(value.text)):
            return None
        for extra in list(arg_exprs[1:4]) + [e for _, e in xmm]:
            if extra is None or extra._unk:
                continue
            if not extra.text or not self._IDENTITY_PURE_ARG.fullmatch(extra.text):
                return None
        return value

    def _string_factory(self, target, method, args):
        """Mono lowers string constructors to a private factory with a null receiver."""
        if (method.is_static or method.flags & 7 != 1 or method.generic_container != -1 or
                not args or args[0] not in ('0', '0L', 'null') or method.param_count != len(args)-1 or
                method.addr != target or self.il.addr_candidates.get(target) != [('method', method.index)] or
                getattr(getattr(self, '_current_method', None), 'index', None) == method.index or
                not 0 <= method.image < len(self.meta.images) or
                self.meta.images[method.image].name not in ('mscorlib.dll', 'System.Private.CoreLib.dll') or
                not 0 <= method.declaring < len(self.meta.typedefs) or
                not 0 <= method.return_type < len(self.il.types)):
            return None
        owner = self.meta.typedefs[method.declaring]
        key = self.il._closed_type_key
        if ((owner.namespace, owner.name) != ('System', 'String') or
                key(self.il.types[method.return_type]) != (14, 0)):
            return None
        params = self.meta.method_params(method)
        if len(params) != method.param_count or any(not 0 <= p.type < len(self.il.types) for p in params):
            return None
        signature = tuple(key(self.il.types[p.type]) for p in params)
        char, count, chars = (3, 0), (8, 0), (0x1d, (3, 0), 0)
        if signature not in ((char, count), (chars,), (chars, count, count)):
            return None
        values = args[1:]
        if signature[0] == chars and values[0] in ('0', '0L', 'null'):
            values[0] = '(char[])null'
        return 'new string(%s)' % ', '.join(values)

    def _string_operator(self, target, method, args, exprs):
        """Only a uniquely registered System.String operator can use C# value equality."""
        if (len(args) != 2 or not method.flags & 0x800 or method.flags & 7 != 6 or
                method.addr != target or getattr(getattr(self, '_current_method', None), 'index', None) == method.index):
            return None
        cands = self.il.addr_candidates.get(target)
        if (cands != [('method', method.index)] or
                self._string_comparison_names(cands, exprs) != {method.name}):
            return None
        left, right = ('null' if a == '0' else a for a in args)
        op = '==' if method.name == 'op_Equality' else '!='
        return '((%s) %s (%s))' % (left, op, right)

    def _string_comparison_names(self, cands, arg_exprs):
        """Exact (string, string) -> bool declarations and operands on the same owner."""
        if len(arg_exprs) < 2:
            return None
        names = set()
        owner_idx = None
        for kind, mi in cands:
            if kind != 'method' or not 0 <= mi < len(self.meta.methods):
                return None
            method = self.meta.methods[mi]
            if (not method.is_static or method.param_count != 2
                    or method.generic_container != -1
                    or not 0 <= method.declaring < len(self.meta.typedefs)
                    or not 0 <= method.return_type < len(self.il.types)):
                return None
            if owner_idx is None:
                owner_idx = method.declaring
            elif owner_idx != method.declaring:
                return None
            owner = self.meta.typedefs[method.declaring]
            ret = self.il.types[method.return_type]
            if ((owner.namespace, owner.name) != ('System', 'String')
                    or self.il._type_enum(ret) != 0x02
                    or (ret[1] >> 29) & 1):
                return None
            params = list(self.meta.method_params(method))
            if len(params) != 2:
                return None
            for param in params:
                if not 0 <= param.type < len(self.il.types):
                    return None
                pty = self.il.types[param.type]
                if self.il._type_enum(pty) != 0x0e or (pty[1] >> 29) & 1:
                    return None
            names.add(method.name)
        for expr in arg_exprs[:2]:
            if (expr is None or expr._unk or not expr.text
                    or expr.kind in ('ptr', 'klass', 'usage')
                    or expr.text.startswith('&')):
                return None
            if expr.text in ('0', 'null'):
                continue
            if (expr.kind == 'str' and expr.text.startswith('"')
                    and expr.text.endswith('"')):
                continue
            if (expr.ty is None or (expr.ty[1] >> 29) & 1
                    or self.il._type_enum(expr.ty) != 0x0e):
                return None
        return names

    def _shared_string_equality(self, cands, arg_exprs, xmm):
        """The two string equality aliases share behavior, without selecting an owner."""
        if (not cands or len(cands) != 2 or
                self._string_comparison_names(cands, arg_exprs) != {'Equals', 'op_Equality'}):
            return False
        for extra in list(arg_exprs[2:4]) + [e for _, e in xmm]:
            if (extra is not None and not extra._unk
                    and (not extra.text
                         or not self._IDENTITY_PURE_ARG.fullmatch(extra.text))):
                return False
        return True

    def _iface_resolve_target(self, arg_exprs):
        """fix 139: (mi, class_args, name, rty) for a resolved interface slot.

        The inline interface dispatch calls the resolve helper (named
        `il2cpp_interface_get_method`, proved structurally) with
        (RCX=receiver, RDX=typeof(I), R8=slot) and invokes the returned
        VirtualInvokeData through `call [rax]` with `[rax+8]` as the
        hidden MethodInfo. Slot S of interface I is I's S-th declared
        method -- the same index `_nullary_interface_dispatch` resolves.
        Declines (None) on an opaque klass, a non-interface, an
        out-of-range slot, a static, or a return the ABI path cannot
        close (open VAR, sret buffer). Never raises.
        """
        try:
            if len(arg_exprs) < 3:
                return None
            recv, iface, slot = arg_exprs[:3]
            if recv is None or iface is None or slot is None or recv._unk:
                return None
            offset = _int_lit(slot.text)
            if offset is None or not 0 <= offset <= 0xffff \
                    or iface.kind != 'klass' or not iface.text.startswith('typeof('):
                return None
            td_index = self._td_of(iface.ty)
            if td_index is None:
                return None
            td = self.meta.typedefs[td_index]
            if not td.flags & 0x20 or not 0 <= offset < td.method_count:
                return None
            mi = td.method_start + offset
            method = self.meta.methods[mi]
            if method.is_static or not 0 <= method.return_type < len(self.il.types):
                return None
            if '.' in method.name.lstrip('.') or '<' in method.name:
                return None
            class_args = self._generic_class_args(iface.ty)
            rty = self.il.types[method.return_type]
            closed_key = getattr(self.il, '_closed_type_key', None)
            if closed_key is not None and closed_key(rty) is None:
                subst = getattr(self.il, '_subst_closed', None)
                rty = subst(rty, class_args, None) if class_args and subst else None
            if rty is None or not self.il._return_abi_is_known(rty) \
                    or self.il.returns_sret(rty):
                return None
            name = self._info_name(('method', mi))
            return mi, (class_args or None), name, rty
        except Exception:
            return None

    def _nullary_interface_dispatch(self, target, arg_exprs):
        """Recognize the Win64 interface-offset search and shared tail call.

        The template fixes slot/type/receiver in RCX/RDX/R8. Only the slow
        lookup's relative call displacement varies; all loads, branches,
        slot arithmetic and both paths to invoke_impl must match. A body
        admitted by `_iface_dispatch_arity` as a nullary member (same
        arithmetic, no R9 read, different prologue -- 0x180002210 and
        0x180002380 on the fixture) takes that structural proof instead of
        the byte template.
        """
        if target is None or len(arg_exprs) < 3:
            return None
        slot, iface, receiver = arg_exprs[:3]
        if slot is None or iface is None or receiver is None:
            return None
        offset = _int_lit(slot.text)
        if offset is None or not 0 <= offset <= 0xffff \
                or iface.kind != 'klass' or not iface.text.startswith('typeof('):
            return None
        if self._iface_arity(target) != 0:
            prefix = bytes.fromhex(
                '48895c2408574883ec20498b184533c9498bf8440fb7932e010000'
                '66453bca73264c8b9bb00000000f1f840000000000410fb7c14803c0'
                '493914c3742d6641ffc166453bca72e9440fb7c1488bcfe8')
            suffix = bytes.fromhex(
                '4c8b00488bcf488b5008488b5c24304883c4205f49ffe0410fb7d1'
                '4803d20fb7c9418b44d30803c1489848c1e0044805380100004803c3ebc7')
            code = self.bin.read(target, len(prefix) + 4 + len(suffix))
            if code is None or not code.startswith(prefix) \
                    or code[len(prefix) + 4:] != suffix:
                return None
        td_index = self._td_of(iface.ty)
        if td_index is None:
            return None
        td = self.meta.typedefs[td_index]
        if not td.flags & 0x20 or not 0 <= offset < td.method_count:
            return None
        mi = td.method_start + offset
        method = self.meta.methods[mi]
        if method.is_static or method.param_count \
                or not 0 <= method.return_type < len(self.il.types):
            return None
        rty = self.il.types[method.return_type]
        # `IEnumerable<T>.GetEnumerator()` returns `IEnumerator<T>`: close
        # the declaring interface's VAR/MVAR from the generic instantiation
        # the call site named. Printing the open tuple would render
        # `IEnumerator_1<T>` with no T in scope; an unclosable return keeps
        # the honest `sub_` fallback instead.
        closed_key = getattr(self.il, '_closed_type_key', None)
        if closed_key is not None and closed_key(rty) is None:
            class_args = None
            gen_fn = getattr(self, '_generic_class_args', None)
            if gen_fn is not None:
                try:
                    class_args = gen_fn(iface.ty)
                except Exception:
                    class_args = None
            subst = getattr(self.il, '_subst_closed', None)
            rty = subst(rty, class_args, None) if class_args and subst else None
        if rty is None or not self.il._return_abi_is_known(rty) \
                or self.il.returns_sret(rty):
            return None
        return mi, receiver, rty

    def _iface_ty_match(self, a, b):
        """Exact-or-closed type equality for the typed-unknown R9 proof.

        A merged `default`-poisoned local (kind '?') may still carry the
        exact declared type; accept it only on proof, never on text.
        """
        try:
            if a is not None and b is not None and a == b:
                return True
            ck = getattr(self.il, '_closed_type_key', None)
            if ck is None:
                return False
            ka, kb = ck(a), ck(b)
            return ka is not None and ka == kb
        except Exception:
            return False

    def _interface_dispatch(self, target, exprs, *, tail=False):
        dispatch = (self._nullary_interface_dispatch(target, exprs) or
                    self._param_interface_dispatch(target, exprs, tail=tail))
        if not dispatch:
            return None
        mi, receiver, rt, *values = dispatch
        method = self.meta.methods[mi]
        if receiver._unk or any(e._unk for e in values):
            return None
        if tail:
            # The wrapper consumes three leading slots. A tail has no
            # subsequent use from which to disambiguate its return ABI.
            caller = self._current_method
            if (not 0 <= caller.return_type < len(self.il.types) or
                    not self._iface_ty_match(self.il.types[caller.return_type], rt) or
                    not self._iface_ty_match(receiver.ty, exprs[1].ty) or
                    method.slot != _int_lit(exprs[0].text) or method.declaring != self._td_of(exprs[1].ty) or
                    method.generic_container != -1 or len(values) > 3):
                return None
            for arg, param in zip(values, self.meta.method_params(method)):
                if not self._iface_ty_match(arg.ty, self.il.types[param.type]):
                    return None
        return dispatch

    def _param_interface_dispatch(self, target, arg_exprs, *, tail=False):
        """(mi, receiver, rty[, r9arg]) for a forwarded interface call.

        The A-family twin of `_nullary_interface_dispatch`: same slot /
        typeof / receiver triple in RCX/RDX/R8, plus the managed
        argument the helper forwards through R9 (proved live on entry
        by `_iface_dispatch_arity`, never by address). A zero-parameter
        target drops the R9 spray the same way arity trimming drops
        unread registers. Multi-parameter targets recover params 1..
        from the Win64 stack homes [rsp+0x20+8k] behind per-parameter
        GPR-class, width and spelling gates. Byref parameters,
        non-GPR R9 values and unclosable returns keep the honest
        `sub_` fallback. A different runtime keeps `sub_` too.
        """
        if target is None or len(arg_exprs) < 4:
            return None
        slot, iface, receiver = arg_exprs[:3]
        r9e = arg_exprs[3]
        if slot is None or iface is None or receiver is None or r9e is None:
            return None
        offset = _int_lit(slot.text)
        if offset is None or not 0 <= offset <= 0xffff \
                or iface.kind != 'klass' or not iface.text.startswith('typeof('):
            return None
        if self._iface_arity(target) != 1:
            return None
        td_index = self._td_of(iface.ty)
        if td_index is None:
            return None
        td = self.meta.typedefs[td_index]
        if not td.flags & 0x20 or not 0 <= offset < td.method_count:
            return None
        mi = td.method_start + offset
        method = self.meta.methods[mi]
        if method.is_static or not 0 <= method.return_type < len(self.il.types):
            return None
        # Zero-parameter targets never consult the parameter table
        # (the landed arity-0 path predates it); consistency between
        # the table and the declared arity binds only param >= 1.
        _ps = []
        if method.param_count >= 1:
            try:
                _ps = self.meta.method_params(method)
            except Exception:
                return None
            if len(_ps) != method.param_count:
                return None
        try:
            _pts = [self.il.types[p.type] if 0 <= p.type < len(self.il.types) else None
                    for p in _ps]
        except Exception:
            return None
        if any(t is None or ((t[1] >> 29) & 1) for t in _pts):
            return None
        # Word-sized GPR parameter types only: floats travel in XMM (a
        # stack home holds shadow garbage, not the argument) and structs
        # span homes. The arity-1 path below keeps its landed gates;
        # the class allowlist binds only the new multi-parameter shape.
        _GPR_TES = (0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x09,
                    0x0a, 0x0b, 0x0e, 0x0f, 0x12, 0x14, 0x1b, 0x1c, 0x1d)
        _STK_TES = {0x08: 4, 0x09: 4, 0x0a: 8, 0x0b: 8, 0x0e: 8, 0x0f: 8,
                    0x12: 8, 0x14: 8, 0x1b: 8, 0x1c: 8, 0x1d: 8}
        if method.param_count >= 1:
            try:
                r9t = (r9e.text or '').strip()
            except Exception:
                return None
            if not r9t or r9t in ('_', '?'):
                return None
            if getattr(r9e, 'kind', None) not in ('obj', 'int', 'ptr', 'arr', 'str', 'local'):
                # A merged `default`-poisoned local keeps the exact
                # declared type under kind '?': accept it only when the
                # type closes to the parameter's own type (mi 104027
                # `action1` vs `System.Action`), never on text alone.
                if getattr(r9e, 'kind', None) != '?' \
                        or not self._iface_ty_match(getattr(r9e, 'ty', None), _pts[0]):
                    return None
            if method.param_count >= 2:
                try:
                    _te0 = self.il._type_enum(_pts[0])
                except Exception:
                    return None
                if _te0 not in _GPR_TES:
                    return None
        _stack_args = []
        if method.param_count >= 2:
            try:
                _rsp = self.rsp_delta
            except Exception:
                return None
            # Tile proving records phi-source types in the ambient
            # hint tables; a speculative recovery must not leak
            # those into statements the twin never names -- snapshot
            # and restore around the loop, resolve or decline.
            _hint_mark = None
            try:
                _hint_mark = (dict(self._type_hints),
                              dict(getattr(self, '_aggregate_phi_types', None) or {}))
            except Exception:
                _hint_mark = None
            try:
                for _i in range(1, method.param_count):
                    try:
                        _te = self.il._type_enum(_pts[_i])
                    except Exception:
                        return None
                    _w = _STK_TES.get(_te)
                    if _w is None:
                        return None
                    try:
                        _sa = self._stack_piece(_rsp + 0x20 + 8 * (_i - 1 + int(tail)), _w, _pts[_i])
                    except Exception:
                        return None
                    if _sa is None:
                        return None
                    try:
                        _sat = (_sa.text or '').strip()
                    except Exception:
                        return None
                    if not _sat or _sat in ('_', '?'):
                        return None
                    _sak = getattr(_sa, 'kind', None)
                    if _sak not in ('obj', 'int', 'ptr', 'arr', 'str', 'local'):
                        # Stack tiles of bare constants carry kind 'bits':
                        # accept only a provable integer-literal spelling.
                        if not (_sak == 'bits' and _int_lit(_sat) is not None):
                            return None
                    _stack_args.append(_sa)
            finally:
                if _hint_mark is not None:
                    try:
                        self._type_hints.clear()
                        self._type_hints.update(_hint_mark[0])
                        _pht = getattr(self, '_aggregate_phi_types', None)
                        if _pht is not None:
                            _pht.clear()
                            _pht.update(_hint_mark[1])
                    except Exception:
                        pass
        rty = self.il.types[method.return_type]
        closed_key = getattr(self.il, '_closed_type_key', None)
        if closed_key is not None and closed_key(rty) is None:
            class_args = None
            gen_fn = getattr(self, '_generic_class_args', None)
            if gen_fn is not None:
                try:
                    class_args = gen_fn(iface.ty)
                except Exception:
                    class_args = None
            subst = getattr(self.il, '_subst_closed', None)
            rty = subst(rty, class_args, None) if class_args and subst else None
        if rty is None or not self.il._return_abi_is_known(rty) \
                or self.il.returns_sret(rty):
            return None
        # Single-field struct returns flow whole unless a consumer
        # provably wants the lane: struct-typed declarations fold
        # through F2-C1 and struct-typed call args through F2-C2,
        # while int/ulong/object consumers keep lane spellings.
        # Unreadable typedefs/chains stay declined; enums flow
        # cleanly (mi 104498 `ProcessRegularUpdates`).
        try:
            _rte = self.il._type_enum(rty)
        except Exception:
            _rte = None
        if _rte in (0x11, 0x15):
            try:
                _rtd = self._td_of(rty)
                _rtdo = self.meta.typedefs[_rtd] if _rtd is not None else None
                _rfm = self.il.instance_field_chain(_rtd) if _rtd is not None else None
            except Exception:
                _rtdo, _rfm = None, None
            if _rtdo is None or _rfm is None:
                return None
        if method.param_count == 0:
            return mi, receiver, rty
        if method.param_count == 1:
            return mi, receiver, rty, r9e
        return (mi, receiver, rty, r9e) + tuple(_stack_args)

    def _wb_operands(self, args, arg_exprs):
        """Render the slot and reference of a proven native pointer store."""
        dst = args[0][1:] if args[0].startswith('&') else args[0]
        src2 = args[1] if len(args) > 1 else '?'
        # A constant address is a dereference, never a variable.
        mnum = re.fullmatch(r'\(?((?:0[xX][0-9a-fA-F]+|\d+))\)?', dst or '')
        if mnum:
            return '((byte*)%s)[0]' % mnum.group(1), src2
        # storing a bare temp into a typed location types the temp -- the
        # write-barrier idiom is a SEPARATE emit path from _write_mem (a
        # reference-typed store almost always compiles through the barrier,
        # not a plain mov), so it needs its own copy of the same hint: the
        # address arg's Expr carries its pointee's type (the "address-of
        # expression carries its pointee's type" convention _bind
        # documents), which is usually far more useful than a shared/
        # unresolved generic return type on the value being stored
        # (GetComponent<T>() and friends -- fix 21f's other half).
        dst_e = arg_exprs[0] if arg_exprs else None
        if dst_e is not None and isinstance(dst_e.ty, tuple) \
                and not _is_unresolved_gp(dst_e.ty) and _BARE_TOKEN_RX.match(src2):
            self._type_hints.setdefault(src2, dst_e.ty)
        # A bare value-typed address targets the first field, without a header.
        if dst_e is not None and re.match(r'[A-Za-z_$][\w$]*$', dst) and self._recv_is_vt(dst_e):
            fe = self._field_expr(dst_e, 0, 8)
            if ('.' in fe.text or '->' in fe.text) \
                    and fe.kind in ('obj', 'arr', 'str'):
                dst = fe.text
        if _paren_spans_all(dst):
            dst = '*' + dst
        elif re.search(r'[+\-*/%]', dst) and not re.match(r'[\w$.]+$', dst):
            # an address composite (or a PARTIAL deref/paren like
            # `*(x) + i*8 + 0x20` or `(x << 4) + i`, whose `*`/parens cover
            # only the first term) must read as the WHOLE write:
            # `*(...) = v;`
            if not _deref_spans_all(dst):
                dst = '*(%s)' % dst
        # single-field whole store through a barrier (F2-S2 twin of the
        # plain fold): `X.f` displays as `X` under the same closed-type
        # proof. Barrier writes are pointer-sized, so the struct must be
        # 8 bytes; the field name (not a displacement) selects the single
        # field.
        try:
            _mx = re.fullmatch(r'([A-Za-z_]\w*)\.([A-Za-z_]\w*)', (dst or '').strip())
            if _mx is not None and len(arg_exprs) > 1:
                _ve = arg_exprs[1]
                _rty = _ve.ty if _ve is not None else None
                _hty = None
                for _mp in ('_var_types', '_type_hints', 'slot_types'):
                    try:
                        _mm = getattr(self, _mp, None)
                        _hty = _mm.get(_mx.group(1)) if _mm else None
                    except Exception:
                        _hty = None
                    if isinstance(_hty, tuple):
                        break
                if isinstance(_hty, tuple) and isinstance(_rty, tuple):
                    _xtd = self._td_of(_hty) if hasattr(self, '_td_of') else None
                    _xtdo = self.meta.typedefs[_xtd] \
                        if _xtd is not None and 0 <= _xtd < len(self.meta.typedefs) else None
                    if _xtdo is not None:
                        _ch = self.il.instance_field_chain(_xtd) \
                            if _xtd is not None else None
                        try:
                            _sz = self.il.value_type_size(_xtd)
                        except Exception:
                            _sz = None
                        if _sz == 8:
                            _got = self._single_field_store(
                                dst, _hty, _rty, 8, 8, 0,
                                _ch or {},
                                bool(getattr(_xtdo, 'is_enum', False)),
                                bool(getattr(_xtdo, 'is_valuetype', False)))
                            if _got is not None:
                                dst = _got
        except Exception:
            pass
        return dst, src2

    def _write_barrier(self, ins, args, values, asm, tail=False):
        if ins.near_branch_target in getattr(self, 'rt_gc_mark', ()):
            if tail or self.asm_comments and asm:
                self.emit(ins.ip, 'return;' if tail else '', asm)
            return
        if len(args) < 2 or len(values) < 2 or any(v is None or v._unk for v in values[:2]):
            raise IncompleteLift('missing write-barrier operands at %#x' % ins.ip)
        dst, src = self._wb_operands(args, values)
        self._kill_stale(dst)
        self.emit(ins.ip, '%s = %s;%s' % (dst, src, ' return;' if tail else ''), asm)
        off = getattr(values[0], '_stack_offset', None)
        if off is not None and hasattr(self.il, '_sf_field_size'):
            self._stack_store(off, 8, values[1])
            if off in self.stack_map:
                self.stack_values[self.stack_map[off]] = values[1]

    def _kill_byref_slots(self, mi, rty, arg_exprs):
        """Sample every argument before a byref write can invalidate another
        argument's stack slot. Only surviving reads need a pre-call snapshot.
        """
        if not hasattr(self.il, '_sf_field_size'):
            return
        method = self.meta.methods[mi]
        sret = self.il.returns_sret(rty)
        if not method.param_count or not sret and not self._argument_base_known(rty):
            return
        base = int(not method.is_static) + int(sret)
        writes, outputs, changed = [], [], {}
        for slot, p in enumerate(self.meta.method_params(method), base):
            pt = self.il.types[p.type] if 0 <= p.type < len(self.il.types) else None
            if not pt or not pt[1] & (1 << 29) and self.il._type_enum(pt) != 0x10:
                continue
            if slot >= 4:
                _, e = self._stack_argument(slot, False)
            else:
                e = arg_exprs[slot] if slot < len(arg_exprs) else None
            if not e or e._unk:
                continue
            off = e._stack_offset
            name = e.text[1:] if e.text.startswith('&') and _REFARG_RX.fullmatch(e.text[1:]) else None
            if name:
                changed[name] = None
                if off is None:
                    homes = [a for a, nm in self.stack_map.items() if nm == name]
                    if len(homes) == 1:
                        off = homes[0]
            if off is None:
                continue
            ty = self._class_type_subst(pt)
            pointee = (self.il.type_from_ptr(ty[0]) if self.il._type_enum(ty) == 0x10
                       else (ty[0], ty[1] & ~(1 << 29)))
            size = (self.il._sf_field_size(pointee, 0)
                    if pointee and self.il._type_enum(pointee) not in (0x13, 0x1e) else None)
            writes.append((off, size))
            if (name and size and size > 0 and parameter_modifier(pt) == 'out ' and
                    self.stack_map.get(off) == name and e._stack_offset == off and
                    (key := self.il._closed_type_key(pointee)) and
                    key == self.il._closed_type_key(self.slot_types.get(name))):
                outputs.append((off, size, Expr(name, pointee, self._ty_kind(pointee))))

        if writes:
            def touched(start, width):
                return any((not width or width < 0 or start + width > off) and
                           (not size or size < 0 or start < off + size) for off, size in writes)

            # A partial overlap invalidates the whole cached value, including
            # any surviving high bytes which still refer to the original.
            for k in list(self.regs):
                if k.startswith('!mem:'):
                    _, lo, n = k.split(':')
                    if touched(int(lo), int(n)):
                        del self.regs[k]
            aliases = getattr(self, 'addr_of', {})
            for start, nm in self.stack_map.items():
                v = self.stack_values.get(nm)
                if nm not in changed and v is None and nm not in aliases:
                    continue
                sl, ty = getattr(v, '_slice', None), getattr(v, 'ty', None)
                width = 8 if nm in aliases else sl[2] if sl else self.il._sf_field_size(ty, 0) if ty else None
                if nm in changed or touched(start, width):
                    self.stack_values.pop(nm, None)
                    aliases.pop(nm, None)
                    changed[nm] = None
        for name in changed:
            self._kill_stale(name)
        for off, size, value in outputs:
            self._stack_store(off, size, value)

    @staticmethod
    def _single_field_arg(arg_text, param_ty, param_byref, x_ty, chain, is_enum, is_valuetype=True):
        """Folded `X` for a single-field lane arg, else None (F2-C2).

        Pure decision: `X.f` becomes `X` when the parameter declares
        the same closed value type X resolves to, that type is a
        non-enum single-field valuetype struct, and f is the field.
        Everything else (byref, mismatched/unknown types, multi-field,
        enums, non-valuetype holders, non-`X.f` shapes) keeps today's
        spelling.
        """
        try:
            import re as _re
            m = _re.fullmatch(r'([A-Za-z_]\w*)\.([A-Za-z_]\w*)',
                               (arg_text or '').strip())
            if not m or param_byref:
                return None
            x, f = m.group(1), m.group(2)
            if not isinstance(x_ty, tuple) or x_ty != param_ty:
                return None
            if is_enum or not is_valuetype or not chain or len(chain) != 1:
                return None
            try:
                (_fo, (_fn, _fti)), = chain.items()
            except Exception:
                return None
            if _fn != f:
                return None
            return x
        except Exception:
            return None

    @staticmethod
    def _single_field_store(lv_text, lv_ty, rhs_ty, width, size, disp,
                            chain, is_enum, is_valuetype=True):
        """Folded `X` for a single-field whole store, else None (F2-S2).

        Pure decision: `X.f = Y` becomes `X = Y` when the holder and
        the RHS resolve to the same closed value type, that type is a
        non-enum single-field valuetype, f is its single field at the
        written displacement, and the access width covers the whole
        struct (size caller-proven, mirroring the C1 unanimity gate).
        Open holders decline via chain resolution at the call site
        (no chain, no fold). Everything else (partial stores,
        mismatched/unknown types, multi-field, enums, non-valuetypes,
        non-`X.f` shapes) keeps today's spelling.
        """
        try:
            import re as _re
            m = _re.fullmatch(r'([A-Za-z_]\w*)\.([A-Za-z_]\w*)',
                               (lv_text or '').strip())
            if not m:
                return None
            x, f = m.group(1), m.group(2)
            if not isinstance(lv_ty, tuple) or not isinstance(rhs_ty, tuple):
                return None
            if lv_ty != rhs_ty:
                return None
            if is_enum or not is_valuetype:
                return None
            if not chain or len(chain) != 1:
                return None
            try:
                (_fo, (_fn, _fti)), = chain.items()
            except Exception:
                return None
            if _fn != f:
                return None
            try:
                if disp + 0x10 != _fo:
                    return None
            except Exception:
                return None
            if size is None:
                return None
            try:
                if width != size:
                    return None
            except Exception:
                return None
            return x
        except Exception:
            return None

    @staticmethod
    def _bare_typeof_target(text):
        """Accept a whole typeof(T), never a method or member on the result."""
        if not isinstance(text, str) or not text.startswith('typeof'):
            return None
        group = text[6:].lstrip()
        if _paren_spans_all(group):
            return group[1:-1].strip() or None
        return None

    def _entry_live_call_args(self, target, gexprs, gtexts, xexprs):
        """Fix 132: positional argument texts for a plain `sub_` call,
        or None to keep the register spray.

        Position i carries RCX/RDX/R8/R9 when the callee reads that GPR
        on entry, XMM0-3 when it reads the XMM; the list ends at the last
        read position. A dead interior position (the callee provably
        never reads either register) renders `0`. Declines (None) when
        the callee has no proof, reads both registers of one position,
        or reads a register whose value the lifter does not hold.
        Never raises.
        """
        try:
            if target is None or self.il.addr_candidates.get(target) \
                    or target in self.bin.exports:
                return None
            sig = entry_live_args(self.il, target)
            if sig is None:
                return None
            n = max([i + 1 for i, k in enumerate(sig) if k] or [0])
            out = []
            for i in range(n):
                k = sig[i]
                if k == '':
                    out.append('0')
                elif k == 'g':
                    e = gexprs[i]
                    if e is None or e._unk or not gtexts[i] or gtexts[i] == '_':
                        return None
                    out.append(gtexts[i])
                elif k == 'x':
                    e = xexprs[i]
                    if e is None or e._unk or not e.text or not e.text.strip():
                        return None
                    # 132e: placeholder spellings (`GenericMethod#N`, a
                    # bare `?`) do not parse; keep the spray instead
                    if '#' in e.text or not _fp32_arg_ok(e.text):
                        return None
                    out.append(e.text)
                else:
                    return None
            return out
        except Exception:
            return None

    def _clobber_call(self):
        if getattr(self, '_methodref_stores', None):
            self._methodref_stores.clear()
        self.flags = None
        for r in VOLATILE:
            self.regs.pop(r, None)
        for i in range(6):
            self.regs.pop('XMM%d' % i, None)
        self._fresh_unknowns()

    def _virtual_method(self, entry, args, exprs):
        """A vtable identifies the implementation only for the actual receiver.
        A structure return buffer, if present, precedes that receiver.
        """
        receiver = int(bool(args) and args[0].startswith('&'))
        obj = entry.recv
        if not obj or obj._unk or receiver >= min(len(exprs), len(args)) or exprs[receiver] is not obj:
            return None
        slot = entry._vslot[1]
        narrow = getattr(self, '_cast_narrow', {}).get(obj)
        for ty in (obj.ty, narrow):
            td = self._td_of(ty)
            if td is None:
                continue
            mi = self.il.vtable_method(td, slot)
            if mi is None or not 0 <= mi < len(self.meta.methods):
                continue
            method = self.meta.methods[mi]
            if (method.is_static or not method.flags & 0x40 or method.declaring not in self.il.base_chain_tds(td)
                    or not 0 <= method.return_type < len(self.il.types)):
                return None
            rt = self.il.types[method.return_type]
            if method.declaring == td:
                self._call_class_args = self._generic_class_args(ty)
                if self._call_class_args:
                    rt = self._class_type_subst(rt)
            if rt is None or self.il.returns_sret(rt) != bool(receiver):
                self._call_class_args = None
                return None
            cast = ty != obj.ty
            if cast:
                if args[receiver] != obj.text or not obj.text.isidentifier():
                    return None
                args[receiver] = '(%s)%s' % (self.il.type_name(ty), obj.text)
                obj = exprs[receiver] = Expr(args[receiver], ty, 'obj')
            return mi, obj, rt, cast or bool(receiver)
        return None

    def _call(self, ins, asm):
        target = entry = None
        self.vt_recv_slot = self.vt_recv = None
        self.ind_slot = None
        self.ic_mi = None
        self._ifm_args = None
        self._ifm_rty = None
        self.delegate_mi = None
        self.delegate_recv = None
        self._call_class_args = self._call_method_args = None
        self._call_class_refs = {}
        if ins.op0_kind == OpKind.NEAR_BRANCH64:
            target = ins.near_branch_target
            name = self._call_name(target)
        elif ins.op0_kind == OpKind.REGISTER:
            e = self.reg(reg_name(ins.op0_register))
            _ifm = getattr(e, '_ifm', None) if e is not None else None
            if _ifm is not None and len(_ifm) == 5 and _ifm[4] == 'methodPtr':
                # fix 139: methodPtr loaded off a resolved interface entry
                name = _ifm[2]
                self.ic_mi = _ifm[0]
                self._ifm_args = _ifm[1]
                self._ifm_rty = _ifm[3]
            elif e is not None and e.kind == 'vtmethod' and e._vslot:
                entry = e
                name = 'VIRT_CALL'
            elif e is not None and e.kind == 'fptr':
                name = e.text
                # fix 66: an icall thunk cell resolved to a real MethodDef
                self.ic_mi = e._mi
            elif e is not None and e.kind == 'delegate_impl' \
                    and getattr(e, 'recv', None) is not None:
                self.delegate_recv = e.recv
                self.delegate_mi = self._delegate_invoke_method(e.recv.ty)
                self._call_class_args = self._generic_class_args(e.recv.ty)
                name = 'DELEGATE_CALL' if self.delegate_mi is not None \
                    else (e.text + '() /*indirect*/')
            else:
                name = (e.text + '() /*indirect*/') if e else 'indirect()'
                # batch 38b: constant-displacement vtable dispatch
                # through a klass chain the type tracker can't name --
                # the outer `+ 0xNNN` is 0x138 + 16*slot. Only when the
                # base under it is a klass-load chain (`)[0]` tail or a
                # folded getClass()): a bare pointer-field base
                # (`((byte*)bounds.m_Center + 0x338)[0]()`, a native
                # callback table) must not be treated as a vtable.
                if e is not None:
                    # lifter-side text is `*(base + 0xNNN)`; the
                    # `)[0]` tail only appears later in _unsafify
                    mvt2 = re.search(r'\+ (0x[0-9a-f]+)\)(?:\[0\])?$', e.text or '')
                    if mvt2 is not None:
                        c2 = int(mvt2.group(1), 16)
                        b2 = e.text[:mvt2.start()].rstrip()
                        if c2 >= 0x138 and (c2 - 0x138) % 16 == 0 \
                                and (b2.endswith('+ 0x0)')
                                    or b2.endswith('getClass()')):
                            self.ind_slot = (c2 - 0x138) // 16
        elif ins.op0_kind == OpKind.MEMORY:
            if ins.memory_index or ins.segment_prefix in (IReg.FS, IReg.GS) or _reg_size(ins.memory_base) == 4:
                raise IncompleteLift('unsupported indirect call address at %#x' % ins.ip)
            entry = self._vtable_entry(ins)
            if entry and entry.kind == 'vtmethod':
                name = 'VIRT_CALL'
            elif ins.memory_base == IReg.RIP:
                slot = ins.ip_rel_memory_address
                cell = self.il.decode_slot(slot) if hasattr(self.il, 'decode_slot') else None
                if cell and cell.get('icall') and cell.get('method') is not None:
                    self.ic_mi = cell['method']
                    name = cell['text']
                else:
                    q = self.bin.qword(slot)
                    name = self._call_name(q) if q and self.bin.is_exec_va(q) else ('sub_%x' % slot)
            else:
                base = self.reg(reg_name(ins.memory_base)) if ins.memory_base != IReg.NONE else None
                idxr = reg_name(ins.memory_index) if ins.memory_index != IReg.NONE else None
                disp = ins.memory_displacement
                _ifm = getattr(base, '_ifm', None) if base is not None else None
                if _ifm is not None and len(_ifm) == 4 and disp == 0 and idxr is None:
                    # fix 139: VirtualInvokeData.methodPtr of a resolved
                    # interface slot -- a managed interface call
                    name = _ifm[2]
                    self.ic_mi = _ifm[0]
                    self._ifm_args = _ifm[1]
                    self._ifm_rty = _ifm[3]
                elif base is not None:
                    name = '*(%s %s)()' % (_term_up(base.text), disp_add(disp)) if base.kind != 'klass' else '?'
                else:
                    name = 'call_ptr_%x' % ins.ip
        else:
            name = 'call_%x' % ins.ip

        if target is not None and (target == getattr(self, 'rethrow_va', None) or
                                   self.rt_names.get(target) == 'il2cpp_codegen_rethrow_exception'):
            self.emit(ins.ip, 'throw;', asm)
            self._clobber_call()
            return
        if target is not None and (target == getattr(self, 'raise_va', None) or
                                   getattr(self, '_raise_targets', {}).get(target)):
            e = self.regs.get('RCX')
            self.emit(ins.ip, 'throw %s;' % (e.text if e else '?'), asm)
            self._clobber_call()
            return
        if target is not None:
            # the pad shapes above are this method's own evidence, and a
            # method with no EH pad has none -- fall back to the helpers
            # proven across the whole binary, each in its dominant role,
            # so a pad-less caller stops printing a bare helper call for
            # a throw -- fix 91
            role = (getattr(self, 'eh_helper_set', None) or {}).get(target)
            if role == 'raise_va':
                e = self.regs.get('RCX')
                self.emit(ins.ip, 'throw %s;' % (e.text if e else '?'), asm)
                self._clobber_call()
                return
            if role:
                self.emit(ins.ip, 'throw;', asm)
                self._clobber_call()
                return

        if target is not None:
            # fix 93: the two evidence-named noreturn raisers raise one
            # specific new exception each -- render the throw, not a named
            # call with a fabricated object result.
            raise_exc = self._named_raise_throw(target, name)
            if raise_exc is not None:
                self.emit(ins.ip, 'throw new %s();' % raise_exc, asm)
                self._clobber_call()
                return

        if target and name == 'sub_%x' % target and self._clear_struct(ins, target, asm):
            return

        if (target is not None and name == 'il2cpp_runtime_class_init' and
                target not in getattr(self, 'rt_class_result', ()) and not is_class_initializer(self, target)):
            name = 'sub_%x' % target
        if (target is not None and name == 'System.Runtime.CompilerServices.RuntimeHelpers.InitializeArray'
                and self._inline_array_data(target)):
            self._clobber_call()
            return

        if target is not None and name == 'il2cpp_codegen_initialize_runtime_metadata':
            arg = self.regs.get('RCX')
            slot = getattr(arg, '_usage_slot', None)
            usage = self.il.decode_slot(slot) if slot is not None and arg.kind == 'usage' else None
            value = getattr(self, 'rt_init_value', None)
            returns_value = value is not None and (target == value or self._thunk_final(target) == value)
            if usage and usage.get('raw'):
                self._clobber_call()
                if returns_value:
                    self.regs['RAX'] = self._usage_value(usage)
                if self.asm_comments and asm:
                    self.emit(ins.ip, '', asm)
                return
            if not returns_value:
                self.emit(ins.ip, '%s(%s);' % (name, arg.text if arg and not arg._unk else '_'), asm)
                self._clobber_call()
                return

        if target is not None and name == 'il2cpp_runtime_class_init':
            klass = self.regs.get('RCX')
            self._clobber_call()
            if target in getattr(self, 'rt_class_result', ()):
                # This distinct Class::Init helper explicitly returns its input.
                if klass is not None:
                    self.regs['RAX'] = klass
                if self.asm_comments and asm:
                    self.emit(ins.ip, '', asm)
            else:
                self._kill_stale()
                stmt = self._class_init_call(klass) + ';'
                block = getattr(self.out, 'block', None)
                if (block is not None and not self.dry and klass and klass.ty and
                        stmt.startswith('System.Runtime.CompilerServices.RuntimeHelpers.RunClassConstructor(')):
                    key = self.il._closed_type_key(klass.ty)
                    calls = self._init_effects.setdefault(block.bid, {})
                    if calls.setdefault(stmt, key) != key:
                        calls[stmt] = None
                self.emit(ins.ip, stmt, asm)
            return

        factory = self._exception_call(target)
        if factory:
            self._clobber_call()
            self._kill_stale()
            result = Expr(*factory, 'obj')
            result.text = self._materialize(result, limit=0)
            self.regs['RAX'] = result
            return
        # The verified sqrt/domain wrapper takes and returns a double in XMM0.
        if self._is_sqrt_target(target):
            value = self.reg('XMM0')
            self._hint_tok(value, _R8_TY)
            text = value.text if value is not None and not value._unk else '?'
            result = self._mk('Math.Sqrt(%s)' % text, _R8_TY, 'float')
            result._no_bind = True
            self._clobber_call()
            self.regs['XMM0'] = result
            if self.asm_comments and asm:
                self.emit(ins.ip, '', asm)
            return

        # Unregistered pure-FP32-unary leaf (ground truth 0x1804cdb00,
        # proved per callee, never by address): the callee reads exactly
        # XMM0 and no GPR/stack argument with no caller-visible effects,
        # and the next instruction consumes a scalar float from XMM0 (see
        # above). Render that shape -- one float argument, a float XMM0
        # result -- instead of the stale-GPR spray with a fabricated
        # `object` RAX result that drops the value (`0f * 20.0f`). The
        # name stays `sub_X`; the managed identity is never inferred.
        if target is not None and name.startswith('sub_') and self._SUB_NAME_RX.fullmatch(name) is not None \
                and self._is_fp32_unary_leaf(target):
            value = self.reg('XMM0')
            width = None
            if value is not None and not value._unk and value.text \
                    and value.text.strip() \
                    and value.text.strip() not in ('?', '_') \
                    and _fp32_arg_ok(value.text):
                width = self._fp32_scalar_next(ins)
            if width is not None:
                rty = _R4_TY if width == 'f' else _R8_TY
                self._hint_tok(value, rty)
                call = '%s(%s)' % (name, value.text)
                self._clobber_call()
                result = Expr(call, rty, 'float')
                self.regs['XMM0'] = result
                self._bind(result)
                if self.asm_comments and asm:
                    self.emit(ins.ip, '', asm)
                return

        # build arg list
        args = []
        arg_exprs = []
        for r in ARG_REGS:
            e = self.regs.get(r)
            arg_exprs.append(e)
            if not e or e._unk:
                # Preserve interior ABI positions without printing a clobber's
                # synthetic name as if it were a declared C# variable.
                args.append('_')
                continue
            if e._ifm is not None or e._vslot is not None or e._usg_idx is not None:
                # fix 139: interface-entry plumbing (the resolve result,
                # its methodPtr / MethodInfo) rides argument registers
                # the arity trim drops; never spill it to a temp
                args.append(e.text)
                continue
            args.append(self._materialize(e, 110))
        gpr_texts = list(args)
        gpr_exprs = list(arg_exprs)
        xmm_exprs = [self.regs.get(x) for x in ARG_XMM]
        self._xmm_pending = []
        for k, e in enumerate(xmm_exprs):
            if e is not None and not e._unk:
                args.append(e.text)
                self._xmm_pending.append((k, e))
        while args and args[-1] == '_':
            args.pop()
        # an expression that rendered to nothing (killed text, empty slot read)
        # must still occupy its argument position -- `f(a, , b)` is not C#;
        # `_` is the placeholder the absent-register path above already uses.
        args = [a if a and a.strip() else '_' for a in args]

        # The native body itself can settle a shared identity leaf even
        # when thousands of MethodSpecs own its address. Bind the copied
        # RCX value where the call executes; no method name is invented.
        if target is not None and '/*shared body,' in name:
            cands = self.il.addr_candidates.get(target)
            identity = self._shared_reference_test(target, cands, arg_exprs, xmm_exprs)
            if identity is None:
                identity = self._shared_identity_value(target, cands, arg_exprs, self._xmm_pending)
            if identity is None:
                result = shared_struct_read(self, target, cands, arg_exprs, xmm_exprs)
                if result:
                    identity = Expr(*result, 'int')
            if identity is not None:
                if identity.kind != 'byref':
                    if identity._defpos is None:
                        blk = getattr(self.out, 'block', None)
                        identity._defpos = (
                            blk, len(blk.stmts) if blk is not None else len(self.out))
                    self._bind(identity)
                self._clobber_call()
                self.regs['RAX'] = identity
                if self.asm_comments and asm:
                    self.emit(ins.ip, '', asm)
                return

        # Inspect the freshly stored awaiter before unknown calls invalidate
        # stack slots passed by address. Only consume this proof if normal
        # call resolution still has no MethodDef.
        awaiter = (awaiter_completion(self, ins, gpr_exprs, xmm_exprs) if target and
                   '/*shared body,' in name else None)
        yielded = (yield_producer(self, ins, gpr_exprs, xmm_exprs) if target and not awaiter and
                   '/*shared body,' in name else None)

        # These two System.String names share one native string-equality
        # body. Emit its string == behavior without assigning a MethodDef.
        if (target is not None and '/*shared body,' in name
                and self._shared_string_equality(
                    self.il.addr_candidates.get(target), arg_exprs,
                    self._xmm_pending)):
            left, right = [('null' if a == '0' else a) for a in args[:2]]
            bool_ty = self.il.types[
                self.meta.methods[self.il.addr_candidates[target][0][1]].return_type]
            result = Expr('(%s == %s)' % (left, right), bool_ty, 'int')
            self._bind(result)
            self._clobber_call()
            self.regs['RAX'] = result
            if ins.ip in getattr(self,'_decision_calls',()):self._decision_results[ins.ip]=result
            if self.asm_comments and asm:
                self.emit(ins.ip, '', asm)
            return

        if target and target == getattr(self, 'rt_value_box', None):
            boxed = self._boxed_value(arg_exprs)
            if boxed:
                self._clobber_call()
                boxed.text = self._materialize(boxed, 0)
                self.regs['RAX'] = boxed
                if self.asm_comments and asm:
                    self.emit(ins.ip, '', asm)
                return

        icall_helper = getattr(self.il, 'rt_icall_resolve', None)
        if target is not None and icall_helper is not None and target == icall_helper:
            # il2cpp_codegen_resolve_icall(sig): the result is the native
            # function pointer; render the managed method it names so the
            # cached-cell store and the indirect call through it read right
            ann = None
            a0 = args[0] if args else ''
            s = None
            m = re.match(r'&data_([0-9a-f]+)', a0)
            if m:
                s = self.bin.cstr(int(m.group(1), 16), 512)
            else:
                m = re.match(r'&"([^"]*)"', a0)
                if m:
                    s = m.group(1)
            ann_mi = None
            if s and self.il._icall_sig_params(s) is not None:
                r = self.il._icall_annotation(s)
                if isinstance(r, dict):
                    ann = r.get('text')
                    ann_mi = r.get('method')
            if ann:
                ex = Expr(ann, None, 'fptr')
                # fix 66: the eager-resolve twin of the cached-cell read --
                # same identity, so the call through it trims the same way
                ex._mi = ann_mi
                self._clobber_call()
                self.regs['RAX'] = ex
                if self.asm_comments and asm:
                    self.emit(ins.ip, '', asm)
                return

        info = self.il.addr_to_method.get(target) if target else None
        recv = arg_exprs[0] if arg_exprs else None
        cands = self.il.addr_candidates.get(target) if target else None
        context = self._methodref_slot(target, arg_exprs)
        if context is not None:
            info = ('generic', context)
            name = self.il.generic_method_name(info[1])
        elif cands and len(cands) > 1:
            # A value in an unrelated register cannot select a MethodSpec.
            info = (self._shared_sret_receiver_target(cands, arg_exprs) or
                    self._shared_parameterless_ctor_target(cands, recv) or
                    self._shared_base_ctor_target(cands, arg_exprs) or
                    self._shared_receiver_method(cands, recv) or
                    self._shared_object_receiver_target(cands, recv) or
                    self._shared_value_receiver_target(cands, recv) or
                    self._shared_static_arg_target(cands, arg_exprs) or
                    self._shared_static_signature_target(cands, arg_exprs) or
                    self._shared_same_render_target(cands))
            if info is not None:
                name = self._info_name(info)
        void_action = None
        copied_getter = (copied_struct_getter(self,ins,gpr_exprs)
                         if target and cands and len(cands)>1 else None)
        copied_getter=getattr(self,'_checked_element_getters',{}).pop(ins.ip,None) or copied_getter
        joined=getattr(self,'_joined_getters',{}).get(ins.ip)
        if joined is not None and len(gpr_exprs)>1:
            r=gpr_exprs[1]
            if r and r.kind=='ptr' and re.fullmatch(r'&s_[0-9a-fA-F]+',r.text):
                copied_getter=(joined,r.text[1:]+'.'+self._accessor_prop(joined)[1])
        if copied_getter and info is not None and info != ('method',copied_getter[0]):
            copied_getter = None
        indexed_setter = None
        lookup = getattr(self,'_component_lookups',{}).get(ins.ip)
        ordinary = ins.ip in getattr(self,'_ordinary_lookups',())
        load = getattr(self,'_lookup_field_origins',{}).get(ins.ip)
        if load is not None and getattr(self,'_lookup_field_values',{}).get(load) is not recv:lookup=None
        previous=getattr(self,'_previous_lookup',{}).get(ins.ip)
        if previous is not None and getattr(self,'_material_values',{}).get(previous) is not recv:lookup=None
        if ordinary and (not recv or recv.kind!='obj'):lookup=None
        if lookup and (info != ('generic',lookup[0]) or not recv or not recv.ty or recv._unk or
                       self.il._closed_type_key(recv.ty) != (0x12,recv.ty[0],0) or lookup[1] not in self.il.base_chain_tds(recv.ty[0]) or
                       getattr(gpr_exprs[1],'_usg_idx',None) != lookup[0]):
            lookup = None
        if info is None and target and '/*shared body,' in name:
            indexed = None if copied_getter else indexed_particle(self,ins,gpr_exprs)
            if indexed:
                info = ('method',indexed[1])
                if indexed[0]:
                    indexed_setter = indexed[2]
                else:
                    copied_getter = indexed[1:]
            else:
                info = ('method',copied_getter[0]) if copied_getter else yield_result(self, ins, gpr_exprs, xmm_exprs)
            if info is None:
                void_action = info = shared_void_action(self, ins, gpr_exprs, xmm_exprs)
            if info is not None:
                name = self._info_name(info)
        # A fresh delegate plus its metadata method pointer proves the ctor,
        # even when the native body is shared with Invoke specializations.
        delegate_target = None
        if recv is not None and len(arg_exprs) > 1:
            ptr_index = next((i for i, value in enumerate(arg_exprs[1:], 1)
                              if value is not None and value.kind == 'methodinfo'), None)
            ptr = arg_exprs[ptr_index] if ptr_index is not None else None
            invoke = self._delegate_invoke_method(recv.ty) if ptr is not None else None
            if invoke is not None and ptr is not None and ptr.kind == 'methodinfo' \
                    and getattr(ptr, '_mi', None) is not None:
                td = self._td_of(recv.ty)
                ctors = [ci for ci in self.meta.type_methods(self.meta.typedefs[td])
                         if self.meta.methods[ci].name == '.ctor'
                         and self.meta.methods[ci].param_count == 2]
                if len(set(ctors)) == 1:
                    info = ('method', ctors[0])
                    name = self.il.method_simple_name(ctors[0])
                    target_method = self.meta.methods[ptr._mi]
                    target_owner = self.meta.typedefs[target_method.declaring]
                    receiver = arg_exprs[ptr_index - 1] if ptr_index > 1 else None
                    if target_method.is_static:
                        owner = ((target_owner.namespace + '.') if target_owner.namespace else '') + target_owner.name
                    else:
                        owner = _recv_fold(receiver.text) if receiver is not None else None
                    if owner is not None:
                        delegate_target = owner + '.' + target_method.name
        rty = None
        mi = None
        shared_rty = False
        array_call = None
        if info and info[0] in ('method', 'generic'):
            mi = info[1] if info[0] == 'method' else self.il.method_specs[info[1]][0]
            if mi is not None and 0 <= mi < len(self.meta.methods):
                rt_idx = self.meta.methods[mi].return_type
                rty = self.il.types[rt_idx] if 0 <= rt_idx < len(self.il.types) else None
                if info[0] == 'generic':
                    closed_return = self.il.candidate_return_type(info)
                    if closed_return is not None:
                        rty = closed_return
                    elif rty and self.il._type_enum(rty) == 0x1d:
                        array_call = ref_array_call(self, ins, info, gpr_exprs, xmm_exprs)
                        if array_call:
                            rty = array_call[0]
                    _, ci, gi = self.il.method_specs[info[1]]
                    self._call_class_args = self.il._method_spec_type_args(ci)
                    self._call_method_args = self.il._method_spec_type_args(gi)
                    if self._call_class_args:
                        from il2cpp.class_byref import byref_context
                        self._call_class_refs=byref_context(self,ins,info,gpr_exprs)
        if info and info[0] == 'generic':
            home = self._proved_struct_home(info, args, rty)
            if home is not None:
                self.slot_types.setdefault(home[0], home[1])
                self._type_hints.setdefault(home[0], home[1])
        # The callee identity can remain honestly ambiguous while every
        # registered owner still declares the exact same closed return type.
        # Use only that all-candidates consensus: it fixes the result register,
        # sret handling, and local declaration without inventing a method name.
        if mi is None and cands and len(cands) > 1:
            consensus = getattr(self.il, 'shared_return_type', None)
            if consensus is not None:  # lightweight test doubles may omit it
                agreed = consensus(target)
                # A managed struct call can be rendered confidently only
                # when its hidden return buffer is an observed address.
                # Otherwise the buffer would leak into the source argument
                # list and RAX is merely its echoed native pointer.
                if agreed is not None and (not self.il.returns_sret(agreed)
                                           or (args and args[0].startswith('&'))):
                    rty = agreed
                    shared_rty = True
        interface_call = self._interface_dispatch(target, arg_exprs) if mi is None else None
        iface_identity = interface_call is not None
        if interface_call:
            mi, recv, rty, *forwarded = interface_call
            name = self.il.method_simple_name(mi)
            arg_exprs = [recv, *forwarded]
            args = [value.text for value in arg_exprs]
        # Resolve a vtable slot to its metadata method up front, so arg trimming,
        # instance-style rendering and property-accessor folding below apply to
        # virtual calls exactly as they do to direct ones.
        vt_slot = None
        _vt_fb = False
        if name == 'VIRT_CALL' and entry:
            vt_slot = self.vt_recv_slot = entry._vslot[1]
            self.vt_recv = entry.recv
            resolved = self._virtual_method(entry, args, arg_exprs)
            if resolved:
                mi, recv, rty, _vt_fb = resolved
                m2 = self.meta.methods[mi]
                name = self._info_name(('method', mi))
                hidden = 1 + m2.param_count + int(self.il.returns_sret(rty))
                if (hidden >= 4 and not self.dry and getattr(self, '_methodref_stores', None)
                        and not self._dynamic_rsp):
                    for index, witness, slot, stmt in self._stack_methodrefs(ins.mnemonic == Mnemonic.JMP):
                        if index == hidden and witness == entry._vslot:
                            self._hide_methodref(slot, stmt)
        # An icall thunk cell (fix 66) names its method as firmly as a
        # vtable slot does: seat it the same way, so everything below --
        # the arity trim, `_hint_arg_types`, `_positional_args`, the
        # byref/`ref` render, the sret and property folds -- applies.
        # Without this `mi` stays None and the site prints its already
        # resolved name as `Foo.Bar() /*indirect*/(...)` followed by every
        # stale GPR/XMM slot the register file happened to be holding.
        if mi is None and self.ic_mi is not None \
                and 0 <= self.ic_mi < len(self.meta.methods):
            mi = self.ic_mi
            m2 = self.meta.methods[mi]
            t2 = self.meta.typedefs[m2.declaring] \
                if 0 <= m2.declaring < len(self.meta.typedefs) else None
            if t2 is None:
                mi = None
            else:
                name = self._info_name(('method', mi))
                rt_idx = m2.return_type
                rty = self.il.types[rt_idx] \
                    if 0 <= rt_idx < len(self.il.types) else None
                if self._ifm_rty is not None:
                    # fix 139: `IEnumerable<T>.GetEnumerator` returns the
                    # IEnumerator<T> closed from typeof(I) at resolve time
                    if self._ifm_args:
                        self._call_class_args = self._ifm_args
                    rty = self._ifm_rty
                    # the enumerator result flows through a stack home
                    # and a phi copy: materialize it once at the call
                    iface_identity = True
        # Delegate invoke_impl is called with method_code in the managed
        # receiver slot, then the real arguments and trailing runtime
        # plumbing.  The delegate TypeDef's Invoke declaration supplies the
        # exact signature: replace method_code with the delegate receiver and
        # let the ordinary resolved-call path trim and render it.  A hidden
        # sret buffer stays in args[0] and shifts the replacement to args[1].
        if mi is None and self.delegate_mi is not None \
                and 0 <= self.delegate_mi < len(self.meta.methods):
            mi = self.delegate_mi
            m2 = self.meta.methods[mi]
            rt_idx = m2.return_type
            rty = self.il.types[rt_idx] \
                if 0 <= rt_idx < len(self.il.types) else None
            rty = self._class_type_subst(rty)
            dri = 1 if self.il.returns_sret(rty) else 0
            drecv = self.delegate_recv
            if drecv is not None and dri < len(args):
                args[dri] = drecv.text
                if dri < len(arg_exprs):
                    arg_exprs[dri] = drecv
                recv = drecv
                name = 'Invoke'
        self._clobber_call()
        self._kill_stale()

        # --- fix 139: il2cpp_interface_get_method(obj, typeof(I), S)
        # resolves I's slot S on obj; its VirtualInvokeData feeds a
        # `call [rax]` (see the MEMORY branch above). RAX carries the
        # identity unbound; an unconsumed result keeps the call text.
        if target is not None and name == 'il2cpp_interface_get_method':
            _ifm = self._iface_resolve_target(arg_exprs)
            if _ifm is not None:
                _res = Expr('%s(%s)' % (name, ', '.join(args[:3])), None, 'ptr')
                _res._ifm = _ifm
                _res._no_bind = True
                self.regs['RAX'] = _res
                if self.asm_comments and asm:
                    self.emit(ins.ip, '', asm)
                return

        if target in getattr(self, 'rt_isinst', ()):
            cast = self._isinst_value(arg_exprs)
            if cast:
                self.regs['RAX'] = self._mk(cast, arg_exprs[1].ty, 'obj')
                if self.asm_comments and asm:
                    self.emit(ins.ip, '', asm)
                return

        # --- Interlocked.CompareExchange(ref loc, value, comparand)
        if target is not None and target in getattr(self, 'rt_interlocked', ()) \
                and len(arg_exprs) >= 3:
            _loc, _val, _cmp = arg_exprs[0], arg_exprs[1], arg_exprs[2]
            if _loc is not None and _val is not None and _cmp is not None \
                    and isinstance(_loc.text, str) and _loc.text.startswith('&'):
                _e = self._mk(
                    'System.Threading.Interlocked.CompareExchange(ref %s, %s, %s)'
                    % (_loc.text[1:], _val.text, _cmp.text),
                    _val.ty if isinstance(_val.ty, tuple) else None, 'obj')
                self._bind(_e)
                self.regs['RAX'] = _e
                retry=getattr(self,'_cas_retry_sites',{}).get(ins.ip)
                if retry:
                    jump,cmp,field,ty,owner,reg=retry
                    expected=dict.get(self.regs,reg)
                    if (_loc.text in ('&'+self.il.typedef_full(owner)+'.'+field,'&typeof('+self.il.typedef_full(owner)+').'+field) and
                            expected is _cmp and not expected._unk and
                            self.il._closed_type_key(_val.ty)==self.il._closed_type_key(ty)):
                        self._cas_retry_values[jump]=_e,expected,cmp
                if self.asm_comments and asm:
                    self.emit(ins.ip, '', asm)
                return

        if (target is not None and self.rt_names.get(target) == 'il2cpp_object_new'
                and recv and recv.kind == 'klass' and recv.ty and not recv._unk
                and self.il._type_enum(recv.ty) in (0x12, 0x15, 0x1c) and not recv.ty[1] & (1 << 29)):
            tn = self.il.type_name(recv.ty)
            owner = self.il.td_of_ty(recv.ty)
            if (owner is not None and recv.text == 'typeof(%s)' % tn
                    and not self.meta.typedefs[owner].is_valuetype and not self.meta.typedefs[owner].flags & 0xa0):
                allocation = Expr('new %s()' % tn, recv.ty, 'obj')
                allocation._alloc = allocation.text
                block = getattr(self.out, 'block', None)
                allocation._defpos = (block, len(self._stmt_sink(block)))
                allocation.text = self._materialize(allocation, limit=0)
                self.regs['RAX'] = allocation
                if self.asm_comments and asm:
                    self.emit(ins.ip, '', asm)
                return

        creation = self._array_creation(target, arg_exprs)
        if creation is not None:
            self.regs['RAX'] = self._array_allocation(creation, recv.ty, ins.ip, asm)
            return

        if target is not None and target in self.rt_wbarrier:
            self._write_barrier(ins, args, arg_exprs, asm)
            return
        # --- ambiguous shared body (the `sub_x/*shared body, N
        # candidates*/` honest-fallback case): `mi` is unknown, but every
        # candidate names a call into the SAME compiled machine code, so
        # they all consume the SAME argument registers regardless of which
        # metadata identity is the true one -- trimming to the largest
        # declared arity among them is sound (not a guess at WHICH
        # candidate), and stops a call that actually reads 2-3 registers
        # from dragging along whatever stale GPR/XMM values a `_bind`
        # elsewhere in the method happened to leave behind as bogus extra
        # "arguments" (unrelated read-before-def temps in the render).
        if mi is None and cands and len(cands) > 1:
            # Consensus applies to every candidate, including a root
            # VAR/MVAR inflated to a concrete struct.  Use it for the
            # hidden-buffer slot when available; the raw MethodDef
            # signature cannot classify that ABI.
            want0 = self._shared_arity_cap(cands, rty if shared_rty else None)
            classes = self._shared_slot_classes(cands, rty if shared_rty else None)
            if classes is not None and 'x' in classes \
                    and len(classes) == want0 and len(classes) <= len(ARG_REGS):
                args = self._shared_positional_args(args, classes)
            elif want0 is not None and len(args) > want0:
                args = args[:want0]
            shapes = set()
            for c in cands:
                m3 = None
                if c[0] == 'method':
                    m3 = self.meta.methods[c[1]]
                elif c[0] == 'generic':
                    md3 = self.il.method_specs[c[1]][0]
                    if 0 <= md3 < len(self.meta.methods):
                        m3 = self.meta.methods[md3]
                if m3 is not None:
                    rt3 = self.il.types[m3.return_type] \
                        if 0 <= m3.return_type < len(self.il.types) else None
                    shapes.add((m3.is_static, m3.param_count,
                                bool(rt3 is not None and self.il.returns_sret(rt3))))
            if len(shapes) > 1 and hasattr(self.il, '_sf_field_size'):
                ae0 = arg_exprs[0] if arg_exprs else None
                off = getattr(ae0, '_stack_offset', None)
                if off is not None:
                    for key in [k for k in self.regs if k.startswith('!mem:')]:
                        _, lo, n = key.split(':'); lo, n = int(lo), int(n)
                        if lo <= off < lo + n:
                            del self.regs[key]
                    for addr, slot in self.stack_map.items():
                        if addr == off:
                            self.stack_values.pop(slot, None)
                            break

        # --- struct-return: Foo(&s_N, ...) with valuetype return -> s_N = Foo(...)
        # When the callee is an instance property getter, the sret buffer is
        # arg0 and the RECEIVER is arg1: fold `buf = recv.get_Prop()` to
        # `buf = recv.Prop` (Transform.get_position -> transform.position).
        if args and args[0].startswith('&') and self.il.returns_sret(rty):
            buf = args[0][1:]
            stack_address = getattr(arg_exprs[0], '_stack_offset', None) if arg_exprs else None
            if stack_address is not None and hasattr(self.il, '_sf_field_size'):
                prev = getattr(self, '_sret_home_buf', {}).get(stack_address)
                fresh = ins.ip in getattr(self, '_snapshot_srets', ())
                if not fresh and prev is not None and prev[1] == rty:
                    buf = prev[0]
                else:
                    buf = self.new_var()
                    self._var_types[buf] = rty
                    hb = getattr(self, '_sret_home_buf', None)
                    if hb is not None and not fresh:
                        hb[stack_address] = (buf, rty)
            rest = args[1:]
            short2 = None
            if mi is not None and 0 <= mi < len(self.meta.methods):
                m2 = self.meta.methods[mi]
                tail = ins.mnemonic == Mnemonic.JMP
                rest = self._positional_args(args, m2, rty, arg_exprs, tail=tail,
                                             direct_target=target if ins.is_call_near else None)[1:]
                if not tail:
                    self._kill_byref_slots(mi, rty, arg_exprs)
                mbase2 = m2.name.rpartition('.')[2] if '.' in m2.name else m2.name
                if not m2.is_static and rest and rest[0] not in ('?', ''):
                    rt2 = rest[0][1:] if rest[0].startswith('&') else rest[0]
                    # fix 140: a parameter / named-local receiver (`node`)
                    # and the receiver cast `(T)x` fold too -- arg1 of an
                    # sret instance call is the receiver by the ABI
                    if rt2 == 'this' or '.' in rt2 or _BARE_TOKEN_RX.match(rt2) \
                            or re.match(r'^s_[0-9a-fA-F]+$', rt2) \
                            or (re.match(r'^[A-Za-z_]\w*$', rt2)
                                and rt2 not in ('null', 'true', 'false', 'default')) \
                            or re.match(r'^\([\w.<>\[\], ]+\)[\w.]+$', rt2) \
                            or re.match(r'^[A-Za-z_][\w.]*(?:\[[^\[\]]*\])+$', rt2):
                        if mbase2 == 'get_Item' and len(rest) == 2:
                            short2 = '%s[%s]' % (rt2, rest[1])
                        elif mbase2.startswith('get_') and len(rest) == 1:
                            short2 = '%s.%s' % (rt2, mbase2[4:].replace('|', '_').replace('@', '_'))
                        elif not mbase2.startswith(('set_', 'get_')) \
                                and mbase2 != '.ctor':
                            short2 = '%s.%s(%s)' % (_recv_fold(rt2), mbase2, ', '.join(rest[1:]))
                # fix 137: static getters, indexer rows and parameter /
                # local receivers (`hits[0]`, `Random.onUnitSphere`)
                if (short2 is None or short2.endswith(')')) and '.' not in m2.name:
                    _sg2 = None
                    if m2.is_static:
                        _own2 = self._static_owner(name, mi)
                        _sg2 = self._accessor_sugar(mi, _own2, list(rest)) if _own2 else None
                    elif rest and rest[0] not in ('?', ''):
                        _r2 = rest[0][1:] if rest[0].startswith('&') \
                            and _REFARG_RX.match(rest[0][1:]) else rest[0]
                        _sg2 = self._accessor_sugar(mi, _r2, list(rest[1:]))
                    if _sg2 is not None and _sg2[0] == 'expr':
                        short2 = _sg2[1]
                if short2 is None and m2.name == 'op_Multiply':
                    short2 = copied_product(self, ins, m2, rest, arg_exprs)
            converted = getattr(self,'_converted_setter',None)
            if (converted and converted[0].conversion == ins.ip and rty == converted[0].curve_type and
                    stack_address == converted[0].homes[1] and mi is not None and m2.name == 'op_Implicit' and rest == [converted[0].value]):
                # This is a user-defined conversion with observable effects.
                # Materialize it at the call, using legal C# cast syntax.
                short2 = acc_get('(%s)%s' % (self.il.type_name(rty),rest[0]))
            elif converted and converted[0].conversion == ins.ip:
                self._converted_setter = None
            self._kill_stale(buf)
            if copied_getter is not None:
                short2 = acc_get(copied_getter[1]) + ' /* shared getter */'
            if (short2 and mi is not None and (ins.ip in getattr(self, '_snapshot_srets', ()) or
                    getattr(self, '_module_reads', {}).get(ins.ip) == mi) and
                    m2.name.startswith('get_') and not short2.startswith('__accget(')):
                short2 = acc_get(short2)
            if short2 is not None:
                self.emit(ins.ip, '%s = %s;' % (buf, short2), asm)
            else:
                self.emit(ins.ip, '%s = %s(%s);' % (buf, name, ', '.join(rest)), asm)
            self.slot_types[buf] = rty
            if stack_address is not None and hasattr(self.il, '_sf_field_size'):
                # unknown layout sizes record no facts (an open generic
                # definition has no row): storing a None width crashes the
                # span math below, and piece reads off it would be guesses.
                _sz = self.il._sf_field_size(rty, 0)
                if _sz is not None:
                    self._stack_store(stack_address, _sz, Expr(buf, rty, 'obj'))
            # Win64 sret ABI: the callee echoes the hidden buffer
            # pointer back in RAX, and MSVC callers read the result
            # through it (`movsd xmm1,[rax]`) -- without this binding
            # every such read dereferences a fresh vN unknown, the
            # *(v80 + 0x0) / ((byte*)obj11 + 0x0)[0] family.
            # Size guard (b35c): structs of size <= 8 come back IN RAX
            # by value (MSVC) -- binding those to the buffer invents a
            # pointer (`if (&s_890 != 256)`, 7 sites in the TMP
            # flat-lift files at b35_out1). fix 59d: that guard was a
            # field-offset guess for "spans past 8 bytes"; the exact
            # size now gates the whole fold one level up, so reaching
            # here already means a real buffer. Keeping the old guess
            # too would re-lose the cases it cannot see (a struct whose
            # single field is a 64-byte struct has no offset >= 0x18).
            self.regs['RAX'] = Expr('&%s' % buf, rty, 'ptr')
            self._last_sret = ins.ip, dict.get(self.regs, 'RAX')
            self._last_accessor_sret = self._last_sret if copied_getter is not None else None
            self.regs['RAX']._stack_offset = stack_address
            return



        # --- trim args to the known signature; instance-style rendering
        short = None
        bind_long_virtual = False
        if mi is not None and 0 <= mi < len(self.meta.methods):
            m2 = self.meta.methods[mi]
            tail = ins.mnemonic == Mnemonic.JMP
            args = self._positional_args(args, m2, rty, arg_exprs, tail=tail,
                                             direct_target=target if ins.is_call_near else None)
            if not tail:
                self._kill_byref_slots(mi, rty, arg_exprs)
            args = self._materialize_float_lanes(args, arg_exprs, m2, rty)
            recv_txt = recv.text if recv is not None else ''
            if not m2.is_static and args and args[0] == 'base':
                recv_txt = 'base'
            bare_inner = recv_txt[1:] if recv_txt.startswith('&') else recv_txt
            byref = recv_txt.startswith('&') and ('.' in recv_txt
                                                  or _BARE_TOKEN_RX.match(bare_inner))
            if byref:
                recv_txt = recv_txt[1:]
            mname = m2.name
            mdot = method_ident(mname)
            # explicit interface implementations carry dotted accessor names
            # (IFace.get_X); the accessor checks read the last segment
            mbase = mname.rpartition('.')[2] if '.' in mname else mname
            # fix 137: a parameterized property is declared `this[...]`
            # whatever its metadata name (String.Chars), so its accessors
            # fold through the indexer branches below exactly like Item.
            _ap137 = self._accessor_prop(mi) if '.' not in mname else None
            if _ap137 is not None and _ap137[2] >= 1:
                mbase = 'get_Item' if _ap137[0] == 'get' else 'set_Item'
            # a proved generic identity (exact hidden-slot match) prints its
            # closed token; the metadata open name feeds only the guards
            if lookup:
                if recv.ty[0] != lookup[1]:
                    recv_txt = '((%s)%s)' % (self.il.typedef_full(lookup[1]), _recv_fold(recv_txt))
                mdot = '%s<%s>' % (lookup[3], self.il.type_name(lookup[2]))
            elif array_call:
                mdot = array_call[1]
            elif info is not None and info[0] == 'generic':
                # A type argument can itself be namespace-qualified.
                marker = '.' + mdot + '<'
                if name.endswith('>') and marker in name:
                    mdot = name[name.rfind(marker) + 1:]
            # fix 69b: args[0] is the receiver only when the return
            # does NOT need a hidden sret buffer -- Win64 puts the
            # buffer in RCX and shifts the receiver to RDX when it
            # does. Same `ri` walk as _hint_arg_types/_positional_args
            # two sections up (only consumed below where `not
            # m2.is_static`, so the static+sret case -- buffer only,
            # no receiver to skip -- never reaches it).
            rest_off = 0 if m2.is_static else 1
            if self.il.returns_sret(rty):
                rest_off += 1
            rest = args[rest_off:] if args else []
            # F2-C2: single-field lane args at struct-typed params.
            # `Foo(X.f, ...)` becomes `Foo(X, ...)` when X resolves
            # to the same closed non-enum single-field value type
            # the parameter declares (exact tuple match) and f is
            # that field. Dotted args are never type-hinted, so no
            # stale hint survives; evaluation count is unchanged
            # (one read either way). Generic/sret/arity-mismatched
            # calls, byref params/args, call/complex bases and
            # unknown types keep today's spelling.
            try:
                _c2ps = self.meta.method_params(m2)
            except Exception:
                _c2ps = None
            if _c2ps is not None and m2.generic_container == -1 \
                    and not self.il.returns_sret(rty) \
                    and len(rest) == len(_c2ps):
                for _i, (_a, _p) in enumerate(zip(rest, _c2ps)):
                    try:
                        _pt = self.il.types[_p.type] \
                            if 0 <= _p.type < len(self.il.types) else None
                    except Exception:
                        _pt = None
                    if _pt is None:
                        continue
                    try:
                        _pb = bool((_pt[1] >> 29) & 1)
                    except Exception:
                        continue
                    _m = re.fullmatch(r'([A-Za-z_]\w*)\.([A-Za-z_]\w*)', (_a or '').strip())
                    if not _m:
                        continue
                    _x = _m.group(1)
                    _xt = None
                    for _mp in ('_var_types', '_type_hints', 'slot_types'):
                        try:
                            _mm = getattr(self, _mp, None)
                            _xt = _mm.get(_x) if _mm else None
                        except Exception:
                            _xt = None
                        if isinstance(_xt, tuple):
                            break
                    if not isinstance(_xt, tuple):
                        continue
                    try:
                        _xtd = self._td_of(_xt) if hasattr(self, '_td_of') else None
                        _xtdo = self.meta.typedefs[_xtd] \
                            if _xtd is not None and 0 <= _xtd < len(self.meta.typedefs) else None
                        _ch = self.il.instance_field_chain(_xtd) if _xtd is not None else None
                        _en = bool(getattr(_xtdo, 'is_enum', False)) if _xtdo is not None else True
                        _vt = bool(getattr(_xtdo, 'is_valuetype', False)) if _xtdo is not None else False
                    except Exception:
                        continue
                    if _xtdo is None:
                        continue
                    _got = self._single_field_arg(_a, _pt, _pb, _xt, _ch or {}, _en, _vt)
                    if _got is None:
                        continue
                    rest[_i] = _got
                    try:
                        args[rest_off + _i] = _got
                    except Exception:
                        pass
            # Constructors are not callable members in C#. Recover the source
            # initializer when the receiver is this, or complete the exact
            # il2cpp_object_new Expr in place so every alias observes one
            # allocation rather than `new T(args); ... = new T();`.
            init_kind = self._constructor_initializer_kind(m2, recv)
            if init_kind is not None:
                self.emit(ins.ip, '%s..ctor(%s);' %
                          (init_kind, ', '.join(rest)), asm)
                return
            if delegate_target is not None:
                rest = [delegate_target]
            if m2.name == '.ctor' and not m2.is_static \
                    and self._complete_fresh_constructor(recv, rest):
                # A consumer's `object` field describes the destination, not
                # the allocation. Record the actual completed constructor,
                # never just a text match on an arbitrary `new` expression.
                if (not self.dry and recv.ty and self.il._closed_type_key(recv.ty)==(0x12,m2.declaring,0) and
                        self.meta.typedefs[m2.declaring].generic_container==-1 and re.fullmatch(r't\d+',recv.text)):
                    self._bound_constructor_types[recv.text]=recv.ty
                return
            # property accessors fold through ANY receiver: the accessor's
            # own metadata declares arg0 an instance of the declaring type,
            # so an untyped `*(x + 0x40)` pointee or a `&local` byref still
            # reads correctly as a member (byref receivers: strip the '&')
            acc = (not m2.is_static and recv is not None
                   and recv_txt and recv_txt != '?'
                   and ((mbase.startswith('get_') and not rest)
                        or (mbase.startswith('set_') and len(rest) == 1
                            and not rty_has_value(self, rty))
                        or (mbase == 'get_Item' and 1 <= len(rest) <= 2)
                        or ((mbase.startswith('add_') or mbase.startswith('remove_')) and len(rest) == 1 and not rty_has_value(self, rty)) or (mbase == 'set_Item' and len(rest) == 2)))
            if acc and recv_txt.startswith('&'):
                recv_txt = recv_txt[1:]
            if not m2.is_static and args and recv is not None \
                    and (acc
                         or (recv.kind in ('obj', 'arr', 'str')
                             and ('.' in recv_txt or recv_txt in ('this', 'base')
                                  or _BARE_TOKEN_RX.match(recv_txt)))
                         or (recv.kind == 'byref' and byref
                             and ('.' in recv_txt or recv_txt in ('this', 'base')
                                  or _BARE_TOKEN_RX.match(recv_txt)))):
                # property accessors
                if mbase.startswith('get_') and not rest:
                    cand = '%s.%s' % (_recv_fold(recv_txt), mbase[4:])
                    if len(cand) < 150:
                        short = cand
                elif mbase.startswith('set_') and len(rest) == 1 and not rty_has_value(self, rty):
                    cand = None
                    if indexed_setter:
                        self.emit(ins.ip, '%s.%s = 0f /* shared implementation */;' % (indexed_setter, mbase[4:]), asm)
                        return
                    converted = getattr(self,'_converted_setter',None)
                    if converted and converted[0].setter == ins.ip:
                        plan, module = converted
                        ip, echo = self._last_sret or (None,None)
                        if (ip == plan.conversion and echo.ty == plan.curve_type and echo.text.startswith('&') and
                                (getattr(gpr_exprs[0],'_stack_offset',None),getattr(echo,'_stack_offset',None),
                                 getattr(gpr_exprs[1],'_stack_offset',None)) == plan.homes):
                            recv_txt, rest = module.text, [echo.text[1:]]
                        self._converted_setter = None
                    lv = '%s.%s' % (_recv_fold(recv_txt), mbase[4:])
                    acc_hint = self._hint_accessor_recv(recv, m2)
                    if acc_hint is not None:
                        self.slot_types.setdefault(acc_hint[0], acc_hint[1])
                        self._type_hints.setdefault(acc_hint[0], acc_hint[1])
                    self._kill_stale(lv)
                    self.emit(ins.ip, '%s = %s;' % (lv, rest[0]), asm)
                    for rr in VOLATILE:
                        self.regs.pop(rr, None)
                    return
                elif (mbase.startswith('add_') or mbase.startswith('remove_')) and len(rest) == 1 and not rty_has_value(self, rty):
                    cand = None
                    lv = '%s.%s' % (_recv_fold(recv_txt), mbase[4:] if mbase.startswith('add_') else mbase[7:])
                    self._kill_stale(lv)
                    self.emit(ins.ip, '%s %s= %s;' % (lv, '+' if mbase.startswith('add_') else '-', rest[0]), asm)
                    for rr in VOLATILE:
                        self.regs.pop(rr, None)
                    return
                elif mbase == 'get_Item' and 1 <= len(rest) <= 2:
                    # indexer accessors: recv.get_Item(k) -> recv[k]
                    cand = '%s[%s]' % (_recv_fold(recv_txt), ', '.join(rest))
                    if len(cand) < 150:
                        short = cand
                elif mbase == 'set_Item' and len(rest) == 2:
                    lv = '%s[%s]' % (_recv_fold(recv_txt), rest[0])
                    self._kill_stale(lv)
                    self.emit(ins.ip, '%s = %s;' % (lv, rest[1]), asm)
                    for rr in VOLATILE:
                        self.regs.pop(rr, None)
                    return
                else:
                    cand = '%s.%s(%s)' % (_recv_fold(recv_txt), mdot, ', '.join(rest))
                    if len(cand) < 150 or lookup and ordinary:
                        short = cand
                    elif (vt_slot is not None and self._call_class_args and
                          recv.kind == 'obj' and _BARE_TOKEN_RX.fullmatch(recv_txt) and
                          m2.generic_container == -1 and not m2.flags & 0x800 and
                          rty is not None and self.il._type_enum(rty) == 2 and
                          not (rty[1] & (1 << 29))):
                        # A closed virtual comparer can have two fully expanded
                        # struct arguments. Its size changes neither its receiver
                        # nor its result. Bind once here before a later movzx
                        # can turn the oversized expression into a zero temp.
                        short, bind_long_virtual = cand, True
        if short is None and mi is not None and 0 <= mi < len(self.meta.methods):
            m2 = self.meta.methods[mi]
            if m2.name == 'CreateString' and ins.is_call_near:
                short = self._string_factory(ins.near_branch_target, m2, args)
            if m2.name in ('op_Equality', 'op_Inequality') and ins.is_call_near:
                short = self._string_operator(ins.near_branch_target, m2, args, gpr_exprs)
            if m2.is_static and m2.name.startswith('get_') and m2.param_count == 0:
                short = '%s.%s' % (name.rsplit('.', 1)[0], m2.name[4:])
            # fix 137: a static property setter is an assignment
            # (`Gizmos.set_color(c)` -> `Gizmos.color = c;`)
            if short is None and m2.is_static:
                _own = self._static_owner(name, mi)
                _sg = self._accessor_sugar(mi, _own, list(args)) if _own else None
                if _sg is not None and _sg[0] == 'stmt':
                    self._kill_stale(acc_lhs(_sg[1]))
                    self.emit(ins.ip, _sg[1] + ';', asm)
                    for rr in VOLATILE:
                        self.regs.pop(rr, None)
                    return
        # receiver-tracked but not folded, or receiver untracked (byref
        # receivers loaded through usage slots, or plain obj receivers the
        # register tracking missed): for non-static calls arg0 IS the
        # receiver by IL2CPP convention -- fold when it reads as a safe
        # receiver (bare token, dotted member, this, or & of those)
        if short is None and mi is not None and 0 <= mi < len(self.meta.methods) \
                and not self.meta.methods[mi].is_static and args:
            a0 = args[0]
            if a0.startswith('&') and ('.' in a0
                                       or _BARE_TOKEN_RX.match(a0[1:])
                                       or re.match(r'^s_[0-9a-fA-F]+$', a0[1:])):
                a0 = a0[1:]
            if a0 != args[0] or a0 == 'this' or '.' in a0 \
                    or _BARE_TOKEN_RX.match(a0) \
                    or re.match(r'^s_[0-9a-fA-F]+$', a0):
                args[0] = a0
                cand = '%s.%s(%s)' % (_recv_fold(args[0]), mdot, ', '.join(args[1:]))
                # fix 137: proved accessor rows use member syntax
                _sg = self._accessor_sugar(mi, a0, list(args[1:])) \
                    if '.' not in m2.name else None
                if _sg is not None and _sg[0] == 'stmt':
                    self._kill_stale(acc_lhs(_sg[1]))
                    self.emit(ins.ip, _sg[1] + ';', asm)
                    for rr in VOLATILE:
                        self.regs.pop(rr, None)
                    return
                if _sg is not None:
                    cand = _sg[1]
                if len(cand) < 150:
                    short = cand
            elif _recv_shaped(a0) and not m2.name.startswith('.'):
                # fix 40: a resolved instance method's arg0 IS the
                # receiver even when it renders as a raw deref, array
                # element, or call result -- the same any-receiver
                # rule the accessor branch above applies
                # (`GameObject.SetActive(obj22[num2], 0)` ->
                # `obj22[num2].SetActive(0)`). ctor names keep their
                # dedicated paths; unshaped texts stay static-style.
                cand = '%s.%s(%s)' % (_recv_fold(a0), mdot, ', '.join(args[1:]))
                # fix 137: proved accessor rows use member syntax
                _sg = self._accessor_sugar(mi, a0, list(args[1:])) \
                    if '.' not in m2.name else None
                if _sg is not None and _sg[0] == 'stmt':
                    self._kill_stale(acc_lhs(_sg[1]))
                    self.emit(ins.ip, _sg[1] + ';', asm)
                    for rr in VOLATILE:
                        self.regs.pop(rr, None)
                    return
                if _sg is not None:
                    cand = _sg[1]
                if len(cand) < 150:
                    short = cand
        # --- runtime-helper arity: `name` from rt_names knows the true
        # signature; the register spray's leftover residues exceed it.
        arity = getattr(self, '_api_arities', {}).get(target, self.RT_ARITY.get(name))
        if arity is not None:
            args = args[:arity]
        elif name.startswith('sub_') and self._SUB_NAME_RX.fullmatch(name):
            # fix 132: the callee's entry-live registers decide the
            # positional list (see il2cpp/entrylive.py); no proof keeps
            # the four-GPR spray.
            proven = self._entry_live_call_args(target, gpr_exprs, gpr_texts, xmm_exprs)
            if proven is not None:
                args = proven
            elif len(args) > 4:
                args = args[:4]
                while args and args[-1] == '_':
                    args.pop()
        elif getattr(self, 'ind_slot', None) is not None:
            # batch 38b: the indirect vtable-dispatch bound -- same
            # max-arity-across-all-types proof as VIRT_CALL's
            mx2 = self.il.slot_max_arity(self.ind_slot)
            if mx2 is not None and len(args) > mx2:
                args = args[:mx2]
            self.ind_slot = None
        call = short if short is not None else '%s(%s)' % (name, ', '.join(args))
        if void_action is not None and mi == void_action[1]:
            call += ' /* shared implementation */'
        if mi is None and target and short is None and name == 'sub_%x' % target:
            getter = static_getter(self, target, gpr_exprs, xmm_exprs)
            if getter:
                member, rty = getter
                call = acc_get(member)
                shared_rty = True  # snapshot this static read at the native call site
        base_action = (shared_base_action(self, ins, gpr_exprs, xmm_exprs) if
                       mi is None and short is None and target and '/*shared body,' in name else None)
        if base_action:
            self.emit(ins.ip, base_action + ';', asm)
            return
        if awaiter and mi is None and short is None and '/*shared body,' in name:
            member, rty = awaiter
            call, shared_rty = acc_get(member), True
        elif yielded and mi is None and short is None and '/*shared body,' in name:
            call, rty = yielded
            shared_rty = True
        elif shared_rty and short is None and '/*shared body,' in name:
            # Keep the original unresolved-call evaluation and result binding.
            # Only the spelling changes, with no claim about MethodDef identity.
            call = (decrement_read(self, ins, gpr_exprs) or material_read(self, ins, gpr_exprs) or reparent_call(self, ins, args, gpr_exprs, xmm_exprs) or
                    shared_icall(self, target, args, gpr_exprs) or
                    shared_getter(self, target, args, gpr_exprs, xmm_exprs) or
                    shared_coroutine(self, target, args, gpr_exprs, xmm_exprs) or call)
        elif mi is None and target and short is None and '/*shared body,' in name:
            module = module_getter(self, ins, gpr_exprs, xmm_exprs, biased_frame=getattr(self,'_array_module_frames',{}).get(ins.ip))
            if module is not None:
                call, rty = module
                shared_rty = True
            field = None if module else shared_field_read(self, target, gpr_exprs, xmm_exprs)
            if field is not None:
                # Bind the loaded reference at the call just like a shared
                # consensus result. No managed MethodDef has been selected.
                call, rty = field
                # The field can change during an intervening managed call.
                # Protect this native snapshot from member-read CSE until
                # final rendering, like an ordinary resolved getter.
                call = acc_get(call)
                shared_rty = True
        # conversion-operator twins (Decimal.op_Explicit x4...): decls
        # render as `explicit/implicit operator`, so a `T.op_X(a)` call
        # names a member that no longer exists. Recast `(R)(a)` for the
        # resolved single-arg collision only; a leading `ref `/`&` (byref
        # group homes) strips to the value, matching the by-value
        # operator decl. ponytail: mi + shape gated; non-colliding op_
        # call spellings keep rendering.
        _m2c = self.meta.methods[mi] \
            if mi is not None and 0 <= mi < len(self.meta.methods) else None
        from il2cpp.truth_operator import truth_owner,truth_cast
        owner=truth_owner(self.il,_m2c) if _m2c and _m2c.name=='op_Implicit' and len(args)==1 else None
        if owner:
            call=truth_cast(owner,'null' if args[0]=='0' else args[0])
            origin=getattr(self,'_lookup_conversions',{}).get(ins.ip)
            if origin is not None and gpr_exprs[0] is not None and self._material_values.get(origin) is gpr_exprs[0]:
                call=acc_get(call);shared_rty=True
        elif _m2c is not None and _m2c.name in ('op_Explicit', 'op_Implicit') \
                and _m2c.is_static and '.' not in _m2c.name and _m2c.generic_container == -1 \
                and len(args) == 1 and args[0] not in ('_', '?', '') and rty is not None:
            try:
                _pc = self.meta.method_params(_m2c)
                _ptc = tuple(self.il.types[p.type] for p in _pc)
                _cc = self.il.op_collision_conv(_m2c.declaring, _m2c.name, _ptc) \
                    if len(_ptc) == 1 else None
                _rtn = self.il.type_name(rty) if _cc is not None else None
            except Exception:
                _cc, _rtn = None, None
            if _cc is not None and _rtn:
                _av = args[0][4:] if args[0].startswith('ref ') else args[0]
                if _av.startswith('&'):
                    _av = _av[1:]
                call = '(%s)(%s)' % (_rtn, _av)
        # --- unresolved vtable slot (receiver type unknown)
        if name == 'VIRT_CALL':
            recv0 = recv if recv is not None else getattr(self, 'vt_recv', None)
            if vt_slot is not None:
                mx = self.il.slot_max_arity(vt_slot)
                if mx is not None and len(args) > mx:
                    args = args[:mx]
            call = '/*vtable slot %s*/ %s(%s)' % (
                vt_slot, recv0.text if recv0 else '?', ', '.join(args))
        saved_dispatch=self.vt_recv
        self.vt_recv_slot = None
        self.vt_recv = None

        if rty is not None:
            te = self.il._type_enum(rty)
            if te == 0x01:
                if mi is not None and m2.name == '.ctor' and not m2.is_static and args:
                    call = self._construct_local(m2, recv, args[1:]) or call
                self.emit(ins.ip, call + ';', asm)
                terminal=getattr(self,'_terminal_virtuals',{}).get(ins.ip)
                if (terminal and mi==terminal[0] and saved_dispatch is gpr_exprs[0] and saved_dispatch is not None and
                        self.rsp_delta==-terminal[2] and (not terminal[3] or
                        self._lookup_field_values.get(terminal[3][-1][0]) is saved_dispatch)):
                    # Edge-local byte fact, not the native store or its
                    # addressable home. Do not change shared named-slot maps.
                    self.regs.pop('!mem:%d:8'%(self.rsp_delta+terminal[1]),None)
                if mi is not None and m2.name == '.ctor' and not m2.is_static \
                        and hasattr(self.il, '_sf_field_size'):
                    re0 = arg_exprs[0] if arg_exprs else None
                    off = getattr(re0, '_stack_offset', None)
                    dt = self.meta.typedefs[m2.declaring] \
                        if 0 <= m2.declaring < len(self.meta.typedefs) else None
                    sz = self.il._sf_field_size((m2.declaring, 0x11 << 16), 0) \
                        if dt is not None and dt.is_valuetype else None
                    slot = args[0][1:] if args and args[0].startswith('&') else None
                    if slot is None and args and re.match(r'^s_[0-9a-fA-F]+$', args[0]):
                        # the member fold strips the `&` (1899-1912);
                        # a slot-shaped receiver still names its home
                        # (18054: `s_48.ctor(t0, t1)` lost both `&`
                        # and the receiver's stack offset).
                        slot = args[0]
                    if slot is None and off is not None:
                        for addr, slot_nm in self.stack_map.items():
                            if addr == off:
                                slot = slot_nm
                                break
                    if slot is not None:
                        # construction proof, sizing-independent: the
                        # sized store below still needs off+sz (an open
                        # genericinst ctor has no provable size), but
                        # the home is constructed either way.
                        cs = getattr(self, '_ctor_slots', None)
                        if cs is not None:
                            cs.add(slot)
                    if off is not None and sz is not None and slot is not None:
                        home = Expr(slot, (m2.declaring, 0x11 << 16), 'obj')
                        self._stack_store(off, sz, home)
                        self.stack_values[slot] = home
                        self.slot_types[slot] = home.ty
                return
            action=getattr(self,'_terminal_actions',{}).get(ins.ip)
            if action is not None:
                from il2cpp.terminal_effect import terminal_statement
                if terminal_statement(self,action,mi,call,gpr_exprs[0]):return
            dstreg = self._return_value_register(rty)
            isf = dstreg == 'XMM0'
            closed = getattr(self.il, '_closed_type_key', None)
            if (closed and rty[1] & (1 << 29) and mi is not None and not shared_rty and
                    name != 'VIRT_CALL' and '/*shared body,' not in call):
                pointee = (rty[0], rty[1] & ~(1 << 29))
                tn = self.il.type_name(pointee) if closed(pointee) else ''
                if tn and tn != 'void' and '*' not in tn and not _is_unresolved_gp(pointee):
                    v = self.new_var()
                    self._var_types[v] = pointee
                    if hasattr(self, '_ref_params'):
                        self._ref_params.add(v)
                    self.emit(ins.ip, 'ref %s %s = ref %s;' % (tn, v, call), asm)
                    self.regs[dstreg] = Expr('&' + v, rty, 'byref')
                    return
            # The return register determines the lane, not the managed layout.
            # String and array results still support indexing and Length.
            kind = self._ty_kind(rty) if not rty[1] & (1 << 29) else 'ptr'
            result = Expr(call, rty, kind)
            self.regs[dstreg] = result
            if lookup and self.il._closed_type_key(rty) == self.il._closed_type_key(lookup[2]):
                if ordinary:result.text=acc_get(result.text)  # an effectful call, even when its spelling ends in >()
                self._bind(result)
                # A consumer accepting Object does not widen the closed result.
                self._type_hints.setdefault(result.text,rty)
                self._material_values[ins.ip] = result
                if lookup[4]:
                    self.emit(ins.ip,'if (%s is null) { throw new System.NullReferenceException(); }' % result.text,None)
                return
            if mi is not None and getattr(self,'_saved_references',{}).get(ins.ip)==('getter',mi):
                from il2cpp.saved_ref import capture_saved_reference
                if capture_saved_reference(self,ins,mi,gpr_exprs[0],result,saved_dispatch):return
            if mi is not None and getattr(self,'_single_array_counts',{}).get(ins.ip)==mi:
                self._bind(result)
                return
            if mi is not None and getattr(self, '_module_reads', {}).get(ins.ip) == mi:
                # The generated client may render a size several times. The
                # module getter and its scalar property each ran only once.
                if not call.startswith('__accget('):
                    result.text = acc_get(call)
                self._bind(result)
                if getattr(self, '_sample_call_sites', {}).get(ins.ip) == mi:
                    self._sample_call_values[ins.ip] = result
                return
            binding = getattr(self, '_hierarchy_bindings', {}).get(ins.ip)
            if binding and (binding == ('method',mi) or (binding == ('parent',target) and call.endswith(' /* shared getter */'))):
                # A call-shaped RHS keeps this native snapshot distinct from
                # a second property access across a hierarchy-changing call.
                if binding[0] == 'method' and not call.startswith('__accget('):
                    result.text = acc_get(call)
                self._bind(result)
                # A use as Instantiate<T>'s original does not turn the
                # GameObject returned by the getter into an open T.
                self._type_hints.setdefault(result.text, rty)
                self._hierarchy_values[ins.ip] = result
                return
            if isf and mi is not None and te in (0x0c, 0x0d):
                saved = getattr(self, '_saved_fp_consumers', {}).get(ins.ip)
                if saved is not None:
                    consumer, reg = saved
                    if shared_field_read(self, consumer, [dict.get(self.regs, reg)], ()) is not None:
                        # Evaluate the producer now. Both the nonvolatile copy
                        # and stale XMM0 will refer to this same local. Thus the
                        # field read need not drop or duplicate a deferred call.
                        self._bind(result)
                        return
            # An unresolved shared call was always materialized at its call
            # instruction.  Keep that ordering guarantee when consensus adds
            # its type: identity/purity is still unknown, and delaying a
            # one-use expression could move the call across visible effects.
            if shared_rty or bind_long_virtual or array_call:
                self._bind(result)
                if getattr(self,'_module_conversion',None) is not None:
                    self._converted_setter = self._module_conversion,result
                    self._module_conversion = None
                return
            # An interface dispatch result regularly flows through a stack
            # home (the enumerator) and a phi copy; left lazy, the home's
            # own declaration and the later `_bind` both materialize the
            # call (a duplicated GetEnumerator whose second instance is the
            # one actually iterated). Materialize once at the call
            # instruction instead, like the shared-return path above.
            # Getters keep the inline property render.
            # fix 140: a slot resolved only through vt_recv / sret / a
            # castclass was materialized at the call while unresolved;
            # keep that ordering (a lazy render duplicates the call)
            if (iface_identity or _vt_fb) and not getattr(self, 'dry', False):
                base = self.meta.methods[mi].name.rpartition('.')[2]
                if not base.startswith('get_'):
                    self._bind(result)
                    return
            if ins.ip in getattr(self,'_saved_references',{}):
                from il2cpp.saved_ref import capture_saved_reference
                if capture_saved_reference(self,ins,mi,gpr_exprs[0],result,saved_dispatch):return
            if mi is not None and not getattr(self, 'dry', False):
                member = self.meta.methods[mi].name.rpartition('.')[2]
                ret = self._dead_shared_forwarder_return(target, ins, call, rty)
                if ret is not None:
                    self.emit(ins.ip, ret, asm)
                    return
                # A getter can mutate storage or throw. Bind even a discarded
                # property/indexer read at the instruction that executed it.
                if member.startswith('get_') and not result.text.startswith('__accget('):
                    result.text = acc_get(result.text)
                result.text = self._materialize(result, limit=0)
                if member == 'op_Implicit' and te == 2:
                    self._bool_conversion = (ins.ip, call, result)
            return
        # unresolved-return calls cannot be emitted bare AND kept as a
        # value: the next store/read would re-render the entire call text
        # (`sub_X(...);` then `*(...) = sub_X(...);` -- twin junk). Bind
        # the result: `var s_N = sub_X(...);` is the one statement that
        # carries the call, and every consumer reads s_N. The register
        # map stamps the def position, so the materialization lands
        # exactly where the call instruction sits; a dead result leaves
        # the line in place, which is also correct (the call executes
        # for effect). Dead-var passes keep call-lines.
        # fix 132b: the caller's own code reads XMM0 -- a volatile
        # register the call just clobbered -- as the result, with a
        # scalar width, without consuming the incoming RAX: the value lives in XMM0.
        if ins.mnemonic == Mnemonic.JMP:
            # There is no next instruction in this body to prove the result lane.
            if self._caller_is_void():
                self.emit(ins.ip, call + ';', asm)
                return
            caller = getattr(self, '_current_method', None)
            rt = self.il.types[caller.return_type] if caller and 0 <= caller.return_type < len(self.il.types) else None
            r = Expr(call, rt, self._ty_kind(rt))
            self.regs[self._return_value_register(rt)] = r
            self._bind(r)
            return
        if name.startswith('sub_') and self._SUB_NAME_RX.fullmatch(name):
            fw = xmm0_result_width(self.bin, ins.next_ip)
            if fw is not None:
                r = Expr('(%s)%s' % ('float' if fw == 4 else 'double', call),
                         _R4_TY if fw == 4 else _R8_TY, 'float')
                self.regs['XMM0'] = r
                self._bind(r)
                return
        r = Expr(call, None, '?')
        self.regs['RAX'] = r
        self._bind(r)
        return

    # ------------------------------------------------------------------
