from il2cpp.prelude import *  # noqa: F401,F403

from bisect import bisect_right
from il2cpp.runtime.helpers import relative32
from il2cpp.x64 import direct_entry


def _throws_wrapper(il, target, info, descriptor):
    """Win64 ThrowInfo -> CatchableTypeArray -> the same wrapper TypeDescriptor."""
    b = il.bin
    if b.va2off(info, 16) is None:
        return False
    array = b.image_base + b.dword(info + 12)
    if b.va2off(array, 8) is None or b.dword(array) != 1:
        return False
    entry = b.image_base + b.dword(array + 4)
    if b.va2off(entry, 8) is None:
        return False
    actual = b.image_base + b.dword(entry + 4)
    if descriptor is None:
        if b.cstr(actual + 16, 32) != '.?AUIl2CppExceptionWrapper@@':
            return False
    elif actual != descriptor:
        return False
    # _CxxThrowException passes the MSVC magic and C++ exception code to RaiseException.
    start, end = il.function_extent(target)
    if start != target or not b.is_exec_va(start) or not 0 < end - start <= 512:
        return False
    raw = b.read(start, end - start) or b''
    if len(raw) != end - start:
        return False
    magic = code = False
    targets = set()
    for i in Decoder(64, raw, ip=start):
        if i.is_invalid or i.has_segment_prefix:
            return False
        targets.discard(i.ip)
        if code:
            # The Windows exception code must still be in ECX at the call.
            if i.mnemonic == Mnemonic.CALL:
                return i.memory_base == IReg.RIP and not i.memory_index
            if (i.mnemonic not in (Mnemonic.MOV, Mnemonic.LEA) or
                    i.op0_register in (IReg.RCX, IReg.ECX, IReg.CX, IReg.CL, IReg.CH)):
                return False
            continue
        if i.flow_control == FlowControl.CONDITIONAL_BRANCH:
            if not magic or not i.next_ip <= i.near_branch_target < end:
                return False
            targets.add(i.near_branch_target)
        elif i.flow_control != FlowControl.NEXT and not (magic and i.mnemonic == Mnemonic.CALL):
            return False
        if i.mnemonic == Mnemonic.MOV and i.op1_kind == OpKind.IMMEDIATE32:
            if i.op0_register == IReg.EDI and i.immediate32 == 0x19930520:
                magic = True
            elif i.op0_register == IReg.ECX and i.immediate32 == 0xe06d7363:
                if not magic or targets:
                    return False
                code = True
    return False


def _wrapper_handler(lift, handler, continuations=1):
    b = lift.bin
    descriptor, start = handler['type_descriptor'], handler['address']
    if (not HAVE_ICED or handler['adjectives'] != 8 or len(handler['continuations']) != continuations or
            not descriptor or b.va2off(descriptor, 45) is None or
            b.cstr(descriptor + 16, 32) != '.?AUIl2CppExceptionWrapper@@' or not b.is_exec_va(start)):
        return None
    lo, hi = lift.il.function_extent(start)
    if lo != start or not 0 < hi - lo <= 192:
        return None
    raw = b.read(start, hi - lo)
    return raw if raw and len(raw) == hi - lo else None


def stored_exception(lift, handler, slot, rethrow):
    """Prove the funclet saves wrapper.ex and rethrows that exception via the same C++ type."""
    raw = _wrapper_handler(lift, handler)
    caught = handler['catch_object']
    if not raw or not 0x20 <= caught <= 0x78 or not 0x20 <= slot <= 0x78 or abs(caught - slot) < 8:
        return False
    save = (bytes.fromhex('4889542410 55 4883ec20 488bea 488b45') + bytes([caught]) +
            bytes.fromhex('488b08 48894d') + bytes([slot]) + bytes.fromhex('48b80000000000000000 4883c420 5d c3'))
    if raw not in (save, save + b'\xcc'):
        return False
    return rethrow_core(lift, lift._noreturn_forwarder(rethrow), handler['type_descriptor'])


