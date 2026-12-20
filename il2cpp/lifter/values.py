from il2cpp.prelude import *  # noqa: F401,F403
from il2cpp.lifter.integer import _INT_SIZE, _LONG_TY, return_lane
from il2cpp.metadata import parameter_modifier
from il2cpp.csharp import declares_member_name
from il2cpp.expr import Expr, _BARE_HINT_RX, _BARE_TOKEN_RX, _INT_TY, _byref_arg_render, _is_unresolved_gp, _mentions, _merge_arr_proof, _recv_fold, same_value
from il2cpp.text import bit_condition, _int_lit, disp_add, mask_literals, reg_name, strip_outer
from il2cpp.x64 import ARG_XMM, KLASS_ELEMENT_CLASS, KLASS_INITIALIZED, KLASS_STATIC_FIELDS, KLASS_VTABLE, _reg_size

class _ValuesMixin:
    def _stack_argument(self, slot, tail):
        # The fifth slot starts at RSP+32 before CALL; a tail jump reuses
        # the existing return address, so its fifth slot starts at RSP+40.
        if getattr(self, '_dynamic_rsp', False):
            raise IncompleteLift('unproved stack argument at %#x' % self._cur_ip)
        address = getattr(self, 'rsp_delta', 0) + 8 * (slot + int(tail))
        name = getattr(self, 'stack_map', {}).get(address)
        return name, getattr(self, 'stack_values', {}).get(name)

    def _stack_arg_texts(self, count, *, callee=False):
        out = []
        for slot in range(4, 4 + count):
            name, e = self._stack_argument(slot, callee)
            txt = name or '_'
            if e is not None and e.text:
                et = e.text
                if re.fullmatch(r'(?:&)?[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*|\[[^\]]+\])*', et) \
                        or re.fullmatch(r'-?(?:0x[0-9A-Fa-f]+|\d+)', et) \
                        or et in ('true', 'false', 'null'):
                    txt = et
            out.append(txt)
        return out

    def _materialize(self, expr: Optional[Expr], limit=100) -> str:
        if expr is None:
            return '???'
        if len(expr.text) > limit:
            v = self.new_var()
            if expr.ty is not None and expr.kind != 'ptr' and not expr.text.startswith('&'):
                if _is_unresolved_gp(expr.ty):
                    self._gp_blocked.add(v)
                else:
                    vt = getattr(self, '_var_types', None)
                    if vt is None:
                        vt = self._var_types = {}
                    vt.setdefault(v, expr.ty)
            if not getattr(self, 'dry', False):
                self.emit(getattr(self, '_cur_ip', 0), 'var %s = %s;' % (v, expr.text), None)
            return v
        return expr.text

    def _hint_tok(self, e, ty):
        """Type a bare-token operand from its instruction class: a GPR or
        SSE operand has a fixed kind even when no call argument, return or
        typed store ever mentions it. Stack-slot tokens are included: the
        renaming pass reads merged hints for them too."""
        if e is None or e.kind in ('ptr', 'klass', 'arr'):
            return
        if isinstance(getattr(e, 'ty', None), tuple):
            return
        t = e.text
        if not t or t[0] == '&' or not _BARE_HINT_RX.match(t):
            return
        h = getattr(self, '_type_hints', None)
        if h is not None:
            h.setdefault(t, ty)

    def _arty(self, a, width=4):
        """Preserve declared operand types; otherwise use the native lane."""
        if a is not None:
            if isinstance(a.ty, tuple):
                if a.kind == 'int' and width <= 4 and 2 <= self.il._type_enum(a.ty) <= 7:
                    return _INT_TY
                return a.ty
            if a.kind == 'ptr':
                return None
        return _LONG_TY if width == 8 else _INT_TY

    def _positional_args(self, args, m2, rty, arg_exprs=(), *, tail=False, direct_target=None):
        """Render a resolved Win64 call by ABI position, not raw register order.

        The raw call-site list is GPR-first with any live XMM values appended,
        so a direct trim can drop real stack arguments and keep a stale XMM tail
        as a bogus fifth parameter. Rebuild the visible argument list from the
        signature's actual positions: receiver/sret first, float params from
        their XMM slot when they live in the first four positions, and 5th+
        arguments from the stack home area.
        """
        want = m2.param_count + (0 if m2.is_static else 1)
        receiver = int(self.il.returns_sret(rty))
        want += receiver
        gpr_want = min(want, 4)
        out = list(args[:gpr_want])
        if len(out) < gpr_want:
            out.extend(['_'] * (gpr_want - len(out)))
        if want > 4:
            # A JMP reuses the caller's return address; CALL still has to push it.
            out.extend(self._stack_arg_texts(want - 4, callee=tail))
            if not tail:
                from il2cpp.stack_literal import stack_literal_args
                stack_literal_args(self, m2, want - m2.param_count, out)
        self._hint_arg_types(out, arg_exprs, m2.index, rty, tail=tail)
        nulls=getattr(self,'_arg_nulls',{}).get(getattr(self,'_cur_ip',None))
        if nulls and nulls[0]==m2.index:
            for slot in nulls[1]:
                if slot<len(out) and out[slot]=='0':out[slot]='null'
        while len(out) > gpr_want and out[-1] == '_':
            out.pop()
        if (direct_target is not None and not m2.is_static and m2.name != 'Finalize'
                and out[receiver] == 'this' and receiver < len(arg_exprs)
                and self._direct_base_target(direct_target, m2.index, arg_exprs[receiver])):
            out[receiver] = 'base'
        return out

    def _argument_base_known(self, rty):
        # The return buffer shifts every source argument by one native slot.
        if rty is None or self.il._type_enum(rty) != 0x15:
            return True
        return hasattr(self.il, '_return_abi_is_known') and self.il._return_abi_is_known(rty)

    def _hint_arg_types(self, args, arg_exprs, mi, rty, *, tail=False):
        """Select scalar lanes and type the arguments at their Win64 positions."""
        m2 = self.meta.methods[mi]
        sret = self.il.returns_sret(rty)
        base = int(not m2.is_static) + int(sret)
        trust = sret or self._argument_base_known(rty)
        for ai, p in enumerate(self.meta.method_params(m2), base):
            if ai >= len(args):
                break
            pt = self.il.types[p.type] if 0 <= p.type < len(self.il.types) else None
            modifier = parameter_modifier(pt)
            pt = self._class_type_subst(pt)
            if pt is None:
                continue
            bits = pt[1]
            if ai >= 4:
                _, e = self._stack_argument(ai, tail)
                width = _INT_SIZE.get((bits >> 16) & 255)
                if (width and trust and not modifier and hasattr(self.il, '_sf_field_size') and
                        (not e or e.kind != 'int' or not e.ty or self.il._sf_field_size(e.ty, 0) != width)):
                    address = self.rsp_delta + 8 * (ai + int(tail))
                    raw = self._constant_piece(self._stack_piece(address, width), width)
                    if raw is not None:
                        args[ai] = self._fimm(str(raw), pt)
                        continue
            elif (bits >> 16) & 255 in (12, 13) and not bits & (1 << 29):
                # A byref float is an address in a general-purpose register.
                e = next((value for slot, value in self._xmm_pending if slot == ai), None)
                args[ai] = e.text if e and e.text and not e._unk else '_'
            else:
                e = arg_exprs[ai] if ai < len(arg_exprs) else None
            # a byref parameter's argument holds the *address*; the pointee
            # type still types the local or stack slot being addressed
            at = args[ai]
            narrowed = self._cast_narrow.get(e) if getattr(self, '_cast_narrow', None) else None
            if (narrowed and trust and e and e.text == at and at.isidentifier() and
                    self.il._closed_type_key(narrowed) == self.il._closed_type_key(pt) and
                    self.il._closed_type_key(e.ty) != self.il._closed_type_key(pt)):
                args[ai] = '(%s)%s' % (self.il.type_name(pt), at)
                continue
            if (at in ('0', '0L') and not tail and trust and e and not e._unk and e.text == at and
                    m2.name == '.ctor' and not modifier):
                from il2cpp.null_argument import constructor_zero
                zero = constructor_zero(self, m2, ai, pt)
                if zero:
                    args[ai] = zero
                    continue
            if (ai >= 4 and trust and not modifier and e and not e._unk and e.kind == 'int' and
                    e.ty and e.text == at and self.il._type_enum(e.ty) in (10, 11) and
                    self.il._type_enum(pt) in (8, 9) and _int_lit(at) is None):
                args[ai] = return_lane(e, pt).text
                continue
            if trust and e and e.text == at and (bits >> 16) & 255 == 0x11:
                assembled = self._assembled_value(e, pt)
                if assembled:
                    args[ai] = assembled
                    continue
            if (bits & (1 << 29) and e and e.kind == 'sfblob' and e.text == at and
                    at.startswith('typeof(') and at.endswith(').__static_fields')):
                # A blob base is the address of its first field. Require
                # the field's exact closed type before passing it by ref.
                field = self._field_expr(e, 0, 0)
                key = self.il._closed_type_key
                actual = key(field.ty)
                if actual and actual == key((pt[0], bits & ~(1 << 29))):
                    args[ai] = (modifier or 'ref ') + field.text
                    continue
            # A resolved System.Char parameter consumes a UTF-16 code unit.
            # Keep punctuation escaped so it cannot look like call syntax.
            if ((bits >> 16) & 0xff) == 3 and not bits & (1 << 29):
                if re.fullmatch(r'[0-9]{1,5}', at) and int(at) <= 0xffff:
                    unit = int(at)
                    args[ai] = {10: r"'\n'", 13: r"'\r'", 32: "' '"}.get(unit, "'\\u%04x'" % unit)
                    continue
                if trust and e and not e._unk and e.text == at and e.kind == 'int' and e.ty:
                    args[ai] = return_lane(e, pt).text
                    continue
            # a bool parameter receives `(cond ? 1 : 0)` (a setcc render of
            # the condition); the ternary is the 0/1 materialization and the
            # param is already bool, so the condition stands alone. Byref
            # params are excluded: their arg is an address render, not a value
            if (bits >> 16) & 0xFF == 0x02 and not bits & (1 << 29):
                if predicate := bit_condition(at):
                    args[ai] = '(%s)' % predicate
                    continue
                # fix 48 (todo lead #3): a Boolean parameter fed the
                # raw int literal the lifter renders for xor edx,edx /
                # mov edx,1 -- the machine passed false/true
                if at in ('0', '1'):
                    args[ai] = 'true' if at == '1' else 'false'
                    continue
            # fix 85: an enum-typed parameter fed a raw integer literal
            # names the member -- the SAME metadata proof the store path
            # (`_fimm`) and the jcc compare path (decompiler.py) have
            # used since batch 39, which the argument path never
            # applied. `new FileStream(text2, 3)` is really
            # `new FileStream(text2, FileMode.Open)`, and the bare 3 is
            # a magic number the reader cannot resolve. Declines unless
            # a constant matches EXACTLY, so a [Flags] combination with
            # no single named member keeps its integer instead of
            # inventing a name. Byref params are excluded exactly as the
            # bool fold above excludes them: their argument renders an
            # address, not a value.
            if (bits >> 16) & 0xFF in (0x11, 0x12, 0x15) \
                    and not ((bits >> 29) & 1):
                ev = _int_lit(at)
                etd = None
                if ev is not None:
                    etd = self._td_of(pt)
                    em = self.il.enum_members(etd) if etd is not None else None
                    if em and ev in em:
                        args[ai] = '%s.%s' % (self.il.type_name(pt), em[ev])
                        continue
                # A typed integer expression is not implicitly convertible to
                # an enum parameter. Shared getter resolution exposes this
                # at StyleEnum<SliceType>.ctor(styleInt.value, keyword): the
                # former object stub supplied a cast at the caller. Keep the
                # conversion where the parameter's closed type proves it.
                if e is not None and not e._unk and e.text == at \
                        and e.ty is not None and not (e.ty[1] >> 29) & 1 \
                        and self.il._type_enum(e.ty) in (
                            0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0a, 0x0b):
                    if etd is None:
                        etd = self._td_of(pt)
                    if etd is not None and getattr(
                            self.meta.typedefs[etd], 'is_enum', False):
                        args[ai] = '(%s)(%s)' % (self.il.type_name(pt), at)
                        continue
            if trust and at.startswith('&') and hasattr(self.il, '_sf_field_size'):
                if (not tail and not sret and (bits >> 16) & 255 == 0x15 and m2.param_count == 1 and
                        (m2.is_static or args[0] == 'this') and e and e.text == at):
                    span = self._array_span_arg(m2, e, pt)
                    if span:
                        args[ai] = span
                        continue
                aggregate = self._copied_struct_arg(at, pt)
                if aggregate is not None:
                    args[ai] = aggregate
                    continue
            if at.startswith('&'):
                if (bits >> 29) & 1:
                    pointee = (pt[0], pt[1] & ~(1 << 29))
                elif (bits >> 16) & 0xFF in (0x10, 0x0f):
                    pointee = self.il.type_from_ptr(pt[0])
                else:
                    pointee = None
                if pointee is not None and self.il._type_enum(pointee) not in (0x13,0x1e):
                    nm = at[1:]
                    if nm.startswith('s_'):
                        # slot_types is what the renamer reads for slots;
                        # _type_hints is what live deref resolution reads
                        self.slot_types.setdefault(nm, pointee)
                        self._type_hints.setdefault(nm, pointee)
                    elif _BARE_HINT_RX.match(nm):
                        self._type_hints.setdefault(nm, pointee)
                else:
                    ck = getattr(self.il, '_closed_type_key', None)
                    trust_ok = trust and self._byval_struct(pt) \
                        and (ck is None or ck(pt) is not None)
                    if trust_ok:
                        # a by-VALUE struct travels by hidden pointer: `&s_N`
                        # is the value's home, not an address the callee keeps
                        # (the byref case above already returned). The declared
                        # substituted parameter type proves the home's content --
                        # the saved Navigation at Dictionary.Add. setdefault:
                        # first writer wins, same as the byref-slot convention.
                        nm = at[1:]
                        if nm.startswith('s_'):
                            self.slot_types.setdefault(nm, pt)
                            self._type_hints.setdefault(nm, pt)
                # fix 54: now that the declared parameter is in hand,
                # spell the `&` the way C# would. The old render came
                # from decompiler.py's `_ADDR_LOCAL_RX`, whose lookbehind
                # is `(?<=[(,])` while args join with ', ' -- so only the
                # argument right after `(` could ever become `ref`, and
                # all 21,955 such renders in b47_out1 were 'argument 0'
                # regardless of the signature.
                rep = _byref_arg_render(
                    at, bool(((bits >> 29) & 1) or (bits >> 16) & 0xFF == 0x10),
                    self._byval_struct(pt), trust, modifier=modifier or 'ref ')
                if rep is not None:
                    args[ai] = rep
                    if (modifier == 'out ' and e and not e._unk and e.text == at and e._stack_offset is not None
                            and self.stack_map.get(e._stack_offset) == at[1:] and not self.dry):
                        key = self.il._closed_type_key(pointee)
                        if self._out_slots.setdefault(at[1:], key) != key:
                            self._out_slots[at[1:]] = None
                continue
            if not _BARE_TOKEN_RX.match(at):
                continue
            if e is not None and (e.kind == 'ptr' or (e.text or '').startswith('&')):
                continue
            self._type_hints.setdefault(at, pt)

    def _tail_method_args(self, mi, args, arg_exprs, direct_target=None, spec=None):
        """Recover Win64 positions, removing a proven forwarded result buffer."""
        m2 = self.meta.methods[mi]
        rty = self.il.types[m2.return_type] if 0 <= m2.return_type < len(self.il.types) else None
        self._call_class_args = self._call_method_args = None
        self._call_class_refs = {}
        if spec is not None:
            _, ci, gi = self.il.method_specs[spec]
            self._call_class_args = self.il._method_spec_type_args(ci)
            self._call_method_args = self.il._method_spec_type_args(gi)
            rty = self.il.candidate_return_type(('generic', spec)) or rty
        self._xmm_pending = []
        sret = self.il.returns_sret(rty)
        if sret or not self._argument_base_known(rty):
            key = getattr(self.il, '_closed_type_key', lambda _: None)
            if (not sret or not args or args[0] != '&__ret' or not key(rty) or
                    key(self.slot_types.get('__ret')) != key(rty)):
                return list(args[:m2.param_count + int(not m2.is_static)])
        prepared = list(args[:4])
        prepared.extend(['_'] * (4 - len(prepared)))
        for k, reg in enumerate(ARG_XMM):
            e = self.regs.get(reg)
            if e is not None and e.text and not e._unk:
                self._xmm_pending.append((k, e))
        out = self._positional_args(prepared, m2, rty, arg_exprs, tail=True, direct_target=direct_target)
        out = self._materialize_float_lanes(out, arg_exprs, m2, rty)
        if sret:
            out = out[1:]
        return out

    def _direct_base_target(self, target, mi, receiver):
        """A direct call or jump to the overridden slot bypasses virtual dispatch.

        Only use C# base lookup when the immediate parent declares the sole
        target and the emitted invocation cannot pick another overload.
        """
        return (self.il.addr_candidates.get(target) == [('method', mi)] and
                self.meta.methods[mi].addr == target and self._base_slot_matches(mi, receiver))

    def _base_slot_matches(self, mi, receiver, *, inherited=False):
        """Would `base.M` select this exact slot/signature from the parent?"""
        caller = getattr(self, '_current_method', None)
        owner = getattr(self, '_current_td', None)
        callee = self.meta.methods[mi]
        if (caller is None or owner is None or caller.name != callee.name or
                caller.is_static or callee.is_static or not (caller.flags & 0x40) or
                caller.flags & (0x100 | 0x400 | 0x800) or not (callee.flags & 0x40) or
                callee.flags & (0x400 | 0x800) or (callee.flags & 7) not in (4, 5, 6) or
                caller.generic_container != -1 or callee.generic_container != -1 or
                caller.slot == 0xffff or caller.slot != callee.slot or '.' in callee.name or
                caller.return_type != callee.return_type or caller.param_count != callee.param_count):
            return False
        if (receiver is None or receiver._unk or receiver.kind != 'obj' or receiver.text != 'this' or
                not receiver.ty or self.il._type_enum(receiver.ty) != 0x12 or receiver.ty[1] & (1 << 29) or
                receiver.ty[0] != owner.index or caller.declaring != owner.index or
                owner.generic_container != -1 or not 0 <= owner.parent < len(self.il.types)):
            return False
        parent = self.il.types[owner.parent]
        if not 0 <= callee.declaring < len(self.meta.typedefs) or callee.declaring == owner.index:
            return False
        seen = {owner.index}
        while (parent and self.il._type_enum(parent) == 0x12 and not parent[1] & (1 << 29) and
               0 <= parent[0] < len(self.meta.typedefs) and parent[0] not in seen):
            if parent[0] == callee.declaring:
                break
            if not inherited: return False
            mid = self.meta.typedefs[parent[0]]
            if (mid.is_valuetype or mid.flags & 0x20 or mid.generic_container != -1 or
                    self.il.vtable_method(mid.index,caller.slot) != mi or declares_member_name(self.il,mid,callee.name) or
                    not 0 <= mid.parent < len(self.il.types)):
                return False
            seen.add(mid.index)
            parent = self.il.types[mid.parent]
        else:
            return False
        base = self.meta.typedefs[callee.declaring]
        if (base.generic_container != -1 or base.flags & 0x20 or
                self.il.vtable_method(owner.index, caller.slot) != caller.index or
                self.il.vtable_method(base.index, caller.slot) != mi):
            return False
        params = self.meta.method_params(caller)
        return (len(params) == caller.param_count and
                [p.type for p in params] == [p.type for p in self.meta.method_params(callee)] and
                sum(self.meta.methods[i].name == callee.name for i in self.meta.type_methods(base)) == 1)

    def _materialize_float_lanes(self, out, arg_exprs, m2, rty):
        """Render GPR `?` args with byte-proven float lanes as composites.

        Shared by tails and resolved direct calls (same ri walk
        `_hint_arg_types`/`_positional_args` use, so receivers and
        hidden sret buffers keep their skip): a slot holding an unknown
        rendering over byte-proven float lanes materializes the
        composite at a closed all-float vector slot (67525 saturate).
        Width-4 renders the literal, width-8 the house `(float2)(l0,l1)`
        for Unity.Mathematics.float2 only. Instance/sret/stack/byref/
        double/open/unresolved/uncovered/part-less/text-mismatched all
        decline; the 80548 integer carries decline by construction.
        """
        base = 0 if m2.is_static else 1
        try:
            if self.il.returns_sret(rty):
                base += 1
        except Exception:
            pass
        try:
            params = self.meta.method_params(m2)
        except Exception:
            return out
        for pi, p in enumerate(params):
            pos = base + pi
            if pos > 3 or pos >= len(out) or pos >= len(arg_exprs):
                continue
            if (out[pos] or '').strip() not in ('?', '_', 'unknown'):
                continue
            pty = self.il.types[p.type] \
                if 0 <= p.type < len(self.il.types) else None
            if pty is None or ((pty[1] >> 29) & 1):
                continue
            te = self.il._type_enum(pty)
            width = None
            tname = None
            if te == 0x0c:
                width = 4
            elif te == 0x11:
                td = self._td_of(pty)
                chain = self.il.instance_field_chain(td) \
                    if td is not None else None
                if not chain:
                    continue
                offs = sorted(chain)
                try:
                    width = self.il._sf_field_size(pty, 0)
                except Exception:
                    width = None
                if width == 4 and offs != [0x10]:
                    continue
                if width == 8 and offs != [0x10, 0x14]:
                    continue
                if width not in (4, 8):
                    continue
                fts = []
                for _off in offs:
                    _ti = chain[_off][1]
                    _ft = self.il.types[_ti] \
                        if 0 <= _ti < len(self.il.types) else None
                    fts.append(self.il._type_enum(_ft)
                               if _ft is not None else None)
                if any(_f != 0x0c for _f in fts):
                    continue
                if width == 8:
                    _ttd = self.meta.typedefs[td] \
                        if 0 <= td < len(self.meta.typedefs) else None
                    if _ttd is None or _ttd.namespace != 'Unity.Mathematics' \
                            or _ttd.name != 'float2':
                        continue
                    tname = 'float2'
            else:
                continue
            e = arg_exprs[pos]
            if e is None or getattr(e, '_unk', False):
                continue
            if (e.text or '') != out[pos]:
                continue
            lanes = self._float_lane_texts(e, width)
            if lanes is None:
                continue
            out[pos] = lanes[0] if width == 4 \
                else '(%s)(%s, %s)' % (tname, lanes[0], lanes[1])
        return out

    def _float_lane_texts(self, e, width):
        """Float-suffixed lane texts covering [0, width), else None.

        Consumer-side SIMD recovery: lanes must come from byte-proven
        parts; integer-tainted values (80548: PSRLDQ-popped sources,
        GPR-binop rebuilds that drop parts) carry none and decline.
        """
        if e is None or getattr(e, '_unk', False):
            return None
        if width == 4:
            spans = [(0, 4)]
        elif width == 8:
            spans = [(0, 4), (4, 4)]
        else:
            return None
        f32 = (0, 0x0c << 16)
        out = []
        for off, sz in spans:
            try:
                v = self._piece_value(e, off, sz, f32)
            except Exception:
                return None
            if v is None or not (v.text or '').endswith(('f', 'F')):
                return None
            out.append(v.text)
        return out

    _HEAP_READ = re.compile(r'\.[A-Za-z_<>]|\[|\*\(')

    def _reads_storage(self, e, lv):
        """A call can change every reachable object. Different receivers, indices
        and byref parameters can also denote the same location on a store."""
        if not e or not e.text or e._unk or e.text.startswith('&'):
            return False
        text = e.text
        if getattr(e, '_byval_addr', False):
            return False
        if lv and lv in text and _mentions(text, lv):
            return True
        if (e.kind not in ('int', 'float', 'arr', 'obj', 'str', 'local') or
                not e.ty or text.startswith(('new ', '"', "'")) or
                text.startswith('typeof(') and self._bare_typeof_target(text)):
            return False
        if lv and e.kind == 'obj' and self.il._type_enum(e.ty) == 17 and (
                lv.startswith(text + '.') or '.' in text and '.' + text.rpartition('.')[2] + '.' in lv or
                '[' in text and '[' in lv):
            return True
        refs = getattr(self, '_ref_params', ())
        if lv and lv not in refs and '.' not in lv and '[' not in lv and not lv.startswith('*('):
            return False
        if any(name in text and _mentions(text, name) for name in refs):
            return True
        if not self._HEAP_READ.search(text):
            return False
        code = mask_literals(text, False)[0]
        if not lv or lv in refs:
            return bool(self._HEAP_READ.search(code))
        if lv.startswith('*('):
            # Keep raw pointer aliases and references through the same base.
            parts = getattr(self, '_lv_raw_parts', None)
            return '*(' in code or bool(parts and _mentions(text, parts[0]))
        if lv.endswith(']'):
            return '[' in code
        return '.' + lv.rpartition('.')[2] in code

    def _kill_one(self, e, lv, seen):
        """Save shared reads once, including live lanes hidden by a scalar display."""
        if e is None or e._unk and not e._slice and not getattr(e, '_parts', None):
            return e
        sl = e._slice
        if (sl and sl[0] is not e and sl[0].ty and sl[0].kind == 'obj' and
                self.il._type_enum(sl[0].ty) == 17 and (self.il._sf_field_size(sl[0].ty, 0) or 0) > 16):
            # Several registers may still hold bytes of the same pre-store struct.
            root = self._kill_one(sl[0], lv, seen)
            if root is not sl[0]:
                return self._fragment(root, sl[1], sl[2])
            if root.text.isidentifier() and root.text in getattr(self, '_var_types', {}):
                return e
        parts = getattr(e, '_parts', None)
        if parts:
            if e in seen:
                return seen[e]
            saved = [(lo, self._kill_one(value, lv, seen), off, n) for lo, value, off, n in parts]
            if saved == parts:
                return e
            t = self._copy_expr(e)
            t._parts = saved
            t._slice = None
            lo, low, off, _ = parts[0]
            if not lo and not off and low.text == e.text and saved[0][1] is not low:
                t.text, t._prec = saved[0][1].text, None
            seen[e] = t
            return t
        if not self._reads_storage(e, lv):
            return e
        if e in seen:
            return seen[e]
        key = e.text, e.kind, e.ty
        prior = seen.get(key)
        if prior is not None and same_value(prior[0], e):
            seen[e] = prior[1]
            return prior[1]
        v = self.new_var()
        if isinstance(e.ty, tuple) and e.kind != 'ptr':
            if _is_unresolved_gp(e.ty):
                self._gp_blocked.add(v)
            else:
                vt = getattr(self, '_var_types', None)
                if vt is None:
                    vt = self._var_types = {}
                vt.setdefault(v, e.ty)
        self.emit(0, 'var %s = %s;' % (v, strip_outer(e.text)), None)
        t = Expr(v, e.ty, e.kind, e.recv)
        # The saved scalar retains its method and array identities, never a
        # slice or predicate that could read the original storage again.
        t._mi, t._usg_idx = e._mi, e._usg_idx
        t._newarr, t._arr_klass, t._dry_proof = e._newarr, e._arr_klass, e._dry_proof
        seen[key] = e, t
        seen[e] = t
        return t

    def _kill_stale(self, lv=None):
        """Freeze reads before an overlapping write, or a call when lv is None."""
        seen = {}
        for reg, value in self.regs.items():
            if reg == '!flags' or value is None or value._unk and not value._slice and not getattr(value, '_parts', None):
                continue
            saved = self._kill_one(value, lv, seen)
            if saved is not value:
                if reg.startswith('!mem:'):
                    saved = self._fragment(saved, 0, int(reg.rsplit(':', 1)[1]))
                self.regs[reg] = saved
        for name, value in getattr(self, 'stack_values', {}).items():
            self.stack_values[name] = self._kill_one(value, lv, seen)
        if not self.flags:
            return
        if self.flags is getattr(self, '_carried_flags', None):
            # A predecessor already evaluated this comparison. Repeating a
            # mutable read in the successor cannot prove the original flags.
            if any(self._reads_storage(e, lv) for e in self.flags):
                self.flags = None
            return
        # This is not a new flag setter. Preserve its mnemonic and lane.
        self._flags = tuple(self._kill_one(e, lv, seen) for e in self.flags)
        if self._flags_inputs and (not lv or any(lv in text for text in self._flags_inputs)):
            self._flags_inputs = None

    def _recv_is_vt(self, base: Expr) -> bool:
        """True when base's (hinted) type is a value type -- its
        field chain offsets carry the 0x10 boxed header, and it has
        no object header to load a klass from."""
        ty = base.ty
        if ty is None and base.text and getattr(self, '_type_hints', None):
            ty = self._type_hints.get(base.text)
        td_idx = self._td_of(ty)
        return td_idx is not None and self.meta.typedefs[td_idx].is_valuetype

    def _field_receiver(self, text, td_index, offset):
        """A hidden field needs its declaring class even on an exact offset hit."""
        owner = getattr(self.il, '_hidden_fields', {}).get((td_index, offset))
        recv = _recv_fold(text)
        if owner is None:
            return recv
        if text == 'this' and self.il.base_chain_tds(td_index)[1] == owner:
            return 'base'
        if self.meta.typedefs[owner].generic_container != -1:
            return None
        return '((%s)%s)' % (self.il.type_name((owner, 0x12 << 16)), recv)

    def _vtable_entry(self, ins):
        """The two pointers of a VirtualInvokeData share the same klass and slot.
        Reading either pointer is bookkeeping, not a second rendering of the receiver.
        """
        disp = ins.memory_displacement
        if (not KLASS_VTABLE <= disp < KLASS_VTABLE + 16 * 0x10000 or disp % 8 or
                ins.memory_index or ins.has_segment_prefix or _reg_size(ins.memory_base) != 8 or
                MemorySizeExt.size(ins.memory_size) != 8):
            return None
        klass = dict.get(self.regs, reg_name(ins.memory_base))
        if not klass or klass._unk or klass.kind != 'klass':
            return None
        slot, off = divmod(disp - KLASS_VTABLE, 16)
        if off:
            value = Expr('*(%s %s)' % (klass.text, disp_add(disp)), None, 'vtinfo', klass.recv)
        else:
            value = Expr('%s.vtable[%d]' % (klass.text, slot), None, 'vtmethod', klass.recv)
        value._vslot = klass, slot
        return value

    def _field_expr(self, base: Expr, disp: int, size: int, elem_fold=False) -> Expr:
        _ifm = getattr(base, '_ifm', None)
        if _ifm is not None and len(_ifm) == 4 and disp in (0, 8) and size == 8:
            # fix 139: VirtualInvokeData.{methodPtr, method} of a resolved
            # interface slot; `_call` renders `call reg` through the first,
            # the second is the hidden MethodInfo the arity trim drops.
            # Neither may bind a temp when it rides an argument register.
            pe = Expr('*(%s %s)' % (base.text, disp_add(disp)), None, 'ptr')
            pe._ifm = _ifm + ('methodPtr' if disp == 0 else 'method',)
            pe._no_bind = True
            return pe
        if size == 8 and getattr(self, '_xor_twin_loads', None) \
                and getattr(self, '_cur_ip', None) in self._xor_twin_loads:
            # proved packed-xor twin lane (double3 negate): the
            # packed twins keep member sugar, the scalar lane stays
            # a raw deref -- refining it also mistypes its store.
            return Expr('*(%s %s)' % (base.text, disp_add(disp)), None, 'ptr')
        if base.kind == 'ptr' and (base.text or '').startswith('&'):
            # &s_N addressing a typed valuetype slot (the sret buffer
            # echoed in RAX after a struct-return call): member loads
            # and stores read the slot's struct fields, not raw byte
            # offsets -- normalize onto the kind-'local' slot path
            nm = base.text[1:]
            sty = self.slot_types.get(nm)
            if sty is not None:
                std_idx = self._td_of(sty)
                if std_idx is not None and self.meta.typedefs[std_idx].is_valuetype:
                    # an access WIDER than the member it starts at spans
                    # more than one field (`movsd [rcx],xmm0` writes
                    # Vector3.x AND .y): naming only the first member
                    # silently drops the rest, so keep the raw deref
                    _fm = self.il.instance_field_chain(std_idx)
                    _fe = _fm.get(disp + 0x10) if _fm else None
                    _fsz = None
                    if _fe is not None and hasattr(self.il, '_sf_field_size'):
                        _fti = _fe[1]
                        _fsz = self.il._sf_field_size(
                            self.il.types[_fti] if 0 <= _fti < len(self.il.types)
                            else None, 0)
                    if _fsz is not None and size and size > _fsz:
                        return Expr('*(%s %s)' % (base.text, disp_add(disp)), None, 'ptr')
                    base = Expr(nm, sty, 'local')
        if base.kind == 'byref' and base.ty and base.ty[1] & (1 << 29):
            target = (base.ty[0], base.ty[1] & ~(1 << 29))
            td = self._td_of(target)
            if td is None or not self.meta.typedefs[td].is_valuetype:
                return Expr('*(%s %s)' % (base.text, disp_add(disp)), None, 'ptr')
            base = Expr(base.text.removeprefix('&'), target, 'local')
        if base.kind == 'obj' and disp == 0 and size == 8 and not self._recv_is_vt(base):
            # klass pointer load: mov rax,[obj] -- never for a value
            # type receiver: an unboxed struct has no header, [r+0]
            # is its first field
            ke = self._mk('%s.getClass()' % _recv_fold(base.text), base.ty, 'klass')
            ke.recv = base
            return ke
        if base.kind == 'usage':
            slot = getattr(base, '_usage_slot', None)
            if elem_fold and slot is not None and not disp and size == 8:
                usage = self.il.decode_slot(slot)
                if usage:
                    return self._usage_value(usage)
            return Expr('*(%s %s)' % (base.text, disp_add(disp)), None, 'ptr')
        if base.kind == 'klass':
            if disp == KLASS_STATIC_FIELDS:
                se = Expr('%s.__static_fields' % base.text, base.ty, 'sfblob')
                if getattr(base, '_td', None) is not None:
                    se._td = base._td
                return se
            km = self._klass_member(disp)
            if km != '%#x' % disp:
                member = '%s.%s' % (base.text, km)
                if km == 'typeHierarchyDepth' and size == 1:
                    return Expr(member, (0, 5 << 16), 'int')
                if km == 'initialized' and size == 4:
                    return Expr(member, _INT_TY, 'int')
                return Expr(member, base.ty, 'kmember')
            return Expr('*(%s %s)' % (base.text, disp_add(disp)), None, 'ptr')
        if base.kind == 'sfblob':
            td_idx = self._td_of(base.ty)
            if td_idx is None:
                # 71c: the owner type stamped at usage-slot decode time
                # -- the only witness when the typeof Expr's own .ty
                # could not be derived (BSS runtime-cache cells).
                td_idx = getattr(base, '_td', None)
            nm = None
            fty = None
            if td_idx is not None:
                # fix 72: static_off_path resolves an inner component
                # through the owning static field's own value type
                # (unboxed blob storage) where the raw base-offset map
                # missed -- zeroVector.z, upVector.y, matrix elements.
                ent = self.il.static_off_path(td_idx, disp,
                                                base.ty)
                if ent is not None:
                    # fix 74: the second element is the field's
                    # Il2CppType tuple itself (a substituted
                    # genericinst field has no field-table index)
                    nm, fty = ent
            if nm:
                fte = self.il._type_enum(fty)
                fkind = 'arr' if fte in (0x1d, 0x14) else (
                    'str' if fte == 0x0e else (
                        'float' if fte in (0x0c, 0x0d) else (
                            'obj' if fte >= 0x10 else 'int')))
                owner = base.text.replace('.__static_fields', '')
                if owner.startswith('typeof(') and owner.endswith(')'):
                    owner = owner[7:-1]
                return Expr('%s.%s' % (owner, nm), fty, fkind)
            return Expr('%s.__static_%x' % (base.text, disp), None, 'obj')
        if base.kind == 'local' and base.text in self.slot_types:
            # a typed stack slot (&s_N given to a byref/sret) resolves its
            # struct members; chain offsets carry the 0x10 header
            sty = self.slot_types[base.text]
            std_idx = self._td_of(sty)
            if std_idx is not None and self.meta.typedefs[std_idx].is_valuetype:
                fm = self.il.instance_field_chain(std_idx)
                if fm is not None and (disp + 0x10) in fm:
                    name, ti = fm[disp + 0x10]
                    ty = self.il.types[ti]
                    return Expr('%s.%s' % (_recv_fold(base.text), name), ty, self._ty_kind(ty))
        ty = base.ty
        text = base.text
        # type inference, live: a bare temp hinted by an earlier call/store
        # resolves this deref to a real member instead of *(tok + 0x18)
        if ty is None and text and getattr(self, '_type_hints', None):
            ty = self._type_hints.get(text)
        if disp >= 0x10 and base.kind == 'obj' and getattr(self, '_cast_narrow', None):
            narrowed = self._cast_narrow.get(base)
            if narrowed and narrowed != ty:
                target = narrowed[0]
                field = (self.il.instance_field_chain(target) or {}).get(disp)
                if (field and 0 <= field[1] < len(self.il.types) and
                        self.il._sf_field_size(self.il.types[field[1]], 0) == size and
                        self.meta.typedefs[target].flags & 0x18 != 0x10):
                    ty = narrowed
                    text = '(%s)%s' % (self.il.type_name(ty), text)
        # arrays
        if base.kind == 'arr':
            if disp == 0x18 and size in (4, 8):
                return Expr('%s.Length' % _recv_fold(text), _INT_TY, 'int')
            if disp >= 0x20:
                ety = self._elem_type(base.ty)
                # the index divides by the ELEMENT STRIDE, never the
                # access width: an 8-byte read from [arr+0x2c] of a
                # 12-byte Vector3 element is element 1, not element 4.
                # An unknown stride or a mid-element offset keeps the
                # raw deref instead of a plausible-wrong index.
                _sf = getattr(self.il, '_sf_field_size', None)
                stride = _sf(ety, 0) if (_sf is not None and ety is not None) else None
                if stride and stride > 0 and self.il._type_enum(base.ty) == 0x1d and not base.ty[1] & (1 << 29):
                    index, inner = divmod(disp - 0x20, stride)
                    item = self._array_item(base, ety, hex(index), stride, inner, size if elem_fold else None)
                    if item is not None:
                        return item
                return Expr('*(%s %s)' % (text, disp_add(disp)), None, 'ptr')
        if base.kind == 'str':
            if disp == 0x10 and size == 4:
                return Expr('%s.Length' % _recv_fold(text), _INT_TY, 'int')
            if 0x14 <= disp < 0x100000 and not disp % 2 and size == 2:
                return Expr('%s[%d]' % (_recv_fold(text), (disp - 0x14) // 2), (0, 3 << 16), 'int')
        # instance fields by type offsets (whole inheritance chain).
        # A PTR/BYREF base (a typed native pointer -- `SimulationMessage*
        # obj10` off Allocate's typed return; ground truth BabyDoll.
        # Rpc_ChangeHittableHealth 0x18060A690) resolves members through
        # its POINTEE. Unwrap HERE, at the member-resolution site, not in
        # _td_of (which feeds receiver folding and vtable dispatch, where
        # a pointer must not silently act as its pointee). An unmanaged T*
        # to a value type targets UNBOXED data (Allocate allocates
        # capacity + sizeof(T): the struct sits at raw 0, payload after),
        # so it shares the local-slot boxed-offset convention (disp+0x10);
        # a T* to a class targets the object and uses raw disp. Pointer
        # members render `->`; offsets past the struct (variable-length
        # payload) miss the chain and keep the honest raw deref.
        _ptr_base = ty is not None and self.il._type_enum(ty) in (0x0f, 0x10)
        td_idx = None
        if _ptr_base:
            _pt = self.il.type_from_ptr(ty[0])
            td_idx = self._td_of(_pt) if _pt is not None else None
        if td_idx is None:
            td_idx = self._td_of(ty)
        if td_idx is not None:
            chain = self.il.instance_field_chain(td_idx)
            if chain:
                _vt = self.meta.typedefs[td_idx].is_valuetype
                _sep = '->' if _ptr_base else '.'
                if not _vt and disp in chain:
                    fname, ftype_idx = chain[disp]
                    fty0 = self.il.types[ftype_idx] if 0 <= ftype_idx < len(self.il.types) else None
                    fty = self._recv_member_ty(td_idx, ty, fty0)
                    fte = self.il._type_enum(fty if fty is not None else fty0)
                    fkind = 'arr' if fte in (0x1d, 0x14) else (
                        'str' if fte == 0x0e else (
                            'float' if fte in (0x0c, 0x0d) else (
                            'obj' if fte >= 0x10 else 'int')))
                    receiver = self._field_receiver(text, td_idx, disp)
                    if receiver is None or _ptr_base and receiver != _recv_fold(text):
                        return Expr('*(%s %s)' % (text, disp_add(disp)), None, 'ptr')
                    fe = Expr('%s%s%s' % (receiver, _sep, fname), fty, fkind)
                    if fte == 0x11 and size and size < 8:
                        scalar = self._register_field(fe, size)
                        if scalar:
                            return scalar
                    if fname == 'invoke_impl' and self._delegate_invoke_method(ty) is not None:
                        fe.kind = 'delegate_impl'
                        fe.recv = base
                    return fe
                if _vt and (disp + 0x10) in chain:
                    fname, ftype_idx = chain[disp + 0x10]
                    fty0 = self.il.types[ftype_idx] if 0 <= ftype_idx < len(self.il.types) else None
                    fty = self._recv_member_ty(td_idx, ty, fty0)
                    fte = self.il._type_enum(fty if fty is not None else fty0)
                    fkind = 'arr' if fte in (0x1d, 0x14) else ('obj' if fte >= 0x10 else 'int')
                    if _ptr_base and fte in (0x0c, 0x0d):
                        fkind = 'float'
                    elif _ptr_base and fte == 0x0e:
                        fkind = 'str'
                    return Expr('%s%s%s' % (_recv_fold(text), _sep, fname), fty, fkind)
        if elem_fold and size == 8 and disp == KLASS_ELEMENT_CLASS and base.kind == 'ptr':
            # element klass of a newarr-proven array: [arrklass+0x40] is
            # Il2CppClass.element_class. The provenance was captured when
            # the klass pointer was loaded ([arr+0] below); the fold fires
            # only on the load path, so stores, LEA and CMP keep today's
            # raw spelling. A proved node renders `typeof(E)`, which the
            # existing IsInst fold in `_call` turns into `obj as E`.
            ak = getattr(base, '_arr_klass', None)
            if ak is not None:
                en = self._elem_klass_name(ak[0], ak[1])
                if en is not None:
                    return Expr('typeof(%s)' % en[0], en[1], 'klass')
        e = Expr('*(%s %s)' % (text, disp_add(disp)), None, 'ptr')
        if elem_fold and size == 8 and base.kind == 'arr' and disp == 0:
            # klass-pointer load off a managed array (Il2CppArray.klass is
            # at offset 0): record the array's type and newarr-exactness
            # for the +0x40 fold above. The effective proof covers a
            # dry-vintage array base too (loop-carried arrays read dry
            # end_states). Provenance only -- the text, kind and type
            # this returns are byte-identical to today's.
            pt = _merge_arr_proof(base)
            e._arr_klass = (pt if pt is not None else base.ty, pt is not None)
        return e

    def _array_item(self, array, element, index, stride, offset, size):
        """Require a whole element or one complete field of a sequential value type."""
        text = '%s[%s]' % (_recv_fold(array.text), index)
        if not offset and (size is None or size == stride):
            return Expr(text, element, self._ty_kind(element))
        field = self._array_field(element, stride, offset, size)
        if not field:
            return None
        name, ty = field
        return Expr(text + '.' + name, ty, self._ty_kind(ty))

    def _array_field(self, element, stride, offset, size):
        if (not size or offset + size > stride or self.il._type_enum(element) != 0x11
                or not 0 <= element[0] < len(self.meta.typedefs)):
            return None
        td = self.meta.typedefs[element[0]]
        if (not td.is_valuetype or getattr(td, 'is_enum', False) or getattr(td, 'flags', 0) & 0x18 == 0x10
                or getattr(td, 'generic_container', -1) != -1):
            return None
        row = (self.il.instance_field_chain(element[0]) or {}).get(16 + offset)
        if not row or not 0 <= row[1] < len(self.il.types):
            return None
        ty = self.il.types[row[1]]
        if not ty or ty[1] & (1 << 29) or self.il._sf_field_size(ty, 0) != size:
            return None
        return row[0], ty

    def _elem_type(self, ty):
        """Element type of an szarray/multidim type tuple."""
        if not isinstance(ty, tuple):
            return None
        te = (ty[1] >> 16) & 0xFF
        if te == 0x14:
            return self.il._array_element_rank(ty[0])[0]
        if te == 0x1d:
            return self.il.type_from_ptr(ty[0])
        return None

    def _elem_klass_name(self, arr_ty, exact):
        """`(name, ety)` for `[arrklass+0x40]` at an IsInst site, else None.

        Soundness rests on exactness: array covariance lets an `E[]`-typed
        local hold a `D[]` (D : E) at runtime, in which case element_class
        is D, not E. Only a same-method newarr (`exact`, from `_newarr`)
        fixes the runtime klass to exactly E[], so params, fields, statics
        and `as`-refinements all decline here. The element itself must be
        directly nameable too: a reference type (C# `as` is illegal on
        value types), closed (no VAR/MVAR), and not System.Object (an `as
        object` fold is noise, and `type_name` also spells its own
        fallback as `object`). Closed generic classes need their own
        argument proof. Nested arrays decline.
        """
        if not exact:
            return None
        ety = self._elem_type(arr_ty)
        if ety is None:
            return None
        te = self.il._type_enum(ety)
        if te == 0x0e:
            return (self.il.type_name(ety), ety)
        if te == 0x15:
            return self._geninst_as_target(ety)
        if te not in (0x11, 0x12):
            return None
        td = self._td_of(ety)
        if td is None:
            return None
        tdt = self.meta.typedefs[td] \
            if 0 <= td < len(self.meta.typedefs) else None
        if tdt is None or tdt.is_valuetype or tdt.is_enum:
            return None
        try:
            nm = self.il.type_name(ety)
        except Exception:
            return None
        if not nm or nm in ('object', 'System.Object') \
                or nm.startswith('object<') or '(' in nm or ')' in nm:
            return None
        return (nm, ety)

    def _geninst_as_target(self, ety):
        """`(name, ety)` for a closed generic-instance class element.

        Slice 1 of the IsInst remainder (see `_elem_klass_name`):
        landing-9's newarr proof fixes the array's runtime klass to
        exactly `E[]`, so `[klass+0x40]` is definitionally `E` and
        `isinst(obj, E)` renders `obj as E`. The gate admits only
        closed instantiations of non-valuetype, non-enum definitions
        with a nameable spelling; everything else keeps the honest
        marker (open VAR/MVAR, unreadable args, nested-definition
        bases, `Nullable<T>` and other valuetypes by construction,
        `object`, paren spellings, nested arrays).
        """
        if self._open_generic(ety):
            return None
        td = self._td_of(ety)
        tdt = self.meta.typedefs[td] \
            if td is not None and 0 <= td < len(self.meta.typedefs) else None
        if tdt is None or tdt.is_valuetype or tdt.is_enum:
            return None
        try:
            nm = self.il.type_name(ety)
        except Exception:
            return None
        if not nm or nm in ('object', 'System.Object') \
                or nm.startswith('object<') or '(' in nm or ')' in nm:
            return None
        return (nm, ety)

    def _open_generic(self, ty, depth=0):
        """True if VAR/MVAR (0x13/0x1e) occurs in `ty` at any depth."""
        if depth > 8:
            return True
        if ty is None:
            return True
        if not isinstance(ty, tuple) or len(ty) != 2:
            return False
        te = self.il._type_enum(ty)
        if te in (0x13, 0x1e):
            return True
        if te == 0x15:
            # unreadable args (no bin/va2off in test doubles, corrupt
            # rows) decline: openness is unprovable, never assumed.
            try:
                args = self._generic_class_args(ty)
            except Exception:
                return True
            if not args:
                return True
            return any(self._open_generic(a, depth + 1) for a in args)
        if te in (0x1d, 0x14):
            inner = self._elem_type(ty)
            if inner is None:
                return True
            return self._open_generic(inner, depth + 1)
        if te in (0x0f, 0x10):
            inner = self.il.type_from_ptr(ty[0])
            if inner is None:
                return True
            return self._open_generic(inner, depth + 1)
        return False

    def _is_byte_ptr_ty(self, ty) -> bool:
        """A genuine metadata `byte*` tuple (PTR-to-U1), reused for
        untyped payload cursors -- never fabricated, so type_name
        spells `byte*` through the ordinary declaration path."""
        if not isinstance(ty, tuple) or self.il._type_enum(ty) != 0x0f:
            return False
        try:
            inner = self.il.type_from_ptr(ty[0])
        except Exception:
            return False
        return self.il._type_enum(inner) == 0x05

    def _byte_ptr_ty(self):
        """First metadata `byte*` row, cached per Lifter instance
        (binary-local, like all lifter state). None when the binary
        declares no byte pointer -- callers keep today's spelling."""
        if not hasattr(self, '_byte_ptr_cache'):
            self._byte_ptr_cache = next((t for t in self.il.types if self._is_byte_ptr_ty(t)), None)
        return self._byte_ptr_cache

    def _is_byte_cursor(self, e) -> bool:
        """A bound `(byte*)P + N` payload cursor declares `byte*`.
        Arithmetic on byte* is always byte-exact, so the declaration
        is honest where a scaled T* spelling would invent semantics
        (see _bind). Other pointer temps stay `object`."""
        return e is not None and e.kind == 'ptr' \
            and self._is_byte_ptr_ty(e.ty)

    def _test_is_value(self, value):
        if value is None:
            return False
        ty = value.ty
        if ty is None:
            ty = getattr(self, '_type_hints', {}).get(value.text)
        if ty is not None:
            te = self.il._type_enum(ty)
            if te in (0x11, 0x18, 0x19):
                try:
                    tn = self.il.type_name(ty)
                except Exception:
                    tn = ''
                if tn in ('System.IntPtr', 'System.UIntPtr'):
                    return False
            if te == 0x11:
                return True
            return te in range(0x02, 0x0e) or te in (0x18, 0x19)
        return False

    def _ty_kind(self, ty):
        te = self.il._type_enum(ty) if ty else 0
        if te in (0x1d, 0x14):
            return 'arr'
        if te == 0x0e:
            return 'str'
        if te in (0x0c, 0x0d):
            return 'float'
        if te >= 0x10:
            return 'obj'
        return 'int'

    def _td_of(self, ty):
        """TypeDef for CLASS/VALUETYPE/OBJECT or GENERICINST-of-class."""
        if ty is None:
            return None
        data, bits = ty
        te = (bits >> 16) & 0xFF
        if te in (0x11, 0x12):
            return data if 0 <= data < len(self.meta.typedefs) else None
        if te == 0x1c:
            find_object = getattr(self.il, '_system_object_td', None)
            return find_object() if find_object is not None else None
        if te in (0x15, 0x16):
            return self.il.td_of_ty(ty)
        return None

    def _delegate_invoke_method(self, ty):
        """Return the MethodDef row for a delegate type's Invoke method."""
        td_idx = self._td_of(ty)
        if td_idx is None:
            return None
        td = self.meta.typedefs[td_idx]
        for mi in range(td.method_start, td.method_start + td.method_count):
            if 0 <= mi < len(self.meta.methods):
                m = self.meta.methods[mi]
                if m.name == 'Invoke' and not m.is_static:
                    return mi
        return None

    def _type_param_owners(self, ty, out, depth=0):
        """Fix 133b: collect the generic-container owner of every VAR in
        `ty` into `out`; False when an MVAR occurs or a shape is
        unreadable (the caller then declines)."""
        if depth > 8 or ty is None or not isinstance(ty, tuple) or len(ty) != 2:
            return False
        te = self.il._type_enum(ty)
        if te == 0x1e:
            return False
        if te == 0x13:
            gi = ty[0]
            if not (0 <= gi < len(self.meta.generic_parameters)):
                return False
            out.add(self.meta.generic_parameters[gi][0])
            return True
        if te == 0x15:
            args = self._generic_class_args(ty)
            if not args:
                return False
            return all(self._type_param_owners(a, out, depth + 1) for a in args)
        if te in (0x1d, 0x14):
            return self._type_param_owners(self._elem_type(ty), out, depth + 1)
        if te in (0x0f, 0x10):
            return self._type_param_owners(self.il.type_from_ptr(ty[0]), out, depth + 1)
        return True

    def _recv_member_ty(self, td_idx, recv_ty, fty):
        """Fix 133b: a member's field type as seen through its receiver.

        Closed field types pass through. An open one (`T[]`) is kept
        only when all its parameters belong to the receiver typedef's
        own container: closed through a GENERICINST receiver's
        arguments, or left in scope for the definition's own `this`.
        Otherwise None -- the member keeps its name, not a foreign `T`.
        """
        try:
            if fty is None or not self._open_generic(fty):
                return fty
            owners = set()
            if not self._type_param_owners(fty, owners) or not owners:
                return None
            gc = self.meta.typedefs[td_idx].generic_container
            if gc < 0 or owners != {gc}:
                return None
            if recv_ty is None or self.il._type_enum(recv_ty) != 0x15:
                return fty
            args = self._generic_class_args(recv_ty)
            if not args or any(a is None for a in args):
                return None
            if self.il._type_enum(fty) == 0x1d and not (fty[1] >> 29) & 1:
                se = self.il._subst_closed(self.il.type_from_ptr(fty[0]), tuple(args), None)
                row = self._closed_szarray_row(se)
                if row is None and se is not None and self._is_ref_elem(se):
                    row = self._closed_szarray_row((0, 0x1c << 16))
                return row
            return self.il._subst_closed(fty, tuple(args), None)
        except Exception:
            return None

    def _is_ref_elem(self, ty):
        """Fix 133b: a non-byref reference type (class, string, object,
        array, class GENERICINST) -- covariant into `object[]`."""
        if ty is None or (ty[1] >> 29) & 1:
            return False
        te = self.il._type_enum(ty)
        if te in (0x0e, 0x12, 0x1c, 0x1d, 0x14):
            return True
        if te == 0x15:
            return not self._byval_struct(ty)
        return False

    def _closed_szarray_row(self, elem):
        """Fix 133b: the binary's non-byref SZARRAY row whose element is
        structurally `elem` (closed), else None. Index built once."""
        if elem is None:
            return None
        ek = self.il._closed_type_key(elem)
        if ek is None:
            return None
        idx = self.il.__dict__.get('_szarray_by_elem')
        if idx is None:
            idx = {}
            for t in self.il.types:
                if not t or ((t[1] >> 16) & 0xFF) != 0x1d or (t[1] >> 29) & 1:
                    continue
                try:
                    k = self.il._closed_type_key(self.il.type_from_ptr(t[0]))
                except Exception:
                    k = None
                if k is not None:
                    idx.setdefault(k, t)
            self.il.__dict__['_szarray_by_elem'] = idx
        return idx.get(ek)

    def _generic_class_args(self, ty):
        return self.il._generic_inst_args(ty) if ty and self.il._type_enum(ty) == 0x15 else None

    def _proved_struct_home(self, info, args, rty):
        """(slot, type) for a proved-generic struct home, else None.

        A closed valuetype instantiation passed by hidden pointer proves
        the home's content: for an instance method RCX is this-or-buffer
        and for a struct return RCX is the buffer -- in both cases args[0]
        names the struct home when it spells `&s_N` (23762: the
        enumerator homes fed to GetEnumerator/MoveNext/Dispose, whose
        MethodRef slots prove closed `Enumerator<Selectable,Navigation>`
        identities). Static non-struct calls keep today's spelling
        (parameter territory, covered by arg hints), and any byref- or
        pointer-typed formal parameter declines (the `&s_N` could be its
        argument, not a struct home). Only slot_types/_type_hints gain
        entries; rendering, sret and trust paths are untouched."""
        if not info or info[0] != 'generic':
            return None
        synth_fn = getattr(self.il, '_synthetic_inst', None)
        spec_args_fn = getattr(self.il, '_method_spec_type_args', None)
        specs = getattr(self.il, 'method_specs', None)
        methods = getattr(self.meta, 'methods', None)
        typedefs = getattr(self.meta, 'typedefs', None)
        types = getattr(self.il, 'types', None)
        if None in (synth_fn, spec_args_fn, specs, methods, typedefs, types):
            return None
        if not isinstance(info, tuple) or len(info) != 2:
            return None
        if not (0 <= info[1] < len(specs)):
            return None
        spec = specs[info[1]]
        if not isinstance(spec, tuple) or len(spec) != 3:
            return None
        if not (0 <= spec[0] < len(methods)):
            return None
        m = methods[spec[0]]
        td_idx = getattr(m, 'declaring', -1)
        if not (0 <= td_idx < len(typedefs)):
            return None
        td = typedefs[td_idx]
        if not getattr(td, 'is_valuetype', False):
            return None
        class_args = spec_args_fn(spec[1])
        if not class_args:
            return None
        gdecl = synth_fn((td_idx, 0x11 << 16), tuple(class_args))
        if gdecl is None:
            return None
        if getattr(m, 'is_static', True):
            if not isinstance(rty, tuple) or len(rty) != 2:
                return None
            if ((rty[1] >> 16) & 0xFF) != 0x11 or ((rty[1] >> 29) & 1):
                return None
            try:
                params = self.meta.method_params(m)
            except Exception:
                return None
            for p in params:
                pti = getattr(p, 'type', -1)
                pt = types[pti] if 0 <= pti < len(types) else None
                if not isinstance(pt, tuple) or len(pt) != 2:
                    return None
                if ((pt[1] >> 29) & 1) or ((pt[1] >> 16) & 0xFF) in (0x0f, 0x10):
                    return None
        if not args or not re.fullmatch(r'&s_[0-9a-fA-F]+', args[0] or ''):
            return None
        return (args[0][1:], gdecl)

    def _hint_accessor_recv(self, recv, m2):
        """(slot, type) for a property-accessor receiver, else None.

        A resolved instance accessor call proves its receiver's type
        through the declaring typedef (23762: `set_navigation` on an
        untyped `s_90` home proves Selectable). Only slots and bare
        temps qualify; dotted receivers already resolve through their
        base, and `this` needs nothing. Address-taken `&s_N` records on
        the home when the owner is a value type (byref-`this` homes hold
        the struct). Open generic owners decline (instantiation proof
        is separate machinery), as do type-token, address and method
        kinds. The caller records the pair with setdefault."""
        if recv is None or m2 is None:
            return None
        if getattr(m2, 'is_static', True):
            return None
        td_idx = getattr(m2, 'declaring', -1)
        typedefs = getattr(self.meta, 'typedefs', None)
        if typedefs is None or not (0 <= td_idx < len(typedefs)):
            return None
        td = typedefs[td_idx]
        if getattr(td, 'generic_container', -1) != -1:
            return None
        text = getattr(recv, 'text', None) or ''
        kind = getattr(recv, 'kind', None)
        if kind in ('ptr', 'klass', 'usage', 'sfblob', 'initflag',
                    'methodinfo', 'fptr', 'vtmethod', 'vtinfo', 'null'):
            if not (kind == 'ptr' and text.startswith('&')
                    and getattr(td, 'is_valuetype', False)):
                return None
            nm = text[1:]
        else:
            nm = text
        if not re.fullmatch(r's_[0-9a-fA-F]+|t\d+', nm):
            return None
        ty = (td_idx, (0x11 << 16) if getattr(td, 'is_valuetype', False)
              else (0x12 << 16))
        return (nm, ty)

    def _class_type_subst(self, ty):
        """Resolve a root class or method parameter at this call only."""
        if ty and (ty[1] >> 16) & 255 == 0x1e:
            method_args = getattr(self, '_call_method_args', None)
            if method_args:
                return self.il._subst_closed(ty, None, method_args) or ty
            return ty
        args = getattr(self, '_call_class_args', None)
        if ty is None or not args or self.il._type_enum(ty) != 0x13:
            return ty
        if ty[1] & (1 << 29):
            # The signature owns the ref bit, even when its pointee cannot
            # be closed. Only expose a concrete slot type with matching ABI.
            return getattr(self,'_call_class_refs',{}).get(ty,ty)
        gi = ty[0]
        if not (0 <= gi < len(self.meta.generic_parameters)):
            return ty
        ordinal = self.meta.generic_parameters[gi][4]
        actual = args[ordinal] if 0 <= ordinal < len(args) else None
        if not actual or actual[1] & (1 << 29):
            return ty
        return actual

    def _byval_struct(self, ty):
        """fix 54: True when `ty` is a non-byref VALUETYPE -- including a
        GENERICINST whose open type is a struct (ReadOnlySpan<char>,
        Nullable<T>, the 616+595 -site shapes in the b48 census). The
        0x15 unwrap mirrors `_td_of` exactly. A generic CLASS
        instantiation (List<int>) is a reference passed in the register
        directly and is deliberately excluded: a `&` at such a slot
        means the mapping is wrong, not that the struct is big."""
        if ty is None:
            return False
        bits = ty[1]
        if (bits >> 29) & 1:
            return False
        te = (bits >> 16) & 0xFF
        if te == 0x11:
            return True
        if te != 0x15:
            return False
        base, _ = self.il._generic_parts(ty[0])
        return self.il._type_enum(base) == 0x11

    def _struct_home_ty(self, e):
        """Proved struct type for a value stored into a stack home.

        A whole-field XMM/GPR value (e.g. an m_Navigation load) carries
        its struct type through the register; recording it on the slot
        lets the renamer declare the home honestly instead of `object`.
        Partial aggregate slices never qualify; open generics, byrefs
        and address-kind values decline, same as the call-site hints.
        """
        if e is None or not isinstance(getattr(e, 'ty', None), tuple):
            return None
        if getattr(e, 'kind', None) not in ('obj', 'local', 'float'):
            return None
        if getattr(e, '_slice', None) is not None \
                or getattr(e, '_parts', None) is not None:
            return None
        ty = e.ty
        if ((ty[1] >> 29) & 1) or ((ty[1] >> 16) & 0xFF) != 0x11:
            return None
        if self.il._closed_type_key(ty) is None:
            return None
        td = self._td_of(ty)
        if td is None or not self.meta.typedefs[td].is_valuetype:
            return None
        return ty

    def _klass_member(self, disp):
        return {KLASS_STATIC_FIELDS: 'static_fields', getattr(self.il, 'cctor_offset', KLASS_INITIALIZED): 'initialized',
                0x10: 'name', 0x18: 'namespace',
                # v31 layout, confirmed against the compiled IsInst fast
                # path: the depth byte at 0x130 indexes the hierarchy array
                # at 0xc8 (hierarchy[target.depth - 1] == target)
                0xc8: 'typeHierarchy', 0x130: 'typeHierarchyDepth'}.get(disp, '%#x' % disp)

    # ------------------------------------------------------------------
    CMP_OPS = {Mnemonic.JE: '==', Mnemonic.JNE: '!=', Mnemonic.JL: '<', Mnemonic.JGE: '>=',
               Mnemonic.JG: '>', Mnemonic.JLE: '<=', Mnemonic.JA: '>', Mnemonic.JBE: '<=',
               Mnemonic.JB: '<', Mnemonic.JAE: '>='} if HAVE_ICED else {}
