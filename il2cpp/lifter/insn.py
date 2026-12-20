from il2cpp.prelude import *  # noqa: F401,F403
from il2cpp.boolmask import enum_mask, enum_storage, mask_seed, mask_step
from il2cpp.initguard import _is_barrier
from il2cpp.expr import Expr, acc_get, _ARR_BIAS_RX, _BARE_TOKEN_RX, _BOOL_TY, _INT_TY, _R4_TY, _R8_TY, _USE_BIND_MIN, _recv_fold, _recv_shaped
from il2cpp.lifter.integer import (_INT_SIZE, _LONG_TY, address_value, bit_test, enum_lane, extend, int_lane, integer_part, read_part, repeat_store, write_part,
                                   result_flags, return_lane, logical_lane, numeric_lane,
                                   prior_flag, rotate, sign_high, signed_value, update_with_flags, wide_math, with_carry, write_lane)
from il2cpp.metadata import source_params
from il2cpp.names import repr_f32, repr_f64, safe_ident
from il2cpp.runtime.meta import IMM_OPS, meta_lit_repr
from il2cpp.text import bit_condition, _ATOM_PREC, _BIN_PREC, _bin_txt, _fold_bin, _int_lit, _outer_parens, _term_up, disp_add, imm_of, reg_name, sdisp, strip_outer
from il2cpp.x64 import ARG_REGS, KLASS_VTABLE, RMW_OPS, STORE_MNEMONICS, _CMOV_AS_J, _SET_AS_J, _reg_size, compare_text, flags_dead
try:
    _MN_NAME = {getattr(Mnemonic, n): n for n in ('MOV', 'MOVZX', 'MOVSX', 'MOVSXD', 'CMP', 'TEST')}
except Exception:                       # no iced (portable fakes)
    _MN_NAME = {}
# fix 134: bases whose raw field reads get a width mark
_W134_BASE_RX = re.compile(r'^[A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)*$')

if HAVE_ICED:
    from iced_x86 import InstructionInfoFactory, MemorySize, OpAccess, RflagsBits
    _INFO = InstructionInfoFactory()
    _WRITES = (OpAccess.WRITE, OpAccess.COND_WRITE, OpAccess.READ_WRITE, OpAccess.READ_COND_WRITE)
    _GPR_MOVES = (Mnemonic.MOV, Mnemonic.MOVZX, Mnemonic.MOVSX, Mnemonic.MOVSXD)
    _WIDE_FLOAT_MN = frozenset((Mnemonic.ADDSS, Mnemonic.ADDSD, Mnemonic.SUBSS,
                                Mnemonic.SUBSD, Mnemonic.MULSS, Mnemonic.MULSD,
                                Mnemonic.DIVSS, Mnemonic.DIVSD))
else:
    _WIDE_FLOAT_MN = frozenset()


def _unary_txt(op, text, prec):
    """Fix 132e: `op text` for a prefix unary operator (`-` / `~`).

    The operand keeps its bare spelling only when it is atomic for a
    unary prefix: outer-parenthesised, or free of composed precedence
    (prec None / _ATOM_PREC), not sign-led (`-` + `-x` would print the
    predecrement `--x`), and without top-level whitespace (a binary,
    ternary, `as`/`is` or comparison spelled elsewhere). Anything else is
    wrapped, which only ever adds redundant parentheses.
    """
    t = (text or '?').strip()
    try:
        if _outer_parens(t):
            return op + t
        wrap = (prec is not None and prec < _ATOM_PREC) or t[:1] in '-+~!'
        if not wrap:
            depth = 0
            q = None
            for ch in t:
                if q:
                    if ch == q:
                        q = None
                    continue
                if ch in '"\'':
                    q = ch
                elif ch in '([{':
                    depth += 1
                elif ch in ')]}':
                    depth -= 1
                elif ch.isspace() and depth <= 0:
                    wrap = True
                    break
        return op + ('(' + t + ')' if wrap else t)
    except Exception:
        return op + '(' + t + ')'