def rethrow_core(lift, core, descriptor=None):
    """Require the complete unregistered exception-wrapper throw path."""
    if not core or lift._native_entry(core) != core:
        return False
    # Construct a new wrapper in the caller's shadow space and throw it
    # with the descriptor that matched the incoming exception.
    code = lift.bin.read(core, 35) or b''
    if (code[:13] != bytes.fromhex('4883ec28 488bd1 488d4c2438 e8') or
            code[17:20] != bytes.fromhex('488d15') or code[24:30] != bytes.fromhex('488d4c2438 e8') or
            code[34:] != b'\xcc'):
        return False
    ctor = relative32(core, code, 17)
    return (lift.bin.is_exec_va(ctor) and lift.bin.read(ctor, 7) == bytes.fromhex('488911 488bc1 c3') and
            _throws_wrapper(lift.il, relative32(core, code, 34), relative32(core, code, 24),
                            descriptor))


def catch_filter(lift, handler):
    """The sole catch type, for callers requiring a single continuation."""
    if len(handler['continuations']) == 1:
        filters = catch_filters(lift, handler)
        if filters:
            return filters[0]
    return None


def catch_filters(lift, handler, *, stack_slot=None):
    """Prove the ordered managed type tests and their EH4 continuation indices."""
    il, b = lift.il, lift.bin
    descriptor, start = handler['type_descriptor'], handler['address']
    pads = handler['continuations']
    if len(pads) not in (1, 2) or len(set(pads)) != len(pads):
        return None
    raw = _wrapper_handler(lift, handler, len(pads))
    if not raw or not getattr(lift, 'rt_init_value', None) or not raw.startswith(bytes.fromhex('4889542410 53 55 57 4883ec')):
        return None
    seq = list(Decoder(64, raw, ip=start))
    if seq and seq[-1].mnemonic == Mnemonic.INT3:
        seq.pop()
    # Seven setup instructions, eleven per filter, one common rethrow and epilogue.
    fail = 7 + 11 * len(pads)
    end = fail + 6
    if stack_slot is not None:
        # A rethrowing catch pushes the filtered wrapper.ex onto a fixed
        # exception stack. The caller separately proves the matching pop.
        if (len(pads) != 1 or len(seq) != end + 9 or handler['catch_object'] is None or
                handler['catch_object'] < stack_slot + 12 and stack_slot < handler['catch_object'] + 8):
            return None
        read, address, push, nop = seq[16:20]
        target = lift._native_entry(push.near_branch_target) if push.is_call_near else None
        if (read.mnemonic != Mnemonic.MOV or read.op0_register != IReg.RDX or
                read.memory_base != seq[6].op0_register or read.memory_displacement or
                address.mnemonic != Mnemonic.LEA or address.op0_register != IReg.RCX or
                address.memory_base != IReg.RBP or address.memory_displacement != stack_slot or
                any(i.memory_index or i.has_segment_prefix for i in seq[16:20]) or
                not target or b.read(target, 12) != bytes.fromhex('48634108 488914c1 ff4108 c3') or
                nop.mnemonic != Mnemonic.NOP):
            return None
        del seq[16:20]
    if (len(seq) != end + 5 or raw[11] not in (32, 48, 64, 80) or raw[12:15] != bytes.fromhex('488bea') or
            raw[seq[end].ip-start:seq[-1].next_ip-start] != bytes.fromhex('4883c4') + raw[11:12] + bytes.fromhex('5f5d5bc3') or
            any(i.has_segment_prefix or i.has_lock_prefix or i.has_rep_prefix or i.has_repne_prefix or
                i.memory_index != IReg.NONE for i in seq)):
        return None

    def load(i, dst, base, disp):
        return (i.mnemonic == Mnemonic.MOV and i.op0_register == dst and
                i.memory_base == base and i.memory_displacement == disp)

    wrapper, klass = seq[6].op0_register, seq[8].op0_register
    assign = direct_entry(b, b.unique_export('il2cpp_class_is_assignable_from'))
    if (not assign or {wrapper, klass} != {IReg.RDI, IReg.RBX} or
            not load(seq[6], wrapper, IReg.RBP, handler['catch_object'])):
        return None
    caught, types = [], set()
    for index in range(len(pads)):
        k = 7 + 11 * index
        obj, cls, slot, init, ex, ty, test, check, reject, success, done = seq[k:k+11]
        if (not load(obj, IReg.RAX, wrapper, 0) or not load(cls, klass, IReg.RAX, 0) or
                slot.mnemonic != Mnemonic.LEA or slot.op0_register != IReg.RCX or slot.memory_base != IReg.RIP or
                not init.is_call_near or lift._native_entry(init.near_branch_target) != lift.rt_init_value or
                ex.mnemonic != Mnemonic.MOV or ex.op0_register != IReg.RDX or ex.op1_register != klass or
                ty.mnemonic != Mnemonic.MOV or ty.op0_register != IReg.RCX or ty.op1_register != IReg.RAX or
                not test.is_call_near or direct_entry(b, test.near_branch_target) != assign or
                check.mnemonic != Mnemonic.TEST or check.op0_register != IReg.AL or check.op1_register != IReg.AL or
                reject.mnemonic != Mnemonic.JE or reject.near_branch_target != seq[k+11].ip or
                success.mnemonic != Mnemonic.MOV or success.op0_register != IReg.RAX or
                success.op1_kind != OpKind.IMMEDIATE64 or success.immediate64 != index or
                not done.is_jmp_short_or_near or done.near_branch_target != seq[end].ip):
            return None
        usage = il.decode_slot(slot.ip_rel_memory_address) or {}
        td = usage.get('td')
        if (usage.get('kind') != 1 or td is None or
                il._closed_type_key(usage.get('type')) != (0x12, td, 0)):
            return None
        chain = il.base_chain_tds(td)
        if types.intersection(chain) or not any(il.typedef_full(n) == 'System.Exception' for n in chain):
            return None
        types.add(td)
        caught.append(il.type_name(usage['type']))
    obj, save, info, arg, throw, nop = seq[fail:end]
    if (not load(obj, IReg.RAX, wrapper, 0) or save.mnemonic != Mnemonic.MOV or
            save.memory_base != IReg.RBP or save.op1_register != IReg.RAX or
            info.mnemonic != Mnemonic.LEA or info.op0_register != IReg.RDX or info.memory_base != IReg.RIP or
            arg.mnemonic != Mnemonic.LEA or arg.op0_register != IReg.RCX or arg.memory_base != IReg.RBP or
            arg.memory_displacement != save.memory_displacement or not throw.is_call_near or
            nop.mnemonic != Mnemonic.NOP or not _throws_wrapper(il, throw.near_branch_target,
                                                                info.ip_rel_memory_address, descriptor)):
        return None
    return caught


