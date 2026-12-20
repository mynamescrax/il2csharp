from il2cpp.prelude import *  # noqa: F401,F403
from il2cpp.expr import Expr, next_value_name, _BINDABLE_KINDS, _RegState, _USE_BIND_MIN, _bind_replace, _is_unresolved_gp, _mentions
from il2cpp.binary import body_backend_error
from il2cpp.gc_mark import barrier_entries
from il2cpp.metadata import MethodDef, TypeDef, source_params
from il2cpp.names import safe_ident
from il2cpp.runtime.core import Il2Cpp
from il2cpp.runtime.eh import rethrow_core
from il2cpp.runtime.helpers import (array_new_wrapper, exception_factory, invalid_cast_raise, isinst_layout,
                                    isinst_targets, named_raise, object_new_core, raise_core, raises_exception, relative32)
from il2cpp.text import reg_name, sdisp, strip_outer
from il2cpp.x64 import ARG_REGS, ARG_XMM, GPRS, GPR_ALIAS, VOLATILE, direct_entry

class _StateMixin:
    """Lift one native method body to pseudo-C# statements."""

    def __init__(self, il2: Il2Cpp, asm_comments=False):
        reason = body_backend_error(il2.bin)
        if reason:
            raise ValueError(reason)
        self.il = il2
        self.bin = il2.bin
        self.meta = il2.meta
        self.asm_comments = asm_comments
        if not hasattr(il2, 'class_init_twins'):
            from il2cpp.initguard import discover_class_init
            discover_class_init(il2)
        self.dry = False       # decompiler pass 1 suppresses use-binding
        self._cur_ip = 0
        self._copying = False  # a reg-reg move re-homes a value; not a use
        self._init_runtime_ids()

    # Runtime-helper arity: the Win64 register spray pads a call with the
    # leftover GPR/XMM residues, and these helpers legitimately read only
    # the first couple arguments. arity is keyed by the rt_names string,
    # so `_call_name` wiring (which follows jmp thunks too) carries it.
    RT_ARITY = {
        'il2cpp_codegen_initialize_runtime_metadata': 1,
        'il2cpp_object_new': 1,
        'il2cpp_array_new': 2,
        'il2cpp_array_new_specific': 2,
        'il2cpp_array_new_full': 3,
        'il2cpp_codegen_array_new': 2,
        'il2cpp_codegen_write_barrier': 2,
        'il2cpp_runtime_class_init': 1,
        'il2cpp_interface_get_method': 3,
        'il2cpp_array_addr': 2,
    }

    @staticmethod
    def _return_value_register(rty):
        """Win64 register carrying a scalar managed return value.

        Single and Double values use XMM0.  Their by-reference forms return
        an address and therefore use RAX despite retaining the R4/R8 element
        enum in metadata.  Other value/reference returns also use RAX; large
        structs are handled separately by the hidden sret-buffer path.
        """
        if isinstance(rty, tuple) and len(rty) >= 2:
            bits = rty[1]
            if ((bits >> 16) & 0xFF) in (0x0c, 0x0d) \
                    and not ((bits >> 29) & 1):
                return 'XMM0'
        return 'RAX'

    def _unregistered(self, target):
        return (target not in self.bin.exports and target not in getattr(self.il, 'addr_to_method', {}) and
                not self.il.addr_candidates.get(target))

    def _is_scalar_sqrt_helper(self, target):
        """Recognize the unregistered double sqrt/domain wrapper by proof.

        Unity's Windows player calls a CRT-style helper on the negative/NaN
        arm of an inlined sqrt diamond.  It has no MethodDef or export, so an
        address/name guess would be target-specific.  Require the helper's
        complete local signature instead: XMM0 double spill/return, a scalar
        SQRTSD path, and the RIP-relative error-name literal ``sqrt``.  A
        different runtime stays unrecognized and therefore keeps the honest
        fallback.
        """
        if not HAVE_ICED or not target or not self._unregistered(target) or not self.bin.is_exec_va(target):
            return False
        start, finish = self.il.function_extent(target)
        if start != target or finish is None or not 0 < finish - target <= 0x400:
            return False
        code = self.bin.read(target, finish - target)
        if not code or len(code) != finish - target:
            return False
        try:
            dec = Decoder(64, code, DecoderOptions.NONE)
            dec.ip = target
            insns = list(dec)
        except Exception:
            return False
        spilled = rooted = named = returned = loaded = False
        for ins in insns:
            if ins.is_invalid:
                return False
            if (ins.mnemonic == Mnemonic.MOVSD
                    and ins.op0_kind == OpKind.MEMORY
                    and ins.memory_base == IReg.RSP
                    and ins.op1_kind == OpKind.REGISTER
                    and reg_name(ins.op1_register) == 'XMM0'):
                spilled = True
            elif ins.mnemonic == Mnemonic.SQRTSD:
                rooted = True
            elif (ins.mnemonic == Mnemonic.LEA
                    and ins.op0_kind == OpKind.REGISTER
                    and reg_name(ins.op0_register) == 'RCX'
                    and ins.op1_kind == OpKind.MEMORY
                    and ins.memory_base == IReg.RIP):
                named = self.bin.cstr(ins.ip_rel_memory_address, 32) == 'sqrt' or named
            elif (ins.mnemonic == Mnemonic.MOVSD
                    and ins.op0_kind == OpKind.REGISTER
                    and reg_name(ins.op0_register) == 'XMM0'
                    and ins.op1_kind == OpKind.MEMORY
                    and ins.memory_base == IReg.RSP):
                loaded = True
            elif ins.mnemonic == Mnemonic.RET:
                returned = True
        if not (spilled and rooted and named and returned):
            return False
        if loaded:
            return True
        # Newer CRTs save XMM0 in XMM2, restore its low double, and test
        # exponent bits before the finite-input sign test and SQRTSD.
        prefix = bytes.fromhex('4883ec58 0f28d0 48b9000000000000f07f 0f57c0 f20f10c2 '
                               '66480f7ec2 488bc2 4823c1 483bc1')
        finite = bytes.fromhex('48b8ffffffffffffff7f 4885d0 0f95c1 480fbae23f 0f92c0 84c8')
        if not code.startswith(prefix) or len(insns) < 21 or insns[9].mnemonic != Mnemonic.JNE:
            return False
        fast = insns[9].near_branch_target
        error = insns[-4]
        return (target < fast < error.ip and code[fast-target:error.ip-target] == finite and
                error.mnemonic == Mnemonic.JNE and target < error.near_branch_target < fast and
                code[error.next_ip-target:] == bytes.fromhex('f20f51c0 4883c458 c3') and
                bytes.fromhex('49b8000000000000f8ff f20f11542430') in code[error.near_branch_target-target:fast-target])

    def _iface_dispatch_arity(self, target):
        """Recognize an interface-offset dispatcher; return its managed
        argument count (0 or 1), or None when the body is not one.

        Unity compiles a call through an interface into a helper that
        searches the receiver class's interface table for the interface
        klass, computes the method entry as
        ``klass + 0x138 + (interfaceOffset + slot) * 16`` and tail-jumps
        into it. The fixture's hot family members (0x180002210 and
        0x180002380 among them) carry different prologues from the byte
        template `_nullary_interface_dispatch` pins, but the same
        arithmetic: exactly one ``movzx ..., word [k+0x12E]`` interface
        count, exactly one ``mov ..., [k+0xB0]`` interface table, exactly
        one ``add ..., 0x138`` and one ``shl ..., 4`` method-entry fold,
        an indirect tail jmp, and a call on the miss path. A read of R9 --
        the register right after the (slot, iface, receiver) triple --
        means the helper forwards one managed argument. A different
        runtime keeps the honest `sub_` fallback.
        """
        if not HAVE_ICED or not target or not self._unregistered(target) or not self.bin.is_exec_va(target):
            return None
        start, finish = self.il.function_extent(target)
        if start != target or finish is None or not 0x20 < finish - target <= 0x400:
            return None
        code = self.bin.read(target, finish - target)
        if not code or len(code) != finish - target:
            return None
        try:
            dec = Decoder(64, code, DecoderOptions.NONE)
            dec.ip = target
            insns = list(dec)
        except Exception:
            return None
        n_count = n_table = n_add = n_shl = n_tail = n_call = 0
        r9_first = None
        for ins in insns:
            if ins.is_invalid:
                return None
            if ins.mnemonic == Mnemonic.MOVZX \
                    and ins.op1_kind == OpKind.MEMORY \
                    and ins.memory_displacement == 0x12E:
                n_count += 1
            elif ins.mnemonic == Mnemonic.MOV \
                    and ins.op0_kind == OpKind.REGISTER \
                    and ins.op1_kind == OpKind.MEMORY \
                    and ins.memory_displacement == 0xB0 \
                    and ins.memory_base != IReg.RIP:
                n_table += 1
            elif ins.mnemonic == Mnemonic.ADD \
                    and ins.op1_kind in (OpKind.IMMEDIATE32TO64,
                                         OpKind.IMMEDIATE32) \
                    and ins.immediate32 == 0x138:
                n_add += 1
            elif ins.mnemonic == Mnemonic.SHL \
                    and ins.op1_kind == OpKind.IMMEDIATE8 \
                    and ins.immediate8 == 4:
                n_shl += 1
            elif ins.mnemonic == Mnemonic.JMP \
                    and ins.op0_kind in (OpKind.REGISTER, OpKind.MEMORY):
                n_tail += 1
            elif ins.mnemonic == Mnemonic.CALL \
                    and ins.op0_kind == OpKind.NEAR_BRANCH64:
                n_call += 1
            # a forwarded managed argument is live on entry: the FIRST
            # touch of R9 decides. A read (source operand, memory base /
            # index, CMP/TEST/JMP/CALL/PUSH/XCHG position) proves the
            # caller passed it; a write (MOV/ZERO/LEA/arithmetic dest,
            # POP) manufactures it inside. The byte-template variant's
            # `xor r9d,r9d` and 0x180540f50's `mov r9,[rip]` + klass
            # compare are writes-first: their callers pass one RCX arg,
            # and forwarding would invent a bogus argument.
            if r9_first is None:
                r9_first = self._r9_touch(ins)
        if n_count == 1 and n_table == 1 and n_add == 1 and n_shl == 1 \
                and n_tail and n_call:
            return 1 if r9_first == 'read' else 0
        return None

    @staticmethod
    def _r9_touch(ins):
        """A conditional or partial write still depends on the incoming lane."""
        from iced_x86 import OpAccess, RegisterExt
        from il2cpp.array_origin import _INFO
        touch = None
        for use in _INFO.info(ins).used_registers():
            if RegisterExt.full_register(use.register) == IReg.R9:
                if use.access != OpAccess.WRITE or use.register != IReg.R9:
                    return 'read'
                touch = 'write'
        return touch

    def _iface_arity(self, target):
        if target is None:
            return None
        arities = self.__dict__.setdefault('rt_iface', {})
        if (target not in arities and target not in getattr(self, '_runtime_checked', ())
                and hasattr(self.il, 'function_extent')):
            arity = self._iface_dispatch_arity(target)
            if arity is not None:
                arities[target] = arity
        return arities.get(target)

    def _is_isinst_helper(self, target):
        """Check the complete instruction layout before resolving address operands."""
        if not HAVE_ICED or not target or not self._unregistered(target) or not self.bin.is_exec_va(target):
            return False
        return (self.il.function_extent(target) == (target, target + 275) and
                isinst_layout(self.bin.read(target, 275) or b''))

    def _is_interlocked_helper(self, target):
        """Recognize the Interlocked.CompareExchange helper.

        Exact body: `lock cmpxchg [rcx],rdx` with the comparand staged in
        RAX from R8, `cmovne` keeping the observed old value, a call (the
        GC write barrier for reference stores), and the old value in RAX.
        Only the write-barrier call displacement varies.
        """
        if not HAVE_ICED or not target or not self._unregistered(target) or not self.bin.is_exec_va(target):
            return False
        prefix = bytes.fromhex('40534883ec20498bd8498bc0f0480fb111480f45d8e8')
        suffix = bytes.fromhex('488bc34883c4205bc3')
        code = self.bin.read(target, len(prefix) + 4 + len(suffix))
        return code is not None and code.startswith(prefix) \
            and code[len(prefix) + 4:] == suffix

    def _is_class_init_helper(self, target):
        """Recognize the out-of-line class-init helper (56 bytes).

        `push rbx; sub rsp,20h; mov rbx,rcx; call Class::Init` then a
        fast-path return of the klass and a slow path through the
        `[klass+0xD8]` initializer cell. Only the three call displacements
        vary; naming the target `il2cpp_runtime_class_init` lets the
        existing one-argument class-init trim apply.
        """
        if not HAVE_ICED or not target or not self._unregistered(target) or not self.bin.is_exec_va(target):
            return False
        code = self.bin.read(target, 0x38)
        if code is None:
            return False
        pos = 0
        for lead, chunk, tail in (
                (0, '40534883ec20488bd9e8', 4),
                (0, '4883bbd8000000007509488bc34883c4205bc3488b8bd8000000e8', 0),
                (4, '488bc833d2e8', 4),
                (0, 'cc', 0)):
            pos += lead
            b = bytes.fromhex(chunk)
            if code[pos:pos + len(b)] != b:
                return False
            pos += len(b) + tail
        return True

    def _is_iface_resolve_helper(self, target):
        """Recognize the interface slow-path resolve helper.

        Ground truth: 0x18043dc60 (extent 0x89, 39 insns). The caller
        inlines the fast-path loop and calls here on miss with
        (RCX=receiver object, RDX=iface klass, R8=slot word). The body
        derefs the klass from the object (`mov rdi,[rcx]`), saves the
        iface (`mov rbp,rdx`) and slot (`movzx esi,r8w`), walks the
        interface table through two search calls plus a class-init-ish
        call, and returns the receiver on hit. The fail path calls a
        noreturn raiser and ends in int3. Four internal `call rel32`
        (only displacements vary); zero jmp refs. R9 is never read --
        the printed 4th arg is spray residue from the fast-path loop.
        Naming routes through `il2cpp_interface_get_method` with arity
        3 (obj, iface, slot). A different runtime keeps `sub_`.
        """
        if not HAVE_ICED or not target or not self._unregistered(target) or not self.bin.is_exec_va(target):
            return False
        start, finish = self.il.function_extent(target)
        if start != target or finish is None or not 0x40 < finish - target <= 0x400:
            return False
        code = self.bin.read(target, finish - target)
        if not code or len(code) != finish - target:
            return False
        if not code.startswith(bytes.fromhex(
                '48895c240848896c24104889742418574883ec20488b39488bd9488bcf410fb7f0')):
            return False
        return (code.count(bytes.fromhex('488beae867000000')) == 1
                and code.count(b'\xe8') == 4
                and bytes.fromhex('f6873601000010') in code
                and bytes.fromhex('48394310') in code
                and b'\xc3' in code
                and code.endswith(b'\xcc'))

    def _is_array_addr_helper(self, target):
        """Stride of the bounds-checked element-address helper, else None.

        Ground truth: 0x1803ed830 (stride 0x178 via `imul
        rax,rdx,imm32`) and 0x1803ed860 (stride 0x60 via
        `lea rax,[rdx+rdx*2]; shl rax,5`). Both are
        `(RCX=array, EDX=index) -> RAX = RCX+0x20+index*stride` with
        an unsigned `cmp edx,[rcx+0x18]; jae fail` OOB guard -- the
        Il2CppArray SZARRAY layout (length at +0x18, vector at +0x20).
        The template pins every byte but the two displacements (the
        jae must land exactly on the fail call, whose own displacement
        varies like the write-barrier one in the interlocked proof).
        Only the stride varies semantically; anything else keeps the
        honest `sub_`. Never hardcodes an address.
        """
        if not HAVE_ICED or not target or not self._unregistered(target) or not self.bin.is_exec_va(target):
            return None
        start, finish = self.il.function_extent(target)
        if start != target or finish is None or finish - target not in (34, 35):
            return None
        code = self.bin.read(target, finish - target)
        if not code or len(code) != finish - target:
            return None
        if code[0:7] != bytes.fromhex('4883ec283b5118') or code[7] != 0x73:
            return None
        if len(code) == 34:
            if code[9:12] != bytes.fromhex('4869c2'):
                return None
            stride = int.from_bytes(code[12:16], 'little')
            tail = bytes.fromhex('4883c0204803c14883c428c3e8')
            if code[16:29] != tail or len(code) != 34:
                return None
            call_off = 28
        else:
            if code[9:13] != bytes.fromhex('488d0452'):
                return None
            if code[13:16] != bytes.fromhex('48c1e0'):
                return None
            stride = 3 * (1 << code[16])
            tail = bytes.fromhex('4883c0204803c14883c428c3e8')
            if code[17:30] != tail or len(code) != 35:
                return None
            call_off = 29
        if code[8] != (call_off - 9) & 0xFF or code[call_off] != 0xE8:
            return None
        if code[-1] != 0xCC:
            return None
        if not 0 < stride < 0x100000:
            return None
        return stride

    # ---- unregistered pure-FP32-unary leaves ---------------------------
    # Ground truth: 0x1804cdb00, the CRT log10f behind AudioVolumeSliders'
    # `sub_1804cdb00(volume)` (mi 23548/23549). The lift sprayed four stale
    # GPR arguments, bound an `object` result in RAX, and dropped the XMM0
    # float the following `mulss` consumes (`real2 = 0f * 20.0f`). The proof
    # below recovers the true shape -- one scalar float in XMM0, scalar
    # float out XMM0, no GPR/stack arguments, no caller-visible effects --
    # while the name stays the honest `sub_X`: the managed identity (e.g.
    # Mathf.Log10, whose registered target differs) is never inferred.
    _FP32_GPR_ARGS = ('RCX', 'RDX', 'R8', 'R9')
    _FP32_XMM_EXTRA = tuple('XMM%d' % i for i in range(1, 16))
    _FP32_XMM_HI = tuple('XMM%d' % i for i in range(6, 16))
    _FP32_NONVOL = ('RBX', 'RBP', 'RDI', 'RSI', 'R12', 'R13', 'R14', 'R15')

    def _fp32_table(self):
        """Operand-access classes for the leaf proof (built once, iced-only).

        Each entry maps a mnemonic to (kind, forms): kind `w1` writes op0
        only, `rw1` reads and writes op0, `rall` reads every operand,
        `vex3` is a 3-operand VEX write of op0, `ctrl` carries no register
        value. Forms use representative immediates; the matcher
        canonicalizes every immediate kind first, since width never changes
        an operand's read/write role. Anything absent declines -- the table
        is an allowlist, so an unknown instruction can only block the
        proof, never weaken it.
        """
        t = getattr(self, '_fp32_access', None)
        if t is not None:
            return t
        t = ({}, {})
        if HAVE_ICED:
            M, O = Mnemonic, OpKind
            R, MM = O.REGISTER, O.MEMORY
            I8, I32 = O.IMMEDIATE8, O.IMMEDIATE32
            RR, RM, MR = (R, R), (R, MM), (MM, R)
            RI8, RI32, MI8, MI32 = (R, I8), (R, I32), (MM, I8), (MM, I32)
            V3 = ((R, R, R), (R, R, MM), (R, R, I8))
            tab = {
                M.MOV: ('w1', (RR, RM, MR, RI8, RI32, MI8, MI32)),
                M.MOVSX: ('w1', (RR, RM)),
                M.MOVZX: ('w1', (RR, RM)),
                M.LEA: ('w1', ((R, MM),)),
                M.MOVSS: ('w1', (RR, RM, MR)),
                M.MOVAPS: ('w1', (RR, RM, MR)),
                M.MOVAPD: ('w1', (RR, RM, MR)),
                M.MOVDQA: ('w1', (RR, RM, MR)),
                M.MOVDQU: ('w1', (RR, RM, MR)),
                M.MOVSD: ('w1', (RR, RM, MR)),
                M.MOVD: ('w1', (RR,)),
                M.MOVQ: ('w1', (RR, RM, MR)),
                M.VMOVSS: ('w1', ((R, MM),)),
                M.VMOVAPS: ('w1', (RR,)),
                M.VMOVAPD: ('w1', ((R, MM),)),
                M.VMOVD: ('w1', (RR,)),
                M.VMOVQ: ('w1', (RR,)),
                M.CVTDQ2PS: ('w1', (RR,)),
                M.VCVTDQ2PS: ('w1', (RR,)),
                M.CVTSI2SS: ('w1', (RR, RM)),
                M.ADD: ('rw1', (RR, RM, RI8, RI32, MI8, MI32)),
                M.SUB: ('rw1', (RR, RM, RI8, RI32, MI8, MI32)),
                M.AND: ('rw1', (RR, RM, MI8, MI32)),
                M.OR: ('rw1', (RR, RM, MI8, MI32)),
                M.XOR: ('rw1', (RR, RM, MI8, MI32)),
                M.SHL: ('rw1', ((R, I8), (R, R))),
                M.SHR: ('rw1', ((R, I8), (R, R))),
                M.SAR: ('rw1', ((R, I8), (R, R))),
                M.NOT: ('rw1', ((R,),)),
                M.NEG: ('rw1', ((R,),)),
                M.INC: ('rw1', ((R,),)),
                M.DEC: ('rw1', ((R,),)),
                M.IMUL: ('rw1', (RR,)),
                M.ADDSS: ('rw1', (RR, RM)),
                M.SUBSS: ('rw1', (RR, RM)),
                M.SUBSD: ('rw1', (RR, RM)),
                M.MULSS: ('rw1', (RR, RM)),
                M.DIVSS: ('rw1', (RR, RM)),
                M.SQRTSS: ('rw1', (RR, RM)),
                M.MAXSS: ('rw1', (RR, RM)),
                M.MINSS: ('rw1', (RR, RM)),
                M.ANDPS: ('rw1', (RR, RM)),
                M.ORPS: ('rw1', (RR, RM)),
                M.XORPS: ('rw1', (RR, RM)),
                M.PAND: ('rw1', (RR, RM)),
                M.POR: ('rw1', (RR, RM)),
                M.PXOR: ('rw1', (RR, RM)),
                M.PSUBD: ('rw1', (RR, RM)),
                M.PADDD: ('rw1', (RR, RM)),
                M.PSRLD: ('rw1', ((R, I8),)),
                M.CMP: ('rall', (RR, RM, MR, RI8, RI32, MI8, MI32)),
                M.TEST: ('rall', (RR, RM)),
                M.COMISS: ('rall', (RR, RM)),
                M.UCOMISS: ('rall', (RR, RM)),
                M.VCOMISS: ('rall', (RR, RM)),
                M.VADDSS: ('vex3', None),
                M.VSUBSS: ('vex3', None),
                M.VMULSS: ('vex3', None),
                M.VDIVSS: ('vex3', None),
                M.VFMADD213SS: ('vex3', None),
                M.VFMADD231SS: ('vex3', None),
                M.VFMSUB213SS: ('vex3', None),
                M.VFMSUB231SS: ('vex3', None),
                M.VPAND: ('vex3', None),
                M.VPOR: ('vex3', None),
                M.VPXOR: ('vex3', None),
                M.VPSUBD: ('vex3', None),
                M.VPADDD: ('vex3', None),
                M.VPSLLD: ('vex3', None),
                M.VPSRLD: ('vex3', None),
                M.VPSRAD: ('vex3', None),
                M.VANDPS: ('vex3', None),
                M.VORPS: ('vex3', None),
                M.VXORPS: ('vex3', None),
                M.NOP: ('ctrl', ((MM,), (R,), ())),
                M.JMP: ('ctrl', ((O.NEAR_BRANCH64,),)),
                M.CALL: ('ctrl', ((O.NEAR_BRANCH64,),)),
                M.RET: ('ctrl', ((),)),
            }
            for _j in ('JA', 'JAE', 'JB', 'JBE', 'JE', 'JNE', 'JG', 'JGE',
                       'JL', 'JLE', 'JP', 'JO', 'JNO', 'JS', 'JNS', 'JNP',
                       'JCXZ', 'JECXZ', 'JRCXZ'):
                if hasattr(M, _j):
                    tab[getattr(M, _j)] = ('ctrl', ((O.NEAR_BRANCH64,),))
            # SETcc writes its byte destination; only flags are read.
            for _s in ('SETE', 'SETNE', 'SETA', 'SETAE', 'SETB', 'SETBE',
                       'SETG', 'SETGE', 'SETL', 'SETLE', 'SETS', 'SETNS',
                       'SETO', 'SETNO', 'SETP', 'SETNP'):
                if hasattr(M, _s):
                    tab[getattr(M, _s)] = ('w1', ((R,),))
            names = {}
            for _k, _v in vars(O).items():
                try:
                    names[int(_v)] = _k
                except Exception:
                    pass
            t = (tab, V3, names)
        self._fp32_access = t
        return t

    @staticmethod
    def _fp32_canon(kind, names):
        try:
            n = names.get(int(kind), '')
        except Exception:
            return kind
        return 'IMM' if 'IMMEDIATE' in n else kind

    def _fp32_forms_match(self, forms, fk, names):
        ck = tuple(self._fp32_canon(k, names) for k in fk)
        for f in forms:
            if tuple(self._fp32_canon(k, names) for k in f) == ck:
                return True
        return False

    @staticmethod
    def _fp32_sdisp(ins):
        # memory_displacement arrives sign-extended to 64 bits here.
        try:
            d = int(ins.memory_displacement)
        except Exception:
            return None
        if d >= 0x8000000000000000:
            d -= 0x10000000000000000
        return d

    def _fp32_rsp_imm(self, ins):
        ck = getattr(ins, 'op1_kind', None)
        O = OpKind
        try:
            if ck == O.IMMEDIATE8:
                return int(ins.immediate8)
            if ck == O.IMMEDIATE32:
                return int(ins.immediate32)
            if ck in (O.IMMEDIATE8TO32, O.IMMEDIATE8TO64,
                      O.IMMEDIATE32TO64):
                return int(ins.immediate32)
        except Exception:
            return None
        return None

    def _is_fp32_unary_leaf(self, target):
        """True when an unregistered target proves the FP32-unary shape.

        The callee must read exactly XMM0 (one scalar float argument),
        never a GPR/stack argument, with no caller-visible effects (the
        `_fp32_inputs` proof); the caller side -- a scalar float consume
        of XMM0 on the next instruction -- is the call site's own check
        in `_call`. Results are memoized per lifter; the address is never
        hardcoded. Anything unprovable keeps today's honest spelling.
        """
        try:
            cache = self._fp32_unary_cache
        except AttributeError:
            cache = self._fp32_unary_cache = {}
        if target in cache:
            return cache[target]
        res = False
        try:
            inputs = self._fp32_inputs(target, 0)
            res = inputs is not None and 'XMM0' in inputs \
                and not (set(inputs) & set(self._FP32_GPR_ARGS)) \
                and not (set(inputs) & set(self._FP32_XMM_EXTRA)) \
                and 'STACKARG' not in inputs \
                and 'SHADOWARG' not in inputs
        except Exception:
            res = False
        cache[target] = res
        return res

    def _fp32_inputs(self, target, depth):
        """Input registers of an unregistered native function, or None.

        Depths 0 (the direct callee) and 1 (its child, for argument
        liveness at the call) run the full proof: CFG by recursive
        descent from the entry VA (never a linear sweep -- a pdata range
        can pack several thunks behind one extent), an operand-access
        allowlist per instruction, an RSP-frame bound on memory, and a
        MUST (must-be-written) fixpoint whose complement of each block's
        reads-before-local-writes is exactly the input set. Depth 2 and
        below require only the unregistered-native identity (no managed
        callbacks one level down); deeper CRT substrate (errno/
        invalid-parameter paths shuttle caller context below the C#
        abstraction) is invisible to the C# dataflow and byte-identical
        under either rendering -- a documented residual, covered
        empirically by reviewing every affected call site.
        """
        if not HAVE_ICED or not target or not self.bin.is_exec_va(target):
            return None
        if not self._unregistered(target):
            return None
        if depth >= 2:
            return frozenset()
        tab, V3, names = self._fp32_table()
        if not tab:
            return None
        M, O = Mnemonic, OpKind
        start, finish = self.il.function_extent(target)
        if start != target or finish is None \
                or not 0 < finish - start <= 0x1000:
            return None
        code = self.bin.read(start, finish - start)
        if not code:
            return None
        try:
            dec = Decoder(64, code, DecoderOptions.NONE)
            dec.ip = start
            raw = list(dec)
        except Exception:
            return None
        by_ip = {ins.ip: ins for ins in raw}
        blocks = {}
        work = [start]
        tailkids = []
        branches = set()
        _INT = getattr(M, 'INT', None)
        _UD2 = getattr(M, 'UD2', None)
        _HLT = getattr(M, 'HLT', None)
        while work:
            ip = work.pop()
            if ip in blocks:
                continue
            if ip < start or ip >= finish or ip not in by_ip:
                return None
            cur = []
            while True:
                ins = by_ip.get(ip)
                if ins is None:
                    return None
                cur.append(ins)
                m = ins.mnemonic
                fc = ins.flow_control
                if m == M.RET or (m == _INT and getattr(ins, 'len', 0) == 1) \
                        or m == _UD2 or m == _HLT:
                    succ = []
                    break
                if fc == FlowControl.INDIRECT_BRANCH:
                    return None
                if m == M.CALL:
                    if getattr(ins, 'op0_kind', None) != O.NEAR_BRANCH64:
                        return None
                    try:
                        ct = ins.near_branch_target
                    except Exception:
                        return None
                    nx = ins.next_ip
                    if not (start <= nx < finish and nx in by_ip):
                        return None
                    succ = [nx]
                    tailkids.append((cur[0].ip, ip, ct, True))
                    break
                if fc == FlowControl.UNCONDITIONAL_BRANCH:
                    try:
                        t = ins.near_branch_target
                    except Exception:
                        return None
                    if start <= t < finish:
                        if t not in by_ip:
                            return None
                        succ = [t]
                        branches.add(t)
                    else:
                        succ = []
                        tailkids.append((cur[0].ip, ip, t, False))
                    break
                if fc == FlowControl.CONDITIONAL_BRANCH:
                    try:
                        t = ins.near_branch_target
                    except Exception:
                        return None
                    nx = ins.next_ip
                    if not (start <= t < finish and start <= nx < finish):
                        return None
                    succ = [nx, t]
                    branches.add(t)
                    break
                nx = ins.next_ip
                if nx in blocks:
                    succ = [nx]
                    break
                if not (start <= nx < finish) or nx not in by_ip:
                    return None
                ip = nx
                continue
            blocks[cur[0].ip] = (cur, succ)
            for s2 in succ:
                if s2 not in blocks:
                    work.append(s2)
        if len(blocks) > 256 or sum(len(c) for c, _ in blocks.values()) > 2048:
            return None
        preds = {k: set() for k in blocks}
        for k, (cur, succ) in blocks.items():
            for s2 in succ:
                if s2 in preds:
                    preds[s2].add(k)
        for k in blocks:
            if k != start and not preds[k]:
                return None
        for _blk, _ip, _ct, _is_call in tailkids:
            if not self.bin.is_exec_va(_ct) \
                    or self.il.addr_candidates.get(_ct) \
                    or _ct in self.il.addr_to_method \
                    or _ct in self.bin.exports:
                return None
            if self._fp32_inputs(_ct, depth + 1) is None:
                return None
        tracked = frozenset(self._FP32_GPR_ARGS + ('XMM0',)
                              + self._FP32_XMM_EXTRA)
        ecur = blocks[start][0]
        entry_end = ecur[-1].next_ip
        for t in branches:
            if start < t < entry_end:
                return None
        frame = None
        alias = None
        try:
            for _e in ecur:
                if _e.mnemonic == M.MOV and _e.op_count == 2 \
                        and getattr(_e, 'op0_kind') == O.REGISTER \
                        and getattr(_e, 'op1_kind') == O.REGISTER \
                        and reg_name(_e.op1_register) == 'RSP':
                    _d = reg_name(_e.op0_register)
                    if _d in ('RAX', 'RCX', 'RDX', 'R8', 'R9', 'R10', 'R11'):
                        alias = _d
                _fc = _e.flow_control
                if _e.mnemonic in (M.RET, M.CALL) \
                        or _fc in (FlowControl.UNCONDITIONAL_BRANCH,
                                   FlowControl.CONDITIONAL_BRANCH,
                                   FlowControl.INDIRECT_BRANCH):
                    break
        except Exception:
            alias = None
        if alias is not None:
            _aw = 0
            for _k, (_cc, _ss) in blocks.items():
                for _i2 in _cc:
                    _kd = tab.get(_i2.mnemonic)
                    if _kd is None:
                        continue
                    _kk2 = _kd[0]
                    for _j in range(_i2.op_count):
                        if getattr(_i2, 'op%d_kind' % _j) != O.REGISTER:
                            continue
                        if reg_name(getattr(_i2, 'op%d_register' % _j)) != alias:
                            continue
                        if (_kk2 in ('w1', 'vex3') and _j == 0) \
                                or (_kk2 == 'rw1' and _j == 0):
                            _aw += 1
            if _aw != 1:
                alias = None
        gen = {}
        kill = {}
        sub_seen = False
        has_sub = False
        try:
            for _e in blocks[start][0]:
                if _e.mnemonic == M.SUB and _e.op_count == 2 \
                        and getattr(_e, 'op0_kind') == O.REGISTER \
                        and reg_name(_e.op0_register) == 'RSP':
                    if self._fp32_rsp_imm(_e) is not None:
                        has_sub = True
        except Exception:
            pass
        # Frameless leaves (no entry frame setup, e.g. tiny CRT
        # thunks using the caller home area as scratch) work over
        # the 0x28 shadow store. The shadow holds caller data, so a
        # sub-shadow read is an input (SHADOWARG) unless its home was
        # written in the entry block, which dominates every later
        # read (mid-entry branch targets already decline above).
        frameless = not has_sub
        if frameless:
            frame = 0x28
        entry_homes = set()
        for k, (cur, succ) in blocks.items():
            g, kk = set(), set()
            for ins in cur:
                m = ins.mnemonic
                entry = tab.get(m)
                if entry is None:
                    return None
                kind, forms = entry
                if forms is not None:
                    fk = tuple(getattr(ins, 'op%d_kind' % i)
                               for i in range(ins.op_count))
                    if not self._fp32_forms_match(forms, fk, names):
                        return None
                else:
                    fk = tuple(getattr(ins, 'op%d_kind' % i)
                               for i in range(ins.op_count))
                    if tuple(self._fp32_canon(x, names) for x in fk) not in tuple(
                            tuple(self._fp32_canon(x, names) for x in f) for f in V3):
                        return None
                if k == start and m == M.SUB and ins.op_count == 2 \
                        and getattr(ins, 'op0_kind') == O.REGISTER \
                        and reg_name(ins.op0_register) == 'RSP':
                    if self._fp32_rsp_imm(ins) is not None:
                        frame = self._fp32_rsp_imm(ins)
                        sub_seen = True
                zero_idiom = m in (M.XOR, M.SUB, M.XORPS, M.PXOR) \
                    and ins.op_count == 2 \
                    and getattr(ins, 'op0_kind') == O.REGISTER \
                    and getattr(ins, 'op1_kind') == O.REGISTER \
                    and ins.op0_register == ins.op1_register
                nops = ins.op_count
                for i in range(nops):
                    r = None
                    if getattr(ins, 'op%d_kind' % i) == O.REGISTER:
                        r = reg_name(getattr(ins, 'op%d_register' % i))
                    if r is None:
                        continue
                    if (kind in ('w1', 'vex3') and i == 0) \
                            or (zero_idiom and i == 0):
                        is_r, is_w = False, True
                    elif kind == 'rw1' and i == 0 and not zero_idiom:
                        is_r, is_w = True, True
                    else:
                        is_r, is_w = True, False
                    if is_r and r in tracked and r not in kk:
                        g.add(r)
                    if is_w and r in tracked:
                        kk.add(r)
                    if is_w and r in self._FP32_NONVOL:
                        return None
                    if is_w and r in self._FP32_XMM_HI:
                        return None
                    if is_w and r == 'RSP':
                        if not self._fp32_rsp_ok(m, k == start, succ == [],
                                                 ins, frame):
                            return None
                for i in range(nops):
                    if getattr(ins, 'op%d_kind' % i) != O.MEMORY:
                        continue
                    try:
                        base = reg_name(ins.memory_base)
                    except Exception:
                        base = '?'
                    try:
                        idx = reg_name(ins.memory_index)
                    except Exception:
                        idx = '?'
                    if base not in ('?', 'RIP', 'RSP', alias):
                        if base in tracked and base not in kk:
                            g.add(base)
                    if idx not in ('?', 'RSP'):
                        if idx in tracked and idx not in kk:
                            g.add(idx)
                    disp = self._fp32_sdisp(ins)
                    if disp is None:
                        return None
                    writes_mem = kind in ('w1', 'rw1') and i == 0
                    pre_sub = k == start and has_sub and not sub_seen
                    if writes_mem:
                        if pre_sub:
                            return None
                        if base == 'RSP' and idx in ('?', 'RSP'):
                            if frame is None or not 0 <= disp < frame:
                                return None
                            if k == start:
                                entry_homes.add((base, disp))
                        elif alias is not None and base == alias \
                                and idx in ('?', 'RSP'):
                            if frame is None or not -frame <= disp < 0:
                                return None
                            if k == start:
                                entry_homes.add((base, disp))
                        else:
                            return None
                    else:
                        if base == 'RSP' and idx in ('?', 'RSP'):
                            if pre_sub or frame is None:
                                g.add('STACKARG')
                            elif disp >= frame + 8:
                                g.add('STACKARG')
                            elif frameless and (base, disp) not in entry_homes:
                                g.add('SHADOWARG')
                        elif base == 'RSP':
                            return None
                        elif alias is not None and base == alias:
                            if idx not in ('?', 'RSP') or frame is None \
                                    or not -frame <= disp < 0:
                                return None
                            elif frameless and (base, disp) not in entry_homes:
                                g.add('SHADOWARG')
                # VPXOR same-reg form check needs the vex path above only
            gen[k] = g
            kill[k] = kk
        must_in = {k: (set() if k == start else None) for k in blocks}
        full = set(tracked) | {'STACKARG', 'SHADOWARG'}
        for k in blocks:
            if k != start:
                must_in[k] = set(full)
        for _ in range(500):
            changed = False
            for k, (cur, succ) in blocks.items():
                if k == start:
                    continue
                new = set(full)
                for p in preds[k]:
                    new &= (must_in[p] | kill[p])
                if new != must_in[k]:
                    must_in[k] = new
                    changed = True
            if not changed:
                break
        else:
            return None
        inputs = set()
        for k in blocks:
            inputs |= (gen[k] - must_in[k])
        for _blk, _ip, _ct, _is_call in tailkids:
            sub = self._fp32_inputs(_ct, depth + 1)
            if sub is None:
                return None
            if depth + 1 > 1:
                continue
            live = set(must_in[_blk])
            cur = blocks[_blk][0]
            for ins2 in cur:
                if ins2.ip == _ip:
                    break
                kind2 = tab[ins2.mnemonic][0]
                for i in range(ins2.op_count):
                    r = None
                    if getattr(ins2, 'op%d_kind' % i) == O.REGISTER:
                        r = reg_name(getattr(ins2, 'op%d_register' % i))
                    if r is None:
                        continue
                    if (kind2 in ('w1', 'vex3') and i == 0) \
                            or (kind2 == 'rw1' and i == 0):
                        live.add(r)
            inputs |= (set(sub) - live)
        return frozenset(inputs)

    def _fp32_rsp_ok(self, m, is_entry, is_tail, ins, frame):
        # The entry frame sub, or a bounded epilogue add in a block that
        # returns (dynamic stack shapes decline).
        if m == Mnemonic.SUB and is_entry and self._fp32_rsp_imm(ins) is not None:
            return True
        if m == Mnemonic.ADD and is_tail and frame is not None:
            v = self._fp32_rsp_imm(ins)
            return v is not None and 0 < v <= frame
        return False

    def _is_fence_body(self, target):
        """Only a locked, zero OR on the stack top followed by a plain RET."""
        from il2cpp.initguard import _is_barrier
        if not HAVE_ICED or not target or not self._unregistered(target) or not self.bin.is_exec_va(target):
            return False
        cache = self.__dict__.setdefault('_fence_cache', {})
        if target in cache:
            return cache[target]
        code = self.bin.read(target, 16) or self.bin.read(target, 9) or self.bin.read(target, 6)
        if not code:
            return False
        decoder = Decoder(64, code, ip=target)
        op, ret = decoder.decode(), decoder.decode()
        cache[target] = (_is_barrier(op) and ret.mnemonic == Mnemonic.RET and not ret.op_count and
                         ret.stack_pointer_increment == 8)
        return cache[target]

    def _fence_target(self, va):
        """Follow at most three direct thunks. Named entries keep their declared ABI."""
        core = direct_entry(self.bin, va, allowed=self._unregistered, max_hops=3)
        return core if core and self._is_fence_body(core) else None

    def _runtime_targets(self):
        """Sample each native body once, bounded by its own method and unwind range."""
        from il2cpp.dec import Decompiler
        from il2cpp.initguard import _entries, metadata_initializers

        dec = Decompiler(self)
        targets, initializers, seen = set(), set(), set()
        images = self.meta.images
        if images:
            image = next((im for im in images if im.name == 'Assembly-CSharp.dll'), images[0])
            for td in self.meta.typedefs[image.type_start:image.type_start + image.type_count]:
                for mi in self.meta.type_methods(td):
                    va = self.meta.methods[mi].addr
                    if not va or va in seen or not self.bin.is_exec_va(va):
                        continue
                    if len(seen) >= 6000:
                        return targets, initializers
                    seen.add(va)
                    start, end = self.il.function_extent(va)
                    if start != va:
                        continue
                    bound = min(end, self.il.next_method_start(va) or end)
                    code = self.bin.read(va, min(2048, bound - va))
                    if not code:
                        continue
                    try:
                        raw, over = dec._decode_window(va, code, bound)
                    except IncompleteLift:
                        continue
                    if over:
                        continue
                    entries = _entries(raw, dec._scan_jump_table_leaders())
                    initializers.update(t for t, _ in metadata_initializers(raw, self.il, entries))
                    targets.update(i.near_branch_target for i in raw if i.is_call_near or
                                   i.is_jmp_short_or_near and not va <= i.near_branch_target < bound)
        return targets, initializers

    def _native_entry(self, target):
        """Every address in this runtime forwarder must be unregistered."""
        core = direct_entry(self.bin, target, allowed=self._unregistered)
        if not core:
            return None
        self._thunk_cache[target] = core if core != target else None
        return core

    def _api_entry(self, name, *aliases):
        target = self.bin.unique_export(name)
        if not target or target in self.il.addr_to_method or self.il.addr_candidates.get(target):
            return None
        # Identical native functions can be folded into a single address.
        # Every name at the entry must have the same managed meaning and ABI.
        exports = {self.bin.exports[target], *getattr(self.bin, '_export_aliases', {}).get(target, ())}
        return target if exports <= {name, *aliases} else None

    def _init_runtime_ids(self):
        """Calls supply candidates; identify each from its ABI and native body."""
        self._thunk_cache = {}
        self.rt_value_box = self._api_entry('il2cpp_value_box')
        self.rt_unbox = self._api_entry('il2cpp_object_unbox', 'mono_object_unbox_internal')
        self._arg_null_api = self._api_entry('il2cpp_get_exception_argument_null')
        self._api_arities = {target: n for target, n in (
            (self.rt_value_box, 2), (self._arg_null_api, 1), (self.rt_unbox, 1),
            (self._api_entry('il2cpp_class_get_type', 'mono_class_get_type'), 1),
            (self._api_entry('il2cpp_object_get_class'), 1),
            (self._api_entry('il2cpp_type_get_object'), 1)) if target}
        self.rt_names = dict.fromkeys(self.il.class_init_twins, 'il2cpp_runtime_class_init')
        self.rt_iface, self.rt_array_addr = {}, {}
        self.rt_isinst, self.rt_interlocked, self.rt_class_result = set(), set(), set()
        self.rt_alloc = None
        self.rt_arrnew, self.rt_multidim, self.rt_wbarrier = set(), set(), set()
        self.rt_init_value = None
        self._allocator = object_new_core(self.bin)
        self._raise_core = raise_core(self)
        self._raise_targets, self.rt_exceptions = {}, {}
        self._specific = direct_entry(self.bin, self.bin.unique_export('il2cpp_array_new_specific'))
        self._full = direct_entry(self.bin, self.bin.unique_export('il2cpp_array_new_full'))
        if self._specific == self._full:
            self._specific = self._full = None
        store, mark = barrier_entries(self.il)
        self.rt_gc_mark = {mark} if mark else set()
        if store:
            self.rt_wbarrier = {store} | self.rt_gc_mark
            self.rt_names.update(dict.fromkeys(self.rt_wbarrier, 'il2cpp_codegen_write_barrier'))
        targets, initializers = self._runtime_targets()
        self.rt_init_meta = None
        self.rt_init_wrappers = set()
        cores = {self._native_entry(t) for t in initializers}
        if len(cores) == 1:
            core, = cores
            if core and core not in self.rt_names and core != self._allocator:
                self.rt_init_meta = min(initializers)
                self.rt_init_wrappers.add(core)
                name = 'il2cpp_codegen_initialize_runtime_metadata'
                self.rt_names[core] = name
                # Only the inner operation returns the slot's value.
                raw = self.bin.read(core, 19) or b''
                if (raw[:5] == bytes.fromhex('4883ec28e8') and
                        raw[9:] == bytes.fromhex('f0830c2400 4883c428 c3')):
                    inner = self._native_entry(relative32(core, raw, 9))
                    if inner and inner not in self.rt_names and inner != self._allocator:
                        self.rt_init_value = inner
                        self.rt_names[inner] = name
        self.rt_sqrt = None
        self._sqrt_helpers = set()
        self._runtime_checked = set()
        for target in sorted(targets):
            self._identify_runtime(target)
        if self._allocator and self.rt_names.get(self._allocator) == 'il2cpp_object_new':
            self.rt_alloc = min((t for t in targets if t != self._allocator and
                                 self.rt_names.get(t) == 'il2cpp_object_new'), default=self._allocator)
        sqrt = {self._thunk_cache.get(t) or t for t in self._sqrt_helpers}
        if len(sqrt) == 1:
            self.rt_sqrt, = sqrt

    def _is_sqrt_target(self, va):
        return va is not None and (va == getattr(self, 'rt_sqrt', None) or va in getattr(self, '_sqrt_helpers', ()))

    def _is_raise_call(self, target):
        if target not in self._raise_targets:
            hit = raises_exception(self, target)
            self._raise_targets[target] = hit
            if hit:
                self.rt_names[target] = 'il2cpp_codegen_raise_exception'
        return self._raise_targets[target]

    def _call_stops(self, target):
        if self._raise_core and self._is_raise_call(target):
            return True
        self._identify_runtime(target)
        name = self.rt_names.get(target)
        return name == 'il2cpp_codegen_rethrow_exception' or name in self._NAMED_RAISE_THROW

    def _identify_runtime(self, target):
        """Classify each native body once, including calls outside the initial sample."""
        if target in self._runtime_checked:
            return
        core = self._native_entry(target)
        if core and core not in self._runtime_checked and core not in self.rt_names:
            self._classify_core(core)
        self._runtime_checked.add(target)
        if not core or target == core:
            return
        self._runtime_checked.add(core)
        for table in (self.rt_names, self.rt_iface, self.rt_array_addr, self.rt_exceptions):
            if core in table:
                table[target] = table[core]
        for group in (self.rt_init_wrappers, self.rt_arrnew, self.rt_multidim, self.rt_wbarrier, self.rt_gc_mark,
                      self.rt_isinst, self.rt_interlocked, self.rt_class_result, self._sqrt_helpers):
            if core in group:
                group.add(target)

    def _classify_core(self, core):
        if core == self._allocator:
            self.rt_names[core] = 'il2cpp_object_new'
            return
        array = array_new_wrapper(self.bin, core, self._specific, self._full)
        if array:
            self.rt_names[core] = array
            (self.rt_arrnew if array == 'il2cpp_array_new_specific' else self.rt_multidim).add(core)
            return
        callee = self._noreturn_forwarder(core)
        if callee:
            name = named_raise(self, callee)
            if name:
                self.rt_names[core] = name
            elif rethrow_core(self, callee):
                self.rt_names[core] = 'il2cpp_codegen_rethrow_exception'
            return
        if self._raise_core and invalid_cast_raise(self, core):
            self.rt_names[core] = 'raise_InvalidCastException'
            return
        exception = exception_factory(self, core)
        if exception:
            self.rt_exceptions[core] = exception
            return
        arity = self._iface_dispatch_arity(core)
        if arity is not None:
            self.rt_iface[core] = arity
        elif self._is_scalar_sqrt_helper(core):
            self._sqrt_helpers.add(core)
        elif self._is_isinst_helper(core) and isinst_targets(self, core):
            self.rt_isinst.add(core)
        elif self._is_interlocked_helper(core):
            barrier = relative32(core, self.bin.read(core, 26), 26)
            if self._native_entry(barrier) in self.rt_gc_mark:
                self.rt_interlocked.add(core)
        elif self._is_class_init_helper(core):
            self.rt_class_result.add(core)
            self.rt_names[core] = 'il2cpp_runtime_class_init'
        elif self._is_iface_resolve_helper(core):
            self.rt_names[core] = 'il2cpp_interface_get_method'
        else:
            stride = self._is_array_addr_helper(core)
            if stride:
                self.rt_names[core] = 'il2cpp_array_addr'
                self.rt_array_addr[core] = stride

    # ------------------------------------------------------------------
    def lift(self, m: MethodDef, td: TypeDef) -> List[str]:
        from il2cpp.dec import Decompiler
        decoder = Decompiler(self)
        insns, self.skip_ips = decoder._decode(m)
        self.cur_va = va = m.addr
        end = insns[-1].next_ip
        fmt = None
        if self.asm_comments:
            fmt = Formatter(FormatterSyntax.NASM)
            fmt.digit_separator = ''

        self.dry = False   # a mid-lift_method exception can leave this set
        self._memory_rhs_loop_guard = False  # flat lift preserves native labels
        self._entry_ref_zeros = {}
        self._entry_reference_loads = {}
        self._this_reloads = {}
        self._ref_field_copies = {}
        self._saved_fp_consumers = {}
        self._saved_references = {}
        self._snapshot_srets = set()
        self._signed_module_slots = set()
        self._converted_modules = {}
        self._hierarchy_bindings = {}
        self._component_lookups = {}
        self._parent_lookup_sites = {}
        self._parent_lookup_windows = {}
        self._material_sites = {}
        self._material_captures = {}
        self._material_reads = {}
        self._reparent_sites = {}
        self._array_allocation_loop_guard = False
        self._single_array_allocs, self._single_array_counts = set(), {}
        self._cur_ip = self.var_n = 0
        self.out: List[Tuple[int, str, Optional[str]]] = []  # (ip, code, asm)
        self.targets = set()

        for ins in insns:
            if (ins.flow_control in (FlowControl.CONDITIONAL_BRANCH, FlowControl.UNCONDITIONAL_BRANCH)
                    and ins.op0_kind == OpKind.NEAR_BRANCH64 and va <= ins.near_branch_target < end):
                self.targets.add(ins.near_branch_target)
        self.targets -= self.skip_ips

        self._seed_registers(m, td)
        self.regs = self._new_regs(self.regs)
        for i, ins in enumerate(insns):
            if ins.ip in self.skip_ips:
                continue
            if ins.ip in self.targets and self.out:
                self.emit(ins.ip, '', None)  # label marker
            self._insn(ins, insns, i, fmt, end)
        return self._render()

    # ------------------------------------------------------------------
    def _seed_registers(self, m, td):
        # Entry values have no defining statement. Stamping a long parameter
        # here would bind it to the preceding method's output block.
        self.regs = {}
        self._u = self.rsp_delta = 0
        self._dynamic_rsp = False
        self._buffer_lea = None
        self.vt_recv_slot = self.vt_recv = None
        self.stack_map, self.slot_types, self.addr_of = {}, {}, {}
        self.cur_va = m.addr
        self.flags = None
        params = source_params(self.meta, m)
        self._param_names = {safe_ident(p.name) for p in params}
        for reg in GPRS + ['XMM%d' % i for i in range(16)]:
            if reg != 'RSP':
                self.regs[reg] = self._unknown_register()
        self._setup_entry(m, td, params)

    def _setup_entry(self, m: MethodDef, td: TypeDef, params=None):
        # Constructor call rendering needs the caller identity: `this` plus a
        # same-type target is `: this(...)`; an ancestor target is `: base(...)`.
        self._current_method = m
        self._initializer_targets = [] if m.name == '.ctor' else None
        self._cleared_ctor = None
        self._methodref_stores = {}
        self._hidden_arguments = {}
        self._out_slots = {}
        self._init_effects = {}
        self._bool_conversion = None
        self._word_swap_ip = None
        self._current_td = td
        self._module_reads = {}
        self._terminal_actions = {}
        self._scale_operands = {}
        self._length_bounds = {}
        self._length_differences = {}
        self._cas_retry_sites = {}
        self._cas_retry_values = {}
        self._arg_nulls = {}
        self._decision_calls = set()
        self._decision_results = {}
        self._sample_call_sites = {}
        self._sample_call_values = {}
        self._module_conversion = self._converted_setter = None
        self._stored_getter_lane = None
        self._hierarchy_values = {}
        self._material_values = {}
        self._captured_arrays = {}
        self._cursor_accesses = {}
        self._byte_offsets = {}
        self._element_samples = {}
        self._element_tail_returns = {}
        self._bound_constructor_types = {}
        self._scratch_getter_lanes = None
        self._last_sret = None
        self.__dict__.pop('_copied_frame', None)
        self._masked_scalar = None
        # reset per method/pass: t-names repeat across methods and v-names
        # differ between the two analysis passes, so leftovers mis-type
        self._var_types = {}
        # this method executed `mov rbp,rsp`: a per-method FACT, so unlike
        # the register value it survives the pass-2 phi merge's Expr('?').
        self._rbp_frame = False
        self._rbp_delta = None
        if not hasattr(self, 'stack_map'):
            self.stack_map = {}
        if not hasattr(self, 'slot_types'):
            self.slot_types = {}
        if not hasattr(self, 'rsp_delta'):
            self.rsp_delta = 0
        # per-method (per-pass) type evidence: token -> Il2CppType tuple,
        # gathered at calls/stores/returns and consumed live by _field_expr
        self._type_hints = {}
        # Only the verified success edge may narrow its exact input object.
        self._cast_narrow = {}
        # tokens whose _bind-time type was withheld specifically because it
        # was an unresolved generic parameter (fix 21f) -- a later type hint
        # for one of these means the token's DECLARATION text was rescued
        # from a bare `T`, so the RHS call/index that produced it lost its
        # own `<T>` too and is worth re-annotating (_rename_locals).
        self._gp_blocked = set()
        # slots proved constructed by an emitted `.ctor()` call below
        # (calls.py) -- a whole-struct reload of one is the home
        # itself, never a stale scalar or first-field slice
        # (aggregates.py; 18054/34279). Reset per method/pass like
        # _type_hints: slot names repeat across methods.
        self._ctor_slots = set()
        # hidden-sret buffer homes reuse one temp per address: both
        # `lea rcx,[rsp+30h]` + call sites fill the SAME native buffer,
        # so the second result is a reassignment, not a fresh temp
        # (32174 `primitiveValue1 = ...(1)`). Reassignment is exactly
        # faithful -- the callee overwrites the buffer. Reset per
        # method/pass with the rest: addresses repeat across methods.
        self._sret_home_buf = {}
        self.stack_values = {}
        self._ref_params = set()
        args = source_params(self.meta, m) if params is None else params
        # fix 57: ONE shared Win64 positional counter, the same walk
        # _positional_args (fix 42b) and _hint_arg_types (fix 53) do on
        # the caller side -- argument N takes register slot N, as RCX/
        # RDX/R8/R9 when integral and XMM0-3 when float, never a
        # per-class ordinal. `this` is argument 0 of an instance method,
        # so `double DateTime.AddDays(double)` reads its parameter from
        # XMM1 (disasm-proven at 0x181c94c40 and three more, see
        # work/probe_b50_entryfloat.py). Two independent counters seated
        # it in XMM0 and left every read of the real register rendering
        # as an undefined temp.
        # fix 59b (todo lead 5b): a valuetype return that does not fit a
        # register takes a hidden buffer in the FIRST slot, so `this` is
        # RDX and every parameter moves one register right. This is the
        # CALLEE side of the shift `_hint_arg_types` has always modelled
        # on the caller side; batch 50 deliberately left it alone for
        # want of an exact size, which `returns_sret` now is. 11,046
        # methods return sret, 7,633 of them with parameters
        # (work/probe_b51_sretsize.py).
        rt0 = self.il.types[m.return_type] \
            if 0 <= m.return_type < len(self.il.types) else None
        self._return_reg = self._return_value_register(rt0)
        base = 1 if self.il.returns_sret(rt0) else 0
        if base:
            # the hidden return buffer itself arrives in RCX: seed it as
            # the address of the method's own result local, so stores
            # through it fold onto `__ret.field` (the &s_N valuetype path
            # in _field_expr) and the `mov rax,rcx` echo returns it.
            # Unseeded, every such method read an undefined register
            # (`((byte*)obj2 + 0x0)[0] = obj1; return obj2;`).
            self.slot_types['__ret'] = rt0
            self.regs[ARG_REGS[0]] = Expr('&__ret', rt0, 'ptr')
        if not m.is_static:
            self.regs[ARG_REGS[base]] = Expr(
                'this', (td.index, 0x12 << 16), 'obj')
            base += 1
        for pi, p in enumerate(args):
            pt = self.il.types[p.type] if 0 <= p.type < len(self.il.types) else None
            bits = pt[1] if pt else 0
            te = (bits >> 16) & 0xFF
            # byref is pointer-class even when the pointee is float: the
            # machine passes an address in a GPR (mirrors _hint_arg_types)
            is_float = te in (0x0c, 0x0d) and not ((bits >> 29) & 1)
            slot = base + pi
            pname = safe_ident(p.name)
            if bits & (1 << 29):
                self._ref_params.add(pname)
                value = Expr('&' + pname, pt, 'byref')
            else:
                value = Expr(pname, pt, self._ty_kind(pt))
                # Win64 passes the address of the caller's private copy.
                # A spill preserves that address even if the callee changes a field.
                if te in (0x11, 0x15, 0x16) and hasattr(self.il, '_sf_field_size'):
                    size = self.il._sf_field_size(pt, 0)
                    if size and size not in (1, 2, 4, 8):
                        value._byval_addr = True
            if slot > 3:
                # The fifth parameter follows the return address and shadow space.
                off = 0x28 + 8 * (slot - 4)
                self.stack_map.setdefault(off, pname)
                if pt is not None:
                    self.slot_types.setdefault(pname, pt)
                    self._type_hints.setdefault(pname, pt)
                self.stack_values.setdefault(pname, value)
            else:
                self.regs[(ARG_XMM if is_float else ARG_REGS)[slot]] = value

    # fix 60: `flags` records WHICH instruction wrote it. The six
    # flag-specific jumps have no comparison operator to splice, but
    # their meaning follows from the setter (arithmetic parks its
    # result in the lhs slot; `test a,a` puts the tested value there;
    # an SSE compare's parity flag means an unordered/NaN operand).
    # A property keeps this impossible to desync: every existing
    # `self.flags = ...` site stamps the mnemonic `_insn` is running.
    @property
    def flags(self):
        return self._flags

    @flags.setter
    def flags(self, v):
        self._flags = v
        self._flags_mn = getattr(self, '_cur_mn', None) if v else None
        self._flags_width = self._flags_inputs = None

    def reg(self, name) -> Optional[Expr]:
        base = GPR_ALIAS.get(name, name)
        return self.regs.get(base)

    def set_reg(self, name, expr):
        base = GPR_ALIAS.get(name, name)
        if base in ('RSP',):
            return
        if base == 'RBP' and expr is not None:
            # A real write to RBP ends the frame-pointer fact. `mov rbp,rsp`
            # stores None (RSP is never tracked) and re-arms it on the next
            # line, so this only fires once RBP holds an actual value.
            self._rbp_frame = False
            self._rbp_delta = None
        self.regs[base] = expr

    # ------------------------------------------------------------------
    def _new_regs(self, init=None) -> _RegState:
        return _RegState(self, init)

    def _stamp(self, e):
        """Record where a register value was defined, so a later use-bind
        inserts `var tN = ...;` right after the defining instruction instead
        of at the (later) point the second use happened. First stamp wins:
        a copy re-stamping the same expression would move the declaration
        past uses that already rendered."""
        if e._defpos is not None:
            return
        t = e.text
        if not t or len(t) < _USE_BIND_MIN:
            return
        o = self.out
        if o is None:
            return
        blk = getattr(o, 'block', None)
        if blk is not None:
            e._defpos = (blk, len(blk.stmts))
        else:
            e._defpos = (None, len(o))

    def _note_use(self, e):
        """Count one rendering of a register value. Registers hold text that
        re-renders at each use, so the second rendering of an expensive
        expression binds it to a temp: the value prints once at its
        definition and every use -- including the statement being composed
        right now -- reads the temp. Counting is per expression object, not
        per text: two calls with identical text are two values, and each
        binds on its own uses."""
        if self.dry or self._copying or e is None or e._no_bind \
                or e.kind == 'sfblob' \
                or (e.kind == 'klass' and e.text.startswith('typeof(')):
            return
        t = e.text
        if len(t) < _USE_BIND_MIN or t[0] == '&':
            return
        if e.kind not in _BINDABLE_KINDS:
            return
        # calls/typeof/arithmetic bind from 16 chars; a bare member chain
        # (this.doorCollider) re-renders cheaply, so only long ones pay
        if '(' not in t and ('.' not in t or len(t) < 24):
            return
        if e._use_ip == self._cur_ip:
            return   # same instruction already counted (test r,r / add r,r)
        e._use_ip = self._cur_ip
        u = e._uses
        e._uses = 1 if u is None else u + 1
        # batch 38: remember where this rendering lands so _bind can
        # rewrite CROSS-block uses (the def-block window alone leaves
        # a use in a later block as the full text -- backlog #4's
        # duplicate impure render). A cond/ret/switch render records
        # len(stmts), which no later stmt occupies (those renders are
        # terminal in their block), so it cannot collide with a twin
        # text from another expression object.
        blk = getattr(self.out, 'block', None)
        st = e._sites
        if st is None:
            st = e._sites = []
        st.append((blk, len(blk.stmts) if blk is not None else len(self.out)))
        if e._uses == 2:
            self._bind(e)

    def _stmt_sink(self, blk):
        return blk.stmts if blk is not None else self.out

    def _last_stmt_text(self):
        st = self._stmt_sink(getattr(self.out, 'block', None))
        if not st:
            return None
        s = st[-1]
        return s if type(s) is str else (s[1] if type(s) is tuple else None)

    def _bind(self, e):
        """Materialize `e` to a temp declared at its definition (or, when no
        definition site was recorded, immediately before the first rendered
        use), then rename the expression so every later rendering -- and
        every register still holding it -- reads the temp. Earlier renderings
        in the declaration's block are found by content, not position:
        positional anchors go stale the moment a declaration shifts lines.
        Renderings in blocks that precede the declaration are left as the
        full text: rewriting them would use the temp before it exists. A
        materialization line whose whole RHS is the old text (`var k =
        old;`, e.g. a kill-on-write temp) freezes the value at its own point
        and keeps it."""
        old = e.text
        v = self.new_var()
        # an address-of expression carries its pointee's type; the temp it
        # binds to holds the ADDRESS, so the type must not rename it.
        # byte* payload cursors are the proved exception: arithmetic on
        # byte* is always byte-exact, so the declaration is honest.
        if isinstance(e.ty, tuple) and (e.kind != 'ptr' or self._is_byte_cursor(e)) \
                and not old.startswith('&'):
            if _is_unresolved_gp(e.ty):
                self._gp_blocked.add(v)
            else:
                vt = getattr(self, '_var_types', None)
                if vt is None:
                    vt = self._var_types = {}
                vt.setdefault(v, e.ty)
        line = 'var %s = %s;' % (v, strip_outer(old))
        dp = e._defpos
        if dp is not None:
            dblk, didx = dp
            sink = self._stmt_sink(dblk)
            # several expressions can share one definition slot (defined
            # between the same two statements): skip past declarations
            # already parked there, but stop before one that reads us --
            # either through our old text or through the temp we just chose
            while didx < len(sink):
                s = sink[didx]
                c = s if type(s) is str else (s[1] if type(s) is tuple else None)
                if c is None or not c.startswith('var '):
                    break
                if old in c or _mentions(c, v):
                    break
                didx += 1
            if dblk is not None:
                dblk.stmts.insert(didx, line)
            else:
                self.out.insert(didx, (self._cur_ip, line, None))
        else:
            # no definition site: declare right before the first statement
            # that renders the text
            dblk = getattr(self.out, 'block', None)
            st = self._stmt_sink(dblk)
            didx = len(st)
            for i in range(len(st)):
                s = st[i]
                c = s if type(s) is str else (s[1] if type(s) is tuple else '')
                if old in c and not (c.startswith('var ')
                                     and c.rstrip().endswith('= %s;' % old)):
                    didx = i
                    break
            if dblk is not None:
                dblk.stmts.insert(didx, line)
            else:
                self.out.insert(didx, (self._cur_ip, line, None))
        st = self._stmt_sink(dblk)
        # the rewrite window is bounded: uses that render far below the
        # declaration are rare, and skipping them only leaves the full text
        # in place (which re-renders correctly) -- while scanning an unbounded
        # tail costs quadratically on the wide blocks of flat-lifted methods
        # fix 58b: a statement that is EXACTLY `old;` is a standalone
        # side-effecting emission -- a distinct instruction's own call,
        # not a re-render of this value. Rewriting it yields `objN;`
        # (not a C# expression statement) and collapses several separate
        # allocations into one identity. The cross-block pass below
        # already reasons per-object for exactly this reason; this window
        # was still per-text. Ground truth: SaveManager 0x1805AA260, five
        # `new List<int>();` at five IPs (work/probe_b58b_bindbare.py).
        bare = '%s;' % old
        # fix 58c: indices of THIS expression object's own render sites in
        # the declaration's block, shifted past the declaration just
        # inserted at didx. A bare `old;` at one of these is this value's
        # own emission -- subsumed by `var v = old;` -- so it is dropped;
        # a bare `old;` anywhere else belongs to a different instruction
        # and is left untouched (fix 58b).
        own = set()
        for _sb, _si in (e._sites or ()):
            if _sb is dblk:
                own.add(_si + 1 if _si >= didx else _si)
        for i in range(didx, min(len(st), didx + 64)):
            s = st[i]
            if type(s) is str:
                if s == line or old not in s:
                    continue
                if s.strip() == bare:
                    if i in own:
                        st[i] = ''
                    continue
                if s.startswith('var ') and s.rstrip().endswith('= %s;' % old):
                    continue
                st[i] = _bind_replace(s, old, v)
            elif type(s) is tuple:
                c = s[1]
                if old not in c or c == line:
                    continue
                if c.strip() == bare:
                    if i in own:
                        st[i] = (s[0], '', s[2])
                    continue
                if c.startswith('var ') and c.rstrip().endswith('= %s;' % old):
                    continue
                st[i] = (s[0], _bind_replace(c, old, v), s[2])
        # a use #1 may have rendered into the block's condition / return /
        # switch index rather than a statement: those are plain strings on
        # the block, rewritten the same way
        if dblk is not None:
            if dblk.cond and old in dblk.cond:
                dblk.cond = _bind_replace(dblk.cond, old, v)
            if dblk.ret and old in dblk.ret:
                dblk.ret = _bind_replace(dblk.ret, old, v)
            if dblk.switch_idx and old in dblk.switch_idx:
                dblk.switch_idx = _bind_replace(dblk.switch_idx, old, v)
        # cross-block render sites (batch 38): the window above covers
        # only the declaration's own block, so a use that rendered in a
        # LATER block kept the full text -- the duplicate impure render
        # (`obj10 = Allocate(...)` decl plus the same call inline one
        # block down). Rewrite the recorded sites of THIS expression
        # object -- per object, not per text, so a real second identical
        # call is never touched -- and only in blocks reachable from
        # the declaration's (a path around the declaration must keep
        # the full text: the temp would not exist there). A site whose
        # index no longer holds our text (shifted by another bind's
        # inserted declaration) is skipped -- the full text re-renders
        # correctly, which is the pre-batch-38 behavior.
        sites = e._sites
        blocks = getattr(self, '_blocks', None)
        reach = None
        if (sites and blocks is not None and dblk is not None and
                any(blk is not None and blk is not dblk for blk, _ in sites)):
            reach = set()
            stk = list(dblk.succs or ())
            while stk:
                x = stk.pop()
                if x in reach or not (0 <= x < len(blocks)):
                    continue
                reach.add(x)
                stk.extend(blocks[x].succs or ())
        for sblk, sidx in sites or ():
            if sblk is None:
                continue
            si = sidx
            if sblk is dblk:
                # window covered [didx, didx+64); before didx renders
                # before the declaration; past the window, shift +1
                if sidx < didx or didx <= sidx < didx + 64:
                    continue
                si = sidx + 1
            elif reach is None or sblk.bid not in reach:
                continue
            stt = sblk.stmts
            if 0 <= si < len(stt):
                s = stt[si]
                c = s if type(s) is str else (s[1] if type(s) is tuple else None)
                # fix 58c: this list is per-OBJECT, so a bare `old;` here
                # is this value's own emission -- the declaration already
                # performs it, and rewriting it would render `objN;`
                if c is not None and c.strip() == bare:
                    stt[si] = '' if type(s) is str else (s[0], '', s[2])
                    continue
                if c and old in c and not (c.startswith('var ')
                                           and c.rstrip().endswith('= %s;' % old)):
                    if type(s) is str:
                        stt[si] = _bind_replace(c, old, v)
                    else:
                        stt[si] = (s[0], _bind_replace(c, old, v), s[2])
            if sblk.cond and old in sblk.cond:
                sblk.cond = _bind_replace(sblk.cond, old, v)
            if sblk.ret and old in sblk.ret:
                sblk.ret = _bind_replace(sblk.ret, old, v)
            if sblk.switch_idx and old in sblk.switch_idx:
                sblk.switch_idx = _bind_replace(sblk.switch_idx, old, v)
        e._sites = None
        # Packed phi provenance is keyed by rendered token.  Binding renames
        # that token, so keep the same proof reachable under the temp name;
        # otherwise a later high-lane read silently loses every predecessor.
        aps = getattr(self, '_aggregate_phi_sources', None)
        if aps is not None and old in aps:
            aps.setdefault(v, aps[old])
        apt = getattr(self, '_aggregate_phi_types', None)
        if apt is not None and old in apt:
            apt.setdefault(v, apt[old])
        e.text = v
        e._prec = None   # the temp name is an atom

    # ------------------------------------------------------------------
    def emit(self, ip, code, asm):
        if getattr(self, 'dry', False):
            return
        self.out.append((ip, code, asm))

    def new_var(self):
        reserved = getattr(self, '_param_names', ())
        while f't{self.var_n}' in reserved:
            self.var_n += 1
        name = f't{self.var_n}'
        self.var_n += 1
        return name

    def _unknown_register(self):
        value = Expr(next_value_name(self), None, '?')
        value._unk = True
        return value

    def _fresh_unknowns(self):
        for r in VOLATILE:
            if r not in self.regs:
                self.regs[r] = self._unknown_register()

    def _fp_operand(self, e):
        return e if e is not None else self._unknown_register()

    def _mk(self, text, ty=None, kind='?', cap=240):
        """Build an Expr, materializing oversized expressions into a temp var
        to prevent exponential text growth from self-referential folds."""
        value = Expr(text, ty, kind)
        if len(text) > cap:
            return Expr(self._materialize(value, limit=cap), ty, kind)
        return value

    def _rbp_is_frame(self) -> bool:
        """Only a tracked frame survives a merge. An unknown RBP is not RSP."""
        return getattr(self, '_rbp_frame', False)

    def slot_var(self, off):
        # Normalize HERE, at the single choke point, because callers hand us
        # three sign conventions: the RSP-copy path passes an already
        # sign-extended `_stack_address`, while the RSP/RBP direct paths and
        # the LEA path pass iced-x86's raw 0xffffffffffffffd0 for [rbp-0x30].
        # One method then held two coordinate systems for one native home, so
        # a [copy+N] write and an [rsp+M] read of the same slot became two C#
        # locals, and the name came out as `s_ffffffffffffffd0`. `sdisp` is
        # idempotent on an already-negative value, so every caller's existing
        # name is unchanged; only the raw paths move -- onto the key space
        # `_stack_address` and the entry-parameter classifier already use.
        off = sdisp(off)
        key = off + self.rsp_delta
        if key not in self.stack_map:
            fmt = 's_0%x' if off in getattr(self, '_signed_module_slots', ()) else 's_%x'
            name = fmt % abs(off)
            while name in self.stack_map.values() or name in getattr(self, '_param_names', ()):
                name = 's_0' + name[2:]
            self.stack_map[key] = name
        return self.stack_map[key]

    @staticmethod
    def _copy_expr(e):
        if e is None:
            return None
        c = Expr(e.text, e.ty, e.kind, e.recv)
        if getattr(e, '_alloc', None):
            c._defpos = e._defpos
        for name in ('_prec', '_unk', '_usg_idx', '_mi', '_td', '_usage_slot', '_field',
                     '_no_bind', '_alloc', '_slice', '_stack_offset', '_bytes', '_parts',
                     '_newarr', '_arr_klass', '_dry_proof', '_ifm', '_vslot', '_low_bool', '_zero_width', '_array_addr', '_matrix',
                     '_index_terms', '_array_delta', '_byval_addr', '_ref_select'):
            val = getattr(e, name, None)
            if val is not None and not (name == '_unk' and not val):
                setattr(c, name, val)
        return c