class _InsnMixin:
    def _lane_value(self, origin, offset, expected):
        """A modeled SIMD lane must be spellable as a binary operand.

        `_piece_value` provenance can still carry the bare `?`/`_`
        placeholder text (an unproven value that happens to have parts);
        stamping it into arithmetic renders `real27 * ?`, which is
        unparseable (LegsAnimator VA 0x180644EF0 gate). Decline those
        to today's spelling; `unknown`-text lanes still render (they
        parse).
        """
        if origin is None:
            return None
        v = self._piece_value(origin, offset, 4, expected)
        if v is None or not v.text or v.text in ('?', '_'):
            return None
        return v

    def _bit_cast(self, source, width, to_float):
        if width == 4:
            method, ty, target = (('Int32BitsToSingle', _R4_TY, 'float') if to_float else
                                  ('SingleToInt32Bits', _INT_TY, 'int'))
        else:
            method, ty, target = (('Int64BitsToDouble', _R8_TY, 'double') if to_float else
                                  ('DoubleToInt64Bits', _LONG_TY, 'long'))
        owner = getattr(self, '_current_td', None)
        if (getattr(owner, 'namespace', None) == 'System' and owner.name == 'BitConverter' and
                self._current_method.name == method):
            # Do not recursively call the intrinsic inside its own implementation.
            if source.text not in self._param_names:
                raise IncompleteLift('unproved intrinsic bit cast at %#x' % self._cur_ip)
            text = '((%s*)&%s)[0]' % (target, source.text)
        else:
            text = 'System.BitConverter.%s(%s)' % (method, source.text)
        return Expr(text, ty, 'float' if to_float else 'int')

    def _move_scalar_bits(self, value, width, to_xmm):
        """MOVD/MOVQ copy raw bits; an XMM destination zeroes all higher bytes."""
        if not value or value._unk:
            return value
        data = getattr(value, '_bytes', None)
        if data and len(data) >= width:
            if not to_xmm:
                return Expr(str(int.from_bytes(data[:width], 'little', signed=True)),
                            _INT_TY if width == 4 else _LONG_TY, 'int')
            out = Expr(value.text, value.ty, value.kind)
            out._bytes = data[:width] + bytes(16-width)
            return out
        te = self.il._type_enum(value.ty)
        if not to_xmm:
            if value.kind == 'float' and te in (12, 13):
                bits = 4 if te == 12 else 8
                raw = (self._piece_value(value, 0, bits, _INT_TY if bits == 4 else _LONG_TY)
                       if getattr(value, '_parts', None) else None)
                low = raw or self._bit_cast(value, bits, False)
                if width <= bits:
                    return int_lane(low, width)
                # MOVQ consumes both low dwords, including the zero written by MOVD.
                high = self._piece_value(value, 4, 4, _INT_TY)
                if not high:
                    lane = self._piece_value(value, 4, 4, _R4_TY)
                    high = self._bit_cast(lane, 4, False) if lane and not lane._unk else None
                if not high or high._unk:
                    return self._unknown_register()
                text = '(long)(uint)(%s)' % low.text
                if _int_lit(high.text) != 0:
                    text += ' | ((long)(%s) << 32)' % high.text
                return self._mk('unchecked(%s)' % text, _LONG_TY, 'int')
            return value
        if value.kind == 'int' and not address_value(self, value):
            raw = numeric_lane(value, width)
            low = self._bit_cast(raw, width, True)
            # A later CVTDQ2PS consumes the original signed dword.
            low._slice = (raw, 0, width)
            parts = [(0, low, 0, width)]
        elif getattr(value, '_parts', None) or value._slice:
            low = value
            parts = self._scalar_parts(value, 0, width)
        elif value.kind == 'float' and (te, width) in ((12, 4), (13, 8)):
            low, parts = value, [(0, value, 0, width)]
        else:
            return value
        out = Expr(low.text, low.ty, low.kind)
        out._prec = low._prec
        zero = Expr('0', None, 'bits')
        zero._bytes = bytes(16-width)
        out._parts = [*parts, (width, zero, 0, 16-width)]
        return out

    def _ref_return_target(self, expr, want_key):
        """Return an escapable C# storage expression matching `want_key`, else None."""
        if not expr or expr._unk or expr._stack_offset is not None:
            return None
        select = getattr(expr, '_ref_select', None)
        if select:
            cond, yes, no = select
            if not cond or cond == 'unknown':
                return None
            a = self._ref_return_target(yes, want_key)
            b = self._ref_return_target(no, want_key)
            return '(%s ? ref %s : ref %s)' % (cond, a, b) if a and b else None
        if expr.kind == 'byref' and expr.text.startswith('&') and expr.ty and expr.ty[1] & (1 << 29):
            name = expr.text[1:]
            pt = (expr.ty[0], expr.ty[1] & ~(1 << 29))
            if self.il._closed_type_key(pt) == want_key and name in getattr(self, '_ref_params', ()):
                return name
            return None
        addr = getattr(expr, '_array_addr', None)
        if addr:
            af = self._arr_elem_expr(*addr, None)
            if (af and not af._unk and af.ty and not af.ty[1] & (1 << 29) and
                    self.il._closed_type_key(af.ty) == want_key and not af.text.startswith('*(')):
                return af.text
            return None
        if expr.kind == 'ptr' and expr.text.startswith('&') and expr.ty and not expr.ty[1] & (1 << 29):
            if self.il._closed_type_key(expr.ty) != want_key:
                return None
            target = expr.text[1:]
            if not target or target.startswith('*('):
                return None
            if target.endswith(']') and '[' in target:
                head = target.split('[', 1)[0]
                if re.fullmatch(r'[A-Za-z_@]\w*(?:\.[A-Za-z_@]\w*)*', head):
                    return target
                return None
            if '.' in target and re.fullmatch(r'[A-Za-z_@]\w*(?:\.[A-Za-z_@]\w*)+', target):
                root = target.split('.', 1)[0]
                if root == 'this':
                    m = getattr(self, '_current_method', None)
                    td = self.meta.typedefs[m.declaring] if m and 0 <= m.declaring < len(self.meta.typedefs) else None
                    return target if td is not None and not td.is_valuetype else None
                if root in getattr(self, '_ref_params', ()):
                    return target
                rty = self.slot_types.get(root) or getattr(self, '_var_types', {}).get(root)
                if rty is not None:
                    return target if self._is_ref_elem(rty) else None
                m = getattr(self, '_current_method', None)
                if m is not None:
                    for param in source_params(self.meta, m):
                        if safe_ident(param.name) == root and 0 <= param.type < len(self.il.types):
                            return target if self._is_ref_elem(self.il.types[param.type]) else None
                if not re.match(r'^(?:s_[0-9a-fA-F]+|t\d+|v\d+)$', root):
                    return target
        return None

    def _return_text(self):
        """Only the declared Win64 result lane is live at RET or a forwarded tail."""
        if getattr(self, '_dynamic_rsp', False):
            raise IncompleteLift('unrestored stack depth at return')
        m = getattr(self, '_current_method', None)
        rt = self.il.types[m.return_type] if m and 0 <= m.return_type < len(self.il.types) else None
        if rt is not None and self.il._type_enum(rt) == 1:
            return ''
        reg = getattr(self, '_return_reg', None)
        if reg is None:
            reg = self._return_value_register(rt) if rt else ('RAX' if 'RAX' in self.regs else 'XMM0')
        rv = self.reg(reg)
        if rv is None or rv._unk:
            return 'unknown' if rt is not None else ''
        if rt and rt[1] & (1 << 29) and hasattr(self.il, '_closed_type_key'):
            want = self.il._closed_type_key((rt[0], rt[1] & ~(1 << 29)))
            if want:
                target = self._ref_return_target(rv, want)
                if target:
                    return 'ref ' + target
        if rt and self._is_ref_elem(rt):
            if rv.kind == 'null' or (rv.kind == 'int' and rv.text in ('0', '0L')):
                return 'null'
            narrowed = getattr(self, '_cast_narrow', {}).get(rv)
            if narrowed and self.il._closed_type_key(narrowed) == self.il._closed_type_key(rt):
                return '(%s)%s' % (self.il.type_name(rt), rv.text)
        if rt and rv.kind == 'int' and rv.text in ('0', '0L') and self.il._type_enum(rt) == 17:
            from il2cpp.null_argument import default_return
            if default_return(self, rt):
                return 'default'
        assembled = self._assembled_value(rv, rt)
        if assembled:
            return assembled
        if rt and not rt[1] & (1 << 29) and self.il._type_enum(rt) in range(2, 12):
            rv = enum_lane(self, rv)
        rv = return_lane(rv, rt)
        if rv.text == '&__ret':
            return '__ret'
        if rt is not None and _BARE_TOKEN_RX.fullmatch(rv.text):
            self._type_hints.setdefault(rv.text, rt)
        text = self._materialize(rv, 160)
        return enum_mask(self, rv, rt, text) if rt is not None else text

    def _adjust_stack(self, ins, insns, idx):
        """Update RSP only from a fixed offset, a saved home or a probed allocation."""
        op, src = ins.mnemonic, ins.op1_register
        value = dict.get(self.regs, reg_name(src)) if src else None
        offset = None
        if ins.op0_register == IReg.RSP:
            if op == Mnemonic.MOV and src:
                if src == IReg.RSP:
                    return
                offset = self._rbp_delta if src == IReg.RBP else getattr(value, '_stack_offset', None)
            elif op == Mnemonic.LEA and ins.memory_base and _reg_size(ins.memory_base) == 8:
                offset = self._stack_address(ins)
            elif op in (Mnemonic.ADD, Mnemonic.SUB) and not getattr(self, '_dynamic_rsp', False):
                n = (imm_of(ins, 1) if ins.op1_kind in IMM_OPS else
                     _int_lit(value.text) if value and not value._unk and value.kind == 'int' else None)
                if n is not None:
                    offset = self.rsp_delta + (n if op == Mnemonic.ADD else -n)
                elif (op == Mnemonic.SUB and src == IReg.RAX and value and not value._unk and
                      0 < idx < len(insns) - 1 and self._rbp_delta is not None):
                    probe, addr = insns[idx - 1], insns[idx + 1]
                    # The buffer begins just above the outgoing argument area.
                    # Keep fixed RBP homes; no later RSP home aliases them.
                    if (probe.is_call_near and probe.next_ip == ins.ip and self._is_stack_probe(probe.near_branch_target)
                            and addr.ip == ins.next_ip and addr.mnemonic == Mnemonic.LEA and
                            addr.memory_base == IReg.RSP and not addr.memory_index and
                            addr.op0_register not in (IReg.RSP, IReg.RBP) and _reg_size(addr.op0_register) == 8 and
                            addr.memory_displacement == self._rbp_delta - self.rsp_delta >= 32):
                        self._buffer_lea = addr.ip
                        self._dynamic_rsp = True
                        return
        if offset is None:
            raise IncompleteLift('unproved stack adjustment at %#x' % ins.ip)
        self.rsp_delta = offset
        self._dynamic_rsp = False

    def _insn(self, ins, insns, idx, fmt, end):
        mn = ins.mnemonic
        asm = fmt.format(ins) if fmt else None
        ip = ins.ip
        self._cur_ip = ip
        self._cur_mn = mn            # fix 60: stamped onto self.flags
        # Only the flags actually written by an instruction are replaced.
        carry = 'unknown'
        saved_flags = ()
        if mn in (Mnemonic.ADC, Mnemonic.SBB, Mnemonic.INC, Mnemonic.DEC):
            carry = prior_flag(self, Mnemonic.JB)
        if mn in (Mnemonic.SHL, Mnemonic.SHR, Mnemonic.SAR, Mnemonic.ROL, Mnemonic.ROR):
            if ins.op1_kind in IMM_OPS:
                width = _reg_size(ins.op0_register) if ins.op0_register else MemorySizeExt.size(ins.memory_size)
                if not imm_of(ins) & (63 if width == 8 else 31):
                    if width == 4 and ins.op0_register:
                        reg = reg_name(ins.op0_register)
                        self.set_reg(reg, int_lane(self.reg(reg), 4))
                    return
            if ins.op1_kind == OpKind.REGISTER or mn in (Mnemonic.ROL, Mnemonic.ROR):
                saved_flags = tuple(prior_flag(self, j) for j in (Mnemonic.JE, Mnemonic.JS, Mnemonic.JP, Mnemonic.JB))
            if mn in (Mnemonic.ROL, Mnemonic.ROR) and ins.op0_kind == OpKind.REGISTER:
                if (idx + 1 < len(insns) and insns[idx + 1].mnemonic == Mnemonic.MOVZX and
                        self._word_bswap_leaf(insns[idx + 1], insns)):
                    self._word_swap_ip = insns[idx + 1].ip
                    return
                rotate(self, ins, saved_flags)
                return
        # A missed writer must never leave a previous comparison live.
        if ins.rflags_modified or mn == Mnemonic.CALL:
            self.flags = None

        def A(i):  # operand helpers
            return ins.op_kind(i)

        if mn in (Mnemonic.NOP, Mnemonic.INT3, Mnemonic.ENDBR64, Mnemonic.VZEROUPPER):
            return
        # A 32-bit effective address truncates the base and index. FS/GS
        # add a thread-specific base that a flat field access cannot express.
        if (ins.memory_base or ins.memory_index or ins.has_segment_prefix) and (
                A(0) == OpKind.MEMORY or A(1) == OpKind.MEMORY):
            narrow = _reg_size(ins.memory_base or ins.memory_index) == 4
            if (mn != Mnemonic.LEA and ins.segment_prefix in (IReg.FS, IReg.GS) or
                    narrow and (mn != Mnemonic.LEA or _reg_size(ins.op0_register) == 8)):
                raise IncompleteLift('unsupported address mode at %#x' % ip)

        # --- branches ---------------------------------------------------
        if ins.flow_control in (FlowControl.CONDITIONAL_BRANCH,) and A(0) == OpKind.NEAR_BRANCH64:
            t = ins.near_branch_target
            op = self.CMP_OPS.get(mn)
            lhs, rhs = (self.flags or (Expr('?', None, '?'), Expr('?', None, '?')))
            self._note_use(lhs)
            self._note_use(rhs)
            lt = strip_outer(lhs.text) if lhs else '?'
            rt = strip_outer(rhs.text) if rhs else '?'
            self.emit(ip, 'if (%s) goto L_%x;' % (compare_text(self, mn, op, lt, rt), t), asm)
            self.flags = None
            return
        if mn == Mnemonic.JMP and A(0) == OpKind.NEAR_BRANCH64:
            target = ins.near_branch_target
            if self.cur_va <= target < end:
                self.emit(ip, 'goto L_%x;' % target, asm)
            else:
                self._direct_tail(ins, insns, asm)
                self._clobber_call()
            return
        if mn == Mnemonic.JMP and A(0) in (OpKind.REGISTER, OpKind.MEMORY):
            if ins.memory_index != IReg.NONE:
                raise IncompleteLift('unresolved indexed dispatch at %#x' % ip)
            self._call(ins, asm)
        if ins.flow_control == FlowControl.RETURN or mn == Mnemonic.JMP:
            text = self._return_text()
            self.emit(ip, 'return %s;' % strip_outer(text) if text else 'return;', asm)
            return
        if mn == Mnemonic.CALL:
            if ins.op0_kind == OpKind.NEAR_BRANCH64 \
                    and self._is_stack_probe(ins.near_branch_target):
                # __chkstk touches pages but preserves the argument registers.
                if self.asm_comments and asm:
                    self.emit(ip, '', asm)
                return
            self._call(ins, asm)
            return
        if mn in (Mnemonic.NEG, Mnemonic.SBB, Mnemonic.AND, Mnemonic.CMOVE) and mask_step(self, insns, idx):
            return
        if mn in (Mnemonic.ADC, Mnemonic.SBB) and A(0) == OpKind.REGISTER:
            with_carry(self, ins, asm, carry)
            return
        if getattr(self, '_dynamic_rsp', False):
            if ip == self._buffer_lea:
                self._buffer_lea = None
                name = self.new_var()
                self.emit(ip, 'byte* %s = stackalloc byte[checked((int)(%s))];' % (name, self.reg('RAX').text), asm)
                self.set_reg(reg_name(ins.op0_register), Expr(name, self._byte_ptr_ty(), 'ptr'))
                return
            if (ins.memory_base in (IReg.RSP, IReg.ESP) or mn in (Mnemonic.PUSH, Mnemonic.POP)
                    or ins.op1_register == IReg.RSP or ins.op0_register == IReg.RBP and
                    _INFO.info(ins).op0_access in _WRITES):
                raise IncompleteLift('inconsistent stack depth at %#x' % ip)
        if (ins.op0_register in (IReg.RSP, IReg.ESP, IReg.SP, IReg.SPL)
                and _INFO.info(ins).op0_access in _WRITES):
            self._adjust_stack(ins, insns, idx)
            return
        if mn == Mnemonic.XCHG and ins.op1_register in (IReg.RSP, IReg.ESP, IReg.SP, IReg.SPL):
            raise IncompleteLift('unproved stack exchange at %#x' % ip)
        if mn == Mnemonic.PUSH:
            width = -ins.stack_pointer_increment
            if A(0) == OpKind.REGISTER:
                value = self.reg(reg_name(ins.op0_register))
            elif A(0) in IMM_OPS:
                value = Expr(str(imm_of(ins, 0)), _LONG_TY if width == 8 else _INT_TY, 'int')
            else:
                value = self._read_mem(ins, asm)
            self.rsp_delta -= width
            self._stack_store(self.rsp_delta, width, value if value and not value._unk else None)
            return
        if mn in (Mnemonic.POP, Mnemonic.LEAVE):
            if mn == Mnemonic.LEAVE:
                if self._rbp_delta is None or ins.len != 1:
                    raise IncompleteLift('unproved frame restore at %#x' % ip)
                self.rsp_delta, self._dynamic_rsp = self._rbp_delta, False
                dest, width = IReg.RBP, 8
            else:
                if A(0) != OpKind.REGISTER:
                    raise IncompleteLift('unsupported pop destination at %#x' % ip)
                dest, width = ins.op0_register, ins.stack_pointer_increment
            value = dict.get(self.regs, f'!mem:{self.rsp_delta}:{width}')
            piece = getattr(value, '_slice', None)
            if piece and piece[1:] == (0, width):
                value = piece[0]
            self._stack_store(self.rsp_delta, width, None)
            self.rsp_delta += width
            if dest == IReg.RBP:
                self._rbp_frame, self._rbp_delta = False, None
            write_lane(self, dest, value)
            return

        # --- memory destinations ------------------------------------------
        # Must precede the register-move handlers: those key off op0_register,
        # which is NONE for a memory destination, so they would swallow the
        # store and write a bogus register instead.
        if mn == Mnemonic.STD:
            raise IncompleteLift('backward string direction at %#x' % ip)
        if mn in (Mnemonic.STOSB, Mnemonic.STOSW, Mnemonic.STOSD, Mnemonic.STOSQ):
            repeat_store(self, ins, asm)
            return
        if mn == Mnemonic.MOVSD and A(0) not in (OpKind.REGISTER, OpKind.MEMORY):
            raise IncompleteLift('unsupported string copy at %#x' % ip)
        if A(0) == OpKind.MEMORY:
            if ins.has_lock_prefix and _is_barrier(ins):
                self.emit(ip, 'System.Threading.Thread.MemoryBarrier();', asm)
                return
            rmw = RMW_OPS.get(mn)
            flags = None
            if rmw and mn != Mnemonic.NOT:
                # INC/DEC preserve CF. An ADC/SBB consumes it even when no
                # later instruction uses the new flags. Read it before writing.
                uses_cf = mn in (Mnemonic.ADC, Mnemonic.SBB)
                if uses_cf or not flags_dead(insns, ins.rflags_modified | RflagsBits.CF, start=idx+1, lift=self):
                    if uses_cf or mn in (Mnemonic.INC, Mnemonic.DEC):
                        if carry == 'unknown':
                            if uses_cf and not self.dry:
                                raise IncompleteLift('unknown carry in memory update at %#x' % ip)
                        else:
                            carry = self._materialize(Expr(carry, _BOOL_TY, 'int'), 0)
                        flags = (carry,)
                    else:
                        flags = saved_flags
            if mn == Mnemonic.MOV or rmw:
                part = integer_part(self, ins)
                if part:
                    write_part(self, ins, asm, part, flags=flags)
                    return
            if mn in STORE_MNEMONICS:
                self._write_mem(ins, asm)
                return
            if rmw:
                self._rmw_mem(ins, asm, rmw, flags)
                return

        # --- gpr moves ----------------------------------------------------
        if mn in _GPR_MOVES:
            if mn == Mnemonic.MOVZX and getattr(self, '_word_swap_ip', None) == ip:
                self._word_swap_ip = None
                return
            dst = reg_name(ins.op0_register)
            if A(0) == OpKind.REGISTER and A(1) in (OpKind.REGISTER,):
                src = reg_name(ins.op1_register)
                if (mn == Mnemonic.MOV and _reg_size(ins.op0_register) == 8 and
                        (src == 'RSP' or src == 'RBP' and getattr(self, '_rbp_delta', None) is not None)):
                    address = self.rsp_delta if src == 'RSP' else self._rbp_delta
                    if dst == 'RBP':
                        self.set_reg(dst, None)
                        self._rbp_frame, self._rbp_delta = True, address
                    else:
                        e = Expr('?', None, 'ptr')
                        e._stack_offset = address
                        self.set_reg(dst, e)
                    return
                self._copying = True
                try:
                    e = self.reg(src)
                finally:
                    self._copying = False
                if (mn == Mnemonic.MOV and ins.op0_register == IReg.RBP and
                        e is not None and e._stack_offset is not None):
                    self.set_reg(dst, None)
                    self._rbp_frame, self._rbp_delta = True, e._stack_offset
                    return
                field = None
                if e and e.kind in ('obj', 'local') and _reg_size(ins.op1_register) < 8:
                    high = ins.op1_register in (IReg.AH, IReg.BH, IReg.CH, IReg.DH)
                    field = self._register_field(e, _reg_size(ins.op1_register), int(high))
                    e = field or e
                if mn != Mnemonic.MOV:
                    # a sign/zero extension moves an integer (chars and
                    # bools included -- both are int-promoted anyway)
                    self._hint_tok(e, _INT_TY)
                    e = extend(self, ins, e, field=field is not None)
                elif _reg_size(ins.op0_register) == 4 and e and e.ty and self.il._type_enum(e.ty) in (10, 11):
                    e = int_lane(e, 4)
                elif _reg_size(ins.op0_register) in (1, 2):
                    e = int_lane(e, _reg_size(ins.op1_register), 0 if field else ins.op1_register)
                write_lane(self, ins.op0_register, e)
                return
            if A(1) in IMM_OPS:
                v = imm_of(ins, 1)
                if _reg_size(ins.op0_register) == 4 and v >= 1 << 31:
                    v -= 1 << 32
                width = _reg_size(ins.op0_register)
                ty = _LONG_TY if width == 8 else _INT_TY if width == 4 else None
                write_lane(self, ins.op0_register, Expr(str(v), ty, 'int'))
                return
            if A(1) == OpKind.MEMORY:
                e = self._read_int_operand(ins, asm, insns, idx)
                if mn != Mnemonic.MOV:
                    e = extend(self, ins, e)
                write_lane(self, ins.op0_register, e)
                return
            return
        if mn in (Mnemonic.MOVSS, Mnemonic.MOVSD, Mnemonic.MOVUPS, Mnemonic.MOVAPS, Mnemonic.MOVUPD, Mnemonic.MOVAPD):
            dst = reg_name(ins.op0_register)
            if A(1) == OpKind.MEMORY:
                e = self._read_mem(ins, asm)
                if e is not None and self.il._type_enum(e.ty) not in (0x0c, 0x0d):
                    e = self._copy_expr(e)
                    if getattr(e, '_slice', None) is None:
                        e.kind = 'float'
                self.set_reg(dst, e)
                return
            if A(1) == OpKind.REGISTER:
                self._copying = True
                try:
                    src_e = self.reg(reg_name(ins.op1_register))
                finally:
                    self._copying = False
                if mn in (Mnemonic.MOVSS, Mnemonic.MOVSD) and ins.op0_register != ins.op1_register:
                    old = dict.get(self.regs, dst)
                    if any(v and (getattr(v, '_parts', None) or getattr(v, '_bytes', None) or v._slice)
                           for v in (src_e, old)):
                        width, ty = (4, _R4_TY) if mn == Mnemonic.MOVSS else (8, _R8_TY)
                        parts = []
                        # Register MOVSS/MOVSD preserve the destination's upper
                        # lanes. A missing lane cannot be taken from the source.
                        for off in range(0, 16, width):
                            origin = old if off else src_e
                            if origin and not origin._unk:
                                lane = self._piece_value(origin, off, width, ty)
                                if lane and lane.text not in ('?', '_', ''):
                                    parts.append((off, lane, 0, width))
                        if parts and parts[0][0] == 0:
                            low = parts[0][1]
                            merged = Expr(low.text, ty, 'float')
                            merged._prec = low._prec
                        else:
                            merged = Expr('?', None, 'bits')
                        merged._parts = parts
                        self.set_reg(dst, merged)
                        return
                self.set_reg(dst, src_e)
                return
            return
        if mn in (Mnemonic.MOVQ, Mnemonic.MOVD, Mnemonic.MOVDQA, Mnemonic.MOVDQU):
            dst = reg_name(ins.op0_register)
            if A(1) == OpKind.REGISTER:
                self._copying = True
                try:
                    src_e = self.reg(reg_name(ins.op1_register))
                finally:
                    self._copying = False
            elif A(1) == OpKind.MEMORY:
                src_e = self._read_mem(ins, asm)
            else:
                raise IncompleteLift('unsupported packed move at %#x' % ip)
            if mn in (Mnemonic.MOVD, Mnemonic.MOVQ):
                src_e = self._move_scalar_bits(src_e, 4 if mn == Mnemonic.MOVD else 8, dst.startswith('XMM'))
            self.set_reg(dst, src_e)
            return
        if mn == Mnemonic.PSRLDQ:
            # Packed byte-granularity shift of a 128-bit XMM register --
            # commonly used right before a movq to pull the SECOND field of
            # a 16-byte struct (loaded whole via an earlier movups) into a
            # GPR. Modeling the actual byte shift would need a real
            # struct-field model this Expr shape doesn't have; the honest
            # move is to invalidate the destination so the following movq
            # renders '?' / drops the arg (matching the `?addr`/omitted-arg
            # conventions elsewhere in this file) instead of silently
            # keeping the PRE-shift value, which is a confidently wrong
            # answer (the first field, not the second) rather than an
            # honestly missing one.
            self.regs.pop(reg_name(ins.op0_register), None)
            return
        if mn == Mnemonic.LEA:
            dst = reg_name(ins.op0_register)
            width = _reg_size(ins.op0_register)
            if A(1) == OpKind.MEMORY:
                if (ins.memory_base == IReg.NONE and ins.memory_index == IReg.NONE
                        or ins.memory_base == IReg.EIP or ins.memory_base == IReg.RIP and width < 8):
                    n = ins.ip_rel_memory_address if ins.is_ip_rel_memory_operand else ins.memory_displacement
                    ty = _LONG_TY if width == 8 else _INT_TY
                    write_lane(self, ins.op0_register, Expr(str(signed_value(n, width)), ty, 'int'))
                    return
                if ins.memory_base == IReg.RIP:
                    slot = ins.ip_rel_memory_address
                    usg = self.il.decode_slot(slot)
                    if usg:
                        e = Expr(usg.get('text', 'usage_%#x' % slot),
                                 usg.get('type'), 'usage')
                        if usg.get('td') is not None:
                            e._td = usg['td']
                        e._usage_slot = slot
                        self.set_reg(dst, e)
                        return
                    s = self._rip_str(slot)
                    if s is not None:
                        literal = Expr('&' + s, None, 'ptr')
                        literal._usage_slot = slot
                        self.set_reg(dst, literal)
                        return
                    self.set_reg(dst, Expr('&data_%x' % slot, None, 'ptr'))
                    return
                address = self._stack_address(ins) if width == 8 and ins.memory_base else None
                if address is not None:
                    name = self.slot_var(address - self.rsp_delta)
                    value = Expr('&' + name, None, 'ptr')
                    value._stack_offset = address
                    self.set_reg(dst, value)
                    if dst == 'RBP':
                        self._rbp_frame, self._rbp_delta = True, address
                    return
                base = self.reg(reg_name(ins.memory_base)) if ins.memory_base else None
                if width < 8 and (address_value(self, base) or ins.memory_index and
                                  address_value(self, dict.get(self.regs, reg_name(ins.memory_index)))):
                    self.set_reg(dst, self._unknown_register())
                    return
                if base and base._stack_offset is not None and ins.memory_index and ins.memory_base != IReg.RBP:
                    self.set_reg(dst, self._indexed_lea(ins, None))
                    return
                disp = sdisp(ins.memory_displacement)
                if width == 2:
                    # LEA into AX preserves the rest of RAX. Its address
                    # calculation uses full registers, not a pair of shorts.
                    if base and not ins.memory_index:
                        src = int_lane(base, 4)
                        text = '(%s %s)' % (_term_up(src.text), disp_add(disp))
                        result = self._mk(text, _INT_TY, 'int')
                    else:
                        result = self._indexed_lea(ins, base)
                    write_lane(self, ins.op0_register, result)
                    return
                if base and base.kind == 'byref' and not disp and width == 8 and ins.memory_index == IReg.NONE:
                    self.set_reg(dst, base)
                    return
                if width == 4 or (base and base.kind == 'int' and ins.memory_index == IReg.NONE):
                    base = numeric_lane(base, width)
                if base is not None and ins.memory_index == IReg.NONE:
                    _bte = self.il._type_enum(base.ty) if isinstance(base.ty, tuple) else 0
                    if (width == 4 and _bte in (0, 8) and base.kind in ('?', 'ptr') and
                            not base._unk and _BARE_TOKEN_RX.fullmatch(base.text)):
                        base = Expr(base.text, _INT_TY, 'int')
                    if _bte != 0x0f and base.kind == 'int' and _int_lit(base.text) is None:
                        # `lea r,[ireg+N]` over an integer (the aligned-size
                        # `+3 & -4` idiom) is integer arithmetic: keep the
                        # integer kind so offset chains stay int-typed
                        # instead of degrading to object temps. A stale int
                        # kind on a pointer-typed base (call results predate
                        # ptr kinds) still takes the cursor path below, and
                        # literal bases keep the constant-fold path below.
                        dtxt = '+ -2147483648' if disp == -0x80000000 else disp_add(disp)
                        ne = self._mk('(%s %s)' % (_term_up(base.text), dtxt),
                                       self._arty(base, width), 'int')
                        ne._prec = _BIN_PREC['+']
                        self.set_reg(dst, ne)
                        return
                    if (disp == 0x18 and width == 8 and base.kind == 'arr' and not base._unk and
                            base.ty and not base.ty[1] & (1 << 29) and self.il._type_enum(base.ty) == 0x1d and
                            base.text.isidentifier() and not ins.has_segment_prefix):
                        self.set_reg(dst, Expr('&' + base.text + '.Length', _INT_TY, 'lengthptr'))
                        return
                    fe = self._field_expr(base, disp, 8)
                    # a named field taken by address: `lea rcx,[this+0x20]` is the
                    # byref receiver of a value-type instance call (int.ToString)
                    if fe.kind in ('obj', 'arr', 'str') or ('->' in fe.text) \
                            or ('.' in fe.text
                                and not fe.text.startswith('*')):
                        self.set_reg(dst, self._mk('&' + fe.text, fe.ty, 'ptr'))
                    else:
                        # `lea r,[reg+N]` with a constant base is how the
                        # compiler materialises a small constant. Unfolded it
                        # reaches every literal consumer (enum member fold,
                        # bool fold, _fimm) as the composite text `(0 + 0x3)`,
                        # which none of them can parse -- which is why
                        # `FileMode.Open` printed as a bare `3`. Only a
                        # literal base folds; a symbolic base keeps the exact
                        # pointer text it had, including the `+ 0x0` form -- fix 88
                        dtxt = disp_add(disp)
                        fold = (_fold_bin(base.text, _ATOM_PREC, dtxt[0],
                                          dtxt[2:], _ATOM_PREC, width)
                                if _int_lit(base.text) is not None else None)
                        if fold is not None:
                            ce = self._mk(fold[0], fe.ty, 'int')
                            ce._prec = fold[1]
                            self.set_reg(dst, ce)
                        else:
                            prefix, ty = '', fe.ty
                            if fe.text.startswith('*') and isinstance(base.ty, tuple) \
                                    and self.il._type_enum(base.ty) == 0x0f:
                                # chain-miss offset from a typed pointer addresses
                                # variable payload: a byte offset, so the honest
                                # rvalue casts first (the convention raw stores
                                # use). An already-byte base needs no cast.
                                try:
                                    _pte = self.il._type_enum(self.il.type_from_ptr(base.ty[0]))
                                except Exception:
                                    _pte = None
                                if _pte == 0x05:
                                    ty = base.ty
                                else:
                                    _bt = self._byte_ptr_ty()
                                    if _bt is not None:
                                        prefix, ty = '(byte*)', _bt
                            if prefix:
                                self.set_reg(dst, self._mk('(byte*)%s %s' % (_term_up(base.text, mul=True), dtxt),
                                                           ty, 'ptr'))
                            else:
                                pe = self._mk('(%s %s)' % (_term_up(base.text), dtxt),
                                              ty, 'ptr')
                                if (width == 8 and base.kind == 'arr' and not base._unk and
                                        base.ty and not base.ty[1] & (1 << 29) and
                                        self.il._type_enum(base.ty) == 0x1d and disp >= 0x20 and
                                        not ins.has_segment_prefix):
                                    pe._array_addr = (base, None, 0, disp)
                                self.set_reg(dst, pe)
                else:
                    self.set_reg(dst, self._indexed_lea(ins, base))
                return
            return

        if mn in (Mnemonic.CDQ, Mnemonic.CQO):
            sign_high(self, 4 if mn == Mnemonic.CDQ else 8)
            return
        if mn == Mnemonic.CDQE:
            a = self.reg('RAX')
            self.set_reg('RAX', self._mk('unchecked((long)(int)(%s))' % a.text, _LONG_TY, 'int') if a else None)
            return
        if mn in (Mnemonic.DIV, Mnemonic.IDIV, Mnemonic.MUL) or (mn == Mnemonic.IMUL and ins.op_count == 1):
            wide_math(self, ins, asm)
            return
        if mn in (Mnemonic.BT, Mnemonic.BTS, Mnemonic.BTR, Mnemonic.BTC) and A(0) == OpKind.REGISTER:
            bit_test(self, ins)
            return
        if mn in (Mnemonic.POPCNT, Mnemonic.BSF, Mnemonic.BSR):
            a = self.reg(reg_name(ins.op1_register)) if A(1) == OpKind.REGISTER else self._read_int_operand(ins, asm)
            width = _reg_size(ins.op0_register)
            ty = {2: 'ushort', 4: 'uint', 8: 'ulong'}[width]
            op = {Mnemonic.POPCNT: 'PopCount', Mnemonic.BSF: 'TrailingZeroCount', Mnemonic.BSR: 'Log2'}[mn]
            text = 'System.Numerics.BitOperations.%s(unchecked((%s)(%s)))' % (op, ty, a.text if a else '?')
            write_lane(self, ins.op0_register, self._mk(text, _INT_TY, 'int'))
            # BSF/BSR leave the destination undefined on zero. Their ZF tests
            # the source, including for a zero index from a nonzero value.
            result_flags(self, int_lane(a, width), width)
            return

        # --- binops -----------------------------------------------------
        if mn in (Mnemonic.ADD, Mnemonic.SUB, Mnemonic.IMUL, Mnemonic.AND, Mnemonic.OR,
                  Mnemonic.XOR, Mnemonic.SHL, Mnemonic.SHR, Mnemonic.SAR):
            dst = reg_name(ins.op0_register)
            width = _reg_size(ins.op0_register)
            # 3-operand `imul dst, src, imm` (MSVC's scaled-index
            # idiom): the left operand is op1, NOT the destination's
            # stale old value, and the multiplier is operand 2 --
            # mishandled, an array held in dst renders `arr * idx`
            # with kind 'arr' and every later [dst + base + disp]
            # deref mangles (InputDeviceBuilder 0x1825AA5B0)
            if mn == Mnemonic.IMUL and A(2) in IMM_OPS:
                if A(1) == OpKind.MEMORY:
                    se = (None if getattr(self, '_memory_rhs_loop_guard', False)
                          else self._read_int_operand(ins, asm))
                else:
                    se = self.reg(reg_name(ins.op1_register))
                se = numeric_lane(enum_lane(self, se), width)
                self._hint_tok(se, _INT_TY)
                st = se.text if se else '?'
                sp = (se._prec if se is not None else None) or _ATOM_PREC
                v3 = str(signed_value(imm_of(ins, 2), width))
                fr = _fold_bin(st, sp, '*', v3, _ATOM_PREC, width)
                if fr is not None:
                    e = self._mk(fr[0], self._arty(se, width), 'int')
                    e._prec = fr[1]
                else:
                    e = self._mk(_bin_txt(st, sp, '*', v3, _ATOM_PREC),
                                 self._arty(se, width), 'int')
                    e._prec = _BIN_PREC['*']
                write_lane(self, ins.op0_register, e)
                result_flags(self, e, width, (st, v3))
                return
            logical = mn in (Mnemonic.XOR, Mnemonic.AND, Mnemonic.OR)
            lane = logical_lane if logical or width < 4 and mn in (Mnemonic.SHL, Mnemonic.SHR) else numeric_lane
            a = lane(enum_lane(self, self.reg(dst)), width, ins.op0_register)
            if not logical and a and a.ty and self.il._type_enum(a.ty) == 2:
                a = numeric_lane(a, width)
            be = None
            if A(1) in IMM_OPS:
                v = imm_of(ins, 1)
                if width == 4 or width < 4 and mn in (Mnemonic.ADD, Mnemonic.SUB):
                    v = signed_value(v, width)
                # Spell pointer offsets like the equivalent memory operand.
                if mn in (Mnemonic.ADD, Mnemonic.SUB) and a is not None \
                        and a.kind == 'ptr' and -0x80000000 < v < 0x80000000:
                    btxt = '%+d' % v if v < 0 else '%#x' % v
                else:
                    btxt = str(v)
            elif A(1) == OpKind.REGISTER:
                be = self.reg(reg_name(ins.op1_register))
                if mn not in (Mnemonic.SHL, Mnemonic.SHR, Mnemonic.SAR) and (not a or a.kind == 'int' or width <= 4):
                    be = lane(enum_lane(self, be), width, ins.op1_register)
                btxt = be.text if be else '?'
            elif A(1) == OpKind.MEMORY:
                # A register destination does not imply a register source:
                # sub ecx,[ammo+slot*4+20h] is the real ReloadSMG capacity
                # calculation, not subtraction of an unmodelled value.
                # Structured direct loops replay their native header, so
                # this operand is recomputed on every back edge (ReadSpan,
                # mi 11974). Potential indirect dispatch still keeps the
                # honest unknown because its hidden control flow is unproved.
                if not getattr(self, '_memory_rhs_loop_guard', False):
                    be = lane(enum_lane(self, self._read_int_operand(ins, asm)), width)
                btxt = be.text if be else '?'
            else:
                btxt = '?'
            op = {Mnemonic.ADD: '+', Mnemonic.SUB: '-', Mnemonic.IMUL: '*', Mnemonic.AND: '&',
                  Mnemonic.OR: '|', Mnemonic.XOR: '^', Mnemonic.SHL: '<<', Mnemonic.SHR: '>>',
                  Mnemonic.SAR: '>>'}[mn]
            if mn in (Mnemonic.SHL, Mnemonic.SAR) and be and be.ty and self.il._type_enum(be.ty) in (9, 10, 11):
                btxt = 'unchecked((int)(%s))' % btxt
            if mn == Mnemonic.SHR:
                if width == 8 and A(1) in IMM_OPS and v == 32:
                    upper = self._register_field(a, 4, 4)
                    if upper:
                        self.set_reg(dst, upper)
                        result_flags(self, int_lane(upper, 8), 8)
                        return
                if width < 4 and a and a.kind == 'int':
                    amount = btxt if A(1) in IMM_OPS else 'unchecked((int)(%s))' % btxt
                    text = _bin_txt(a.text, a._prec or _ATOM_PREC, '>>', amount, _ATOM_PREC)
                    e = self._mk(text, _INT_TY, 'int')
                    e._prec = _BIN_PREC['>>']
                else:
                    target, cast = {1: ('int', 'byte'), 2: ('int', 'ushort'),
                                    4: ('int', 'uint'), 8: ('long', 'ulong')}[width]
                    text = 'unchecked((%s)((%s)(%s) >> (int)(%s)))' % (target, cast, a.text if a else '?', btxt)
                    e = self._mk(text, _LONG_TY if width == 8 else _INT_TY, 'int')
                write_lane(self, ins.op0_register, e)
                result_flags(self, e, width, (a.text if a else '?', btxt, *saved_flags))
                return
            if op == '&' and a and be:
                # A zero-extended predicate masks every bit except bit 0.
                if a.ty == _BOOL_TY and getattr(be, '_low_bool', None):
                    be = be._low_bool
                    btxt = be.text
                elif be.ty == _BOOL_TY and getattr(a, '_low_bool', None):
                    a = a._low_bool
            if (a and be and a.ty == be.ty == _BOOL_TY and op in ('&', '|', '^') and
                    (left := bit_condition(a.text)) and (right := bit_condition(btxt))):
                e = self._mk('((%s) %s (%s) ? 1 : 0)' % (left, op, right), _BOOL_TY, 'int')
                write_lane(self, ins.op0_register, e)
                result_flags(self, e, width)
                return
            # `imul r,idx,S; add r, arr` -- the scaled index lands in
            # the base slot; keep the composite ARRAY-typed so a later
            # [r + D] deref folds to `(arr + idx*S)[k]` element syntax
            # instead of raw byte-pointer arithmetic
            if mn == Mnemonic.ADD and be is not None and be.kind == 'arr' \
                    and (a is None or a.kind in ('int', '?')):
                e = self._mk('%s + %s' % (be.text,
                                           _term_up(a.text, mul=True) if a else '?'), be.ty, 'arr')
                write_lane(self, ins.op0_register, e)
                result_flags(self, e, width)
                return
            # self-operand folds: xor/sub with itself -> 0; and/or with itself -> itself
            if A(1) == OpKind.REGISTER and ins.op0_register == ins.op1_register and mn in (Mnemonic.XOR, Mnemonic.SUB):
                e = Expr('0', _LONG_TY if width == 8 else _INT_TY, 'int')
                write_lane(self, ins.op0_register, e)
                result_flags(self, e, width, ('0', '0') if mn == Mnemonic.SUB else None)
                return
            # ADD/SUB of an object address and a constant is also how
            # native code forms a field address for a GC write barrier.
            if mn in (Mnemonic.ADD, Mnemonic.SUB) and a is not None \
                    and a.kind in ('obj', 'sfblob') and A(1) in IMM_OPS \
                    and _reg_size(ins.op0_register) == 8:
                offset = imm_of(ins, 1) * (1 if mn == Mnemonic.ADD else -1)
                field = self._field_expr(a, offset, 8)
                if field.ty is not None and not field.text.startswith('*') \
                        and (field.text.startswith(_recv_fold(a.text) + '.') or a.kind == 'sfblob'):
                    e = self._mk('&' + field.text, field.ty, 'ptr')
                    write_lane(self, ins.op0_register, e)
                    result_flags(self, e, width)
                    return
            if mn == Mnemonic.XOR and btxt == '1' and a is not None \
                    and a.ty is not None and self.il._type_enum(a.ty) == 0x02:
                cond = bit_condition(a.text) or a.text
                if _int_lit(cond) is None:
                    result = self._mk('!(%s)' % cond, a.ty, 'int')
                    write_lane(self, ins.op0_register, result)
                    result_flags(self, result, width)
                    return
            if op in ('&', '|', '^'):
                if a and a.ty and self.il._type_enum(a.ty) == 2:
                    a = numeric_lane(a, width)
                if be and be.ty and self.il._type_enum(be.ty) == 2:
                    be = numeric_lane(be, width)
                    btxt = be.text
            # The signed loop limit comes from SUB r32,r32; the immediately
            # following CMP replaces its flags. Preserve dword wraparound
            # even if the emitted assembly is compiled in checked mode.
            bound=getattr(self,'_length_differences',{}).get(ins.ip)
            if (bound and a and be and a.text==bound[0]+'.Length' and be.text==bound[1] and
                    self.il._closed_type_key(a.ty)==self.il._closed_type_key(be.ty)==(8,0)):
                e=self._mk('unchecked(%s - %s)' % (a.text,be.text),_INT_TY,'int')
                self.set_reg(dst,e);self.flags=None;return
            # GPR arithmetic/logic is integer by construction (floats go
            # through SSE): type the operands and, when nothing better is
            # known, the result
            lane = _LONG_TY if width == 8 else _INT_TY
            self._hint_tok(a, lane)
            self._hint_tok(be, _INT_TY if op in ('<<', '>>') else lane)
            rty = self._arty(a, width)
            rkind = a.kind if a else '?'
            if width <= 4 and rkind == '?' and rty == _INT_TY:
                rkind = 'int'
            if mn == Mnemonic.ADD and be is not None and be.kind == 'ptr' \
                    and (a is None or a.kind in ('int', '?')):
                # integer offset plus a pointer (`off + cursor` payload
                # destinations) composes an address: pointer kind so uses
                # render compilable arithmetic. The type only when the
                # pointer is byte-proven; otherwise honestly untyped.
                rkind = 'ptr'
                rty = be.ty if self._is_byte_ptr_ty(be.ty) else None
            a_txt = a.text if a else '?'
            if width == 8 and mn in (Mnemonic.SHL, Mnemonic.SAR) and _int_lit(a_txt) is not None:
                a_txt = str(_int_lit(a_txt)) + 'L'
            ap = a._prec if a is not None else None
            bp = be._prec if be is not None else None
            if len(a_txt) + len(btxt) > 160:
                if a is not None and not getattr(self, 'dry', False) \
                        and not getattr(a, '_no_bind', False) \
                        and getattr(a, '_alloc', None) is None \
                        and len(a.text or '') >= _USE_BIND_MIN:
                    # the operand re-renders at every later use; bind it
                    # so one typed temp is shared. Minting an anonymous
                    # twin here would sit outside a later bind's rewrite
                    # window and duplicate the full text. Dry keeps the
                    # old spelling so phi discovery sees today's texts.
                    self._bind(a)
                    a_txt, ap = a.text, None
                else:
                    temp = self.new_var()
                    self.emit(ip, 'var %s = %s;' % (temp, a_txt), None)
                    a_txt = temp
                    ap = None
            if mn in (Mnemonic.ADD, Mnemonic.SUB) and btxt == '1':
                e = self._mk(_bin_txt(a_txt, ap or _ATOM_PREC, op, '1', _ATOM_PREC),
                             rty, rkind)
                e._prec = _BIN_PREC[op]
                write_lane(self, ins.op0_register, e)
            elif op in ('&', '|') and btxt == a_txt:
                e = a
                write_lane(self, ins.op0_register, a)
            else:
                # LEA can form the scaled address before ADD supplies the header.
                if mn == Mnemonic.ADD and width == 8 and a and a.ty and A(1) in IMM_OPS:
                    address = a._array_addr
                    if address and address[1] is not None:
                        array, index, scale, bias = address
                        address = (array, index, scale, bias + imm_of(ins))
                        af = self._arr_elem_expr(*address, None)
                    else:
                        af = self._arr_add_fold(a.text, btxt, a.ty)
                    if af is not None:
                        value = self._mk('&' + af.text, af.ty, 'ptr')
                        value._array_addr = address
                        self.set_reg(dst, value)
                        return
                fr = _fold_bin(a_txt, ap or _ATOM_PREC, op, btxt,
                               bp or _ATOM_PREC, width)
                if fr is not None:
                    ftxt, fprec = fr
                    e = self._mk(ftxt, rty,
                                 rkind if rkind != '?' else 'int')
                    e._prec = fprec
                else:
                    e = self._mk(_bin_txt(a_txt, ap or _ATOM_PREC, op, btxt,
                                          bp or _ATOM_PREC), rty, rkind)
                    e._prec = _BIN_PREC[op]
                write_lane(self, ins.op0_register, e)
            if width == 8 and a and mn == Mnemonic.ADD:
                if A(1) in IMM_OPS:
                    self._record_index(e, a, 1, v)
                    if (not a._unk and a.kind == 'arr' and a.ty and not a.ty[1] & (1 << 29) and
                            self.il._type_enum(a.ty) == 0x1d and a._array_addr is None and v >= 0x20):
                        e._array_addr = (a, None, 0, v)
                elif ins.op0_register == ins.op1_register:
                    self._record_index(e, a, 2, 0)
            if width == 8 and a and be and not a._unk and not be._unk:
                if (mn == Mnemonic.SUB and a.kind == be.kind == 'arr' and a.ty and be.ty and
                        a.text.isidentifier() and be.text.isidentifier() and self.il._type_enum(a.ty) == 0x1d and
                        self.il._closed_type_key(a.ty) == self.il._closed_type_key(be.ty)):
                    e._array_delta = a, be
                # Row-major addressing: row * bounds[1].length + column.
                if mn == Mnemonic.IMUL and be._matrix and len(be._matrix) == 1 and a.kind == be.kind == 'int':
                    e._matrix = (*be._matrix, a)
                elif mn == Mnemonic.ADD and a._matrix and len(a._matrix) == 2 and be.kind == 'int':
                    e._matrix = (*a._matrix, be)
            operands = ((a_txt, btxt, *saved_flags) if mn in
                        (Mnemonic.ADD, Mnemonic.SUB, Mnemonic.IMUL, Mnemonic.SHL, Mnemonic.SAR) else None)
            result_flags(self, e, width, operands)
            return
        if mn in (Mnemonic.INC, Mnemonic.DEC):
            dst = reg_name(ins.op0_register)
            width = _reg_size(ins.op0_register)
            a = numeric_lane(self.reg(dst), width, ins.op0_register)
            self._hint_tok(a, _LONG_TY if width == 8 else _INT_TY)
            e = self._mk(_bin_txt(a.text if a else '?', (a._prec if a else None) or _ATOM_PREC,
                                  '+' if mn == Mnemonic.INC else '-', '1', _ATOM_PREC),
                         self._arty(a, width), a.kind if a else '?')
            e._prec = _BIN_PREC['+'] if mn == Mnemonic.INC else _BIN_PREC['-']
            write_lane(self, ins.op0_register, e)
            # inc/dec write ZF/SF/OF (not CF): keep the result for jcc
            result_flags(self, e, width, (a.text, '1', carry) if a else None)
            return
        if mn in (Mnemonic.NEG, Mnemonic.NOT) and A(0) == OpKind.REGISTER:
            dst = reg_name(ins.op0_register)
            width = _reg_size(ins.op0_register)
            a = numeric_lane(self.reg(dst), width, ins.op0_register)
            self._hint_tok(a, _LONG_TY if width == 8 else _INT_TY)
            # 132e: NOT is the bitwise complement, not negation
            op = '-' if mn == Mnemonic.NEG else '~'
            e = self._mk(_unary_txt(op, a.text if a else '?', a._prec if a else None),
                         self._arty(a, width), a.kind if a else '?')
            write_lane(self, ins.op0_register, e)
            if mn == Mnemonic.NEG:
                result_flags(self, e, width, ('0', a.text) if a else None)
            return
        if mn == Mnemonic.BSWAP:
            if self._bswap_leaf(ins, insns):
                return
            dst = reg_name(ins.op0_register)
            width = _reg_size(ins.op0_register)
            a = int_lane(self.reg(dst), width)
            method = getattr(self, '_current_method', None)
            if (a and a.ty and a.kind == 'int' and not a._unk and not a.ty[1] & (1 << 29) and
                    self.il._type_enum(a.ty) in (8, 9, 10, 11) and width in (4, 8) and
                    getattr(method, 'name', '') != 'ReverseEndianness' and
                    not (method and 0 <= method.return_type < len(self.il.types) and
                         self.il.types[method.return_type] and self.il.types[method.return_type][1] & (1 << 29))):
                ty = 'int' if width == 4 else 'long'
                text = 'System.Buffers.Binary.BinaryPrimitives.ReverseEndianness(unchecked((%s)(%s)))' % (ty, a.text)
                self.set_reg(dst, self._mk(text, _INT_TY if width == 4 else _LONG_TY, 'int'))
                return
        if mn in (Mnemonic.MAXSS, Mnemonic.MINSS, Mnemonic.MAXSD, Mnemonic.MINSD):
            # MAXSS/MINSS were absent from every handler, so the destination
            # kept a stale live value (usually a fabricated `0f`). Hardware
            # semantics: return the SECOND operand on equal or unordered
            # (NaN), which is exactly this conditional -- not Math.Max,
            # which propagates NaN differently.
            dst = reg_name(ins.op0_register)
            a = self.reg(dst)
            if A(1) == OpKind.REGISTER:
                be = self.reg(reg_name(ins.op1_register))
            else:
                be = self._read_mem(ins, asm)
            fty = _R4_TY if mn in (Mnemonic.MAXSS, Mnemonic.MINSS) else _R8_TY
            self._hint_tok(a, fty)
            self._hint_tok(be, fty)
            av = self._fp_operand(a)
            bv = self._fp_operand(be)
            if len(av.text) + len(bv.text) > 40:
                # a nested max/min doubles both operand texts at every
                # level; bind long operand expressions to real temps once
                # (never the fabricated = 0 overflow placeholder that
                # _mk emits past its cap).
                for _e in (av, bv):
                    if len(_e.text) > 12 and not _e._unk:
                        self._bind(_e)
            cmp_op = '>' if mn in (Mnemonic.MAXSS, Mnemonic.MAXSD) else '<'
            e = self._mk('(%s %s %s ? %s : %s)' % (
                av.text, cmp_op, bv.text, av.text, bv.text),
                av.ty if (av is not None and isinstance(av.ty, tuple)) else fty,
                'float')
            self.set_reg(dst, e)
            return
        if mn in (Mnemonic.ADDSS, Mnemonic.ADDSD, Mnemonic.SUBSS, Mnemonic.SUBSD,
                  Mnemonic.MULSS, Mnemonic.MULSD, Mnemonic.DIVSS, Mnemonic.DIVSD):
            dst = reg_name(ins.op0_register)
            a = self.reg(dst)
            if A(1) == OpKind.REGISTER:
                be = self.reg(reg_name(ins.op1_register))
            else:
                e = self._read_mem(ins, asm)
                be = e
                if ins.ip in getattr(self,'_scale_operands',()):
                    from il2cpp.two_lane_scale import sample_operand
                    be=sample_operand(self,ins,e,self._scale_operands[ins.ip])
            op = {Mnemonic.ADDSS: '+', Mnemonic.ADDSD: '+', Mnemonic.SUBSS: '-', Mnemonic.SUBSD: '-',
                  Mnemonic.MULSS: '*', Mnemonic.MULSD: '*', Mnemonic.DIVSS: '/', Mnemonic.DIVSD: '/'}[mn]
            sfx = 'f' if mn in (Mnemonic.ADDSS, Mnemonic.SUBSS, Mnemonic.MULSS, Mnemonic.DIVSS) else 'd'
            # SSE arithmetic is float by construction; SS operates on R4 and
            # SD on R8
            fty = _R4_TY if sfx == 'f' else _R8_TY
            if (a and a._prec in (_BIN_PREC['^'], _BIN_PREC['&']) and
                    self.il._type_enum(a.ty) == self.il._type_enum(fty)):
                a = self._masked_scalar_operand(a, insns, idx)
            aparts = getattr(a, '_parts', None)
            a_lane = getattr(a, '_slice', None) is not None
            b_lane = getattr(be, '_slice', None) is not None
            if (not aparts and not a_lane and not b_lane) or (
                    aparts and not all(self.il._type_enum(v.ty) == 0x0c
                                       for _, v, _, _ in aparts)):
                self._hint_tok(a, fty)
                self._hint_tok(be, fty)
                b_txt = self._fp_operand(be).text
                if op == '+' and _int_lit(b_txt) is not None and _int_lit(b_txt) < 0:
                    op, b_txt = '-', str(-_int_lit(b_txt))
                fe = self._mk(_bin_txt(self._fp_operand(a).text,
                                       (a._prec if a else None) or _ATOM_PREC,
                                       op, b_txt,
                                       (be._prec if be else None) or _ATOM_PREC),
                              a.ty if (a is not None and isinstance(a.ty, tuple)) else fty,
                              'float')
                fe._prec = _BIN_PREC.get(op)
                self.set_reg(dst, fe)
                return
            width = 4 if sfx == 'f' else 8
            # Scalar SSE arithmetic changes only the low lane.  Keep the
            # untouched high lanes as provenance for a later shuffle/unpack
            # instead of replacing the whole symbolic XMM register.
            a0 = self._piece_value(a, 0, width, fty) if a is not None else None
            b0 = self._piece_value(be, 0, width, fty) if be is not None else None
            a0 = a0 or a
            b0 = b0 or be
            self._hint_tok(a0, fty)
            self._hint_tok(b0, fty)
            b_txt = self._fp_operand(b0).text
            if op == '+' and _int_lit(b_txt) is not None and _int_lit(b_txt) < 0:
                op, b_txt = '-', str(-_int_lit(b_txt))
            low = self._mk(_bin_txt(self._fp_operand(a0).text,
                                    (a0._prec if a0 else None) or _ATOM_PREC,
                                    op, b_txt,
                                    (b0._prec if b0 else None) or _ATOM_PREC),
                           a0.ty if (a0 is not None and isinstance(a0.ty, tuple)) else fty,
                           'float')
            low._prec = _BIN_PREC.get(op)
            fe = self._copy_expr(low)
            parts = [(0, low, 0, width)]
            for off in range(width, 16, width):
                high = self._piece_value(a, off, width, fty) if a is not None else None
                if high is not None:
                    parts.append((off, high, 0, width))
            if len(parts) > 1:
                fe._parts = parts
            self.set_reg(dst, fe)
            return
        if mn == Mnemonic.UNPCKLPS:
            dst = reg_name(ins.op0_register)
            left = self.reg(dst)
            right = (self.reg(reg_name(ins.op1_register)) if A(1) == OpKind.REGISTER
                     else self._read_mem(ins, asm))
            packed = Expr('?', None, 'bits')
            parts = []
            for lo, origin, offset in ((0, left, 0), (4, right, 0),
                                       (8, left, 4), (12, right, 4)):
                if origin is not None:
                    value = self._piece_value(origin, offset, 4, _R4_TY)
                    if value is not None:
                        parts.append((lo, value, 0, 4))
            packed._parts = parts
            self.set_reg(dst, packed)
            return
        if mn == Mnemonic.SHUFPS and A(2) in (OpKind.IMMEDIATE8, OpKind.IMMEDIATE8TO32):
            # Two low lanes from the destination, two high lanes from the source.
            dst = reg_name(ins.op0_register)
            left = self.reg(dst)
            right = (self.reg(reg_name(ins.op1_register)) if A(1) == OpKind.REGISTER
                     else self._read_mem(ins, asm))
            try:
                imm8 = imm_of(ins, 2) & 0xFF
            except Exception:
                imm8 = None
            parts = []
            ok = left is not None and right is not None and imm8 is not None
            if ok:
                for i in range(4):
                    sel = (imm8 >> (2 * i)) & 3
                    origin = left if i < 2 else right
                    value = self._lane_value(origin, sel * 4, _R4_TY)
                    if value is None:
                        ok = False
                        break
                    parts.append((i * 4, value, 0, 4))
            if ok:
                packed = Expr('?', None, 'bits')
                packed._parts = parts
                self.set_reg(dst, packed)
                return
        if mn == Mnemonic.PSHUFD and A(2) in (OpKind.IMMEDIATE8, OpKind.IMMEDIATE8TO32):
            # All four lanes from src under the same imm8 map.
            dst = reg_name(ins.op0_register)
            right = (self.reg(reg_name(ins.op1_register)) if A(1) == OpKind.REGISTER
                     else self._read_mem(ins, asm))
            try:
                imm8 = imm_of(ins, 2) & 0xFF
            except Exception:
                imm8 = None
            parts = []
            ok = right is not None and imm8 is not None
            if ok:
                for i in range(4):
                    sel = (imm8 >> (2 * i)) & 3
                    value = self._lane_value(right, sel * 4, _R4_TY)
                    if value is None:
                        ok = False
                        break
                    parts.append((i * 4, value, 0, 4))
            if ok:
                packed = Expr('?', None, 'bits')
                packed._parts = parts
                self.set_reg(dst, packed)
                return
        if mn == Mnemonic.UNPCKHPS:
            # Interleave UPPER halves: dst = [d2, s2, d3, s3].
            dst = reg_name(ins.op0_register)
            left = self.reg(dst)
            right = (self.reg(reg_name(ins.op1_register)) if A(1) == OpKind.REGISTER
                     else self._read_mem(ins, asm))
            parts = []
            ok = left is not None and right is not None
            if ok:
                for lo, origin, offset in ((0, left, 8), (4, right, 8),
                                          (8, left, 12), (12, right, 12)):
                    value = self._lane_value(origin, offset, _R4_TY)
                    if value is None:
                        ok = False
                        break
                    parts.append((lo, value, 0, 4))
            if ok:
                packed = Expr('?', None, 'bits')
                packed._parts = parts
                self.set_reg(dst, packed)
                return
        if mn in (Mnemonic.CVTDQ2PS, Mnemonic.CVTDQ2PD) and ip not in getattr(self, '_sqrt_low_sites', {}).get('convert', ()):
            dst = reg_name(ins.op0_register)
            src = (self.reg(reg_name(ins.op1_register)) if A(1) == OpKind.REGISTER
                   else self._read_mem(ins, asm))
            width, ty, cast = (4, _R4_TY, 'float') if mn == Mnemonic.CVTDQ2PS else (8, _R8_TY, 'double')
            parts = []
            for i in range(16 // width):
                lane = self._lane_value(src, i * 4, _INT_TY)
                if not lane:
                    break
                value = Expr('(%s)(%s)' % (cast, lane.text), ty, 'float')
                parts.append((i * width, value, 0, width))
            else:
                packed = Expr(parts[0][1].text, ty, 'float')
                packed._parts = parts
                self.set_reg(dst, packed)
                return
        if mn in (Mnemonic.XORPS, Mnemonic.XORPD, Mnemonic.ANDPS, Mnemonic.ANDPD, Mnemonic.ANDNPS,
                  Mnemonic.ORPS, Mnemonic.PXOR):
            dst = reg_name(ins.op0_register)
            a = self.reg(dst)
            if A(1) == OpKind.REGISTER:
                be = self.reg(reg_name(ins.op1_register))
            else:
                be = self._read_mem(ins, asm)
            op = {Mnemonic.XORPS: '^', Mnemonic.XORPD: '^', Mnemonic.PXOR: '^',
                  Mnemonic.ANDPS: '&', Mnemonic.ANDPD: '&', Mnemonic.ANDNPS: '&', Mnemonic.ORPS: '|'}[mn]
            # the packed logicals are float-class even though they operate
            # on raw bits; self-xor is the compiler's float zero
            if mn in (Mnemonic.XORPS, Mnemonic.XORPD, Mnemonic.PXOR) \
                    and A(1) == OpKind.REGISTER \
                    and ins.op0_register == ins.op1_register \
                    and (a is None or be is None or a.text == be.text
                         or (a.text == '0f' and be.text == '0f')):
                e = Expr('0f', a.ty if a else None, 'float')
                e._bytes = bytes(16)
                self.set_reg(dst, e)
                # Unlike integer XOR, packed logicals preserve EFLAGS. A
                # subsequent jcc still tests the preceding cmp/test/ucomis.
                return
            # xor of two materialized float zeros folds (ctor zeroing
            # sprays `xor xmm0,xmm0` after both sides were already
            # loaded as 0f by earlier moves)
            if mn in (Mnemonic.XORPS, Mnemonic.XORPD, Mnemonic.PXOR) \
                    and a is not None and be is not None \
                    and a.text == '0f' and be.text == '0f':
                e = Expr('0f', a.ty, 'float')
                self.set_reg(dst, e)
                return
            self._hint_tok(a, _R4_TY)
            self._hint_tok(be, _R4_TY)
            b_txt = self._fp_operand(be).text
            packed = _bin_txt(self._fp_operand(a).text, (a._prec if a else None) or _ATOM_PREC,
                              op, b_txt, (be._prec if be else None) or _ATOM_PREC)
            fe = self._mk(packed, a.ty if (a is not None and isinstance(a.ty, tuple)) else _R4_TY, 'float')
            fe._prec = _BIN_PREC.get(op)
            if (mn in (Mnemonic.ANDPS, Mnemonic.ANDPD, Mnemonic.XORPS, Mnemonic.XORPD) and ins.is_ip_rel_memory_operand and
                    a is not None and a.kind == 'float' and not a._unk and a.ty and
                    not (a.ty[1] & (1 << 29)) and self.il._type_enum(a.ty) in (12, 13) and
                    a.text not in ('?', '_', '') and fe.text == packed):
                bits = getattr(be, '_bytes', b'')
                size = 4 if self.il._type_enum(a.ty) == 12 else 8
                sign = 1 << (size * 8 - 1)
                mask = (sign if op == '^' else sign - 1).to_bytes(size, 'little')
                va = ins.ip_rel_memory_address
                if len(bits) == 16 and bits[:size] == mask and any(
                        s.name == '.rdata' and not s.chars & 0x80000000 and
                        s.addr <= va <= s.addr + s.rawsize - 16 for s in self.bin.sections):
                    # Retain the packed spelling in the register: other lanes
                    # need not contain anything related to the scalar value.
                    low = (_unary_txt('-', a.text, a._prec) if op == '^' else
                           'System.Math.Abs(%s)' % a.text)
                    owner = getattr(self, '_current_td', None)
                    method = getattr(self, '_current_method', None)
                    if (op == '&' and getattr(owner, 'namespace', '') == 'System' and
                            owner.name in ('Math', 'MathF') and getattr(method, 'name', '') == 'Abs'):
                        # The implementation of the intrinsic must not call itself.
                        low = (('System.BitConverter.Int32BitsToSingle('
                                'System.BitConverter.SingleToInt32Bits(%s) & int.MaxValue)') if size == 4 else
                               ('System.BitConverter.Int64BitsToDouble('
                                'System.BitConverter.DoubleToInt64Bits(%s) & long.MaxValue)')) % a.text
                    consumer = insns[idx + 1] if idx + 1 < len(insns) else None
                    block = getattr(self.out, 'block', None)
                    if consumer is None and block is not None and len(block.succs) == 1:
                        # A second branch can join directly at the scalar RET.
                        following = self._blocks[block.succs[0]].insns
                        consumer = following[0] if following else None
                    if (dst == 'XMM0' and consumer and consumer.mnemonic == Mnemonic.RET and
                            consumer.ip == ins.next_ip and method is not None and
                            0 <= method.return_type < len(self.il.types)):
                        rt = self.il.types[method.return_type]
                        if rt and not rt[1] & (1 << 29) and self.il._type_enum(rt) == self.il._type_enum(a.ty):
                            # RET consumes only the managed float. No high lane
                            # is observable in this return, including in flat mode.
                            self.set_reg(dst, Expr(low, rt, 'float'))
                            return
                    self._masked_scalar = ip, fe, packed, low
            self.set_reg(dst, fe)
            return
        # Packed opcodes used as scalar low-lane operations in the
        # compiler's proved sqrt/helper diamond.  Decompiler records only the
        # exact native IPs whose alternate arm calls the structurally
        # recognized scalar helper; that alternate cannot produce an
        # observable high lane, which proves the packed high lane is dead.
        sqrt_sites = getattr(self, '_sqrt_low_sites', {})
        if (mn in (Mnemonic.CVTPS2PD, Mnemonic.CVTDQ2PD)
                and ip in sqrt_sites.get('convert', ())):
            dst = reg_name(ins.op0_register)
            if A(1) == OpKind.REGISTER:
                value = self.reg(reg_name(ins.op1_register))
            else:
                value = self._read_mem(ins, asm)
            sty = _R4_TY if mn == Mnemonic.CVTPS2PD else _INT_TY
            self._hint_tok(value, sty)
            self.set_reg(dst, self._mk('(double)(%s)' % (
                value.text if value else '?'), _R8_TY, 'float'))
            return
        if mn == Mnemonic.SQRTPD and ip in sqrt_sites.get('root', ()):
            dst = reg_name(ins.op0_register)
            if A(1) == OpKind.REGISTER:
                value = self.reg(reg_name(ins.op1_register))
            else:
                value = self._read_mem(ins, asm)
            self._hint_tok(value, _R8_TY)
            result = self._mk('Math.Sqrt(%s)' % (
                value.text if value else '?'), _R8_TY, 'float')
            result._no_bind = True
            self.set_reg(dst, result)
            return
        if mn == Mnemonic.CVTPD2PS and ip in sqrt_sites.get('narrow', ()):
            dst = reg_name(ins.op0_register)
            if A(1) == OpKind.REGISTER:
                value = self.reg(reg_name(ins.op1_register))
            else:
                value = self._read_mem(ins, asm)
            self._hint_tok(value, _R8_TY)
            result = self._mk('(float)(%s)' % (
                value.text if value else '?'), _R4_TY, 'float')
            self.set_reg(dst, result)
            return
        if mn in (Mnemonic.SQRTSS, Mnemonic.SQRTSD):
            dst = reg_name(ins.op0_register)
            if A(1) == OpKind.REGISTER:
                a = self.reg(reg_name(ins.op1_register))
            else:
                a = self._read_mem(ins, asm)
            fty = _R4_TY if mn == Mnemonic.SQRTSS else _R8_TY
            self._hint_tok(a, fty)
            # Math.Sqrt returns Double; SQRTSS produces a Single. Keep
            # that narrowing explicit so the recovered expression compiles
            # in a float return/assignment on Unity profiles without MathF.
            text = 'Math.Sqrt(%s)' % (a.text if a else '?')
            if mn == Mnemonic.SQRTSS:
                text = '(float)' + text
            fe = self._mk(text, fty, 'float')
            self.set_reg(dst, fe)
            return
        if mn in (Mnemonic.CVTSS2SD, Mnemonic.CVTSD2SS, Mnemonic.CVTSI2SS, Mnemonic.CVTSI2SD,
                  Mnemonic.CVTTSS2SI, Mnemonic.CVTTSD2SI):
            dst = reg_name(ins.op0_register)
            if A(1) == OpKind.REGISTER:
                a = self.reg(reg_name(ins.op1_register))
            else:
                a = self._read_mem(ins, asm)
            if mn == Mnemonic.CVTSS2SD:
                t, txt, sty, dty = 'float', '(double)(%s)', _R4_TY, _R8_TY
            elif mn == Mnemonic.CVTSD2SS:
                t, txt, sty, dty = 'float', '(float)(%s)', _R8_TY, _R4_TY
            elif mn in (Mnemonic.CVTSI2SS, Mnemonic.CVTSI2SD):
                width = _reg_size(ins.op1_register) if ins.op1_register else MemorySizeExt.size(ins.memory_size)
                sty = _LONG_TY if width == 8 else _INT_TY
                a = numeric_lane(a, width)
                t, txt, dty = ('float', '(float)(%s)', _R4_TY) if mn == Mnemonic.CVTSI2SS else (
                    'float', '(double)(%s)', _R8_TY)
            else:
                sty = _R4_TY if mn == Mnemonic.CVTTSS2SI else _R8_TY
                wide = _reg_size(ins.op0_register) == 8
                cast, dty = ('long', _LONG_TY) if wide else ('int', _INT_TY)
                if not a or a._unk:
                    self.set_reg(dst, self._unknown_register())
                    return
                self._hint_tok(a, sty)
                # Masked CVTT returns integer indefinite on NaN and overflow.
                # Modern CLR casts saturate instead. Sample mutable operands once.
                x = (a.text if a.text.isidentifier() and a.text not in getattr(self, '_ref_params', ()) else
                     self._materialize(a, limit=0))
                limit = str(1 << (63 if wide else 31)) + ('f' if sty == _R4_TY else 'd')
                text = f'({x} >= -{limit} && {x} < {limit} ? unchecked(({cast}){x}) : {cast}.MinValue)'
                self.set_reg(dst, self._mk(text, dty, 'int'))
                return
            self._hint_tok(a, sty)
            self.set_reg(dst, self._mk(txt % (a.text if a else '?'), dty, t))
            return
        # --- float compares ---------------------------------------------
        if mn in (Mnemonic.COMISS, Mnemonic.UCOMISS, Mnemonic.COMISD, Mnemonic.UCOMISD):
            # flag-operand reads render nothing: the jcc/setcc/cmov
            # consumer counts the comparison text's single rendering,
            # so these reads must not also count (batch 37)
            self._copying = True
            a = self.reg(reg_name(ins.op0_register)) if A(0) == OpKind.REGISTER else None
            if A(1) == OpKind.REGISTER:
                be = self.reg(reg_name(ins.op1_register))
            else:
                be = self._read_mem(ins, asm)
            self._copying = False
            # SSE compares are float compares; SS pairs with R4, SD with R8
            fty = _R4_TY if mn in (Mnemonic.COMISS, Mnemonic.UCOMISS) else _R8_TY
            self._hint_tok(a, fty)
            self._hint_tok(be, fty)
            self.flags = (a, be)
            return

        # --- cmp/test/flags ---------------------------------------------
        if mn in (Mnemonic.CMP, Mnemonic.TEST):
            width = (MemorySizeExt.size(ins.memory_size) if A(0) == OpKind.MEMORY
                     else _reg_size(ins.op0_register))
            # The flag consumer counts the render. Keep the cast witness for
            # pointer compares; integer comparisons use only the native lane.
            self._copying = True
            try:
                a = (self._read_int_operand(ins, asm, insns, idx) if A(0) == OpKind.MEMORY
                     else self.reg(reg_name(ins.op0_register)))
                if A(1) in IMM_OPS:
                    v = signed_value(imm_of(ins), width)
                    if v:
                        self._hint_tok(a, _INT_TY)
                    rhs = str(v)
                    if (mn == Mnemonic.CMP and v == 0 and width == 8 and a and not a._unk and
                            a.kind in ('arr', 'obj', 'str') and self._is_ref_elem(a.ty) and
                            (self.il._type_enum(a.ty) != 0x15 or self._td_of(a.ty) is not None)):
                        rhs = 'null'
                    be = Expr(rhs, None, 'int')
                elif A(1) == OpKind.REGISTER:
                    be = self.reg(reg_name(ins.op1_register))
                else:
                    be = self._read_int_operand(ins, asm, insns, idx)
            finally:
                self._copying = False
            # Keep the enum until the consumer can name a literal comparison.
            if mn == Mnemonic.TEST or A(1) not in IMM_OPS:
                a = enum_lane(self, a)
            a = int_lane(a, width, ins.op0_register)
            if A(1) not in IMM_OPS:
                be = int_lane(enum_lane(self, be), width, ins.op1_register)
            self.flags = self._test_flags(a, be) if mn == Mnemonic.TEST else (a, be)
            self._flags_width = width
            return
        if mn in _SET_AS_J:
            jump = _SET_AS_J[mn]
            op = self.CMP_OPS.get(jump)
            lhs, rhs = self.flags or (None, None)
            self._note_use(lhs)
            self._note_use(rhs)
            lt, rt = lhs.text if lhs else '?', rhs.text if rhs else '?'
            cond = compare_text(self, mn, op, lt, rt)
            # SETcc reads flags without modifying them. A second SETcc may
            # use the same unordered/ordered comparison (e.g. SETE, SETNP).
            # Bind the predicate itself so a long SETcc never declares a
            # Boolean temporary with a numeric ternary on its right side.
            if len(cond) > 128:
                cond = self._materialize(Expr(cond, _BOOL_TY, 'int'), limit=0)
            if A(0) == OpKind.MEMORY:
                part = integer_part(self, ins)
                if part:
                    write_part(self, ins, asm, part, source=f'({cond} ? 1 : 0)')
                else:
                    self._write_mem(ins, asm, predicate=cond)
            else:
                write_lane(self, ins.op0_register, Expr('(%s ? 1 : 0)' % cond, _BOOL_TY, 'int'))
            return
        if mn in _CMOV_AS_J:
            width = _reg_size(ins.op0_register)
            # Selecting zero precisely when the tested reference is null
            # preserves its identity. A memory-source CMOV still performs a read.
            if (width == 8 and A(1) == OpKind.REGISTER and mn in (Mnemonic.CMOVE, Mnemonic.CMOVNE) and
                    self.flags and self._flags_width == 8 and self._flags_mn in (Mnemonic.TEST, Mnemonic.CMP)):
                tested, rhs = self.flags
                keep = dict.get(self.regs, reg_name(ins.op0_register))
                take = dict.get(self.regs, reg_name(ins.op1_register))
                value, zero = (keep, take) if mn == Mnemonic.CMOVE else (take, keep)
                if (value and value is tested and not value._unk and self._is_ref_elem(value.ty) and
                        rhs and rhs.text in ('null', '0', '0L') and zero and not zero._unk and
                        zero.kind in ('int', 'null') and zero.text in ('0', '0L', 'null')):
                    self.set_reg(reg_name(ins.op0_register), value)
                    return
            old = int_lane(self.reg(reg_name(ins.op0_register)), width)
            op = self.CMP_OPS.get(_CMOV_AS_J[mn])
            lhs, rhs = self.flags or (None, None)
            self._note_use(lhs)
            self._note_use(rhs)
            cond = compare_text(self, mn, op, lhs.text if lhs else '?', rhs.text if rhs else '?')
            if cond != 'unknown':
                cond = '(%s)' % cond
            if A(1) == OpKind.REGISTER:
                src = self.reg(reg_name(ins.op1_register))
            elif A(1) == OpKind.MEMORY:
                src = self._read_int_operand(ins, asm)
                if (width == 8 and src and not src._unk and src.kind in ('obj', 'str', 'arr') and
                        self._is_ref_elem(src.ty) and old and not old._unk and old.kind == 'int' and
                        old.text in ('0', '0L')):
                    old = Expr('null', src.ty, 'null')
            else:
                src = None
            src = int_lane(src, width)
            ty = src.ty if (src is not None and src.ty is not None) else (old.ty if old is not None else None)
            kind = src.kind if src is not None else (old.kind if old is not None else '?')
            if (mn == Mnemonic.CMOVE and width == 8 and self._flags_mn == Mnemonic.CMP and
                    self._flags_width == 8 and lhs and lhs.kind == 'klass' and src and lhs.recv is src and
                    not src._unk and rhs and rhs.kind == 'klass' and not rhs._unk and
                    old and not old._unk and old.text in ('0', '0L', 'null')):
                from il2cpp.dec.typechecks import sealed_select
                selected = sealed_select(self, src, rhs)
                if selected:
                    self.set_reg(reg_name(ins.op0_register), selected)
                    return
            res = self._mk('(%s ? %s : %s)' % (
                cond, src.text if src is not None else '?',
                old.text if old is not None else '?'), ty, kind)
            if width == 8 and cond != 'unknown' and src and old and not src._unk and not old._unk:
                res._ref_select = (cond, src, old)
            write_lane(self, ins.op0_register, res)
            return
        if mn == Mnemonic.XCHG and A(0) == A(1) == OpKind.REGISTER:
            left, right = ins.op0_register, ins.op1_register
            width = _reg_size(left)
            a = int_lane(self.reg(reg_name(left)), width, left)
            b = int_lane(self.reg(reg_name(right)), width, right)
            write_lane(self, left, b)
            write_lane(self, right, a)
            return

        # Unmodelled register results are unknown. A memory write cannot be
        # represented by killing a register: report an incomplete body.
        info = _INFO.info(ins)
        if any(mem.access in _WRITES for mem in info.used_memory()):
            raise IncompleteLift('unsupported memory effect at %#x: %s' % (ip, ins))
        for used in info.used_registers():
            if used.access in _WRITES:
                if reg_name(used.register) == 'RSP':
                    raise IncompleteLift('unsupported stack effect at %#x' % ip)
                unknown = Expr('unknown', None, '?')
                unknown._unk = True
                self.set_reg(reg_name(used.register), unknown)
        if asm:
            self.emit(ip, '', asm)

    def _test_flags(self, a, b):
        if not a or not b:
            return None
        if a.text == b.text:
            return a, Expr('0' if self._test_is_value(a) else 'null', None, 'int')
        if a.ty and self.il._type_enum(a.ty) == 2 and b.text == '1':
            return a, Expr('0', None, 'int')
        value = _bin_txt(a.text, a._prec or _ATOM_PREC, '&', b.text, b._prec or _ATOM_PREC)
        masked = self._mk(value, _INT_TY, 'int')
        masked._prec = _BIN_PREC['&']
        return masked, Expr('0', None, 'int')

    def _masked_scalar_operand(self, a, insns, idx):
        """Use only at the first, destructive scalar arithmetic consumer.

        The packed mask stays intact at copies, binds, joins and wider reads.
        One unrelated self-zero may separate producer and consumer (MSVC's
        scheduling in CraneController.Update); it can't observe the value.
        """
        proof = getattr(self, '_masked_scalar', None)
        if not proof or proof[1] is not a or proof[2] != a.text or idx < 1:
            return a
        ins = insns[idx]
        if ins.op1_kind == OpKind.REGISTER and ins.op0_register == ins.op1_register:
            return a
        prev = insns[idx - 1]
        if prev.ip != proof[0]:
            if (idx < 2 or prev.mnemonic not in (Mnemonic.XOR, Mnemonic.XORPS, Mnemonic.PXOR) or
                    prev.op0_kind != OpKind.REGISTER or prev.op1_kind != OpKind.REGISTER or
                    prev.op0_register != prev.op1_register or prev.op0_register == ins.op0_register):
                return a
            prev = insns[idx - 2]
        if prev.ip != proof[0] or prev.op0_register != ins.op0_register:
            return a
        return Expr(proof[3], a.ty, 'float')

    def _bswap_leaf(self, ins, insns):
        """One register copy from an argument, one byte swap, one return.

        Prove both widths: `mov eax,ecx; bswap rax` zeroes the high half
        BEFORE the swap, and `bswap eax` returning a long zeroes it AFTER.
        A register Expr alone doesn't preserve either distinction.
        """
        m = getattr(self, '_current_method', None)
        if (m is None or len(insns) != 3 or insns[0].ip != m.addr or
                insns[-1].mnemonic != Mnemonic.RET):
            return False
        swap_first = ins.ip == insns[0].ip
        mov = insns[1] if swap_first else insns[0]
        if (mov.mnemonic != Mnemonic.MOV or mov.op1_kind != OpKind.REGISTER or
                mov.op0_register not in (IReg.EAX, IReg.RAX) or
                reg_name(mov.op1_register) not in ARG_REGS or
                ins.op0_register != (mov.op1_register if swap_first else mov.op0_register)):
            return False
        reg = reg_name(ins.op0_register)
        width = 4 if mov.op0_register == IReg.EAX else 8
        return self._set_swapped_arg(reg, reg, width, m)

    def _word_bswap_leaf(self, ins, insns):
        """A word rotated by eight bits then zero-extended to EAX is a ushort swap."""
        if (len(insns) != 3 or insns[1].ip != ins.ip or insns[-1].mnemonic != Mnemonic.RET or
                ins.op0_register != IReg.EAX or ins.op1_kind != OpKind.REGISTER):
            return False
        rotate = insns[0]
        m = getattr(self, '_current_method', None)
        if (m is None or rotate.ip != m.addr or rotate.mnemonic not in (Mnemonic.ROL, Mnemonic.ROR) or
                rotate.op0_kind != OpKind.REGISTER or rotate.op0_register != ins.op1_register or
                _reg_size(ins.op1_register) != 2 or reg_name(ins.op1_register) not in ARG_REGS or
                rotate.op1_kind != OpKind.IMMEDIATE8 or rotate.immediate8 != 8):
            return False
        return self._set_swapped_arg(reg_name(ins.op1_register), 'RAX', 2, m)

    def _set_swapped_arg(self, src, dst, width, m):
        a = dict.get(self.regs, src)  # no use-binding on a declined probe
        if (not 0 <= m.return_type < len(self.il.types) or
                a is None or a.kind != 'int' or a._unk or not a.ty or
                a.ty[1] & (1 << 29) or a.text in ('', '?', '_')):
            return False
        rt = self.il.types[m.return_type]
        te = self.il._type_enum(a.ty)
        if (not rt or rt[1] & (1 << 29) or self.il._type_enum(rt) != te or
                te not in {2: (7,), 4: (8, 9), 8: (10, 11)}[width]):
            return False
        value = self.reg(src).text
        owner = getattr(self, '_current_td', None)
        if (getattr(owner, 'namespace', None) == 'System.Buffers.Binary' and
                owner.name == 'BinaryPrimitives' and m.name == 'ReverseEndianness'):
            # Calling the intrinsic inside its own implementation recurses. The
            # input is a bare parameter in this exact leaf: copying its bytes
            # in reverse order repeats no effects. Cast each lane before the
            # shift so a signed high bit and ulong shifts both stay bit-exact.
            name = {7: 'ushort', 8: 'int', 9: 'uint', 10: 'long', 11: 'ulong'}[te]
            lanes = []
            for i in range(width):
                lane = '(byte)' + ('(%s >> %d)' % (value, 8 * i) if i else value)
                if width == 8:
                    lane = '(ulong)' + lane
                shift = 8 * (width - i - 1)
                lanes.append('%s << %d' % (lane, shift) if shift else lane)
            text = 'unchecked((%s)(%s))' % (name, ' | '.join(lanes))
        else:
            text = 'System.Buffers.Binary.BinaryPrimitives.ReverseEndianness(%s)' % value
        self.set_reg(dst, Expr(text, rt, 'int'))
        return True

    # ------------------------------------------------------------------
    def _indexed_lea(self, ins, base) -> Expr:
        """`lea r,[b+i*s+d]`: compose the real text; '?addr' only when the
        base register is genuinely untracked. base==index is the compiler's
        multiply idiom (`lea rcx,[rax+rax*2]` == rax*3, integer by
        construction); a distinct base+index is address math (array-element
        addressing) or plain integer addition. An arr base resolves to the
        element (or element member) whose address the LEA computes."""
        if base is None:
            if ins.memory_base != IReg.NONE:
                return Expr('?addr', None, 'ptr')
            base = Expr('0', None, 'int')   # [idx*s+d] with no base register
        width = _reg_size(ins.op0_register)
        arithmetic = base.kind == 'int'
        result_ty = _LONG_TY if width == 8 and arithmetic else _INT_TY
        idx = self.reg(reg_name(ins.memory_index))
        if width == 4:
            base = self._register_field(base, width) or base
            idx = self._register_field(idx, width) or idx
            arithmetic = base.kind == 'int'
        if width == 4 or arithmetic:
            idx = numeric_lane(idx, width)
            base = numeric_lane(base, width)
        itxt = idx.text if idx is not None else '?'
        ip = (idx._prec if idx is not None else None) or _ATOM_PREC
        scale = ins.memory_index_scale or 1
        disp = sdisp(ins.memory_displacement)
        if idx is not None and reg_name(ins.memory_base) == reg_name(ins.memory_index):
            # x*(1+scale): the same text `imul r, x, 1+scale` would give
            if base.kind != 'ptr':
                self._hint_tok(idx, _INT_TY)
            rty = None if base.kind == 'ptr' else result_ty
            fr = _fold_bin(itxt, ip, '*', str(1 + scale), _ATOM_PREC, width)
            if fr is not None:
                txt, prec = fr
            else:
                txt = _bin_txt(itxt, ip, '*', str(1 + scale), _ATOM_PREC)
                prec = _BIN_PREC['*']
            if disp:
                txt = '%s %s' % (txt, disp_add(disp))
                prec = _BIN_PREC['+']
            e = self._mk(txt, rty, 'int')
            e._prec = prec
            if width == 8 and _reg_size(ins.memory_index) == 8:
                self._record_index(e, idx, 1 + scale, disp)
            return e
        address = None
        if (base.kind == 'arr' and width == 8 and idx and not idx._unk and not ins.has_segment_prefix
                and _reg_size(ins.memory_base) == 8 and _reg_size(ins.memory_index) == 8):
            be0, d0 = self._arr_unbias(base, disp)
            # LEA can form just array + index*stride; a later instruction
            # supplies the header bias or member offset. Keep the operands.
            if be0.text.isidentifier() or re.fullmatch(r'[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+', be0.text):
                # Length is immutable even if a later call replaces an element.
                reads = idx.text.replace(be0.text + '.Length', '')
                if idx._matrix or not self._HEAP_READ.search(reads):
                    address = (be0, idx, scale, d0)
            fe = self._arr_elem_expr(be0, idx, scale, d0, None)
            if fe is not None:
                e = self._mk('&' + fe.text, fe.ty, 'ptr')
                e._array_addr = address
                return e
        bp = base._prec or _ATOM_PREC
        if scale == 1:
            mtxt, mp = itxt, ip
        else:
            fr = _fold_bin(itxt, ip, '*', str(scale), _ATOM_PREC, width)
            if fr is not None:
                mtxt, mp = fr
            else:
                mtxt = _bin_txt(itxt, ip, '*', str(scale), _ATOM_PREC)
                mp = _BIN_PREC['*']
        fr = _fold_bin(base.text, bp, '+', mtxt, mp, width)
        if fr is not None:
            txt, prec = fr
        else:
            txt = _bin_txt(base.text, bp, '+', mtxt, mp)
            prec = _BIN_PREC['+']
        if disp:
            # Folding 0 + index can expose a lower-precedence expression.
            txt = '%s %s' % (_term_up(txt) if prec < _BIN_PREC['+'] else txt, disp_add(disp))
            prec = _BIN_PREC['+']
        ptrish = base.kind not in ('int', 'float', '?')
        if not ptrish and idx is not None:
            self._hint_tok(idx, _INT_TY)
        e = self._mk(txt, base.ty if base.kind == 'arr' else (None if ptrish else result_ty),
                     'ptr' if ptrish else 'int')
        e._prec = prec
        if address:
            e._array_addr = address
            e._no_bind = True
        return e

    def _arr_unbias(self, be, disp):
        """MSVC often `add r, 0x20` an array base before indexing it; the
        header bias then sits in the register TEXT (`arr + 32`) and blinds
        _arr_elem_expr's D-0x20 element fold (k goes negative). Lift a
        trailing positive constant back into the displacement when the
        head is a plain token; anything else passes through unchanged."""
        if be is not None and be.kind == 'arr':
            m = _ARR_BIAS_RX.match(be.text)
            if m is not None:
                v = _int_lit(m.group(2))
                if v is not None and v > 0:
                    return Expr(m.group(1), be.ty, 'arr'), disp + v
        return be, disp

    def _arr_add_fold(self, a_txt, btxt, ty):
        """`lea r,[arr+i*S]; add r, 0x20` composes `arr + i*S + 0x20`: the
        array header bias lands AFTER the index term (Shape B). Fold it to
        the element address `&arr[i]` (generalised: any positive bias whose
        (bias-0x20) is a multiple of S folds into the index). Requires the
        head to be a plain token and the type to be array-typed."""
        try:
            vb = int(btxt, 0)
        except (ValueError, TypeError):
            return None
        m = re.match(r'^([\w.\[\]]+) \+ (.+?) \* (\d+)$', a_txt)
        if m is None or self._ty_kind(ty) != 'arr':
            return None
        head, itxt, s_txt = m.group(1), m.group(2), m.group(3)
        if not itxt or not re.fullmatch(r'\w+', itxt):
            return None
        return self._arr_elem_expr(Expr(head, ty, 'arr'), Expr(itxt, _INT_TY, 'int'),
                                   int(s_txt), vb, None)

    @staticmethod
    def _record_index(result, value, scale, disp):
        """MSVC forms (index + bias) * factor before applying the SIB scale."""
        if not value or value._unk or value.kind != 'int' or value.ty != _LONG_TY:
            return
        terms = getattr(value, '_index_terms', None)
        if terms:
            value, factor, bias = terms
            disp += scale * bias
            scale *= factor
        elif not (value.text.isidentifier() or
                  re.fullmatch(r'unchecked\(\(long\)\(u?int\)\(\w+\)\)', value.text)):
            return
        if scale <= 0x10000 and abs(disp) < 0x100000:
            result._index_terms = value, scale, disp

    @staticmethod
    def _array_index(index, scale, disp):
        terms = getattr(index, '_index_terms', None)
        if terms:
            index, factor, bias = terms
            return index, scale * factor, disp + scale * bias
        return index, scale, disp

    def _arr_elem_expr(self, be, ie, scale, disp, size) -> Optional[Expr]:
        """Translate a byte offset into exact SZArray elements. The SIB scale
        is not necessarily the stride (an unrolled loop may skip elements)."""
        if not be.ty or be.ty[1] & (1 << 29) or not _recv_shaped(be.text):
            return None
        ty = self._elem_type(be.ty)
        if not ty or ty[1] & (1 << 29):
            return None
        stride = self.il._sf_field_size(ty, 0)
        if ie is None and scale == 0:
            offset = sdisp(disp) - 0x20
            if self.il._type_enum(be.ty) != 0x1d or not stride or stride < 0 or not 0 <= offset < 0x100000:
                return None
            return self._array_item(be, ty, str(offset // stride), stride, offset % stride, size)
        if not ie or ie._unk or scale <= 0:
            return None
        if self.il._type_enum(be.ty) == 0x1d and stride and (scale % stride or sdisp(disp) < 0x20):
            ie, scale, disp = self._array_index(ie, scale, disp)
        offset = sdisp(disp) - 0x20
        if not stride or stride < 0 or not 0 <= offset < 0x100000 or scale % stride:
            return None
        if self.il._type_enum(be.ty) == 0x14:
            if (not ie._matrix or len(ie._matrix) != 3 or ie._matrix[0] is not be or
                    scale != stride or offset or self.il._array_element_rank(be.ty[0])[1] != 2):
                return None
            _, row, column = ie._matrix
            return self._array_item(be, ty, '%s, %s' % (row.text, column.text), stride, 0, size)
        text, prec = ie.text, ie._prec or _ATOM_PREC
        for op, n in (('*', scale // stride), ('+', offset // stride)):
            if n == (1 if op == '*' else 0):
                continue
            folded = _fold_bin(text, prec, op, str(n), _ATOM_PREC)
            if folded:
                text, prec = folded
            else:
                text, prec = _bin_txt(text, prec, op, str(n), _ATOM_PREC), _BIN_PREC[op]
        return self._array_item(be, ty, text, stride, offset % stride, size)

    def _rip_str(self, slot):
        """A string constant whose ADDRESS is taken (`lea reg,[rel wstr]` --
        native-api names, interface strings). Printable + NUL-terminated
        within 48 wide or 96 narrow characters, including a complete terminator."""
        d = self.bin.read(slot, 98)
        if not d:
            return None
        if len(d) >= 8 and d[1] == 0:
            for i in range(0, len(d) - 1, 2):
                lo, hi = d[i], d[i + 1]
                if lo == hi == 0 and i >= 6:
                    return meta_lit_repr(d[:i:2].decode('ascii'))
                if hi or not 0x20 <= lo <= 0x7e:
                    break
        cs = self.bin.cstr(slot, 97)
        if cs and 3 <= len(cs) <= 96 and all(0x20 <= ord(ch) <= 0x7e for ch in cs):
            return meta_lit_repr(cs)
        return None

    # fix 134: (mnemonic, memory bytes) -> (C# type, element type) of a
    # load whose width the instruction proves; absent = keep raw
    _W134 = {
        ('MOVZX', 2): ('ushort', 0x07), ('MOVSX', 1): ('sbyte', 0x04),
        ('MOVSX', 2): ('short', 0x06), ('MOVSXD', 4): ('int', 0x08),
        ('MOV', 2): ('short', 0x06), ('MOV', 4): ('int', 0x08),
        ('CMP', 2): ('short', 0x06), ('CMP', 4): ('int', 0x08),
        ('TEST', 2): ('short', 0x06), ('TEST', 4): ('int', 0x08),
    }

    def _byref_value(self, ins):
        """A complete read/write through an entry byref accesses the parameter itself."""
        if (not ins.memory_base or ins.memory_index or ins.memory_displacement or ins.has_segment_prefix or
                _reg_size(ins.memory_base) != 8):
            return None
        base = dict.get(self.regs, reg_name(ins.memory_base))
        if (not base or base.kind != 'byref' or base._unk or not base.text.startswith('&') or
                not base.ty or not base.ty[1] & (1 << 29)):
            return None
        ty = (base.ty[0], base.ty[1] & ~(1 << 29))
        if self.il._sf_field_size(ty, 0) != MemorySizeExt.size(ins.memory_size):
            return None
        return Expr(base.text[1:], ty, self._ty_kind(ty))

    def _cursor_element(self, ins):
        if (ins.memory_base not in (IReg.NONE, IReg.RIP, IReg.EIP, IReg.RSP, IReg.ESP)
                and not ins.memory_index and not ins.has_segment_prefix):
            saved = dict.get(self.regs, reg_name(ins.memory_base))
            if (saved and not saved._unk and saved.kind == 'lengthptr' and
                    re.fullmatch(r'&\w+\.Length', saved.text) and not ins.memory_displacement and
                    _reg_size(ins.memory_base) == 8 and MemorySizeExt.size(ins.memory_size) == 4 and
                    (ins.mnemonic in (Mnemonic.CMP, Mnemonic.TEST) or
                     ins.mnemonic == Mnemonic.MOV and ins.op1_kind == OpKind.MEMORY)):
                return Expr(saved.text[1:], _INT_TY, 'int')
            address = getattr(saved, '_array_addr', None)
            if address and address[1] is not None and _reg_size(ins.memory_base) == 8:
                base, index, scale, bias = address
                return self._arr_elem_expr(base, index, scale, bias + sdisp(ins.memory_displacement),
                                           MemorySizeExt.size(ins.memory_size))
        cursor = getattr(self, '_cursor_accesses', {}).get(ins.ip)
        if cursor is not None:
            reg, array, elem, bias, member = cursor
            index = self.reg(reg).text
            if bias:
                index = '%s %s %d' % (index, '+' if bias > 0 else '-', abs(bias))
            return Expr(f'{array}[{index}]{member}', elem, self._ty_kind(elem))
        return None

    def _read_int_operand(self, ins, asm, seq=(), idx=0):
        """A memory source is read even if a conditional move keeps its destination
        or subsequent arithmetic discards the value. Sample it before either fold.
        """
        value = self._read_mem(ins, asm)
        if (not value or not value.ty or value._unk or value._slice or not getattr(self.out, 'block', None)
                or value.ty[1] & (1 << 29) or getattr(value, '_parts', None)):
            return value
        marked = value.kind == 'int' and value.text.startswith('(__w_') and ins.mnemonic not in _GPR_MOVES
        if not marked and not self._sample_managed_load(ins, value, seq, idx):
            return value
        # Two native reads of the same field must survive expression reuse.
        read = Expr(acc_get(value.text), value.ty, value.kind)
        return Expr(self._materialize(read, limit=0), value.ty, value.kind)

    def _single_compare_use(self, ins, seq, idx):
        """Keep an immediate branch or returned predicate inline only if it uses the read once."""
        if idx + 1 >= len(seq):
            return False
        use = seq[idx + 1]
        jump = _SET_AS_J.get(use.mnemonic, use.mnemonic)
        if jump not in self.CMP_OPS or ins.mnemonic == Mnemonic.TEST and jump not in (Mnemonic.JE, Mnemonic.JNE):
            return False
        if use.flow_control == FlowControl.CONDITIONAL_BRANCH:
            return flags_dead(seq, ins.rflags_modified, start=idx + 2, lift=self)
        return (use.op0_register == IReg.AL and idx + 2 < len(seq) and seq[idx + 2].mnemonic == Mnemonic.RET
                and getattr(self, '_return_reg', None) == 'RAX' and not self._caller_is_void())

    def _sample_managed_load(self, ins, value, seq, idx):
        if ('.' not in value.text and '[' not in value.text or '*(' in value.text or
                ins.memory_base in (IReg.RSP, IReg.RIP)):
            return False
        base = dict.get(self.regs, reg_name(ins.memory_base))
        if base and base._array_addr and '[' in value.text:
            base = base._array_addr[0]
        if not base or base._unk or base.kind not in ('obj', 'str', 'arr') or not self._is_ref_elem(base.ty):
            return False
        if ins.mnemonic in _CMOV_AS_J:
            width = MemorySizeExt.size(ins.memory_size)
            # The native array length slot can be read as a qword even though Length is int.
            length = (base.kind == 'arr' and width == 8 and ins.memory_displacement == 0x18 and
                      not ins.memory_index and value.text.endswith('.Length'))
            size = self.il._sf_field_size(value.ty, 0)
            if size and size != width and not length:
                raise IncompleteLift('conditional load width disagrees with field at %#x' % ins.ip)
            if value.kind in ('str', 'obj', 'arr'):
                return width == 8 and self._is_ref_elem(value.ty)
        if value.kind == 'int':
            te = self.il._type_enum(value.ty)
            if te not in range(2, 12) or te == 2 and mask_seed(self, seq, idx, value):
                return False
            if ins.mnemonic in (Mnemonic.CMP, Mnemonic.TEST):
                # The mask and unsigned-bound passes consume the original field.
                if (ins.ip in getattr(self, '_field_bounds', ()) or
                        te == 2 and base.text == 'this' and idx + 1 < len(seq) and
                        seq[idx + 1].mnemonic == Mnemonic.CMOVE and seq[idx + 1].op1_kind == OpKind.REGISTER):
                    return False
                return not self._single_compare_use(ins, seq, idx)
        elif (base.kind != 'arr' or value.kind not in ('str', 'obj') or not value.text.endswith(']') or
              ins.mnemonic != Mnemonic.MOV or MemorySizeExt.size(ins.memory_size) != 8 or
              not self._is_ref_elem(value.ty) or value in getattr(self, '_ref_array_elements', ())):
            return False
        # Simple getters already perform exactly one read at their return.
        return not (ins.mnemonic in _GPR_MOVES and idx + 1 < len(seq) and seq[idx+1].mnemonic == Mnemonic.RET and
                    reg_name(ins.op0_register) == getattr(self, '_return_reg', None) == 'RAX' and
                    not self._caller_is_void())

    def _read_mem(self, ins, asm) -> Optional[Expr]:
        offset = getattr(self, '_byte_offsets', {}).get(ins.ip)
        if offset:
            count, array = (dict.get(self.regs, reg) for reg in offset)
            if (count and not count._unk and count.kind == 'int' and count.text.isidentifier() and
                    array and not array._unk and array.kind == 'arr' and array.ty and
                    self.il._type_enum(array.ty) == 0x1d and not array.ty[1] & (1 << 29)):
                ty = self._elem_type(array.ty)
                if ty and self._is_ref_elem(ty) and self.il._sf_field_size(ty, 0) == 8:
                    item = self._array_item(array, ty, '(%s - 32) / 8' % count.text, 8, 0, 8)
                    return Expr(self._materialize(item, 0), ty, item.kind)
        cursor = self._cursor_element(ins)
        if cursor:
            if (ins.ip in getattr(self, '_cursor_accesses', {}) and
                    ins.mnemonic in (Mnemonic.MOV, Mnemonic.MOVZX, Mnemonic.MOVSX, Mnemonic.MOVSXD,
                                     Mnemonic.MOVSS, Mnemonic.MOVSD)):
                self._bind(cursor)
            return cursor
        if ins.memory_displacement == 8 and not ins.memory_index and MemorySizeExt.size(ins.memory_size) == 4:
            base = dict.get(self.regs, reg_name(ins.memory_base))
            if (base and not base._unk and base.ty and base.kind == 'obj' and base.text.isidentifier() and
                    self.il._type_enum(base.ty) == 0x15 and self.il.span_element(base.ty)):
                return Expr(base.text + '.Length', _INT_TY, 'int')
        if ins.memory_index or not ins.memory_displacement:
            from il2cpp.array_origin import checked_span_read
            read = checked_span_read(self, ins)
            if read:
                value = Expr(read[0], read[1], 'int')
                self._bind(value)
                return value
        if ins.ip in getattr(self, '_this_reloads', ()):
            return Expr('this', (self._current_td.index, 0x12 << 16), 'obj')
        if ins.memory_base == IReg.RBP:
            param = getattr(self, '_entry_reference_loads', {}).get(ins.ip)
            if param is not None:
                return Expr(param[0], param[1], self._ty_kind(param[1]))
        if (ins.mnemonic in _GPR_MOVES or ins.mnemonic in _CMOV_AS_J or ins.mnemonic in RMW_OPS or
                ins.mnemonic in (Mnemonic.CMP, Mnemonic.TEST, Mnemonic.IMUL, Mnemonic.DIV, Mnemonic.IDIV)):
            part = integer_part(self, ins)
            if part:
                return read_part(*part)
        return self._byref_value(ins) or self._read_mem_raw(ins, asm)

    def _width_mark(self, ins, e, *, numeric=False):
        """Fix 134: tag a whole raw deref `*(...)` with the width the
        instruction proves (`(__w_int)*(E + N)`, typed); else `e`."""
        if e is None or e.ty is not None or e.kind != 'ptr':
            return e
        t = e.text or ''
        if not t.startswith('*(') or not _outer_parens(t[1:]) or any(c in t for c in ('"', "'", '?')):
            return e
        if numeric:
            width = MemorySizeExt.size(ins.memory_size)
            if ins.mnemonic in _WIDE_FLOAT_MN or ins.mnemonic in (
                    Mnemonic.MOVSS, Mnemonic.MOVSD, Mnemonic.COMISD, Mnemonic.COMISS,
                    Mnemonic.UCOMISD, Mnemonic.UCOMISS, Mnemonic.SQRTSD, Mnemonic.SQRTSS,
                    Mnemonic.CVTTSS2SI, Mnemonic.CVTTSD2SI):
                if width == 4:
                    return Expr('(__w_float)' + t, _R4_TY, 'float')
                if width == 8:
                    return Expr('(__w_double)' + t, _R8_TY, 'float')
            if ins.mnemonic in _CMOV_AS_J or ins.mnemonic in (
                    Mnemonic.MOV, Mnemonic.CMP, Mnemonic.TEST, Mnemonic.ADD, Mnemonic.SUB,
                    Mnemonic.IMUL, Mnemonic.MUL, Mnemonic.IDIV, Mnemonic.DIV, Mnemonic.XOR,
                    Mnemonic.AND, Mnemonic.OR, Mnemonic.ADC, Mnemonic.SBB):
                if width == 8:
                    return Expr('(__w_long)' + t, _LONG_TY, 'int')
                if width == 4:
                    return Expr('(__w_int)' + t, _INT_TY, 'int')
                if width == 2:
                    return Expr('(__w_short)' + t, (0, 6 << 16), 'int')
                if width == 1:
                    return Expr(t, (0, 5 << 16), 'int')
        name = _MN_NAME.get(ins.mnemonic)
        if name in ('MOV', 'MOVZX', 'MOVSX', 'MOVSXD'):
            if ins.op_kind(0) != OpKind.REGISTER or _reg_size(ins.op0_register) not in (2, 4, 8):
                return e
        elif name in ('CMP', 'TEST'):
            if not any(ins.op_kind(k) == OpKind.MEMORY for k in range(ins.op_count)):
                return e
        else:
            return e
        w = self._W134.get((name, MemorySizeExt.size(ins.memory_size) or 0))
        if w is None:
            return e
        return Expr('(__w_%s)%s' % (w[0], t), (0, w[1] << 16), 'int')

    @staticmethod
    def _usage_value(usg):
        ty = usg.get('type')
        k = usg['kind']
        if k == 5:
            return Expr(usg.get('text', '?'), None, 'str')
        if k == 2:
            # A RuntimeTypeHandle contains the Il2CppType*, never an Il2CppClass*.
            name = usg.get('text', '?')
            if ty and ty[1] & (1 << 29):
                name += '.MakeByRefType()'
            return Expr(name + '.TypeHandle', None, 'usage')
        if k == 1:
            e = Expr(usg.get('text', '?'), ty, 'klass')
            if usg.get('td') is not None:
                e._td = usg['td']
            return e
        # fix 66: an icall thunk cell holds the NATIVE function
        # pointer for `Type::Method`, resolved once from the
        # signature string that fills it (scan_icall_cache).  A
        # call through it IS a call to that managed method, so
        # hand `_call` the identity: the `fptr` kind drops the
        # `/*indirect*/` marker and `_mi` puts the site on the
        # ordinary resolved-call path.  Gated on the signature
        # having actually resolved -- an unresolved one keeps the
        # honest `Type.Method() /*indirect*/(...)` render.
        if k == 3 and usg.get('icall') \
                and usg.get('method') is not None:
            e = Expr(usg.get('text', '?'), None, 'fptr')
            e._mi = usg['method']
            return e
        e = Expr(usg.get('text', '?'), ty, 'obj')
        if k == 4 and 'field' in usg:
            e.kind, e._field = 'fieldinfo', usg['field']
        elif k == 6:
            e._usg_idx = usg['idx']
        elif k == 3 and usg.get('method') is not None:
            e.kind = 'methodinfo'
            e._mi = usg['method']
        return e

    def _read_mem_raw(self, ins, asm) -> Optional[Expr]:
        if hasattr(self.il, '_sf_field_size'):
            packed = self._aggregate_load(ins)
            if packed is not None:
                return packed
        if ins.memory_base == IReg.RIP:
            slot = ins.ip_rel_memory_address
            msz = ins.memory_size
            usg = self.il.decode_slot(slot) if msz == MemorySize.UINT64 else None
            if usg:
                return self._usage_value(usg)
            # A global's initial bytes are not a constant; a narrow load never
            # consumes its neighbour as the upper half of a metadata pointer.
            if msz in (MemorySize.UINT32, MemorySize.UINT64, MemorySize.FLOAT32,
                       MemorySize.FLOAT64, MemorySize.PACKED128_FLOAT32, MemorySize.PACKED128_FLOAT64):
                width = MemorySizeExt.size(msz)
                data = self.bin.read(slot, width)
                if data and len(data) == width and not any(
                        s.chars & 0x80000000 and s.addr <= slot < s.addr + (s.size or s.rawsize)
                        for s in self.bin.sections):
                    if msz == MemorySize.UINT32:
                        return Expr(str(struct.unpack('<i', data)[0]), _INT_TY, 'int')
                    if msz == MemorySize.UINT64:
                        q = int.from_bytes(data, 'little')
                        if self.bin.is_exec_va(q):
                            return Expr('fnptr_%x' % q, None, 'fptr')
                        if not self.bin.valid_va(q):
                            return Expr(str(signed_value(q, 8)), _LONG_TY, 'int')
                        cs = self.bin.cstr(q, 64)
                        if cs and len(cs) > 2:
                            return Expr(meta_lit_repr(cs), None, 'str')
                    else:
                        if msz == MemorySize.FLOAT32:
                            text = repr_f32(struct.unpack('<f', data)[0])
                        elif msz == MemorySize.FLOAT64:
                            text = repr_f64(struct.unpack('<d', data)[0])
                        else:
                            a, b = struct.unpack_from('<2f', data)
                            text = '(float2)(%s, %s)' % (repr_f32(a), repr_f32(b))
                        scalar = Expr(text, None, 'float')
                        scalar._bytes = bytes(data)
                        return scalar
            return Expr('data_%x' % slot, None, 'ptr')
        base = reg_name(ins.memory_base) if ins.memory_base != IReg.NONE else None
        idxr = reg_name(ins.memory_index) if ins.memory_index != IReg.NONE else None
        disp = ins.memory_displacement
        # iced reports a MemorySize enum here, not a byte count:
        # ask MemorySizeExt for the true width (an unknown/unmapped
        # size keeps the old 8-byte default).
        size = MemorySizeExt.size(ins.memory_size) or 8
        _caddr = self._stack_address(ins) if base and idxr is None else None
        if _caddr is not None or base == 'RBP' and idxr is None and self._rbp_is_frame():
            # loads through an RSP-copy register key the slot by absolute
            # address so [copy+N] aliases [rsp+M] of the same home; the
            # RSP-path key is identical to today's.
            var = self.slot_var(disp) if _caddr is None else self.slot_var(_caddr - self.rsp_delta)
            # a recorded slot type restores the reload's kind the way
            # entry classification does (state._setup_entry): a stack
            # parameter reload keeps its declared type instead of
            # degrading to untyped 'local' (GetChars mi 5769: the
            # baseDecoder reload fed an untyped cmov merge). A spilled
            # array register still resolves `&arr[i]`; other kinds
            # follow the same entry mapping (float/arr/obj/int).
            sty = self.slot_types.get(var)
            if sty is not None:
                if sty[1] & (1 << 29) and size == 8:
                    return Expr('&' + var, sty, 'byref')
                entry = getattr(self, 'stack_values', {}).get(var)
                if getattr(entry, '_byval_addr', False) and entry.text == var and entry.ty == sty:
                    return self._copy_expr(entry) if size == 8 else self._unknown_register()
                return Expr(var, sty, self._ty_kind(sty))
            return Expr(var, None, 'local')
        if ins.mnemonic == Mnemonic.MOV and disp >= KLASS_VTABLE and not idxr:
            entry = self._vtable_entry(ins)
            if entry:
                return entry
        # SIB with no base still uses the full scaled index and displacement.
        be = self.reg(base) if base else Expr('0', None, 'ptr')
        if be is not None and getattr(be, '_stack_offset', None) is not None and idxr is not None \
                and base != 'RBP':
            # index arithmetic on a frame copy: the honest unknown-base shape.
            _cie = self.reg(idxr)
            return Expr('*(%s %s)' % (_cie.text if _cie else '?', disp_add(disp)), None, 'ptr')
        if be is not None and idxr is not None:
            ie = self.reg(idxr)
            scale = ins.memory_index_scale
            if (scale or 1) == 1 and be.kind == 'int' and ie is not None \
                    and ie.kind == 'ptr' and self._is_byte_ptr_ty(ie.ty):
                # cursor-as-index: the encoder put the integer offset in
                # the base slot and the byte* cursor in the index slot
                # ([rdx+r15] stores at cursor+offset). Render
                # pointer-first: value-identical at scale 1 and the
                # only compilable order (ptr*int does not exist).
                be, ie = ie, be
            # Resolved calls can carry an exact reference-array return with
            # the coarse kind 'obj'. A qword load from its element area at
            # pointer stride produces a managed element reference, not a byte.
            if ((be.kind == 'obj' or be.kind == 'arr' and ins.ip in getattr(self,'_snapshot_ref_elements',()))
                    and not be._unk and be.ty and not be.ty[1] & (1 << 29)
                    and self.il._type_enum(be.ty) == 0x1d and disp == 0x20 and scale == size == 8
                    and ins.mnemonic == Mnemonic.MOV and ins.op0_kind == OpKind.REGISTER
                    and _reg_size(ins.op0_register) == _reg_size(ins.memory_base) == 8
                    and not ins.has_segment_prefix and ie and not ie._unk and ie.kind == 'int'
                    and ie.text not in ('?', '_', '') and _recv_shaped(be.text)):
                element = self._elem_type(be.ty)
                if element and not element[1] & (1 << 29):
                    indexed = '%s[%s]' % (_recv_fold(be.text), ie.text)
                    if self.il._type_enum(element) == 0x0e:
                        # A callee-saved register holds the *loaded string*,
                        # not a live array[index] expression. Later calls or
                        # another iteration may replace the element.
                        if (not self.dry and ins.op0_register in (IReg.RBX,IReg.RDI,IReg.RSI,IReg.R12,IReg.R13,IReg.R14,IReg.R15) and
                                getattr(getattr(self,'out',None),'block',None) is not None):
                            local=self.new_var();self._var_types[local]=element;self._type_hints[local]=element
                            self.emit(ins.ip,f'var {local} = {acc_get(indexed)};',None);return Expr(local,element,'str')
                        return Expr(indexed, element, 'str')
                    if self.il._type_enum(element) == 0x12 and getattr(self, '_ref_array_loads', {}).get(ins.ip) == be.ty:
                        if ins.ip in getattr(self,'_snapshot_ref_elements',()) and not self.dry:
                            local=self.new_var();self._var_types[local]=element;self._type_hints[local]=element
                            self.emit(ins.ip,f'var {local} = {acc_get(indexed)};',None);indexed=local
                        value = Expr(indexed, element, 'obj')
                        self._ref_array_elements.add(value)
                        if be.kind=='arr' and not self.dry and ins.ip in getattr(self,'_snapshot_ref_elements',()):
                            self._element_samples[ins.ip]=value
                        return value
            if be.kind == 'arr':
                be0, d0 = self._arr_unbias(be, disp)
                fe = self._arr_elem_expr(be0, ie, scale or 1, d0, size)
                if fe is not None:
                    return fe
            # scaled index in the BASE slot, array in the INDEX slot
            # (`imul r,idx,S; ... [r + arr + D]`): roles swap
            if scale == 1 and be.kind == 'int' and ie is not None and ie.kind == 'arr':
                be0, d0 = self._arr_unbias(ie, disp)
                fe = self._arr_elem_expr(be0, be, 1, d0, size)
                if fe is not None:
                    return fe
            raw = Expr('*(%s + %s*%d %s)' % (
                _term_up(be.text), _term_up(ie.text, mul=True) if ie else '?',
                scale, disp_add(disp)), None, 'ptr')
            marked = self._width_mark(ins, raw, numeric=True)
            return self._mk(marked.text, marked.ty, marked.kind)
        if be is None:
            return Expr('mem_%x' % disp, None, 'ptr')
        bound=getattr(self,'_length_bounds',{}).get(ins.ip)
        if bound:
            rhs=dict.get(self.regs,reg_name(ins.op1_register))
            if (not be._unk and be.text==bound[0] and self.il._closed_type_key(be.ty)==(14,0) and
                    rhs and not rhs._unk and rhs.text==bound[1] and self.il._closed_type_key(rhs.ty)==(8,0)):
                return Expr('%s.Length' % _recv_fold(be.text), _INT_TY, 'int')
        if (ins.mnemonic == Mnemonic.MOV and size == 4 and disp == 0x10 and
                not ins.has_segment_prefix and _reg_size(ins.memory_base) == 8 and
                _reg_size(ins.op0_register) == 4 and be.kind == 'int' and be.ty and
                self.il._type_enum(be.ty) == 0x0e and not be.ty[1] & (1 << 29)):
            # A call returning string can carry the GPR kind 'int'. The
            # dword at this offset is its length, not a raw byte-pointer read.
            return Expr('%s.Length' % _recv_fold(be.text), _INT_TY, 'int')
        if (disp == 0x10 and size == 8 and not ins.has_segment_prefix and
                _reg_size(ins.memory_base) == 8):
            if (be.kind == 'arr' and be.ty and self.il._type_enum(be.ty) == 0x14 and
                    not be.ty[1] & (1 << 29) and self.il._array_element_rank(be.ty[0])[1] == 2):
                bounds = Expr('*(%s + 0x10)' % be.text, None, 'bounds', be)
                bounds._matrix = (be,)
                bounds._no_bind = True
                return bounds
            if be.kind == 'bounds' and be.recv:
                length = Expr('(long)%s.GetLength(1)' % _recv_fold(be.recv.text), _LONG_TY, 'int')
                length._matrix = (be.recv,)
                return length
        fe = self._field_expr(be, disp, size, elem_fold=True)
        if (not base or ins.mnemonic == Mnemonic.IMUL or ins.mnemonic in _CMOV_AS_J or
                be.ty and self.il._type_enum(be.ty) == 0x0f):
            return self._width_mark(ins, fe, numeric=True)
        if be.kind not in ('arr', 'str') and _W134_BASE_RX.fullmatch(be.text or ''):
            return self._width_mark(ins, fe)
        return fe

    def _mem_lvalue(self, ins) -> Optional[str]:
        """Assignable text for a memory destination, or None when the write is
        runtime bookkeeping that should not appear in the body."""
        self._lv_ty = None
        self._lv_parts = None
        # fix 102: native width + (base, disp) parts for a raw
        # `*(...)` lvalue, so _write_mem/_rmw_mem can render a
        # width-preserving cast. Bookkeeping keeps raw text.
        # fix 103: the indexed branch additionally records
        # (index text, scale); None for plain stores.
        self._lv_width = None
        self._lv_raw_parts = None
        self._lv_raw_idx = None
        ref = self._cursor_element(ins) or self._byref_value(ins)
        if ref:
            self._lv_ty = ref.ty
            return ref.text
        if ins.memory_base == IReg.RIP:
            # Proven flag and icall fills were already removed by runtime_guards.
            return 'data_%x' % ins.ip_rel_memory_address
        base = reg_name(ins.memory_base) if ins.memory_base != IReg.NONE else None
        idxr = reg_name(ins.memory_index) if ins.memory_index != IReg.NONE else None
        disp = ins.memory_displacement
        # iced reports a MemorySize enum here, not a byte count:
        # ask MemorySizeExt for the true width (an unknown/unmapped
        # size keeps the old 8-byte default).
        size = MemorySizeExt.size(ins.memory_size) or 8
        _caddr = self._stack_address(ins) if base and idxr is None else None
        if _caddr is not None or base == 'RBP' and idxr is None and self._rbp_is_frame():
            # stores through an RSP-copy register key the slot by absolute
            # address (same aliasing as the load path); RSP-key identical.
            return self.slot_var(disp) if _caddr is None else self.slot_var(_caddr - self.rsp_delta)
        be = self.reg(base) if base else Expr('0', None, 'ptr')
        if be is None:
            return 'mem[%d]' % sdisp(disp)
        if be is not None and getattr(be, '_stack_offset', None) is not None and idxr is not None \
                and base != 'RBP':
            # indexed store through a frame copy: unknown-base shape.
            return 'mem[%d]' % sdisp(disp)
        if be.kind == 'klass':
            return None
        if idxr is not None:
            ie = self.reg(idxr)
            scale = ins.memory_index_scale or 1
            if scale == 1 and be.kind == 'int' \
                    and ie is not None and ie.kind == 'ptr' \
                    and self._is_byte_ptr_ty(ie.ty):
                # same cursor-as-index swap as the load path.
                be, ie = ie, be
            if scale == 1 and be.kind == 'int' and ie is not None and ie.kind == 'arr':
                # scaled index in the BASE slot, array in the INDEX
                # slot -- swap roles before the element fold
                be0, d0 = self._arr_unbias(ie, disp)
                fe = self._arr_elem_expr(be0, be, 1, d0, size)
                if fe is not None:
                    self._lv_ty = fe.ty
                    return fe.text
            if be.kind == 'arr':
                be0, d0 = self._arr_unbias(be, disp)
                fe = self._arr_elem_expr(be0, ie, scale, d0, size)
                if fe is not None:
                    self._lv_ty = fe.ty
                    return fe.text
            itxt = ie.text if ie else '?'
            self._lv_width = MemorySizeExt.size(ins.memory_size)
            self._lv_raw_parts = (be.text, disp_add(disp))
            self._lv_raw_idx = (itxt, scale)
            return '*(%s + %s*%d %s)' % (_term_up(be.text), _term_up(itxt, mul=True), scale, disp_add(disp))
        region = self._value_region(be, sdisp(disp), size)
        if region is not None:
            if region.kind != 'bits':
                self._lv_ty = region.ty
                return region.text
            self._lv_parts = getattr(region, "_parts", None)
            self._lv_width, self._lv_raw_parts = size, (be.text, disp_add(disp))
            return '*(%s %s)' % (be.text, disp_add(disp))
        fe = self._field_expr(be, disp, size, elem_fold=be.kind == 'arr')
        if fe.kind == 'klass' and fe.text.endswith('.getClass()'):
            return None
        if be.kind == 'arr' and disp >= 0x20:
            # `_field_expr` already decided: a stride-verified element
            # access (possibly with a primitive-kind element, which the
            # generic branch below would miss) or a raw deref. Never
            # re-derive the index from the ACCESS WIDTH here -- that
            # legacy formula is the F4 bug's second home and would
            # override the stride-correct result.
            self._lv_ty = fe.ty if fe.kind != 'ptr' else None
            if fe.kind == 'ptr':
                self._lv_width = MemorySizeExt.size(ins.memory_size)
                self._lv_raw_parts = (be.text, disp_add(disp))
            return fe.text
        if fe.kind in ('obj', 'arr', 'str') or ('.' in fe.text) \
                or ('->' in fe.text):
            self._lv_ty = fe.ty
            if fe.text == '*(%s %s)' % (be.text, disp_add(disp)):
                # fix 102c: _field_expr's raw passthrough over a
                # dotted base (`*(this.field + disp)` on a field
                # map miss); the raw branch below would record
                # these identical parts. Same text either way.
                self._lv_width = MemorySizeExt.size(ins.memory_size)
                self._lv_raw_parts = (be.text, disp_add(disp))
            return fe.text
        self._lv_width = MemorySizeExt.size(ins.memory_size)
        self._lv_raw_parts = (be.text, disp_add(disp))
        return '*(%s %s)' % (be.text, disp_add(disp))

    def _store_value_region(self, ins, asm, lv, width):
        """Copy all proved fields before overwriting an alias, or clear a whole struct."""
        parts = self._lv_parts
        if not parts and (not self._lv_ty or self.il._type_enum(self._lv_ty) != 17 or width != 16):
            return False
        if ins.op1_kind == OpKind.REGISTER:
            reg = reg_name(ins.op1_register)
            src = dict.get(self.regs, reg)
            if not src or src._unk:
                return False
            zero = self._zero_bits(src, width)
        elif ins.op1_kind in IMM_OPS and imm_of(ins) == 0:
            zero = True
        else:
            return False
        if not parts:
            if (not zero or self._lv_ty[1] & (1 << 29) or
                    self.il._sf_field_size(self._lv_ty, 0) != width):
                return False
            self._kill_stale(lv)
            self.emit(ins.ip, lv + ' = default;', asm)
            return True
        if not zero:
            for off, field, _, n in parts:
                v = self._piece_value(src, off, n, field.ty)
                if not v or v._unk or v.text in ('', '_', '?', 'unknown'):
                    return False
        for _, field, _, _ in parts:
            self._kill_stale(field.text)
        for off, field, _, n in parts:
            value = 'default' if zero else self._piece_value(dict.get(self.regs, reg), off, n, field.ty).text
            self.emit(ins.ip, '%s = %s;' % (field.text, value), asm)
        return True

    def _zero_return_fields(self, ins, asm):
        """A packed zero store can cover several complete fields of an sret buffer."""
        if (not self.slot_types.get('__ret') or ins.memory_index or ins.has_segment_prefix or
                ins.op1_kind != OpKind.REGISTER):
            return False
        buf = dict.get(self.regs, reg_name(ins.memory_base))
        if not buf or buf.text != '&__ret' or buf.ty != self.slot_types['__ret']:
            return False
        src = dict.get(self.regs, reg_name(ins.op1_register))
        width = MemorySizeExt.size(ins.memory_size)
        if width not in (8, 16) or not self._zero_bits(src, width):
            return False
        td = self._td_of(buf.ty)
        if td is None or self.il._type_enum(buf.ty) != 0x16:
            return False
        fields = self.il.instance_field_chain(td) or {}
        if set(fields) != {16, 24, 32} or any(self.il._sf_field_size(self.il.types[ti], 0) != 8
                                              for _, ti in fields.values()):
            return False
        start = sdisp(ins.memory_displacement) + 16
        if start not in fields or start + width > 40:
            return False
        for off in range(start, start + width, 8):
            field = '__ret.' + fields[off][0]
            self._kill_stale(field)
            self.emit(ins.ip, field + ' = default;', asm)
        return True

    def _packed_field_store(self, ins, asm, width):
        """Split a known bit pattern only across complete, non-overlapping scalar fields."""
        if (ins.mnemonic != Mnemonic.MOV or ins.memory_index or ins.has_segment_prefix or
                ins.memory_base in (IReg.NONE, IReg.RIP, IReg.RSP, IReg.RBP)):
            return False
        if ins.op1_kind in IMM_OPS:
            value = imm_of(ins)
        elif ins.op1_kind == OpKind.REGISTER:
            src = dict.get(self.regs, reg_name(ins.op1_register))
            value = _int_lit(src.text) if src and not src._unk and src.kind == 'int' else None
        else:
            return False
        be = dict.get(self.regs, reg_name(ins.memory_base))
        if value is None or not be or be._unk or be.kind not in ('obj', 'local'):
            return False
        ti = self._td_of(be.ty or self._type_hints.get(be.text) or self.slot_types.get(be.text))
        if ti is None:
            return False
        td = self.meta.typedefs[ti]
        if getattr(td, 'flags', 0) & 0x18 == 0x10:
            return False
        chain = self.il.instance_field_chain(ti) or {}
        offset = sdisp(ins.memory_displacement) + (16 if td.is_valuetype else 0)
        fields, used = [], 0
        while used < width:
            pos = offset + used
            ent = chain.get(pos)
            if not ent or not 0 <= ent[1] < len(self.il.types):
                return False
            ty = self.il.types[ent[1]]
            te = self.il._type_enum(ty)
            storage = enum_storage(self, ty) if te == 0x11 else te
            size = 1 if te == 2 else _INT_SIZE.get(storage)
            if (not size or ty[1] & (1 << 29) or used + size > width or
                    any(p in chain for p in range(pos + 1, pos + size))):
                return False
            bits = (value >> (used * 8)) & ((1 << (size * 8)) - 1)
            if te == 2 and bits > 1:
                return False
            literal = "'\\u%04x'" % bits if te == 3 else self._fimm(str(bits), ty)
            if te == 0x11:
                if self.il._sf_field_size(ty, 0) != size:
                    return False
                n = signed_value(bits, size) if storage in (4, 6, 8, 10) else bits
                literal = self._fimm(str(n), ty)
                if n and literal == str(n):
                    literal = 'unchecked((%s)(%d))' % (self.il.type_name(ty), n)
            fields.append((pos, ent[0], literal))
            used += size
        if len(fields) < 2 or len({name for _, name, _ in fields}) != len(fields):
            return False
        for _ in range(len(fields) - 1):
            self._note_use(be)
        stores = []
        for pos, name, literal in fields:
            receiver = self._field_receiver(be.text, ti, pos)
            if receiver is None:
                return False
            stores.append((receiver + '.' + name, literal))
        for lv, _ in stores:
            self._kill_stale(lv)
        for lv, literal in stores:
            self.emit(ins.ip, '%s = %s;' % (lv, literal), asm)
        return True

    _WIDE_SIGNED = {2: 'short', 4: 'int', 8: 'long'}
    _WIDE_UNSIGNED = {2: 'ushort', 4: 'uint', 8: 'ulong'}
    _WIDE_INT_RX = re.compile(r'^([+-]?)(?:(0[xX][0-9a-fA-F]+)|(\d+))([uUlL]*|[fFdD])?$')
    _WIDE_FLOAT_RX = re.compile(r'^[+-]?(?:\d+\.\d*|\.\d+|\d+[eE][+-]?\d+)(?:[eE][+-]?\d+)?[fFdD]?$')
    # il2cpp element type -> (signedness, size); only primitives with C#
    # implicit conversions. Natives, enums, references, strings, bools
    # and pointers decline.
    _WIDE_SRC_KIND = {
        0x03: ('u', 2),  # char
        0x04: ('s', 1), 0x05: ('u', 1),
        0x06: ('s', 2), 0x07: ('u', 2),
        0x08: ('s', 4), 0x09: ('u', 4),
        0x0a: ('s', 8), 0x0b: ('u', 8),
        0x0c: ('f', 4), 0x0d: ('f', 8),
    }
    _WIDE_EXACT = {
        0x08: ('int', 4), 0x09: ('uint', 4),
        0x0a: ('long', 8), 0x0b: ('ulong', 8),
        0x0c: ('float', 4), 0x0d: ('double', 8),
    }

    def _wide_int_cast(self, width, v):
        """Signed/unsigned `width` cast accepting integer `v`, else None.

        Signed first when the value fits (the default C# integral
        family); unsigned for the wrapped upper half. Out-of-width
        values decline: no cast can hold them.
        """
        if width not in (2, 4, 8):
            return None
        bits = width * 8
        if -(1 << (bits - 1)) <= v <= (1 << (bits - 1)) - 1:
            return self._WIDE_SIGNED[width]
        if 0 <= v <= (1 << bits) - 1:
            return self._WIDE_UNSIGNED[width]
        return None

    @staticmethod
    def _wide_float_cast(width, src):
        """Float/double cast for a float-literal `src` at `width`, else None.

        The lifter always suffixes float texts (`1.0f`, `1.0d`), so the
        suffix decides: `f` is 4 bytes, `d`/bare is 8. A 4-byte float
        widened to 8 (or the reverse) would change the value.
        """
        if width == 4 and src[-1:] in ('f', 'F'):
            return 'float'
        if width == 8 and (src[-1:] in ('d', 'D')
                           or src[-1:].isdigit()):
            return 'double'
        return None

    def _wide_src_cast(self, width, src, src_ty):
        """Pointer cast rendering a raw native-width store compilable, else None. -- fix 102

        A raw `*(base + disp)` lvalue renders `((byte*)base + disp)[0]`,
        which fails to compile whenever the stored value is not a byte.
        The native width is ground truth from the store instruction, so a
        same-width cast preserves address, value and width: integer
        literals pick signedness by fit (constant expressions convert
        implicitly when representable), float literals keep their
        suffixed width, and register sources are accepted only when the
        source type's size equals the native width, so every rendered
        byte is value-determined (a narrower source would leave upper
        bytes unexplained). Unknown, reference, enum, bool and
        over-wide sources decline and keep today's spelling. Never
        invents a width: only 2/4/8 native widths render.
        """
        if width not in (2, 4, 8):
            return None
        if not src:
            return None
        m = self._WIDE_INT_RX.match(src)
        if m:
            try:
                v = int(m.group(1) + (m.group(2) or m.group(3)), 0)
            except ValueError:
                return None
            return self._wide_int_cast(width, v)
        if self._WIDE_FLOAT_RX.match(src):
            return self._wide_float_cast(width, src)
        if not isinstance(src_ty, tuple) or len(src_ty) != 2:
            return None
        if (src_ty[1] >> 29) & 1:
            return None
        kind = self._WIDE_SRC_KIND.get((src_ty[1] >> 16) & 0xFF)
        if kind is None:
            return None
        sign, size = kind
        if size != width:
            return None
        if sign == 'f':
            return {4: 'float', 8: 'double'}[width]
        return (self._WIDE_SIGNED if sign == 's' else self._WIDE_UNSIGNED)[width]

    def _wide_rmw_cast(self, width, mn, src, src_ty):
        """Pointer cast for a raw read-modify-write store, else None. -- fix 102

        `C = C op S` must stay `C`: integer mnemonics take int-literal
        sources fitting the signed width (an unsigned target would
        promote the arithmetic result away) or a register whose type
        maps exactly to the width cast; float mnemonics take suffixed
        float sources onto float/double. Width 2 never unifies (short
        + int is int) and declines, like everything unproven.
        """
        if width not in (4, 8):
            return None
        if not src:
            return None
        if mn in _WIDE_FLOAT_MN:
            if self._WIDE_FLOAT_RX.match(src):
                return self._wide_float_cast(width, src)
            if isinstance(src_ty, tuple) and len(src_ty) == 2 \
                    and not (src_ty[1] >> 29) & 1:
                exact = self._WIDE_EXACT.get((src_ty[1] >> 16) & 0xFF)
                if exact is not None and exact[1] == width \
                        and exact[0] in ('float', 'double'):
                    return exact[0]
            return None
        m = self._WIDE_INT_RX.match(src)
        if m:
            try:
                v = int(m.group(1) + (m.group(2) or m.group(3)), 0)
            except ValueError:
                return None
            bits = width * 8
            if -(1 << (bits - 1)) <= v <= (1 << (bits - 1)) - 1:
                return self._WIDE_SIGNED[width]
            return None
        if isinstance(src_ty, tuple) and len(src_ty) == 2 \
                and not (src_ty[1] >> 29) & 1:
            exact = self._WIDE_EXACT.get((src_ty[1] >> 16) & 0xFF)
            if exact is not None and exact[1] == width \
                    and exact[0] in ('int', 'uint', 'long', 'ulong'):
                return exact[0]
        return None

    def _wide_store_disp(self, ins, lv, src):
        """Wide display lvalue for one raw plain store, else None. -- fix 102

        Bookkeeping (kills, slots, barriers, twin dedup) keeps the raw
        `*(...)` text; only the emitted statement spells the width. The
        `__static_fields` blob keeps its byte spelling so the sfblob
        twin machinery matches exactly what it always did.
        """
        if not lv.startswith('*('):
            return None
        parts = getattr(self, '_lv_raw_parts', None)
        if parts is None or '__static_fields' in parts[0]:
            return None
        st = strip_outer(src)
        ref = getattr(self, '_entry_ref_zeros', {}).get(ins.ip)
        if ref and ref[0] == parts[0] and st == '0':
            return ref  # display only; kill-on-write still sees the native lvalue
        copy = getattr(self, '_ref_field_copies', {}).get(ins.ip)
        if copy and copy[0] == parts[0]:
            name, reg, off, owner, field = copy
            obj = dict.get(self.regs, reg)
            if obj and not obj._unk and re.fullmatch(r'[A-Za-z_]\w*', obj.text):
                if st == '(__w_int)*(%s %s)' % (obj.text, disp_add(off)):
                    return name, '((%s)%s).%s' % (owner, obj.text, field)
                if obj.ty and self.il.type_name(obj.ty) == owner and st == obj.text + '.' + field:
                    return name, st
        src_ty = None
        if ins.op_kind(1) == OpKind.REGISTER:
            se = dict.get(self.regs, reg_name(ins.op1_register))
            src_ty = se.ty if se is not None else None
        cast = self._wide_src_cast(self._lv_width, st, src_ty)
        return (self._raw_target(cast), st) if cast else None

    def _raw_target(self, cast):
        """Address in bytes before applying the native width, including for RMW."""
        base, disp = self._lv_raw_parts
        address = '(byte*)' + _term_up(base)
        idx = self._lv_raw_idx
        if idx is not None:
            address += ' + %s*%d' % (_term_up(idx[0], mul=True), idx[1])
        return '((%s*)(%s %s))[0]' % (cast, address, disp)

    def _wide_rmw_disp(self, ins, lv, op, src):
        """Wide display lvalue for one raw RMW store, else None. -- fix 102"""
        if not lv.startswith('*('):
            return None
        parts = getattr(self, '_lv_raw_parts', None)
        if parts is None or '__static_fields' in parts[0]:
            return None
        if op in ('++', '--'):
            src, src_ty = '1', None
        else:
            src_ty = None
            if ins.op_kind(1) == OpKind.REGISTER:
                se = dict.get(self.regs, reg_name(ins.op1_register))
                src_ty = se.ty if se is not None else None
        if self._lv_width in (1, 2):
            # C# promotes byte and short arithmetic to int. Narrow explicitly
            # at the write, after evaluating the operation at its native address.
            self._lv_ty = (0, (5 if self._lv_width == 1 else 6) << 16)
            return lv if self._lv_width == 1 else self._raw_target('short')
        cast = self._wide_rmw_cast(self._lv_width, ins.mnemonic, strip_outer(src), src_ty)
        return self._raw_target(cast) if cast else None

    def _wide_raw_lvalue(self, ins, width):
        """Keep the complete native write when a packed store cannot split."""
        be = self.reg(reg_name(ins.memory_base)) if ins.memory_base != IReg.NONE else None
        base = _term_up(be.text) if be is not None else 'unknown'
        address = '(byte*)%s' % base
        if ins.memory_index != IReg.NONE:
            ie = self.reg(reg_name(ins.memory_index))
            address += ' + %s*%d' % (_term_up(ie.text, mul=True) if ie else 'unknown',
                                    ins.memory_index_scale or 1)
        address += ' ' + disp_add(ins.memory_displacement)
        unsigned_type = {2: 'ushort', 4: 'uint', 8: 'ulong'}[width]
        return '((%s*)(%s))[0]' % (unsigned_type, address)

    def _write_mem(self, ins, asm, *, predicate=None):
        address = self._stack_address(ins) if hasattr(self.il, '_sf_field_size') else None
        lv = self._mem_lvalue(ins)
        if lv is None:
            raise IncompleteLift('unresolved memory store at %#x' % ins.ip)
        if self._zero_return_fields(ins, asm):
            return
        width = MemorySizeExt.size(ins.memory_size)
        if width in (8, 16) and self._store_value_region(ins, asm, lv, width):
            return
        te = self.il._type_enum(self._lv_ty) if self._lv_ty else None
        storage = enum_storage(self, self._lv_ty) if te == 0x11 else te
        size = 1 if te == 2 else 4 if te == 12 else _INT_SIZE.get(storage)
        if size and width in (2, 4, 8) and size < width and not self._lv_ty[1] & (1 << 29):
            if self._packed_field_store(ins, asm, width):
                return
            # Never narrow a rejected packed store to its first member.
            self._kill_stale(lv)
            lv = self._wide_raw_lvalue(ins, width)
            self._lv_ty = None
        self._kill_stale(lv)
        value = None
        if predicate is not None:
            target = self._lv_ty or self.slot_types.get(lv)
            if target and self.il._type_enum(target) == 2:
                value = Expr(predicate, target, 'int')
            else:
                value = Expr(f'(byte)({predicate} ? 1 : 0)', (0, 5 << 16), 'int')
        src = value.text if value else self._src_text(ins)
        if address is not None:
            if predicate is None and ins.op_kind(1) == OpKind.REGISTER:
                value = self.reg(reg_name(ins.op1_register))
                if (value and not value._unk and value.kind == 'int' and ins.mnemonic == Mnemonic.MOV and
                        value.ty and width == 4 and self.il._type_enum(value.ty) in (10, 11)):
                    value = int_lane(value, width)
                    src = value.text
                elif (width == 8 and ins.mnemonic == Mnemonic.MOV and value and not value._unk and
                      value.kind == 'int' and value.text == '0' and value.ty and self.il._type_enum(value.ty) == 8):
                    # XOR r32,r32 zeroes all eight bytes of the subsequent GPR spill.
                    value = Expr('0', _LONG_TY, 'int')
            elif predicate is None and ins.op_kind(1) in IMM_OPS:
                ty = {1: (0, 5 << 16), 2: (0, 7 << 16), 4: _INT_TY, 8: _LONG_TY}.get(width)
                imm = imm_of(ins, 1)
                src = str(signed_value(imm, width) if width >= 4 else imm)
                value = Expr(src, ty, 'int')
            if value and value.ty and value.kind not in ('ptr', 'byref'):
                # A field of a larger struct can itself be an entire value.
                sl = value._slice
                if (sl and sl[2] == width and sl[0].ty and self.il._type_enum(sl[0].ty) == 0x11 and
                        self.il._sf_field_size(value.ty, 0) == width and not getattr(value, '_parts', None)):
                    field = self._piece_value(sl[0], sl[1], width, value.ty)
                    if field and field.text == value.text and not field._unk:
                        value = field
                ty = self._struct_home_ty(value) if self.il._type_enum(value.ty) == 0x11 else value.ty
                if ty and not ty[1] & (1 << 29) and self.il._sf_field_size(ty, 0) == width:
                    self.slot_types.setdefault(lv, ty)
                    self._type_hints.setdefault(lv, ty)
                    # The emitted spill is already the snapshot. A later reload
                    # must not re-read a field or array changed by another call.
                    whole = (self.il._type_enum(ty) == 0x11 and self.slot_types[lv] == ty and
                             not getattr(self.meta.typedefs[ty[0]], 'is_enum', False))
                    if ((whole or self._reads_storage(value, None)) and not getattr(value, '_parts', None)
                            and not getattr(value, '_slice', None)):
                        value = Expr(lv, ty, 'obj' if whole else value.kind)
            # A later edge copies the saved pointer, never the original
            # receiver's class lookup. Keep the proof on the store itself.
            saved = Expr(lv, None, 'local') if value and value.kind == 'vtinfo' else value
            self._stack_store(address, width, saved)
        if (ins.mnemonic == Mnemonic.MOV and self._lv_ty and ins.op1_kind == OpKind.REGISTER and
                self.il._type_enum(self._lv_ty) in range(3, 12) and _int_lit(src) is None):
            incoming = dict.get(self.regs, reg_name(ins.op1_register))
            if (incoming and not incoming._unk and incoming.text == src and incoming.ty and
                    self.il._sf_field_size(self._lv_ty, 0) == width):
                src = return_lane(incoming, self._lv_ty).text
        src = self._fimm(src, self._lv_ty)
        if ins.mnemonic == Mnemonic.MOV and ins.op1_kind == OpKind.REGISTER:
            incoming = dict.get(self.regs, reg_name(ins.op1_register))
            if te == 2 and width == 1 and incoming:
                bit = getattr(incoming, '_low_bool', incoming)
                if bit.ty and self.il._type_enum(bit.ty) == 2 and not bit._unk:
                    src = bit_condition(bit.text) or bit.text
            if te == 0x11:
                if size == width:
                    src = enum_mask(self, incoming, self._lv_ty, src)
                elif (incoming and getattr(incoming, '_parts', None) and
                      self.il._sf_field_size(self._lv_ty, 0) == width):
                    src = self._assembled_value(incoming, self._lv_ty) or src
        # Resuming a yield copies <>u__N and clears its entire one-byte
        # value. An integer zero is not assignable to a managed awaiter.
        if (src == '0' and width == 1 and ins.mnemonic == Mnemonic.MOV and self._lv_ty and
                self.il._type_enum(self._lv_ty) == 0x11 and not self._lv_ty[1] & (1 << 29) and
                re.fullmatch(r'this\.<>u__\d+', lv) and self.il.value_type_size(self._lv_ty[0]) == 1 and
                self.il.typedef_full(self._lv_ty[0]) == 'System.Runtime.CompilerServices.YieldAwaitable.YieldAwaiter'):
            src = 'default'
        if self._lv_ty is None and (ins.op_kind(1) in IMM_OPS
                or (ins.op_kind(1) == OpKind.REGISTER
                    and _int_lit(src) is not None)):
            # a scalar immediate at a struct-typed home's base addresses
            # the home's first field, not the whole struct (`mov [home],0`
            # zeroes Navigation.m_Mode). Render it field-precisely so the
            # line still compiles once the home is struct-typed; decline
            # (today's scalar) when the proof fails anywhere.
            fp = self._home_field_store(lv, MemorySizeExt.size(ins.memory_size), src)
            if fp is not None:
                lv, src = fp[0], fp[1]
                self._lv_ty = fp[2]
        if lv in self.stack_map.values():
            if value is None and ins.op_kind(1) == OpKind.REGISTER:
                value = self.reg(reg_name(ins.op1_register))
            sev = self._copy_expr(value)
            if sev is None:
                self.stack_values.pop(lv, None)
            else:
                self.stack_values[lv] = sev
        # address-of alias tracking: a bare slot stored `&pointee` records
        # addr_of[slot] = pointee; a non-address store to the slot pops it
        addr_of = getattr(self, 'addr_of', None)
        if addr_of is not None:
            if src.startswith('&'):
                addr_of[lv] = src[1:]
            elif lv in addr_of:
                addr_of.pop(lv, None)
        # storing a bare temp into a typed location types the temp
        if self._lv_ty is not None and _BARE_TOKEN_RX.match(src):
            self._type_hints.setdefault(src, self._lv_ty)
        wide = self._wide_store_disp(ins, lv, src)
        st = wide[1] if wide is not None else strip_outer(src)
        stmt = '%s = %s;' % (wide[0] if wide is not None else lv, st)
        if (address is not None and width == 8 and value and not value._unk and
                (value._usg_idx is not None or value.kind == 'vtinfo' and value._vslot) and
                ins.memory_base == IReg.RSP and not ins.memory_index and value.text == st and
                lv == self.stack_map.get(address) and getattr(self.out, 'block', None) is not None):
            witness = value._vslot if value.kind == 'vtinfo' else value._usg_idx
            self._methodref_stores[address] = self.out.block, ins.ip, witness, lv, stmt
        self.emit(ins.ip, stmt, asm)

    def _rmw_mem(self, ins, asm, op, flags=None):
        """Update storage and the flag result together, invalidating old stack bytes."""
        lv = self._mem_lvalue(ins)
        if lv is None:
            raise IncompleteLift('unresolved memory update at %#x' % ins.ip)
        width = MemorySizeExt.size(ins.memory_size)
        address = self._stack_address(ins)
        if address is not None:
            self._stack_store(address, width, None)
            self.stack_values.pop(lv, None)
            self.addr_of.pop(lv, None)
            if width in (4, 8):
                self._lv_ty = self.slot_types.setdefault(lv, _INT_TY if width == 4 else _LONG_TY)
        self._kill_stale(lv)
        unary = op in ('++', '--')
        invert = ins.mnemonic in (Mnemonic.NEG, Mnemonic.NOT)
        src = '1' if unary else '0' if invert else self._fimm(self._src_text(ins), self._lv_ty)
        dest = self._wide_rmw_disp(ins, lv, op, src) or lv
        operator = op[0] if unary else op
        ty = self._lv_ty
        te = (ty[1] >> 16) & 255 if ty else None
        if ins.has_lock_prefix:
            if (te not in (8, 10) or width != (4 if te == 8 else 8) or ty[1] & (1 << 29)
                    or ins.mnemonic not in (Mnemonic.ADD, Mnemonic.SUB, Mnemonic.INC, Mnemonic.DEC)
                    or src in ('?', 'unknown', '_')):
                raise IncompleteLift('unsupported atomic update at %#x' % ins.ip)
            if unary:
                method = 'Increment' if operator == '+' else 'Decrement'
                call = f'System.Threading.Interlocked.{method}(ref {dest})'
            else:
                delta = src if operator == '+' else f'unchecked(-({src}))'
                call = f'System.Threading.Interlocked.Add(ref {dest}, {delta})'
            # The returned value is the native result even if another thread
            # immediately writes the field again.
            result = self._materialize(Expr(call, ty, 'int'), limit=0)
            if flags is not None:
                inverse = '-' if operator == '+' else '+'
                cast = 'int' if width == 4 else 'long'
                old = f'unchecked(({cast})(({result}) {inverse} ({src})))'
                result_flags(self, Expr(result, ty, 'int'), width, (old, src, *flags))
        elif flags is not None and _INT_SIZE.get(enum_storage(self, ty) if te == 17 else te) == width:
            rhs = update_with_flags(self, ins, dest, operator, src, width, flags)
            if te not in (8, 10):
                rhs = f'unchecked(({self.il.type_name(ty)})({rhs}))'
            self.emit(ins.ip, f'{dest} = {rhs};', asm)
        elif ins.mnemonic in (Mnemonic.ADC, Mnemonic.SBB):
            raise IncompleteLift('unproven carry destination at %#x' % ins.ip)
        else:
            rhs = f'{operator}({dest})' if invert else f'{dest} {operator} {_term_up(src, mul=True)}'
            if invert and te in (3, 4, 5, 6, 7, 9, 11, 17):
                cast = self.il.type_name(ty)
                rhs = f'unchecked(({cast})({operator}(long)({dest})))'
            elif (te == 17 and operator in ('&', '|', '^') and (n := _int_lit(src)) is not None and
                    _INT_SIZE.get(enum_storage(self, ty)) == width):
                rhs = f'{dest} {operator} unchecked(({self.il.type_name(ty)})({n}))'
            elif ins.mnemonic == Mnemonic.SHR:
                signed = {1: 'sbyte', 2: 'short', 4: 'int', 8: 'long'}[width]
                unsigned = {1: 'byte', 2: 'ushort', 4: 'uint', 8: 'ulong'}[width]
                cast = unsigned if te in (5, 7, 9, 11) else signed
                rhs = f'unchecked(({cast})(({unsigned})({dest}) >> (int)({src})))'
            elif te in (3, 4, 5, 6, 7):
                cast = {3: 'char', 4: 'sbyte', 5: 'byte', 6: 'short', 7: 'ushort'}[te]
                rhs = f'unchecked(({cast})({rhs}))'
            elif operator == '+' and (n := _int_lit(src)) is not None and -0x80000000 < n < 0:
                rhs = f'{dest} - {-n}'
            self.emit(ins.ip, f'{dest} = {rhs};', asm)

    def _fimm(self, src, ty):
        """An integer immediate stored into a float/double-typed location is
        the value's bit pattern (`mov [x+off], 0x3D4CCCCD` is 0.05f):
        reinterpret instead of printing the integer."""
        v = _int_lit(src)
        if v is None or not isinstance(ty, tuple):
            return src
        te = (ty[1] >> 16) & 0xFF
        # a 0/1 immediate stored into a Boolean location is the
        # literal (`this.InvokeRpc = 0;` -> `= false;`), and an int
        # immediate into an enum-typed location is the member
        # (`Stage = 4;` -> `Stage = SimulationStage.X;`) -- batch 39
        if v == 0 and not ((ty[1] >> 29) & 1):
            td_index = self._td_of(ty) if te == 0x15 else None
            if te in (0x0e, 0x12, 0x14, 0x1c, 0x1d) or (td_index is not None
                    and not self.meta.typedefs[td_index].is_valuetype):
                return 'null'
        if te == 0x02 and v in (0, 1):
            return 'true' if v else 'false'
        # Signed integer immediates arrive as unsigned bit patterns at every
        # width, not only Int16: the compiler stores -2 as 0xFFFFFFFE, which
        # printed as `__1__state = 4294967294`. Reinterpret at the declared
        # width; values already in range (and already-negative ones) round
        # trip unchanged, so this only ever rewrites a genuine wrap -- fix 89
        if te in (0x04, 0x06, 0x08, 0x0a):
            width = {0x04: 8, 0x06: 16, 0x08: 32, 0x0a: 64}[te]
            half = 1 << (width - 1)
            return str(((v + half) & ((1 << width) - 1)) - half)
        if te in (0x11, 0x12, 0x15):
            etd = self._td_of(ty)
            em = self.il.enum_members(etd) if etd is not None else None
            if em and v in em:
                return '%s.%s' % (self.il.type_name(ty), em[v])
        try:
            if te == 0x0c:
                return repr_f32(struct.unpack('<f', struct.pack('<I', v & 0xFFFFFFFF))[0])
            if te == 0x0d:
                return repr_f64(struct.unpack('<d', struct.pack('<Q', v & 0xFFFFFFFFFFFFFFFF))[0])
        except struct.error:
            pass
        return src

    def _home_field_store(self, lv, width, src):
        """Field-precise (lvalue, text, type) for a scalar immediate at a
        struct-typed home's base, or None to keep today's scalar spelling.

        Every step is proved from metadata, never guessed: the home's
        recorded struct type must be an exact closed valuetype, the store
        must be strictly smaller than the struct (a full-home zero is not
        one field), the offset-0 field must exist at its exact width, and
        the rendered literal must compile there (integer fields always do;
        enum/bool/float fields only when `_fimm` names the member)."""
        if not isinstance(lv, str) or not re.fullmatch(r's_[0-9a-fA-F]+', lv):
            return None
        ty = (getattr(self, 'slot_types', None) or {}).get(lv)
        if not isinstance(ty, tuple) or ((ty[1] >> 29) & 1) \
                or ((ty[1] >> 16) & 0xFF) != 0x11:
            return None
        if self.il._closed_type_key(ty) is None:
            return None
        td = self._td_of(ty)
        if td is None or not self.meta.typedefs[td].is_valuetype:
            return None
        size = self.il.value_type_size(td)
        if size is None or not (width < size):
            return None
        chain = self.il.instance_field_chain(td) or {}
        ent = chain.get(0x10)
        if ent is None:
            return None
        name, ti = ent
        fty = self.il.types[ti] if 0 <= ti < len(self.il.types) else None
        if fty is None or self.il._sf_field_size(fty, 0) != width:
            return None
        fte = (fty[1] >> 16) & 0xFF
        text = self._fimm(src, fty)
        if text == src and fte not in (0x04, 0x05, 0x06, 0x07, 0x08, 0x09,
                                      0x0a, 0x0b, 0x18, 0x19):
            return None
        return ('%s.%s' % (lv, name), text, fty)

    def _src_text(self, ins) -> str:
        k = ins.op_kind(1)
        if k in IMM_OPS:
            return str(imm_of(ins, 1))
        if k == OpKind.REGISTER:
            e = self.reg(reg_name(ins.op1_register))
            if ins.op1_register in (IReg.AH, IReg.BH, IReg.CH, IReg.DH):
                e = self._register_field(e, 1, 1) or int_lane(e, 1, ins.op1_register)
            return e.text if e else '?'
        if k == OpKind.MEMORY:
            # mov [mem],[mem] impossible on x86
            return '?'
        return '?'

    # ------------------------------------------------------------------
