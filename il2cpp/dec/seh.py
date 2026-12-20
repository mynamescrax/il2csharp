from il2cpp.prelude import *  # noqa: F401,F403
from il2cpp.initguard import is_class_initializer, runtime_guards
from il2cpp.runtime.eh import catch_filter, catch_filters, rethrow_core, stored_exception
from il2cpp.x64 import KLASS_STATIC_FIELDS, VOLATILE
from il2cpp.text import imm_of, mask_literals, reg_name

class _SehMixin:
    def _stack_rethrow(self, handler, blocks, bmap):
        """Recover a typed rethrow only for one matched, private exception slot."""
        if len(blocks) != 4 or bmap.get(handler['continuations'][0]) != 2:
            return None
        entry, body, pad, fail = blocks
        if (entry.preds or entry.term != ('fall', 1) or body.preds != [0] or body.term != ('ret',) or
                len(body.insns) < 3 or pad.preds or pad.term != ('fall', 3) or
                fail.preds != [2] or fail.term != ('abort',) or len(fail.insns) != 2 or fail.stmts != ['throw;'] or
                not pad.stmts or len(pad.insns) < 3 or len(entry.insns) < 3):
            return None
        address, pop, move = pad.insns[-3:]
        throw, trap = fail.insns
        slot = address.memory_displacement
        target = self.L._native_entry(pop.near_branch_target) if pop.is_call_near else None
        if (address.mnemonic != Mnemonic.LEA or address.op0_register != IReg.RCX or
                address.memory_base != IReg.RSP or address.memory_index or address.has_segment_prefix or
                slot < 32 or slot % 8 or not target or
                self.L.bin.read(target, 16) != bytes.fromhex('48635108 8d42ff 894108 488b44d1f8 c3') or
                not re.fullmatch(r'var t\d+ = sub_%x\(&s_[0-9a-f]+\);' % pop.near_branch_target, pad.stmts[-1]) or
                move.mnemonic != Mnemonic.MOV or move.op0_register != IReg.RCX or move.op1_register != IReg.RAX or
                not throw.is_call_near or move.next_ip != throw.ip or trap.mnemonic != Mnemonic.INT3 or
                not rethrow_core(self.L, self.L._noreturn_forwarder(throw.near_branch_target), handler['type_descriptor'])):
            return None
        # Fixed parent frame; only the count initialization may touch the slot.
        frame = entry.insns[1]
        if (self.L.bin.read(entry.insns[0].ip, 5) != bytes.fromhex('48894c2408') or
                frame.mnemonic != Mnemonic.SUB or frame.op0_register != IReg.RSP or
                frame.op1_kind != OpKind.IMMEDIATE8TO64 or not slot + 12 <= imm_of(frame) <= 127):
            return None
        restore, ret = body.insns[-2:]
        if (restore.mnemonic != Mnemonic.ADD or restore.op0_register != IReg.RSP or
                restore.op1_kind != frame.op1_kind or imm_of(restore) != imm_of(frame) or
                ret.mnemonic != Mnemonic.RET or ret.op_count or handler.get('catch_object') is None or
                not 32 <= handler['catch_object'] <= imm_of(frame) - 8):
            return None
        cleared = False
        for i in entry.insns[2:] + body.insns[:-2] + pad.insns[:-3]:
            if (i.memory_base == IReg.ESP or i.memory_base == IReg.RSP and
                    (i.memory_index or i.has_segment_prefix or i.mnemonic in
                     (Mnemonic.LEA, Mnemonic.BT, Mnemonic.BTC, Mnemonic.BTR, Mnemonic.BTS)) or
                    i.mnemonic in (Mnemonic.PUSH, Mnemonic.POP, Mnemonic.LEAVE, Mnemonic.ENTER) or
                    any(i.op_kind(j) == OpKind.REGISTER and reg_name(i.op_register(j)) == 'RSP'
                        for j in range(i.op_count))):
                return None
            if i.flow_control in (FlowControl.CALL, FlowControl.INDIRECT_CALL):
                rows = self.L.il.addr_candidates.get(i.near_branch_target) if i.is_call_near else None
                if not rows or any(k != 'method' or self.L.meta.methods[n].param_count + 3 > slot // 8 for k, n in rows):
                    return None
            if i.memory_base != IReg.RSP:
                continue
            off = i.memory_displacement
            if off >= slot + 12 or off + MemorySizeExt.size(i.memory_size) <= slot:
                continue
            if (cleared or i.ip >= body.insns[0].ip or i.mnemonic != Mnemonic.MOV or off != slot + 8 or
                    i.memory_index or i.has_segment_prefix or i.op0_kind != OpKind.MEMORY or
                    i.op1_kind != OpKind.IMMEDIATE32 or i.immediate32):
                return None
            cleared = True
        caught = catch_filters(self.L, handler, stack_slot=slot) if cleared else None
        if not caught:
            return None
        pad.stmts.pop()
        return caught[0]

    def _seh_prepare(self, blocks, bmap, reach):
        """Use the continuation inside the method as the clause entry. The
        external funclet decides which exception can reach that entry."""
        self._seh_starts = sorted(bmap.items())
        regions_data = self.eh.get('regions') or []
        self._catch_filters = {}
        for handler in self.eh.get('handlers', ()):
            if len(handler['continuations']) == 1:
                pad = handler['continuations'][0]
                caught = None if pad in self._catch_filters else catch_filter(self.L, handler)
                if (not caught and self.eh.get('ntry') == 1 and len(self.eh['handlers']) == 1
                        and len(regions_data) == 1 and regions_data[0]['pads'] == [pad]
                        and bmap.get(regions_data[0]['start']) == 1 and reach == {0, 1}):
                    caught = self._stack_rethrow(handler, blocks, bmap)
                self._catch_filters[pad] = caught
        nested = self._catch_finally(blocks, bmap, reach) or self._paired_catches(blocks, bmap, reach)
        if nested:
            self._seh_regions = [nested]
            return
        out_regions = []
        for rd in regions_data:
            open_bid = self._block_of_va(rd['start'], blocks)
            if open_bid is None:
                continue
            r = self._seh_build_region(rd['pads'], blocks, bmap, reach, open_bid,
                                       rd.get('end'), rd.get('end1'))
            if r is not None:
                out_regions.append(r)
        if not out_regions and len(self.eh['pads']) == 1:
            r = self._seh_build_region(self.eh['pads'], blocks, bmap, reach, None)
            if r is not None:
                out_regions.append(r)
        self._seh_regions = out_regions

    def _paired_catches(self, blocks, bmap, reach):
        """One protected operation with two independent typed returns and a shared epilogue."""
        handlers = self.eh.get('handlers', ())
        if (self.eh.get('ntry') != 1 or len(handlers) != 1 or self.eh.get('states') != [] or
                len(self.eh['pads']) != 2 or handlers[0]['continuations'] != self.eh['pads'] or
                len(reach) != 2 or len(blocks[0].succs) != 1):
            return None
        entry = blocks[0]
        join = entry.succs[0]
        pads = [bmap.get(ip) for ip in self.eh['pads']]
        if (len(set(pads)) != 2 or any(p is None or p in reach or blocks[p].preds or
                blocks[p].term != ('ret',) and blocks[p].succs != [join] for p in pads) or
                blocks[join].term != ('ret',) or blocks[join].stmts or
                sum(i.mnemonic in (Mnemonic.IDIV, Mnemonic.DIV, Mnemonic.CALL) for i in entry.insns) != 1):
            return None
        caught = catch_filters(self.L, handlers[0])
        if not caught:
            return None
        # Saved arguments are initialized before the operation that can throw.
        prefix = []
        while entry.stmts and re.fullmatch(r's_[0-9a-f]+ = \w+;', entry.stmts[0]):
            prefix.append(entry.stmts.pop(0))
        return dict(kind='catch', open=0, close=join, opened=False, closed=False, pad=pads[0],
                    catch_type=caught[0], next_catch=(pads[1], caught[1]), prefix=prefix)

    def _catch_finally(self, blocks, bmap, reach):
        """MSVC may omit the IP range of a division but keep its filtered handler.
        Require matching inline and outlined cleanup on all three exits.
        """
        ranges = self.eh.get('try_ranges') or ()
        handlers = self.eh.get('handlers') or ()
        if len(ranges) != 2 or len(handlers) != 2 or len(reach) < 3:
            return None
        inner, outer = ranges
        if (inner[3] or len(outer[3]) != 1 or not outer[0] < inner[0] <= inner[1] < inner[2] <= outer[1]
                or [h['try_index'] for h in handlers] != [0, 1]):
            return None
        start, stop = outer[3][0]
        caught = self._catch_filters.get(start)
        if (not caught or handlers[0]['continuations'] != [start] or len(handlers[1]['continuations']) != 1 or
                handlers[0]['type_descriptor'] != handlers[1]['type_descriptor']):
            return None
        pad = handlers[1]['continuations'][0]
        if any(ip not in bmap or bmap[ip] in reach for ip in (start, stop, pad)):
            return None
        catch, action, cleanup = (blocks[bmap[ip]] for ip in (start, stop, pad))
        if (catch.term != ('fall', action.bid) or len(catch.insns) != 3 or len(action.insns) != 2 or
                action.term[0] != 'jmp' or len(action.stmts) != 1 or len(cleanup.insns) != 5 or
                cleanup.term[0] != 'jcc' or action.preds != [catch.bid]):
            return None
        join = action.term[1]
        _, fail, resume = cleanup.term
        if (min(join, fail, resume) < 0 or join not in reach or blocks[join].term != ('ret',) or
                blocks[join].stmts or blocks[resume].term != ('fall', join) or len(blocks[resume].insns) != 1 or
                blocks[fail].term != ('abort',) or len(blocks[fail].insns) != 2):
            return None
        value, save, arg = catch.insns
        other, call, load, test, branch = cleanup.insns
        throw, trap = blocks[fail].insns
        reload = blocks[resume].insns[0]
        if (value.mnemonic != Mnemonic.MOV or value.op1_kind != OpKind.IMMEDIATE32 or
                save.mnemonic != Mnemonic.MOV or save.memory_base != IReg.RSP or save.op1_register != value.op0_register or
                reload.mnemonic != Mnemonic.MOV or reload.op0_register != value.op0_register or
                reload.memory_base != IReg.RSP or reload.memory_displacement != save.memory_displacement or
                arg != other or arg.mnemonic != Mnemonic.LEA or arg.op0_register != IReg.RCX or
                arg.memory_base != IReg.RSP or not call.is_call_near or action.insns[0] != call or
                load.mnemonic != Mnemonic.MOV or load.memory_base != IReg.RSP or load.op0_register != IReg.RCX or
                test.mnemonic != Mnemonic.TEST or test.op0_register != IReg.RCX or test.op1_register != IReg.RCX or
                branch.mnemonic != Mnemonic.JNE or not throw.is_call_near or trap.mnemonic != Mnemonic.INT3 or
                any(i.memory_index or i.has_segment_prefix for i in (save, arg, load, reload)) or
                not stored_exception(self.L, handlers[1], load.memory_displacement, throw.near_branch_target)):
            return None

        path = [blocks[0]]
        while len(path) < len(reach) and len(path[-1].succs) == 1:
            path.append(blocks[path[-1].succs[0]])
        if len(path) != len(reach) or path[-1].bid != join:
            return None
        body, normal = path[-3:-1]
        init = None
        if (len(path) >= 4 and len(body.insns) == 3 and len(body.stmts) == 1 and
                body.stmts[0].startswith('System.Runtime.CompilerServices.RuntimeHelpers.RunClassConstructor(')):
            init, body = body, path[-4]
        code = [i for i in body.insns if i.ip not in self.skip_ips]
        if (len(code) < 6 or sum(i.mnemonic in (Mnemonic.IDIV, Mnemonic.DIV) for i in code) != 1 or
                any(i.mnemonic == Mnemonic.CALL for i in code) or
                normal.term != ('jmp', join) or len(normal.stmts) != 2 or len(normal.insns) != 5):
            return None
        # Compare native operations after removing only independently proven
        # class-init guards. A different cell, offset, update or extra effect
        # must keep both paths separate.
        ops = [code[-1], *(init.insns if init else ()), *normal.insns[:-1]]
        if init:
            arg, invoke, reload = init.insns
            if (any(i.ip not in self.skip_ips for i in body.insns[-2:]) or
                    arg.mnemonic != Mnemonic.MOV or arg.op0_register != IReg.RCX or
                    arg.op1_register != code[-1].op0_register or reload != code[-1] or
                    not invoke.is_call_near or not is_class_initializer(self.L, invoke.near_branch_target)):
                return None
        target = self.L._native_entry(call.near_branch_target)
        if not target:
            return None
        lo, hi = self.L.il.function_extent(target)
        if lo != target or not 0 < hi - lo <= 128:
            return None
        raw = self.L.bin.read(lo, hi - lo)
        if not raw or len(raw) != hi - lo or not raw.startswith(bytes.fromhex('4883ec28')) or not raw.endswith(bytes.fromhex('4883c428 c3')):
            return None
        seq = list(Decoder(64, raw, ip=lo))
        skip = runtime_guards(self.L, seq)
        if [i for i in seq[1:-2] if i.ip not in skip] != ops:
            return None
        klass, blob, read, update, store = ops[-5:]
        if (klass.mnemonic != Mnemonic.MOV or klass.memory_base != IReg.RIP or
                blob.mnemonic != Mnemonic.MOV or blob.memory_base != klass.op0_register or
                blob.memory_displacement != KLASS_STATIC_FIELDS or read.mnemonic != Mnemonic.MOV or
                read.memory_base != blob.op0_register or store.mnemonic != Mnemonic.MOV or
                store.memory_base != read.memory_base or store.memory_displacement != read.memory_displacement or
                update.mnemonic not in (Mnemonic.INC, Mnemonic.DEC) or update.op0_register != read.op0_register or
                store.op1_register != read.op0_register or any(i.has_segment_prefix or i.memory_index for i in ops) or
                not re.fullmatch(r'var (t\d+) = ([\w.]+) [+-] 1; \2 = \1;', ' '.join(normal.stmts))):
            return None
        effect, normal.stmts, action.stmts = normal.stmts, [], []
        if init:
            effect, init.stmts = init.stmts + effect, []
        return dict(open=body.bid, close=join, pad=catch.bid, opened=False, closed=False,
                    kind='catch', catch_type=caught, finally_body=effect)

    def _saved_rethrow(self, blocks, pad, slot):
        """A handler saves its exception, tests that slot and rethrows on non-null."""
        cleanup = blocks[pad]
        if len(cleanup.insns) < 3 or not cleanup.term or cleanup.term[0] != 'jcc':
            return None
        _, fail, done = cleanup.term
        if (min(fail, done) < 0 or len({pad, fail, done}) != 3 or cleanup.preds or
                blocks[fail].preds != [pad] or not blocks[done].insns or
                blocks[fail].term != ('abort',) or len(blocks[fail].insns) != 2):
            return None
        load, test, branch = cleanup.insns[-3:]
        call, trap = blocks[fail].insns
        handlers = [h for h in self.eh.get('handlers', ()) if h['continuations'] == [cleanup.insns[0].ip]]
        if (len(handlers) != 1 or load.mnemonic != Mnemonic.MOV or load.memory_base != IReg.RSP or
                load.memory_index or load.has_segment_prefix or load.op0_register != IReg.RCX or
                load.memory_displacement != slot or test.mnemonic != Mnemonic.TEST or
                test.op0_register != IReg.RCX or test.op1_register != IReg.RCX or branch.mnemonic != Mnemonic.JNE or
                not call.is_call_near or trap.mnemonic != Mnemonic.INT3 or call.next_ip != trap.ip or
                load.next_ip != test.ip or test.next_ip != branch.ip or
                branch.near_branch_target != call.ip or branch.next_ip != blocks[done].insns[0].ip or
                not stored_exception(self.L, handlers[0], slot, call.near_branch_target)):
            return None
        return fail, done

    def _inline_finally(self, blocks, reach, pad, slot, open_bid, close_bid):
        """Prove the cleanup on both exits of a straight-line protected operation."""
        mapped = self.eh.get('regions') or ()
        if (self.eh.get('ntry') != 1 or len(self.eh.get('handlers', ())) != 1 or
                len(mapped) > 1 or bool(mapped) != (open_bid is not None)):
            return None
        cleanup = blocks[pad]
        if len(cleanup.stmts) != 1 or len(cleanup.insns) not in (5, 6):
            return None
        exits = self._saved_rethrow(blocks, pad, slot)
        if not exits:
            return None
        fail, done = exits
        start = 0 if open_bid is None else open_bid
        if mapped and (mapped[0]['end'] != mapped[0]['end1'] or len(mapped[0].get('spans', ())) > 1):
            return None
        if len(cleanup.insns) == 6 and cleanup.insns[1].mnemonic == Mnemonic.LEA:
            # The normal path may call the very same cleanup on a stack local.
            if not mapped or close_bid not in reach or start >= close_bid:
                return None
            normal = blocks[close_bid]
            clear, addr, call = cleanup.insns[:3]
            if (normal.term[0] not in ('jmp', 'fall') or normal.stmts != cleanup.stmts or
                    normal.insns[:3] != cleanup.insns[:3] or len(normal.insns) != 3 + (normal.term[0] == 'jmp') or
                    clear.mnemonic != Mnemonic.XOR or clear.op0_register != IReg.EDX or clear.op1_register != IReg.EDX or
                    addr.mnemonic != Mnemonic.LEA or addr.op0_register != IReg.RCX or addr.memory_base != IReg.RSP or
                    addr.has_segment_prefix or addr.memory_index or addr.memory_displacement < 32 or
                    not call.is_call_near or call.near_branch_target != normal.insns[2].near_branch_target):
                return None
            candidates = self.L.il.addr_candidates.get(call.near_branch_target, ())
            if len(candidates) != 1 or candidates[0][0] != 'method':
                return None
            method = self.L.meta.methods[candidates[0][1]]
            size = self.L.il.value_type_size(method.declaring)
            if (method.is_static or method.param_count or method.generic_container != -1 or
                    not self.L.meta.typedefs[method.declaring].is_valuetype or not size or
                    self.L.il._closed_type_key(self.L.il.types[method.return_type]) != (1, 0) or
                    addr.memory_displacement < slot + 8 and slot < addr.memory_displacement + size):
                return None
            protected = {bid for bid in reach if start <= bid < close_bid}
            if (not normal.preds or not set(normal.preds) <= protected or
                    any(not blocks[k].succs or any(s not in protected and s != close_bid for s in blocks[k].succs)
                        or k != start and not set(blocks[k].preds) <= protected for k in protected)):
                return None
            join = normal.term[1]
            if join not in reach or pad in reach or fail in reach:
                return None
            if self.L._caller_is_void():
                if done != join:
                    return None
            elif len(normal.preds) != 1 or not self._cleanup_return(
                    blocks[normal.preds[0]].insns, blocks[done], blocks[join], slot, True):
                return None
            return dict(kind='finally', open=start, close=close_bid, opened=False, closed=False, pad=pad,
                        cleanup=[normal.stmts.pop()])

        body, normal = blocks[start], blocks[start]
        if body.term and body.term[0] == 'fall' and body.term[1] == close_bid:
            normal = blocks[close_bid]
            if normal.preds != [start] or len(normal.insns) != 2:
                return None
        if not normal.term or normal.term[0] != 'jmp' or normal.term[1] < 0:
            return None
        join = normal.term[1]
        if (reach != {0, start, normal.bid, join} or fail in reach or pad in reach or
                start and blocks[0].term != ('fall', start) or start == join or
                len(normal.insns) < 2 or blocks[join].term != ('ret',) or blocks[join].stmts):
            return None
        if self.L._caller_is_void():
            if done != join or blocks[join].ret:
                return None
        else:
            calls = len(cleanup.insns) == 6
            before = body.insns
            if normal is body:
                before = before[:-4 if calls else -2]
                if not calls and before and before[-1].ip in self.L._this_reloads:
                    before = before[:-1]
            if not self._cleanup_return(before, blocks[done], blocks[join], slot, calls):
                return None
        if len(blocks) != len(reach | {pad, fail, done}):
            return None
        if len(cleanup.insns) == 6:
            clear, home, call = cleanup.insns[:3]
            if (normal.insns[-4:-1] != cleanup.insns[:3] or normal.stmts[-1:] != cleanup.stmts or
                    clear.mnemonic != Mnemonic.XOR or clear.op0_register != IReg.EDX or clear.op1_register != IReg.EDX or
                    home.ip not in self.L._this_reloads or normal.insns[-3].ip not in self.L._this_reloads or
                    home.op0_register != IReg.RCX or not call.is_call_near or
                    sum(i.mnemonic == Mnemonic.CALL for i in body.insns) != 2 or
                    not re.fullmatch(r'this\.\w+\(\);', cleanup.stmts[0])):
                return None
            return dict(kind='finally', open=start, close=join, opened=False, closed=False,
                        pad=pad, cleanup=[normal.stmts.pop()])
        if sum(i.mnemonic == Mnemonic.CALL for i in body.insns) != 1:
            return None
        home, update = cleanup.insns[:2]
        last = normal.insns[-2]
        if (home.ip not in self.L._this_reloads or home.op0_register != IReg.RCX or
                update.mnemonic not in (Mnemonic.INC, Mnemonic.DEC) or update.memory_base != IReg.RCX or
                MemorySizeExt.size(update.memory_size) not in (4, 8) or update.memory_index or
                update.has_lock_prefix or update.has_segment_prefix or
                not re.fullmatch(r'this\.(\w+) = this\.\1 [+-] 1;', cleanup.stmts[0])):
            return None
        same = (last.mnemonic == update.mnemonic and not last.has_lock_prefix and
                not last.has_segment_prefix and not last.memory_index and last.op0_kind == OpKind.MEMORY and
                last.memory_displacement == update.memory_displacement and last.memory_size == update.memory_size and
                normal.stmts[-1:] == cleanup.stmts)
        if not same:
            # A distinct exceptional update runs only when the protected call throws.
            if mapped:
                return dict(kind='catch', open=start, close=normal.bid if normal is not body else join,
                            opened=False, closed=False, pad=pad, cleanup=[cleanup.stmts[0], 'throw;'])
            return None
        return dict(kind='finally', open=start, close=join, opened=False, closed=False, pad=pad,
                    cleanup=[normal.stmts.pop()])

    @staticmethod
    def _cleanup_return(before, reload, join, slot, calls):
        """The normal edge already carries the value saved for the pad's resume arm."""
        if (not before or reload.term != ('fall', join.bid) or len(reload.insns) != 1 or reload.stmts or
                join.term != ('ret',) or not join.insns or not join.ret):
            return False
        load, move = reload.insns[0], join.insns[0]
        width = MemorySizeExt.size(load.memory_size)
        pos = load.memory_displacement
        if (load.mnemonic != Mnemonic.MOV or load.memory_base != IReg.RSP or load.memory_index or
                load.has_segment_prefix or width not in (4, 8) or pos < 32 or pos < slot + 8 and slot < pos + width or
                move.mnemonic != Mnemonic.MOV or move.op0_register != (IReg.EAX if width == 4 else IReg.RAX) or
                move.op1_register != load.op0_register):
            return False
        # Require the final save immediately before cleanup. A store earlier
        # in the body may have been overwritten or may hold a different value.
        save = before[-1]
        reg = reg_name(load.op0_register)
        if (reg in ('RCX', 'RSP') or calls and reg in VOLATILE or
                save.mnemonic != Mnemonic.MOV or save.op0_kind != OpKind.MEMORY or
                save.memory_base != IReg.RSP or save.memory_index or save.has_segment_prefix or
                save.memory_displacement != pos or MemorySizeExt.size(save.memory_size) != width or
                save.op1_kind != OpKind.REGISTER):
            return False
        if save.op1_register == load.op0_register:
            return True
        copy = before[-2] if len(before) >= 2 else None
        return bool(copy and copy.mnemonic == Mnemonic.MOV and copy.next_ip == save.ip and
                    copy.op0_register == load.op0_register and copy.op1_register == save.op1_register)

    def _seh_build_region(self, pads, blocks, bmap, reach, open_bid, end=None, end1=None):
        seh = {'opened': False, 'closed': False}
        if len(pads) != 1 or pads[0] not in bmap:
            return None
        pad = bmap[pads[0]]
        if pad in reach:
            return None
        # pad component: everything reachable from this try's own pads that
        # is not reachable from the entry
        comp = set()
        stack = [pad]
        while stack:
            x = stack.pop()
            if x in comp or x in reach:
                continue
            comp.add(x)
            for s in blocks[x].succs:
                if s >= 0:
                    stack.append(s)
        seh['pad'] = pad
        # exception slot: loaded then tested inside the pad component
        ex_slot = None
        for bi in sorted(comp):
            insns = blocks[bi].insns
            for i, ins in enumerate(insns):
                if ins.mnemonic == Mnemonic.MOV and ins.op0_kind == OpKind.REGISTER \
                        and ins.op1_kind == OpKind.MEMORY \
                        and ins.memory_base == IReg.RSP and ins.memory_index == IReg.NONE \
                        and reg_name(ins.op0_register) in ('RCX', 'RDX', 'RAX', 'RBX', 'RSI', 'RDI'):
                    rg = reg_name(ins.op0_register)
                    k = i + 1
                    while k < len(insns) and k < i + 4:
                        w = insns[k]
                        if w.mnemonic in (Mnemonic.TEST, Mnemonic.CMP) \
                                and w.op0_kind == OpKind.REGISTER \
                                and reg_name(w.op0_register) == rg:
                            ex_slot = ins.memory_displacement
                            break
                        # a write to the same register re-binds it; the
                        # next test belongs to the newer load
                        if w.op0_kind == OpKind.REGISTER \
                                and reg_name(w.op0_register) == rg:
                            break
                        k += 1
                    if ex_slot is not None:
                        break
            if ex_slot is not None:
                break
        external = self._catch_filters.get(pads[0])
        if ex_slot is not None and not external:
            region = self._inline_finally(blocks, reach, pad, ex_slot, open_bid, bmap.get(end1))
            if region:
                return region
        # A tested stack local alone does not prove a finally. An exceptional
        # continuation must not also execute on every normal exit.
        seh['kind'] = 'catch'
        # A class test in or after the continuation may be ordinary user
        # code. Only the handler deciding entry can prove a catch filter.
        seh['catch_type'] = external
        # MSVC may omit the IP map for a single straight-line protected
        # operation. The only other reachable block must be the shared return.
        if (external and open_bid is None and self.eh.get('states') == [] and
                self.eh.get('ntry') == self.eh.get('nhandlers') == 1 and len(reach) == 2 and
                len(blocks[0].succs) == 1 and blocks[0].succs == blocks[pad].succs):
            join = blocks[0].succs[0]
            if (blocks[join].term == ('ret',) and not blocks[join].stmts and
                    sum(i.mnemonic in (Mnemonic.IDIV, Mnemonic.DIV, Mnemonic.CALL)
                        for i in blocks[0].insns) == 1):
                open_bid = 0
        # try entry: the exact ehdata-derived block, else the reachable
        # block that zeroes the exception slot
        pad_ip = min(blocks[bi].insns[0].ip for bi in comp)
        if open_bid is None:
            if ex_slot is not None:
                for b in blocks:
                    if b.bid not in reach:
                        continue
                    for ins in b.insns:
                        if ins.mnemonic == Mnemonic.MOV and ins.op0_kind == OpKind.MEMORY \
                                and ins.memory_base == IReg.RSP and ins.memory_index == IReg.NONE \
                                and ins.memory_displacement == ex_slot and imm_of(ins, 1) == 0 \
                                and ins.memory_size in (5, 3):
                            open_bid = b.bid
                            break
                    if open_bid is not None:
                        break
            else:
                # catch-throw shape: the pad never tests the wrapper slot,
                # but the try entry still zero-initialises it; take the
                # last such store before the pad
                for b in blocks:
                    if b.bid not in reach:
                        continue
                    for ins in b.insns:
                        if ins.ip >= pad_ip:
                            continue
                        if ins.mnemonic == Mnemonic.MOV and ins.op0_kind == OpKind.MEMORY \
                                and ins.memory_base == IReg.RSP and ins.memory_index == IReg.NONE \
                                and imm_of(ins, 1) == 0 and ins.memory_size == 5:
                            open_bid = b.bid
        if open_bid is None:
            return None
        # The protected interval is half open. Closing on the block that
        # contains end-1 would put its last (possibly throwing) call outside.
        boundary = end1 if ex_slot is not None and not external and end1 is not None else end
        close_bid = bmap.get(boundary)
        joins = {s for n in comp for s in blocks[n].succs if s in reach}
        if close_bid is None or close_bid not in reach:
            if len(joins) > 1:
                return None
            close_bid = next(iter(joins), None)
        elif external and len(joins) == 1 and any(r['start'] == boundary for r in self.eh.get('regions', ())):
            # MSVC can start the next IP state at the call. Both the
            # preceding try and its handler execute the argument setup.
            join = blocks[next(iter(joins))]
            if (open_bid < join.bid < close_bid and join.term == ('fall', close_bid) and
                    set(join.preds) == {open_bid, pad} and blocks[open_bid].succs == blocks[pad].succs == [join.bid]
                    and join.insns[-1].next_ip == boundary and all(
                        i.op0_kind == OpKind.REGISTER and not i.has_segment_prefix and not i.memory_index and
                        (i.mnemonic in (Mnemonic.MOV, Mnemonic.MOVZX, Mnemonic.MOVSX, Mnemonic.MOVSXD) or
                         i.mnemonic == Mnemonic.XOR and i.op0_register == i.op1_register)
                        for i in join.insns)):
                close_bid = join.bid
        if close_bid == open_bid:
            return None
        seh['open'] = open_bid
        seh['close'] = close_bid
        return seh

    def _seh_emit_clause(self, blocks, out, depth, seh):
        sub: List[str] = []
        # the pads are entered by the exception dispatcher, never by flow:
        # the clause walk must stop at the first entry-reachable block, or
        # a funclet whose tail re-joins the main flow drags the WHOLE rest
        # of the method into the clause (ScriptableRenderer.Execute: the
        # ret-close finally's body was the entire remaining ~300 lines).
        stop = {seh['close']} | set(self.reach)
        previous = getattr(self, '_seh_in_clause', False)
        self._seh_in_clause = True
        try:
            if 'cleanup' in seh:
                sub.extend(seh['cleanup'])
            else:
                # Two protected ranges can share a native handler. Its
                # return belongs to both, even if their normal joins differ.
                shared = seh['kind'] == 'catch' and any(
                    r is not seh and r['pad'] == seh['pad'] for r in self._seh_regions)
                if not shared or not self._return_path(blocks, seh['pad'], sub, shared_catch=True):
                    self._seq(blocks, seh['pad'], stop, set(), sub, depth + 1)
                if 'next_catch' in seh:
                    pad, name = seh['next_catch']
                    sub.extend(['}', 'catch (%s)' % name, '{'])
                    self._seq(blocks, pad, stop, set(), sub, depth + 1)
        finally:
            self._seh_in_clause = previous
        if seh['kind'] == 'finally' and sub and sub[-1] == 'return;':
            sub.pop()
        if self._bstack:
            self._bstack.pop()
        out.append('}')
        ct = seh.get('catch_type')
        if seh['kind'] == 'finally':
            out.append('finally')
        elif ct:
            out.append('catch (%s)' % ct)
        else:
            out.append('catch')
        out.append('{')
        self._brace_push('catch')
        out.extend(sub)
        out.append('}')
        if 'finally_body' in seh:
            out.extend(['finally', '{', *seh['finally_body'], '}'])
        self._brace_pop(blocks, out, depth)
        seh['clause_end'] = len(out)

    # ------------------------------------------------------------------
    # region-stack: self._seh_regions is outer-to-inner ordered (a wider
    # [tryLow,tryHigh] state range is never nested inside a narrower one --
    # see Il2Cpp._eh4_regions). Opens walk outer-to-inner so an outer `try {`
    # always precedes an inner one recorded at the same block; closes walk
    # the reverse (inner-to-outer) so an inner `}` always precedes the
    # outer's, matching how nested clauses must brace.
    def _seh_open_here(self, cur, out):
        for seh in self._seh_regions:
            if cur == seh['open'] and not seh['opened']:
                seh['opened'] = True
                out.extend(seh.get('prefix', ()))
                seh['try_idx'] = len(out)
                seh['try_out'] = out
                out.append('try')
                out.append('{')
                self._bstack.append('try')
                seh['brace_pos'] = len(self._bstack)

    def _seh_close_one(self, seh, blocks, out, depth):
        """Common close path for `_seh_close_here`/`_seh_close_all_open`/
        `_seh_close_sublist`: emit the `} catch/finally` clause when the
        try's own brace is (or is about to be) the innermost open brace --
        otherwise, when the close fired inside a fork/loop/case frame (an
        `if`/`else` body, a `while` body, a switch-case body), defer it to
        `_flush_pclose` at that frame's closing `}`. Without the deferral,
        the clause landed in the MIDDLE of another statement's braces and
        rendered `try { } else { }` / `try { } if (...)` -- invalid C# at
        1,026 sites tree-wide (try-with-bad-follower scan), the deeper part
        invisible to the per-file brace audit because every brace still
        pairs up."""
        seh['closed'] = True
        if seh.get('clause_end'):
            return
        if (self._bstack and len(self._bstack) > seh.get('brace_pos', 0)) \
                or seh.get('try_out') is not out:
            # deferred: the try's own brace is not (or not in THIS buffer)
            # the innermost open brace -- emit when the owning walk pops
            # down to `brace_pos` (_flush_pclose). A cross-buffer close
            # (try opened in the main method list, closed while a switch-
            # case sub-walk runs in a scratch list) must NOT emit here:
            # the clause would close the try at the wrong nesting depth
            # (d__100.MoveNext: finally mid-switch, `} finally {` inside
            # the case body).
            self._pclose.append(seh)
        else:
            self._seh_emit_clause(blocks, out, depth, seh)

    def _flush_pclose(self, blocks, out, depth):
        """Emit deferred closes whose try-brace has become the innermost
        open brace again (every enclosing fork/loop brace was popped).
        The queue is NOT popped FIFO: an outer region's close can fire
        before an inner one (FocusController.SwitchFocus: the inner
        region's close fires mid-else-arm, while the outer ret-close
        deferred earlier), so the matching entry is found by brace depth
        -- emitting front-to-back only works when deferrals arrive in
        postorder, which ehdata close blocks do not guarantee."""
        while True:
            hit = -1
            for i, seh in enumerate(self._pclose):
                if seh.get('brace_pos') == len(self._bstack):
                    hit = i
                    break
            if hit < 0:
                return
            seh = self._pclose.pop(hit)
            self._seh_emit_clause(blocks, out, depth, seh)

    def _seh_close_top_try(self, blocks, out, depth):
        """An arm walk returned with an unclosed `try` frame on top of the
        brace stack (its close block lives on a loop-exit arm the walk
        rendered as a bare `break;`, e.g. WorkStealingQueue.LocalPop):
        close it here, before the fork emits its own closing `}` --
        otherwise the fork's `_brace_pop` eats the `try` frame and the
        finally clause lands after the enclosing `}` (rendered
        `} finally` unbracketed). A Fix-A-hoisted try is skipped: its
        close lives past the join and the join leg continues inside it."""
        if not self._bstack or self._bstack[-1] != 'try':
            return
        for seh in reversed(self._seh_regions):
            if seh.get('opened') and not seh.get('closed') \
                    and seh.get('brace_pos') == len(self._bstack) \
                    and seh.get('try_out') is out \
                    and not seh.get('hoisted'):
                self._seh_close_one(seh, blocks, out, depth)
                return

    def _brace_push(self, tag):
        self._bstack.append(tag)

    def _brace_pop(self, blocks, out, depth):
        """Pop one open frame and flush any region close deferred to it.
        A LIVE `try` frame on top (its region never reached its close
        block -- SocketNativeSource.ReceiveLoop: the try sits inside a
        `while (true)` whose body walk abandons at the header and the
        close only fires on the post-loop continuation) is closed HERE,
        so its clause lands at its own `}`, not after the loop's --
        except a Fix-A-hoisted try, whose close lives past the join and
        must stay open for the join leg."""
        if self._bstack:
            if self._bstack[-1] == 'try':
                self._seh_close_top_try(blocks, out, depth)
            self._bstack.pop()
        self._flush_pclose(blocks, out, depth)

    def _brace_pop_silent(self):
        """Pop a frame whose `}` closed but where a deferred close must NOT
        land (the if-fork of an if/else: the `else` is still to come)."""
        if self._bstack:
            self._bstack.pop()

    def _seh_close_here(self, cur, blocks, out, depth):
        for seh in reversed(self._seh_regions):
            if seh['opened'] and not seh['closed'] and cur == seh['close']:
                self._seh_close_one(seh, blocks, out, depth)

    def _arm_reach(self, blocks, start, stop):
        """Blocks walkable from `start` without crossing `stop` -- the
        conservative superset of what an arm sub-walk can touch, used to
        decide whether a try's open block lies inside a fork arm (Fix A:
        region opens in an arm but closes beyond the join must have its
        `try` hoisted above the fork, or the arm's brace pop eats it)."""
        if start < 0:
            return set()
        seen = {start}
        stack = [start]
        while stack:
            x = stack.pop()
            if x in stop:
                continue
            for s in blocks[x].succs:
                if s >= 0 and s not in seen:
                    seen.add(s)
                    stack.append(s)
        return seen

    def _seh_close_overdue(self, blocks, out, depth, from_bid, stop=None):
        """Close open regions a walk is abandoning without reaching their
        close block: the `cur in stop` early return fires for every fork-
        join J, but a region whose close block lies BEYOND J (or in dead
        code never walked -- e.g. an ehdata close landing on the `abort`
        tail after a ret) is left open, and the fork arm's `_brace_pop`
        then pops the stray `try` frame instead of its own `if` (the
        TryAdjustYear class: clause emitted after the method's final `}`,
        rendered `} catch` unbracketed). Close only when the close block
        is unreachable from `from_bid` here -- a region whose close is
        reachable past the join legitimately continues once the parent
        walk resumes at `cur`. `stop` (when given) is the abandoning
        walk's stop set: a close only reachable by crossing a stop block
        (a loop back-edge through the header) is NOT legitimately
        reachable -- the walk can never get there (the WorkSteakingQueue.
        LocalPop class: try opened right after a loop-header fork, close
        only reachable via the header it abandoned)."""
        if not self._seh_regions:
            return
        seen = self._arm_reach(blocks, from_bid, stop or ())
        for seh in reversed(self._seh_regions):
            if seh.get('opened') and not seh.get('closed') \
                    and seh.get('try_out') is out:
                # only close a region that is currently the DEEPEST brace
                # frame: one sitting under an open fork frame is closed by
                # that frame's pop+flush once the walk returns -- closing
                # it here defers it into _pclose and the flush fires at
                # the WRONG arm boundary (a Fix-A-hoisted try whose close
                # lives past the join must stay open for the join leg).
                if seh.get('brace_pos') != len(self._bstack):
                    continue
                cb = seh.get('close')
                if cb is None or cb not in seen:
                    self._seh_close_one(seh, blocks, out, depth)

    def _seh_close_all_open(self, blocks, out, depth):
        """A `return`/stop/abort point inside one or more open tries closes
        all of them (innermost first) -- the walk is leaving the region
        without reaching its recorded close block. Inside a CLAUSE walk
        (this method re-walking the pads of another region) only the
        deepest open frame is closed: an outer region whose try-brace
        lies under the clause's frames must survive to the end of the
        main walk, or its clause is deferred and flushed between the
        clause's `}`s (UIElementsUtility.DoDispatch: the outer ret-close
        finally landed inside the inner finally's body)."""
        for seh in reversed(self._seh_regions):
            if seh['opened'] and not seh['closed']:
                if getattr(self, '_seh_in_clause', False) \
                        and seh.get('brace_pos') < len(self._bstack):
                    continue
                self._seh_close_one(seh, blocks, out, depth)

    def _seh_close_sublist(self, sub, blocks, depth):
        """A goto-target sublist or switch-case body that opened a try must
        close it before merging into the parent output, or the recorded
        index points into a list nobody will repair."""
        for seh in reversed(self._seh_regions):
            if seh.get('opened') and not seh.get('closed') and seh.get('try_out') is sub:
                self._seh_close_one(seh, blocks, sub, depth)

    def _block_of_va(self, va, blocks):
        """Block id whose instruction range contains `va` (leader-only
        `bmap`/`ip2bid` won't have it directly -- ehdata try-state
        boundaries land wherever the compiler put them, not at our
        branch-derived block leaders)."""
        starts = self._seh_starts
        import bisect as _bi
        i = _bi.bisect_right(starts, (va, float('inf'))) - 1
        if i < 0:
            return None
        _, bid = starts[i]
        b = blocks[bid]
        if b.insns and b.insns[0].ip <= va < b.insns[-1].next_ip:
            return bid
        return None

    def _forward_empty(self, blocks):
        """Route edges around blocks that carry nothing but an unconditional
        jump; they only exist to host a label nobody needs to see."""
        boundaries = set(getattr(self, '_pad_bids', ()))
        for region in (getattr(self, 'eh', None) or {}).get('regions') or ():
            for edge in ('start', 'end', 'end1'):
                boundaries.add(self.ip2bid.get(region[edge]))

        def skip_to(bid, seen):
            while True:
                b = blocks[bid]
                if b.bid in seen or bid in boundaries or b.is_entry or b.stmts or b.cond is not None \
                        or b.ret is not None or not b.term or b.term[0] not in ('jmp', 'fall'):
                    return bid
                nxt = b.term[1]
                if nxt < 0 or nxt == bid:
                    return bid
                if (bid, nxt) in self.phi_copies:
                    return bid
                seen.add(bid)
                bid = nxt

        changed = False
        for b in blocks:
            # Switch slots point at original IPs and must agree with the CFG.
            if not b.succs or b.switch_targets:
                continue
            new = []
            for s in b.succs:
                t = skip_to(s, {b.bid}) if s >= 0 else s
                if t != s and (b.bid, s) in self.phi_copies:
                    t = s      # keep the edge that carries the phi copies
                if t != s:
                    changed = True
                new.append(t)
            if new != b.succs:
                b.succs = []
                for t in new:
                    if t not in b.succs:
                        b.succs.append(t)
                if b.term:
                    k = b.term[0]
                    if k in ('jmp', 'fall'):
                        b.term = (k, new[0])
                    elif k == 'jcc':
                        b.term = ('jcc', new[0] if len(new) > 0 else -1,
                                  new[1] if len(new) > 1 else -1)
        if not changed:
            return
        # jcc with both edges collapsed to the same block is not a branch anymore
        for b in blocks:
            if b.term and b.term[0] == 'jcc' and b.term[1] == b.term[2] >= 0:
                # Both successors coincide, but the predicate may still throw.
                if b.cond and not self._discardable(mask_literals(b.cond, False)[0]):
                    b.stmts.extend(['if (%s)' % b.cond, '{', '}'])
                b.term = ('jmp', b.term[1])
                b.cond = None
        for b in blocks:
            b.preds = []
        for b in blocks:
            for s in b.succs:
                if 0 <= s < len(blocks):
                    blocks[s].preds.append(b.bid)