class _EhMixin:
    def load_function_bounds(self):
        b = self.bin
        pd = next((s for s in b.sections if s.name == '.pdata'), None)
        entries = []
        if pd and getattr(b, 'machine', 0x8664) == 0x8664:
            size = min(pd.size or pd.rawsize, pd.rawsize)
            raw = memoryview(b.d)[pd.offset:pd.offset + size - size % 12]
            entries = sorted((start, end, unwind) for start, end, unwind in struct.iter_unpack('<III', raw)
                             if 0 < start < end)
        self._eh4_entries = entries
        self._eh4_begins = [row[0] for row in entries]
        self._eh4_state = None
        self.func_ranges = [(b.image_base + start, b.image_base + end) for start, end, _ in entries]
        self._starts = [row[0] for row in self.func_ranges]

    def function_extent(self, va) -> Tuple[int, int]:
        """best-effort (start,end) of the function containing va."""
        if not self._starts:
            return va, va + 0x1000
        bi = bisect_right(self._starts, va) - 1
        if bi >= 0:
            s, e = self.func_ranges[bi]
            if s <= va < e:
                return s, e
        return va, va + 0x1000

    def next_function_start(self, va) -> Optional[int]:
        if not self._starts:
            return None
        bi = bisect_right(self._starts, va)
        return self._starts[bi] if bi < len(self._starts) else None

    # ---------------- Windows x64 __CxxFrameHandler4 region recovery -----
    # MSVC ehdata4_export.h: the first nibble identifies the encoded length.
    EH_TBL1 = (-1, -2, -1, -3, -1, -2, -1, -4, -1, -2, -1, -3, -1, -2, -1, -5)
    EH_TBL2 = (25, 18, 25, 11, 25, 18, 25, 4, 25, 18, 25, 11, 25, 18, 25, 0)

    def _unwind_handler(self, unwind):
        b = self.bin
        addr = b.image_base + unwind
        off = b.va2off(addr, 4) if unwind else None
        if off is None or b.d[off] & 7 not in (1, 2) or b.d[off] >> 3 not in (1, 2, 3):
            return None
        # UNWIND_CODE is two bytes, padded to an even count before the trailer.
        trailer = 4 + 2 * ((b.d[off + 2] + 1) & ~1)
        if b.va2off(addr, trailer + 8) is None:
            return None
        return struct.unpack_from('<II', b.d, off + trailer)

    def _eh4_init(self):
        if getattr(self, '_eh4_state', None) is not None:
            return self._eh4_state
        if not hasattr(self, '_eh4_entries'):
            self.load_function_bounds()
        self._eh4_state = False
        if not self._eh4_entries:
            return False
        b = self.bin
        sig = bytes(x & 255 for x in self.EH_TBL1) + bytes(self.EH_TBL2)
        if not any(b.d.find(sig, s.offset, s.offset + s.rawsize) >= 0 for s in b.sections):
            return False
        counts = Counter()
        for _, _, unwind in self._eh4_entries:
            pair = self._unwind_handler(unwind)
            if pair and pair[0] and pair[1]:
                counts[pair[0]] += 1
        top = counts.most_common(2)
        if not top or len(top) == 2 and top[0][1] == top[1][1]:
            return False
        self._eh4_handler = top[0][0]
        self._eh4_cache = {}
        self._eh4_state = True
        return True

    def _eh4_nib(self, rva):
        """Decode only the encoded bytes; the CRT reads a preceding word for speed."""
        b = self.bin
        addr = b.image_base + rva
        off = b.va2off(addr)
        if off is None:
            raise ValueError('missing EH4 integer')
        size = -self.EH_TBL1[b.d[off] & 15]
        if b.va2off(addr, size) is None:
            raise ValueError('truncated EH4 integer')
        raw = int.from_bytes(b.d[off:off + size], 'little')
        return raw >> (8 if size == 5 else size), rva + size

    def eh_regions(self, va):
        """Try/catch structure for the function containing va (PE x64,
        __CxxFrameHandler4 compressed tables). None when absent:
        `pads` are in-function continuations, `handlers` are the separate
        C++ funclets which decide whether and where to resume."""
        if not self._eh4_init():
            return None
        rva = va - self.bin.image_base
        if rva not in self._eh4_cache:
            try:
                self._eh4_cache[rva] = self._eh4_parse(rva)
            except ValueError:
                self._eh4_cache[rva] = None
        return self._eh4_cache[rva]

    def _eh4_parse(self, rva):
        b = self.bin
        ib = b.image_base
        bi = bisect_right(self._eh4_begins, rva) - 1
        if bi < 0:
            return None
        bg, en, un = self._eh4_entries[bi]
        if not (bg <= rva < en):
            return None
        pair = self._unwind_handler(un)
        if not pair or pair[0] != self._eh4_handler or not pair[1]:
            return None
        fi = pair[1]
        fo = b.va2off(ib + fi)
        if fo is None:
            return None
        hdr = b.d[fo]
        # DecompFuncInfo: BBT flags, optional unwind map, try map, IP map.
        if not hdr & 0x10:
            return None
        c2 = fi + 1
        if hdr & 4:
            _, c2 = self._eh4_nib(c2)
        if hdr & 8:
            c2 += 4
        if b.va2off(ib + fi, c2 + 8 - fi) is None:
            return None
        trymap = b.dword(ib + c2)
        if not trymap:
            return None
        ipmap = b.dword(ib + c2 + 4) if not hdr & 2 else None
        tc = trymap
        ntry, tc = self._eh4_nib(tc)
        pads = []
        handlers = []
        trys = []
        try_pads = []                          # pads[i] belongs to trys[i]
        if ntry > 32:
            return None
        for ti in range(ntry):
            tlow, tc = self._eh4_nib(tc)       # tryLow  (EH state)
            thigh, tc = self._eh4_nib(tc)      # tryHigh (EH state)
            chigh, tc = self._eh4_nib(tc)      # catchHigh
            if not tlow <= thigh <= chigh:
                return None
            trys.append((tlow, thigh, chigh))
            tpads = []
            try_pads.append(tpads)
            harr = b.dword(ib + tc)
            tc += 4
            if not harr or b.va2off(ib + trymap, tc - trymap) is None:
                return None
            nh, hc = self._eh4_nib(harr)
            if nh > 32:
                return None
            for _ in range(nh):
                off = b.va2off(ib + hc)
                if off is None:
                    return None
                fl = b.d[off]
                hc += 1
                adjectives, descriptor, obj = 0, None, None
                if fl & 1:
                    adjectives, hc = self._eh4_nib(hc)
                if fl & 2:
                    descriptor = b.dword(ib + hc)
                    hc += 4
                if fl & 4:
                    obj, hc = self._eh4_nib(hc)
                handler = b.dword(ib + hc)
                hc += 4
                count = (fl >> 4) & 3
                if count == 3 or fl & 0xc0 or not handler:
                    return None
                continuations = []
                # HandlerMap4 continuations are independent function offsets
                # or full RVAs. They re-enter the managed body after the funclet.
                for _ in range(count):
                    if fl & 8:
                        target = b.dword(ib + hc)
                        hc += 4
                    else:
                        delta, hc = self._eh4_nib(hc)
                        target = bg + delta
                    if target is None:
                        return None
                    continuations.append(ib + target)
                    if bg <= target < en:
                        pads.append(ib + target)
                        tpads.append(ib + target)
                if b.va2off(ib + harr, hc - harr) is None:
                    return None
                handlers.append(dict(try_index=ti, address=ib + handler, adjectives=adjectives,
                                     type_descriptor=ib + descriptor if descriptor else None,
                                     catch_object=obj, continuations=continuations))
        if not pads:
            return None
        states = self._eh4_ipstates(ib, bg, ipmap) if ipmap else None
        if states and states[-1][0] > ib + en:
            return None
        try_ranges = self._eh4_try_ranges(states, trys, ib + en) if states else None
        regions = self._eh4_regions(trys, try_pads, try_ranges) if try_ranges else None
        return {'pads': pads, 'ntry': ntry, 'nhandlers': len(handlers), 'handlers': handlers,
                'trys': trys, 'states': states, 'try_ranges': try_ranges,
                'regions': regions, 'try_pads': try_pads}

    @staticmethod
    def _eh4_regions(trys, try_pads, try_ranges):
        """One dict per TryBlockMapEntry4, nesting-ordered outermost-first
        (a wider [tryLow,tryHigh] state range is never nested inside a
        narrower one, so sorting by range width descending is exactly
        outer-to-inner).

        Exact-region wiring needs a try resolved to a contiguous protected
        range. A single contiguous span is ideal; a multi-span try (the
        state re-enters its own range at disjoint IPs -- see try_ranges
        docstring) is bridged [first-span.start, last-span.end) ONLY when
        no SIBLING try's span overlaps the bridged range -- bridging an
        interleaved pair is unsound (one open/close pair wide enough to
        swallow the sibling's entire span, rendering it twice; that was
        tried and reverted in batch 11). The gap itself (the spans' own
        unprotected stretch -- e.g. the compiler leaving a call out of the
        protected range) over-renders inside the try braces, which is
        valid C# and honest enough; a try that can't be bridged safely is
        dropped here and `_seh_prepare` falls back to the structural scan
        for it.

        `start`/`end` are the bridged range (used verbatim in the common
        case); `end1` is the FIRST span's exclusive end, which a `finally`
        region uses instead: the extra spans of a finally-shaped try are
        the funclet-dedup tail (the compiled finally re-protects its own
        exit path, which usually sits far from the try inside foreign
        code), and pulling the close across to the last span lands the
        `} finally` after unrelated statements -- the try-follower scan's
        multi-span finally sites."""
        out = []
        n = len(trys)
        for i in range(n):
            (tlow, thigh, chigh), pads = trys[i], try_pads[i]
            if not pads:
                continue
            spans = try_ranges[i][3]
            if not spans:
                continue
            start, end1 = spans[0]
            end = end1
            if len(spans) > 1:
                start, end = spans[0][0], spans[-1][1]
                interleaved = False
                for j in range(n):
                    if j == i:
                        continue
                    for s2, e2 in try_ranges[j][3]:
                        if s2 < end and e2 > start:
                            interleaved = True
                            break
                    if interleaved:
                        break
                if interleaved:
                    continue
            out.append({'tlow': tlow, 'thigh': thigh, 'chigh': chigh,
                         'pads': pads, 'start': start, 'end': end,
                         'end1': end1, 'spans': spans})
        out.sort(key=lambda r: (r['thigh'] - r['tlow']), reverse=True)
        return out

    def _eh4_ipstates(self, ib, bg, ipmap_rva):
        """Decode IPtoStateMap4 at dispIPtoStateMap (image-relative) into a
        sorted list of (va, state) transition points, VA to match `pads`
        (block lookups key on absolute VA) -- ehdata4_export.h: NumEntries
        (nibble), then NumEntries * (Ip delta (nibble, cumulative and
        function-relative), State (nibble, encoded as State+1))."""
        c = ipmap_rva
        n, c = self._eh4_nib(c)
        out = []
        prev = 0
        if n > 20000:
            raise ValueError('oversized EH4 IP map')
        for _ in range(n):
            d, c = self._eh4_nib(c)
            prev += d
            st1, c = self._eh4_nib(c)
            out.append((ib + bg + prev, st1 - 1))
        if self.bin.va2off(ib + ipmap_rva, c - ipmap_rva) is None:
            raise ValueError('truncated EH4 IP map')
        return out

    @staticmethod
    def _eh4_try_ranges(states, trys, end):
        """[(tryLow, tryHigh, catchHigh, [(start_va, end_va), ...]), ...]
        -- the exact instruction ranges where the current EH state falls in
        [tryLow, tryHigh]. The last state remains active to the end of
        the function when no subsequent transition closes it."""
        out = []
        for tlow, thigh, chigh in trys:
            spans = []
            span_start = None
            for ip, st in states:
                active = tlow <= st <= thigh
                if active and span_start is None:
                    span_start = ip
                elif not active and span_start is not None:
                    if span_start < ip:
                        spans.append((span_start, ip))
                    span_start = None
            if span_start is not None and span_start < end:
                spans.append((span_start, end))
            out.append((tlow, thigh, chigh, spans))
        return out


