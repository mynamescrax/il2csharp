from il2cpp.prelude import *  # noqa: F401,F403
if HAVE_ICED:
    from iced_x86 import RegisterExt
    from il2cpp.lifter.aggregates import _VECTOR_MOVES
    from il2cpp.dec.ifaceprune import _dead_at, _gpr_writes
    from il2cpp.dec.typechecks import checked_array_store, checked_unbox, class_receiver_loads, hierarchy_test, null_guard
from il2cpp.cfg import Block, _Sink
from il2cpp.common import reachable
from il2cpp.lifter.integer import _LONG_TY
from il2cpp.array_origin import array_byte_offsets, array_cursor
from il2cpp.expr import Expr, next_value_name, _FLAGS_KEY, _INT_TY, _merge_arr_proof, acc_get
from il2cpp.expr import _tile_proof_for, same_value
from il2cpp.text import imm_of, mask_literals, reg_name, sdisp, sub_code
from il2cpp.runtime.meta import IMM_OPS
from il2cpp.x64 import VOLATILE, compare_text
from il2cpp.shared_field import saved_fp_consumers
from il2cpp.shared_coroutine import coroutine_null_test
from il2cpp.sret_copy import copied_sret_before_getter, copied_sret_return
from il2cpp.simd_getter import keep_scalars, snapshot_plans
from il2cpp.simd_return import capture_return, emit_return, return_plans
from il2cpp.ref_vectors import fold_ref_vectors
from il2cpp.vector_field_copy import copy_via_getter, vector_field_getter
from il2cpp.decrement_getter import decrement_body
from il2cpp.module_getter import signed_module_slots
from il2cpp.module_curve import emit_update, fixed_frame, fold_update, probed_frame
from il2cpp.converted_module import conversion_uses
from il2cpp.copied_getter import array_fill_sites, mixed_copy_stores, write_snapshot
from il2cpp.curve_join import joined_updates
from il2cpp.curve_bridge import prefixes_before_join
from il2cpp.reparent import bind_array_operand, hierarchy_sites
from il2cpp.aggregate_apply import application_sites, application_step
from il2cpp.material_setter import assignment as material_assignment, material_sites, snapshot as material_snapshot
from il2cpp.inline_task import inline_tasks, emit_kickoff
from il2cpp.joined_sret import joined_srets, copied_argument
from il2cpp.indexed_binary import binary_sites, binary_use, echo_at, store_value, unary_argument
from il2cpp.checked_element import element_sites,element_step
from il2cpp.parent_lookup import parent_lookup_sites
from il2cpp.closed_lookup import closed_lookup_sites
from il2cpp.scalar_snapshot import scalar_sites,capture_field

class _AnalyzeMixin:
    def _analyze(self, m, td, blocks):
        """An unseen back edge only provisionally agrees with the other inputs.
        Retry with explicit merge variables for each disproved assumption."""
        forced = {}
        terms = [b.term for b in blocks]
        for _ in range(8):
            retry = self._analyze_pass(m, td, blocks, forced)
            if not retry:
                return
            forced.update(retry)
            self._var_types.clear()
            for b, term in zip(blocks, terms):
                b.term = term
                b.stmts = []
                b.cond = b.ret = b.switch_idx = b.end_state = None
        raise IncompleteLift('loop values did not converge at %#x' % m.addr)

    def _analyze_pass(self, m, td, blocks, forced):
        L = self.L
        L._saved_fp_consumers = saved_fp_consumers(blocks)
        from il2cpp.saved_ref import saved_references,parked_properties
        L._saved_references=saved_references(L,blocks)
        L._saved_references.update(parked_properties(L,m,blocks,self._pad_bids))
        from il2cpp.array_header import header_sites
        headers,header_calls=header_sites(L,m,blocks,self._pad_bids)
        L._saved_references.update(header_calls)
        from il2cpp.array_member import checked_ref_elements
        checked_ref_loads=checked_ref_elements(L,m,blocks,self._pad_bids)
        from il2cpp.indexed_lookup import fixed_lookup_elements
        checked_ref_loads.update(fixed_lookup_elements(L,m,td,blocks,self._pad_bids))
        scalar_fields,scalar_getters=scalar_sites(L,m,td,blocks,self._pad_bids)
        from il2cpp.parked_scalar_pair import scalar_pairs
        paired_fields, paired_calls = scalar_pairs(L, m, td, blocks, self._pad_bids)
        scalar_fields.update(paired_fields)
        scalar_getters.update(paired_calls)
        from il2cpp.accessor_chain import reacquired_accessors
        chain_fields,chain_getters=reacquired_accessors(L,m,td,blocks,self._pad_bids)
        scalar_fields.update(chain_fields);scalar_getters.update(chain_getters)
        from il2cpp.sret_value import copied_values,bind_value
        paired_fields,value_loads=copied_values(L,m,td,blocks,self._pad_bids)
        for ip,row in paired_fields.items():scalar_fields.setdefault(ip,row)
        from il2cpp.field_remainder import field_divisions,division_step
        divisions=field_divisions(L,m,blocks,self._pad_bids)
        from il2cpp.boxed_quotient import boxed_divisions, apply_division
        boxed = boxed_divisions(L, m, blocks, self._pad_bids)
        from il2cpp.dispatch_fields import dispatch_fields,bind_dispatch_field
        dispatch_reads=dispatch_fields(L,m,blocks,self._pad_bids)
        from il2cpp.packed_call import packed_calls,apply_packed_call
        packed_sites=packed_calls(L,m,td,blocks,self._pad_bids)
        from il2cpp.toggle import toggle_sites,bind_toggle
        toggles=toggle_sites(L,m,blocks,self._pad_bids,dispatch_reads)
        vector_getter = vector_field_getter(L,m) if len(blocks)==1 and len(blocks[0].insns)==6 and not self._pad_bids else None
        dec_getter = decrement_body(L,m) if len(blocks)==1 and len(blocks[0].insns)==3 and not self._pad_bids else None
        # _rpo appends the unreachable tail (the EH pads, entered only by the
        # exception dispatcher) after the reachable order, so they lift too
        rpo = self._rpo(blocks)
        self.rpo = rpo
        # batch 38: _bind's cross-block render-site rewrite needs the
        # CFG (reachable-from-the-declaration check); blocks[bid] and
        # Block.bid line up by construction
        L._blocks, L.skip_ips = blocks, self.skip_ips
        element_plans=element_sites(L,m,blocks,self._pad_bids)
        result_homes,result_copies,L._joined_getters=joined_srets(L,m,blocks,self._pad_bids)
        kickoffs,owner_loads,task_getters,task_zeroes = inline_tasks(L,m,td,blocks,self.eh)
        kickoff_values = {}
        L._array_module_frames = {}
        L._single_array_allocs, L._single_array_counts = array_fill_sites(L, blocks, self._pad_bids, m)
        L._single_array_allocs.update(getattr(self, '_once_calls', ()))
        applications,fresh_app,parked_counts=application_sites(L,m,blocks,self._pad_bids)
        from il2cpp.forked_index import forked_indices
        applications.update(forked_indices(L,m,blocks,self._pad_bids,scalar_getters))
        from il2cpp.inline_static_guard import checked_statics
        for ip,action in checked_statics(L,m,blocks,self._pad_bids).items():applications.setdefault(ip,action)
        L._single_array_counts.update(parked_counts);app_values={}
        L._signed_module_slots = signed_module_slots(L, blocks)
        module_frame = probed_frame(L, m, blocks, self._pad_bids)
        L._converted_modules = conversion_uses(L,blocks,fixed_frame(L,m,blocks,self._pad_bids,immediate=True))
        L._module_tail_insns = None
        curve_arms, curve_joins = joined_updates(L, m, td, blocks, module_frame)
        curve_prefixes, curve_refs = prefixes_before_join(L, m, td, blocks, module_frame, curve_arms)
        L._hierarchy_bindings, L._reparent_sites = hierarchy_sites(L, m, blocks, self._pad_bids)
        L._parent_lookup_sites,L._parent_lookup_windows = parent_lookup_sites(L.il,blocks,self._pad_bids)
        (L._component_lookups,L._material_sites,L._material_captures,L._material_reads) = material_sites(L,m,blocks,self._pad_bids)
        L._component_lookups.update(L._parent_lookup_sites)
        L._ordinary_lookups=set()
        lookup_producers={};L._lookup_conversions={};field_inputs={};L._lookup_field_origins={};previous_inputs={};virtuals={}
        L._previous_lookup={}
        for ip,lookup in closed_lookup_sites(L,m,blocks,self._pad_bids,producers=lookup_producers,conversions=L._lookup_conversions,element_loads=checked_ref_loads,field_inputs=field_inputs,previous_inputs=previous_inputs,virtuals=virtuals).items():
            if ip not in L._component_lookups:
                if ip in field_inputs:
                    load,row=field_inputs[ip]
                    if load in self.skip_ips or scalar_fields.get(load,row)!=row:continue
                    scalar_fields[load]=row;L._lookup_field_origins[ip]=load
                L._component_lookups[ip]=lookup;L._ordinary_lookups.add(ip)
                if ip in previous_inputs:L._previous_lookup[ip]=previous_inputs[ip]
        from il2cpp.virtual_edges import terminal_homes
        from il2cpp.inherited_guard import inherited_guards
        for ip,row in inherited_guards(L,m,blocks,self._pad_bids,virtuals).items():
            if ip not in applications:scalar_fields.setdefault(ip,row)
        L._terminal_virtuals=terminal_homes(L,m,blocks,self._pad_bids,virtuals)
        nested_fields={}
        for _,_,_,fields in L._terminal_virtuals.values():
            prev=None
            if any(ip in self.skip_ips for ip,_,_ in fields):continue
            for ip,name,ty in fields:
                if prev is None:scalar_fields[ip]=('this.'+name,ty)
                else:nested_fields[ip]=(prev,name,ty)
                prev=ip
        L._snapshot_srets, packed_loads, snapshot_getters = snapshot_plans(L, td, blocks, self._pad_bids)
        for site,_ in element_plans.values():L._snapshot_srets.update((*site.getters,site.rotate))
        from il2cpp.echo_field import echo_stores, emit_copy
        echo_fields = echo_stores(L, m, td, blocks, self._pad_bids)
        L._snapshot_srets.update(plan[0] for plan in echo_fields.values())
        from il2cpp.split_field import split_field_sites, split_step
        split_fields=split_field_sites(L,m,td,blocks,self._pad_bids)
        L._snapshot_srets.update(plan[1] for plan in split_fields.values() if plan[0]=='first')
        binary_reads,binary_stores,binary_uses=binary_sites(L,m,blocks,self._pad_bids)
        L._snapshot_srets.update(binary_reads.values());L._snapshot_srets.update(v[0] for v in binary_uses.values())
        binary_values={}
        packs, extra_srets = return_plans(L, m, blocks, self._pad_bids, snapshot_getters)
        L._snapshot_srets.update(extra_srets)
        from il2cpp.scaled_projection import project_sites,project_result
        projections=project_sites(L,m,td,blocks,self._pad_bids)
        L._snapshot_srets.update(p[0] for p in projections.values())
        L._snapshot_srets.update(fresh_app)
        from il2cpp.saved_binary import binary_arguments,save_echo,call_binary
        saved_reads,saved_calls=binary_arguments(L,m,blocks,self._pad_bids);saved_values={}
        L._snapshot_srets.update(ip for ip,ty,home in saved_reads.values())
        L._ref_array_pads = self._pad_bids
        from il2cpp.low_byte_test import mask_sites, predicate
        masks, mask_calls = mask_sites(L, m, blocks, self._pad_bids)
        from il2cpp.scalar_ratio import ratio_sites, ratio_step
        ratios, ratio_calls = ratio_sites(L, m, td, blocks, self._pad_bids)
        from il2cpp.terminal_effect import terminal_effects
        terminal_actions = terminal_effects(L, m, td, blocks, self._pad_bids)
        from il2cpp.unsigned_field import field_bounds, sample_bound
        bounds = field_bounds(L, m, td, blocks, self._pad_bids)
        from il2cpp.sampled_return import sampled_returns
        output_samples = sampled_returns(L, m, td, blocks, self._pad_bids)
        from il2cpp.saved_decision import decision_sites,apply_decision,continue_decision
        decisions,decision_calls=decision_sites(L,m,td,blocks,self._pad_bids)
        from il2cpp.null_argument import null_sites
        arg_nulls=null_sites(L,m,blocks,self._pad_bids)
        from il2cpp.saved_float_flags import comparison_sites,save_comparison
        float_flags=comparison_sites(L,m,td,blocks,self._pad_bids)
        from il2cpp.cas_retry import retry_sites
        retries = retry_sites(L,m,td,blocks,self._pad_bids)
        from il2cpp.string_ratio import string_ratios,string_score
        string_scores,metric_calls=string_ratios(L,m,td,blocks,self._pad_bids)
        from il2cpp.joined_barrier import joined_marks,store_witness
        marks,mark_calls,mark_writes=joined_marks(L,m,td,blocks,self._pad_bids)
        mark_values=set()
        from il2cpp.reference_cells import ref_loads,read_cell
        cells=ref_loads(L,m,td,blocks,self._pad_bids)
        from il2cpp.string_length_bound import bound_sites,difference_sites
        length_bounds=bound_sites(L,m,blocks,self._pad_bids)
        length_differences=difference_sites(L,m,blocks,length_bounds)
        from il2cpp.two_lane_scale import operand_samples
        scale_operands,shared_divisors=operand_samples(L,m,td,blocks,self._pad_bids)
        from il2cpp.parked_destination import destination_reads
        parked_destinations=destination_reads(L,m,td,blocks,self._pad_bids)
        from il2cpp.guarded_ref_alias import compared_fields
        alias_reads=compared_fields(L,m,td,blocks,self._pad_bids)
        from il2cpp.sampled_vector_math import vector_polls,unordered_component
        vector_scales,component_bounds=vector_polls(L,m,td,blocks,self._pad_bids)
        for ip,row in vector_scales.items():
            if ip not in self.skip_ips and ip not in applications and ip not in dispatch_reads:scalar_fields.setdefault(ip,row)
        from il2cpp.buffered_dispatch import buffered_receivers
        buffered_fields=buffered_receivers(L,m,td,blocks,self._pad_bids)
        if not any(ip in self.skip_ips or ip in applications or ip in owner_loads or ip in dispatch_reads or ip in nested_fields or ip in scalar_fields for ip in buffered_fields):
            scalar_fields.update(buffered_fields)
        from il2cpp.sampled_membership import membership_samples
        map_fields,map_calls=membership_samples(L,m,td,blocks,self._pad_bids)
        if not any(ip in self.skip_ips or ip in applications or ip in dispatch_reads or ip in owner_loads or ip in nested_fields or scalar_fields.get(ip,row)!=row for ip,row in map_fields.items()):
            scalar_fields.update(map_fields);scalar_getters.update(map_calls)
        self.phi_pre = {}
        L._aggregate_phi_sources = {}
        L._aggregate_phi_types = {}

        from il2cpp.sampled_element import sampled_elements
        sampled_fields = sampled_elements(L, m, td, blocks, self._pad_bids)
        if all(ip not in scalar_fields and ip not in owner_loads and ip not in dispatch_reads and
               ip not in applications and ip not in self.skip_ips and ip not in nested_fields for ip in sampled_fields):
            dispatch_reads.update(sampled_fields)

        from il2cpp.truth_element import checked_elements, park_element
        truth_fields, truth_reads = checked_elements(L,m,td,blocks,self._pad_bids)
        from il2cpp.parked_array_loop import parked_arrays
        truth_fields.update(parked_arrays(L,m,td,blocks,self._pad_bids))
        if any(ip in applications or ip in dispatch_reads or ip in scalar_fields or ip in owner_loads or
               ip in nested_fields or ip in self.skip_ips for ip in (*truth_fields,*truth_reads)):
            truth_reads = {}
        else:
            for ip,(field,ty,kind) in truth_fields.items():
                load=next(i for b in blocks for i in b.insns if i.ip==ip)
                applications[ip]=('field_value',(field,ty),reg_name(load.op0_register),kind)
        from il2cpp.precall_addend import addend_sites
        old_fields,old_calls=addend_sites(L,m,td,blocks,self._pad_bids)
        if (not set(old_fields).intersection(self.skip_ips) and
                not any(ip in scalar_fields or ip in applications or ip in dispatch_reads or ip in owner_loads or ip in nested_fields for ip in old_fields) and
                not any(ip in self.skip_ips or ip in scalar_getters and scalar_getters[ip]!=mi for ip,mi in old_calls.items())):
            scalar_fields.update(old_fields);scalar_getters.update(old_calls)
        consumed_ips = set()
        checked_selects = getattr(self, '_checked_selects', {})
        capture = getattr(self, '_captured_receiver', None)

        receiver_loads = class_receiver_loads(blocks, self.skip_ips)
        cursor_steps, class_checks, class_selects = {}, {}, {}
        success_only = set()
        frames = {}
        frame_edges = []

        def fresh_regs():
            frames.clear()
            frame_edges.clear()
            cursor_steps.clear()
            class_checks.clear()
            class_selects.clear()
            success_only.clear()
            L._lookup_field_values={}
            L._checked_element_getters={}
            binary_values.clear()
            kickoff_values.clear()
            L._ref_array_loads = dict(checked_ref_loads)
            L._snapshot_ref_elements = checked_ref_loads.keys()
            app_values.clear()
            L._ref_array_elements = set()
            consumed_ips.clear()
            L._seed_registers(m, td)
            L._parked_getter_values=set()
            L._terminal_actions=terminal_actions
            L._length_bounds=length_bounds
            L._length_differences=length_differences
            L._cas_retry_sites = retries
            L._arg_nulls=arg_nulls
            L._decision_calls=decision_calls
            L._sample_call_sites = dict(mask_calls)
            L._sample_call_sites.update(ratio_calls)
            L._sample_call_sites.update(mark_calls)
            mark_values.clear()
            L._sample_call_sites.update(metric_calls)
            L._sample_call_values = {}
            L._module_reads.update(L._sample_call_sites)
            L._module_reads.update(output_samples)
            L._module_reads.update(scalar_getters)
            L._module_reads.update(parked_destinations)
            L._scale_operands=scale_operands
            L._module_reads.update(shared_divisors)
            L._module_reads.update(lookup_producers)

        narrowed = {}

        def narrow_null_edge(b, preds):
            if len(b.preds) != 1 or len(preds) != 1:
                return
            guard = null_guard(preds[0], self.skip_ips)
            if not guard or guard[1] != b.bid or not L._is_ref_elem(guard[0].ty):
                return
            for reg, value in L.regs.items():
                if value is guard[0] and not reg.startswith('!'):
                    null = Expr('null', value.ty, 'null')
                    L.regs[reg] = null
                    if value.text in L._param_names and value.text not in L._ref_params:
                        narrowed[null] = value, b

        def flag_state():
            return L.flags, L._flags_mn, L._flags_width, L._flags_inputs

        def restore_frame(b):
            # RPO neighbors can be sibling paths, even different epilogues.
            # Only restore named slot values and aliases common to all paths.
            if b.is_entry:
                frame_edges.extend((b, p, 0, None, False) for p in b.preds if p >= 0)
                return
            states = [frames[p] for p in b.preds if p in frames]
            L._dynamic_rsp = any(state[6] for state in states)
            if states:
                L.rsp_delta, L._rbp_delta = states[0][:2]
                if any(state[1] != L._rbp_delta for state in states[1:]):
                    L._rbp_delta = None
                # Different stackalloc sizes can converge through many blocks.
                # Only fixed-frame homes are valid until RSP is restored.
                if any(state[0] != L.rsp_delta for state in states[1:]):
                    L._dynamic_rsp = True
                if L._dynamic_rsp and L._rbp_delta is None:
                    raise IncompleteLift('inconsistent stack depth at %#x' % b.insns[0].ip)
                L._rbp_frame = L._rbp_delta is not None
            elif b.bid in self._pad_bids and 0 in frames:
                L.rsp_delta, L._rbp_delta = frames[0][:2]
                L._rbp_frame = L._rbp_delta is not None
            if not states or len(states) != len(b.preds):
                frame_edges.extend((b, p, L.rsp_delta, L._rbp_delta, L._dynamic_rsp)
                                   for p in b.preds if p not in frames)
                L.stack_values, L.addr_of, L._sret_home_buf, L._ctor_slots = {}, {}, {}, set()
                return
            def common(index):
                values = states[0][index]
                if len(states) == 1:
                    return values.copy()
                return {k: v for k, v in values.items() if all(s[index].get(k) == v for s in states[1:])}

            L.stack_values, L.addr_of, L._sret_home_buf = common(2), common(3), common(4)
            L._ctor_slots = set.intersection(*(s[5] for s in states))

        def exec_block(b, dry):
            restore_frame(b)
            division_values={}
            decision_values={}
            split_values={}
            ratio_values={}
            element_plan=element_plans.get(b.bid);element_values={}
            L.out = _Sink(b)
            L.dry = dry
            L._jcc_flags = None
            L._cast_narrow = {}
            if class_checks:
                for pred in b.preds:
                    if pred in class_checks:
                        obj, ty, _, hit = class_checks[pred]
                        # A C# reference cast accepts null, too. No other
                        # incoming edge may bypass the successful type test.
                        if hit == b.bid and all(p == pred or p >= 0 and
                                null_guard(blocks[p], self.skip_ips) == (obj, b.bid) for p in b.preds):
                            L._cast_narrow[obj] = ty
            copied_until = -1
            mask_condition = None
            field_bound = None
            saved_compare = None
            receiver_stores = {}
            joined_echo = None
            finish_spill = None
            unary_store = None
            packed_homes = {}
            packed_return = {}
            for idx, ins in enumerate(b.insns):
                if ins.ip in result_homes:
                    ins=ins.copy();ins.memory_displacement=result_homes[ins.ip]
                # the branch/return/jmp handlers below render at THIS
                # instruction's ip but run here, not through L._insn;
                # without this their note_use counts under the previous
                # instruction's ip and the same-ip guard eats it (the
                # flags-cond duplicate, batch 37)
                L._cur_ip = ins.ip
                if b.switch_snap_ip is not None and ins.ip == b.switch_snap_ip:
                    e = L.regs.get(b.switch_idx_reg)
                    b.switch_idx = L._materialize(e, 160) if e and e.text and not e._unk else None
                if idx <= copied_until or ins.ip in self.skip_ips or ins.ip in consumed_ips:
                    continue
                if capture and ins.ip in capture[:2]:
                    # The EH continuation's register file isn't the parent's.
                    # Both RDI definitions carry the *same local*, initialized
                    # at the native field read. Never inline a later field read
                    # across the intervening calls or into the iterator factory.
                    if ins.ip == capture[0]:
                        L.emit(ins.ip, 'var %s = %s;' % (snapshot, acc_get('this.<>4__this')), None)
                    L.regs['RDI'] = Expr(snapshot, capture[2], 'obj')
                    continue
                mn = ins.mnemonic
                if (idx == 0 and b.term == ('ret',) and mn in (Mnemonic.MOV, Mnemonic.MOVZX, Mnemonic.MOVSX) and
                        ins.op1_kind == OpKind.MEMORY and not ins.memory_index and not ins.has_segment_prefix and
                        RegisterExt.is_gpr64(ins.memory_base) and ins.memory_displacement < 0x10000 and
                        not self._pad_bids and getattr(dict.get(L.regs, reg_name(ins.memory_base)), 'kind', None) == 'null'):
                    # Windows reserves the low 64 KiB. This path terminates at
                    # the first instance read, before the nominal epilogue.
                    L.emit(ins.ip, 'throw new System.NullReferenceException();', None)
                    if not dry:
                        b.term, b.ret = ('abort',), None
                    break
                if idx == 0 and mn == Mnemonic.MOV and len(b.insns) == 6 and not self._pad_bids:
                    mismatch = checked_array_store(L, blocks, b, self.skip_ips)
                    if mismatch is not None:
                        if mismatch:
                            b.cond = mismatch
                        else:
                            success_only.add(b.bid)
                        L.flags = None
                        break
                if (mn == Mnemonic.MOV and len(b.insns) - idx in (4, 5) and
                        b.insns[-1].mnemonic == Mnemonic.JNE and not self._pad_bids and
                        (b.insns[-2].memory_displacement == 0x40 or b.insns[-3].memory_displacement == 0x40)):
                    unbox = checked_unbox(L, blocks, b, self.skip_ips, idx)
                    if unbox:
                        value, consumed, returned = unbox
                        L._clobber_call()
                        L._bind(value)
                        if returned:
                            L.regs['RAX'] = value
                        else:
                            ty = value.ty[0], value.ty[1] | (1 << 29)
                            L.regs['RAX'] = Expr('&' + value.text, ty, 'byref')
                        consumed_ips.update(i.ip for i in consumed)
                        success_only.add(b.bid)
                        break
                if b.bid in class_checks:
                    # The comparison was folded into the preceding test.
                    if len(b.insns) == 5:
                        L._insn(b.insns[3], b.insns, 3, None, self.last_ip)
                    L.flags = None
                    break
                if ins.ip in class_selects:
                    obj, ty = class_selects[ins.ip]
                    dst = reg_name(ins.op0_register)
                    zero = dict.get(L.regs, dst)
                    if (zero and not zero._unk and zero.kind == 'int' and zero.text == '0' and
                            dict.get(L.regs, reg_name(ins.op1_register)) is obj):
                        L.regs[dst] = Expr('(%s as %s)' % (obj.text, L.il.type_name(ty)), ty, 'obj')
                        continue
                if (mn == Mnemonic.MOVZX and ins.memory_displacement == 0x130 and
                        (idx == len(b.insns) - 3 or idx == len(b.insns) - 4 and
                         b.insns[-3].mnemonic == Mnemonic.MOV) and not self._pad_bids):
                    proof = hierarchy_test(L, blocks, b, self.skip_ips)
                    if proof:
                        obj, ty, scratch, miss, hit, select, copied = proof
                        if copied:
                            L.regs[reg_name(copied[0])] = copied[1]
                        class_checks[b.term[2]] = obj, ty, miss, hit
                        if select is not None:
                            class_selects[select] = obj, ty
                        if L._cast_narrow.get(obj) == ty:
                            success_only.add(b.bid)
                        for reg in scratch:
                            L.regs.pop(reg_name(reg), None)
                        b.cond = '!(%s is %s)' % (obj.text, L.il.type_name(ty))
                        L.flags = None
                        break
                if ins.ip in cursor_steps:
                    reg, step = cursor_steps[ins.ip]
                    old = L.reg(reg)
                    op = '+' if step > 0 else '-'
                    L.regs[reg] = Expr(f'({old.text} {op} {abs(step)})', _LONG_TY, 'int')
                    continue
                if mn == Mnemonic.MOV and ins.op1_kind in IMM_OPS and ins.immediate(1) == 32 and not self._pad_bids:
                    reads = array_byte_offsets(blocks, b, idx, self.skip_ips)
                    if reads:
                        L._byte_offsets.update(reads)
                        L.regs[reg_name(ins.op0_register)] = Expr('32', _LONG_TY, 'int')
                        continue
                if mn in (Mnemonic.LEA, Mnemonic.ADD) and not self._pad_bids:
                    plan = array_cursor(L, blocks, b, idx)
                    if plan:
                        reg, first, (advance, step), accesses = plan
                        cursor_steps[advance] = reg, step
                        L._cursor_accesses.update(accesses)
                        L.regs[reg] = Expr(str(first), _LONG_TY, 'int')
                        continue
                if ins.ip in decisions and apply_decision(L,ins.ip,decisions[ins.ip],decision_values,self.skip_ips | consumed_ips):continue
                if ins.ip in decision_values and continue_decision(L,ins,decision_values[ins.ip]):continue
                if ins.ip in ratios and ratio_step(L,ins,ratios[ins.ip],ratio_values):continue
                if ins.ip in projections and project_result(L,ins,projections[ins.ip]):
                    copied_until=idx+5
                    continue
                if ins.ip in string_scores and string_score(L,ins,string_scores[ins.ip]):
                    copied_until=idx+11
                    continue
                if ins.ip in marks and all(ip in mark_values for ip in marks[ins.ip]):
                    L.emit(ins.ip,'return;',None)
                    continue
                if ins.ip in cells:
                    read_cell(L,ins,cells[ins.ip]);continue
                if ins.ip in boxed and apply_division(L, boxed[ins.ip]):
                    copied_until = idx + 6
                    continue
                if ins.ip in split_fields and split_step(L,ins,split_fields[ins.ip],split_values):continue
                if ins.ip in echo_fields and emit_copy(L, ins, echo_fields[ins.ip]):continue
                if ins.ip in saved_reads:save_echo(L,saved_reads[ins.ip],saved_values)
                if ins.ip in saved_calls and call_binary(L,ins,saved_calls[ins.ip],saved_values):continue
                if ins.ip in value_loads and ins.ip not in packed_loads and bind_value(L,ins,value_loads[ins.ip]):continue
                if ins.ip in packed_sites and apply_packed_call(L,ins.ip,packed_sites[ins.ip]):
                    copied_until=idx+packed_sites[ins.ip][0]-1;continue
                if ins.ip in toggles and bind_toggle(L,ins,b.insns[idx+3],toggles[ins.ip]):
                    copied_until=idx+3;continue
                # A specialized async kickoff needs the same owner local in
                # its per-pass identity map. Let that producer bind the load.
                if ins.ip in dispatch_reads and ins.ip not in owner_loads and ins.ip not in scalar_fields:
                    bind_dispatch_field(L,ins,dispatch_reads[ins.ip])
                    L._lookup_field_values[ins.ip]=dict.get(L.regs,reg_name(ins.op0_register));continue
                if ins.ip in alias_reads:
                    r,expected,origin,member,ty=alias_reads[ins.ip];value=dict.get(L.regs,r)
                    if (value and not value._unk and value.text==expected and (not origin or L.il._closed_type_key(value.ty)==L.il._closed_type_key(origin))):
                        capture_field(L,ins,(expected+'.'+member,ty));continue
                if ins.ip in nested_fields:
                    source,name,ty=nested_fields[ins.ip];base=dict.get(L.regs,reg_name(ins.memory_base))
                    if base and base is L._lookup_field_values.get(source):
                        capture_field(L,ins,(base.text+'.'+name,ty));L._lookup_field_values[ins.ip]=dict.get(L.regs,reg_name(ins.op0_register));continue
                if ins.ip in divisions and division_step(L,ins,divisions[ins.ip],division_values):continue
                if ins.ip in headers:
                    array=dict.get(L.regs,'RAX')
                    if array is not None and L._captured_arrays.get(headers[ins.ip]) is array:
                        L.flags=(Expr(array.text+'.LongLength',(0,0x0a<<16),'int'),Expr('0',None,'int'))
                        L._flags_mn=Mnemonic.CMP
                        L._flags_width=8
                        continue
                if ins.ip in scalar_fields and ins.ip not in owner_loads:
                    capture_field(L,ins,scalar_fields[ins.ip])
                    L._lookup_field_values[ins.ip]=dict.get(L.regs,reg_name(ins.op0_register));continue
                if element_plan and element_step(L,element_plan,element_values,ins):continue
                if mn==Mnemonic.XOR and idx and b.insns[idx-1].mnemonic==Mnemonic.CALL:
                    unary_store=unary_argument(L,b.insns,idx)
                if unary_store and ins.ip==unary_store[0]:
                    _,off,value=unary_store;store_value(L,ins.ip,off,value)
                    arg=Expr('&'+value.text,value.ty,'ptr');arg._stack_offset=L.rsp_delta+off
                    L.regs['RDX']=arg;unary_store=None;copied_until=idx+1
                    continue
                if ins.ip in binary_reads:
                    origin=binary_reads[ins.ip];value=echo_at(L,origin)
                    if value:binary_values[origin]=value
                if ins.ip in binary_stores:
                    end,src,off=binary_stores[ins.ip]
                    if src in binary_values:
                        finish_spill=end,off,binary_values[src]
                        continue
                if finish_spill and ins.ip==finish_spill[0]:
                    store_value(L,ins.ip,*finish_spill[1:]);finish_spill=None
                    continue
                if ins.ip in binary_uses and binary_use(L,ins,binary_uses[ins.ip],binary_values):
                    copied_until=idx+7
                    continue
                if ins.ip in result_copies:
                    echo=dict.get(L.regs,'RAX')
                    if (echo and echo.kind=='ptr' and re.fullmatch(r'&t\d+',echo.text) and
                            L.il._closed_type_key(echo.ty)==result_copies[ins.ip] and L.slot_types.get(echo.text[1:])==echo.ty):joined_echo=echo
                if idx==5 and joined_echo is not None:
                    copied_argument(L,ins,joined_echo);copied_until=idx+1
                    continue
                if ins.ip in task_zeroes:continue
                if ins.ip in task_getters:
                    member,ty=task_getters[ins.ip];name=L.new_var();L._var_types[name]=ty
                    L.emit(ins.ip,'var %s = %s;'%(name,acc_get(member)),None)
                    for r in (*VOLATILE,*('XMM%d'%n for n in range(6))):L.regs.pop(r,None)
                    value=Expr(name,ty,'obj');L.regs['RAX']=value;kickoff_values[ins.ip]=value
                    L.flags=None;L._fresh_unknowns();continue
                if ins.ip in owner_loads:
                    (field,ty),dst=owner_loads[ins.ip];base=dict.get(L.regs,reg_name(ins.memory_base))
                    if base and not base._unk and base.text=='this' and base.ty and base.ty[0]==td.index:
                        name=L.new_var();L._var_types[name]=ty
                        L.emit(ins.ip,'var %s = %s;'%(name,acc_get(field)),None)
                        value=Expr(name,ty,'obj');L.regs[dst]=value;kickoff_values[ins.ip]=value
                        if scalar_fields.get(ins.ip)==(field,ty) or dispatch_reads.get(ins.ip)==(field,ty,'obj'):
                            L._lookup_field_values[ins.ip]=value
                        continue
                if ins.ip in kickoffs:
                    end=emit_kickoff(L,ins.ip,kickoffs[ins.ip],kickoff_values)
                    if end is not None:
                        copied_until=end
                        continue
                if ins.ip in truth_reads and park_element(L,ins,truth_reads[ins.ip],app_values):continue
                if ins.ip in applications and application_step(L,ins,applications[ins.ip],app_values):continue
                if vector_getter or dec_getter:
                    if mn == Mnemonic.RET and not dry:
                        b.term=('ret',); b.ret=dec_getter or vector_getter[0]
                    continue
                if idx==0 and mn==Mnemonic.MOVSD and not self._pad_bids and copy_via_getter(L,b):
                    copied_until=3
                    continue
                if ins.ip in L._material_captures and material_snapshot(L,ins):
                    continue
                if ins.ip in L._material_sites:
                    stmt = material_assignment(L,ins)
                    if stmt is not None:
                        L.emit(ins.ip,stmt + (' return;' if mn == Mnemonic.JMP else ''),None)
                        for r in (*VOLATILE, *('XMM%d'%n for n in range(6))):
                            L.regs.pop(r,None)
                        L.flags = None; L._fresh_unknowns()
                        continue
                if (L._last_sret and idx and b.insns[idx - 1].ip == L._last_sret[0] and
                        '__ret' in L.slot_types and not self._pad_bids):
                    result = copied_sret_return(L, b.insns, idx)
                    if result:
                        copied_until, name = result
                        L.regs['RAX'] = Expr(name, L.slot_types['__ret'], 'obj')
                        continue
                if mn == Mnemonic.MOVUPS and idx and b.insns[idx-1].mnemonic == Mnemonic.CALL:
                    receiver_stores = mixed_copy_stores(L,b.insns,idx)
                if ins.ip in receiver_stores:
                    write_snapshot(L,ins,receiver_stores[ins.ip])
                    continue
                if ins.ip in curve_refs:
                    (field, ty), dst = curve_refs[ins.ip]
                    name = L.new_var(); L._var_types[name] = ty
                    L.emit(ins.ip,'var %s = %s;' % (name,acc_get(field)),None)
                    L.regs[reg_name(dst)] = Expr(name,ty,'obj')
                    continue
                if ins.ip in curve_arms:
                    arm = curve_arms[ins.ip]
                    copied_until = arm.last
                    emit_update(L, ins, arm.plan, arm.member, arm.edit, arm.setter)
                    continue
                if ins.ip in curve_joins:
                    copied_until = curve_joins[ins.ip]
                    continue
                if module_frame and mn == Mnemonic.CALL:
                    end = fold_update(L, b, idx, module_frame, curve_prefixes.get(ins.ip))
                    if end is not None:
                        copied_until = end
                        continue
                if ins.ip in packs:
                    store, regs, fields, origin = packs[ins.ip]
                    witness = L._scratch_getter_lanes
                    values = capture_return(L, regs) if witness and witness[0] == origin else None
                    if values is not None:
                        packed_return[store] = fields, values
                if ins.ip in packed_return and emit_return(L, ins, *packed_return[ins.ip]):
                    continue
                if mn == Mnemonic.XOR and ins.op0_register == IReg.R8D and not self._pad_bids:
                    end_copy = fold_ref_vectors(L, b.insns, idx)
                    if end_copy is not None:
                        copied_until = end_copy
                        continue
                if ins.ip in packed_loads:
                    producer = packed_loads[ins.ip]
                    echo = dict.get(L.regs, 'RAX')
                    # Each load must take its own materialized result, even
                    # when both calls reuse the same physical return buffer.
                    if (echo and getattr(L, '_last_sret', None) == (producer, echo) and echo.kind == 'ptr' and
                            re.fullmatch(r'&t\d+', echo.text) and getattr(echo, '_stack_offset', None) is not None and
                            L.slot_types.get(echo.text[1:]) == echo.ty):
                        packed_homes[ins.ip] = echo.text[1:]
                if mn == Mnemonic.MOVSS and ins.next_ip in snapshot_getters:
                    _, reads, _ = snapshot_getters[ins.next_ip]
                    if all(ip in packed_homes for ip in reads) and packed_homes[reads[0]] != packed_homes[reads[1]]:
                        keep_scalars(L, [i for i in b.insns[:idx] if i.ip > reads[-1]])
                if ins.ip in snapshot_getters:
                    getter_ip, reads, (field, ty) = snapshot_getters[ins.ip]
                    base = dict.get(L.regs, reg_name(ins.memory_base))
                    if (all(ip in packed_homes for ip in reads) and packed_homes[reads[0]] != packed_homes[reads[1]] and
                            base and not base._unk and base.text == 'this' and
                            L.il._closed_type_key(base.ty) == (0x12, td.index, 0)):
                        name = L.new_var()
                        L._var_types[name] = ty
                        L.emit(ins.ip, 'var %s = %s;' % (name, acc_get(field)), None)
                        L.regs['RCX'] = Expr(name, ty, 'obj')
                        L._scratch_getter_lanes = getter_ip, tuple(dict.get(L.regs, 'XMM%d'%k) for k in range(4))
                        continue
                if mn == Mnemonic.MOVSD and ins.op0_kind == OpKind.MEMORY and not self._pad_bids:
                    copied = copied_sret_before_getter(L, b, idx)
                    if copied is not None:
                        dest, home, (field, ty), getter_ip, lane = copied
                        L._kill_stale(dest)
                        L.emit(ins.ip, '%s = %s;' % (dest, home), None)
                        # The two adjacent stores are complete. Capture the
                        # following field reload here, after the store and
                        # before either its null check or the getter.
                        name = L.new_var()
                        L._var_types[name] = ty
                        L.emit(b.insns[idx+2].ip, 'var %s = %s;' % (name, acc_get(field)), None)
                        L.regs['RCX'] = Expr(name, ty, 'obj')
                        L._stored_getter_lane = getter_ip, lane
                        copied_until = idx + 2
                        continue
                if (mn in _VECTOR_MOVES and ins.op0_kind == OpKind.MEMORY and b.bid not in self._pad_bids
                        and L._copy_group(b, idx, consumed_ips)):
                    continue
                fc = ins.flow_control
                if fc == FlowControl.RETURN:
                    b.ret = L._return_text()
                    continue
                if fc == FlowControl.CONDITIONAL_BRANCH and ins.op0_kind == OpKind.NEAR_BRANCH64:
                    lhs, rhs = (L.flags or (Expr('?', None, '?'), Expr('?', None, '?')))
                    L._jcc_flags = flag_state()
                    if ins.ip in component_bounds and L._flags_mn in (Mnemonic.COMISS,Mnemonic.UCOMISS):
                        component=unordered_component(L,component_bounds[ins.ip],lhs,rhs)
                        if component:
                            b.cond=component;L.flags=None;continue
                    if (saved_compare and saved_compare[0]==ins.ip and saved_compare[1] is lhs and saved_compare[2] is rhs
                            and L._flags_mn in (Mnemonic.COMISS,Mnemonic.UCOMISS)):
                        b.cond=saved_compare[3]; L.flags=None; continue
                    if (field_bound and field_bound[0] == ins.ip and L._flags_mn == Mnemonic.CMP and
                            field_bound[1] is lhs and field_bound[2] is rhs):
                        b.cond = field_bound[3]
                        L.flags = None
                        continue
                    if (mask_condition and mask_condition[0] == ins.ip and
                            L._flags_mn == Mnemonic.TEST and mn in (Mnemonic.JE, Mnemonic.JNE)):
                        _, value, zero = mask_condition
                        b.cond = '%s %s %s' % (value, '==' if mn == Mnemonic.JE else '!=', zero)
                        L.flags = None
                        continue
                    L._note_use(lhs)
                    L._note_use(rhs)
                    retry = L._cas_retry_values.get(ins.ip)
                    if (retry and retry[0] is lhs and retry[1] is rhs and L._flags_mn==Mnemonic.CMP and
                            idx and b.insns[idx-1].ip==retry[2] and mn==Mnemonic.JNE):
                        b.cond = '!(object.ReferenceEquals(%s, %s))' % (lhs.text,rhs.text)
                        L.flags = None
                        continue
                    lt = lhs.text if lhs else '?'
                    rt = rhs.text if rhs else '?'
                    if (idx and mn in (Mnemonic.JE,Mnemonic.JNE) and lhs in L._parked_getter_values and rt=='null' and
                            b.insns[idx-1].mnemonic==Mnemonic.TEST and b.insns[idx-1].op0_register==b.insns[idx-1].op1_register and
                            RegisterExt.is_gpr64(b.insns[idx-1].op0_register)):
                        b.cond=lt+(' is null' if mn==Mnemonic.JE else ' is not null');L.flags=None;continue
                    if idx and mn in (Mnemonic.JB,Mnemonic.JBE):
                        from il2cpp.float_branch import unordered_bound
                        bound=unordered_bound(b.insns[idx-1],ins,getattr(L,'_flags_mn',None),lhs,rhs)
                        if bound is not None:
                            b.cond=bound;L.flags=None;continue
                    op = L.CMP_OPS.get(mn)
                    if op is None:
                        b.cond = compare_text(L, mn, op, lt, rt)
                        L.flags = None
                        continue
                    if rt == 'null':
                        # `test r,r` renders its zero as null; only a reference
                        # comparison should read that way. Preserve explicit
                        # string and pointer types even on an integer lane.
                        _lte = None
                        try:
                            _lil = getattr(L, 'il', None)
                            _lte = _lil._type_enum(lhs.ty) \
                                if _lil is not None and lhs is not None and lhs.ty is not None else None
                        except Exception:
                            _lte = None
                        zero = '0' if (op not in ('==', '!=')
                                       or (lhs is not None and lhs.kind in ('int', 'float')
                                           and _lte not in (0x0e, 0x0f))) \
                            else 'null'
                        b.cond = compare_text(L, mn, op, lt, zero)
                    else:
                        b.cond = compare_text(L, mn, op, lt, rt)
                        if idx and rt=='0' and op in ('==','!='):
                            b.cond = coroutine_null_test(L,b.insns[idx-1],ins,lhs) or b.cond
                    L.flags = None
                    continue
                if mn == Mnemonic.JMP:
                    if b.switch_targets:
                        # A proved table lookup is internal to the switch. Do not
                        # carry its raw destination into a dead merge at a case.
                        if ins.op0_kind == OpKind.REGISTER and all(
                                _dead_at(blocks, s, {ins.op0_register}) for s in b.succs):
                            L.regs.pop(reg_name(ins.op0_register), None)
                        continue
                    if ins.op0_kind == OpKind.NEAR_BRANCH64:
                        if b.term == ('stop',):
                            L._direct_tail(ins, b.insns, None)
                    elif ins.op0_kind in (OpKind.REGISTER, OpKind.MEMORY):
                        if ins.memory_index != IReg.NONE:
                            raise IncompleteLift('unresolved indexed dispatch at %#x' % ins.ip)
                        L._call(ins, None)
                        if not dry:
                            b.ret = L._return_text()
                            b.term = ('ret',)
                    else:
                        raise IncompleteLift('unsupported jump at %#x' % ins.ip)
                    continue
                L._insn(ins, b.insns, idx, None, self.last_ip)
                if receiver_loads and ins.ip in receiver_loads:
                    reg = receiver_loads[ins.ip]
                    value = dict.get(L.regs, reg)
                    if (value and not value._unk and value.kind == 'obj' and L._is_ref_elem(value.ty) and
                            re.fullmatch(r'\w+(?:\.\w+)+', value.text)):
                        L.regs[reg] = Expr(L._materialize(value, limit=0), value.ty, value.kind)
                if ins.ip in mark_writes and store_witness(L,mark_writes[ins.ip]):mark_values.add(ins.ip)
                if ins.ip in float_flags:saved_compare=save_comparison(L,ins,float_flags[ins.ip])
                if ins.ip in bounds:
                    field_bound = sample_bound(L, ins, bounds[ins.ip])
                if ins.ip in masks:
                    mask_condition = predicate(L, ins, masks[ins.ip], L._sample_call_values)
                binding = L._hierarchy_bindings.get(ins.ip)
                if binding and binding[0] in ('array','element'):
                    bind_array_operand(L, ins, binding)
                select = checked_selects and checked_selects.get(ins.ip)
                if select:
                    # The select's RDI starts null; nothing reads or writes
                    # it until the cmovne. Form the same value at the initial
                    # RAX -> R8 copy, preserving the other registers' traces.
                    obj = dict.get(L.regs, 'R8')
                    if (obj and not obj._unk and obj.ty and not obj.ty[1] & (1 << 29) and
                            L.il._type_enum(obj.ty) in (0x12, 0x1c) and obj.text not in ('?', '_', '')):
                        if not re.fullmatch(r'[A-Za-z_]\w*', obj.text):
                            L._bind(obj)
                        cmov, ty = select
                        value = Expr('%s as %s' % (obj.text, L.il.type_name(ty)), ty, 'obj')
                        L.regs['RDI'] = value
                        L._bind(value)
                        consumed_ips.add(cmov)
            frames[b.bid] = (L.rsp_delta, L._rbp_delta, L.stack_values, L.addr_of,
                             L._sret_home_buf, L._ctor_slots, L._dynamic_rsp)

        # Only edges from a later block need a provisional end state. In
        # topological order every predecessor is final on the first visit.
        dry_order = ()
        visited = set()
        for bid in rpo:
            if not visited.issuperset(blocks[bid].preds):
                dry_order = rpo
                break
            visited.add(bid)
        if dry_order:
            fresh_regs()
            L.var_n = 1000
            snapshot = L.new_var() if capture else None
            entry_state = dict(L.regs)
            end_flags1 = {}
        _fl_live = {}

        def _flags_live_in(b):
            # fix 131: restore a predecessor's pair only into a block that
            # reads a flag before defining it (`setg`/`jp`/`cmovcc` right
            # after a jcc split).  A block that rewrites the flags first
            # never needs them, and handing it the pair anyway exposed the
            # operands to bounds/use-count readers (KeybindsManager.Update:
            # a loop body re-read `FOBT.Length` and the bound became a phi).
            v = _fl_live.get(b.bid)
            if v is None:
                v, done = False, 0
                for ins in b.insns:
                    if ins.rflags_read & ~done:
                        v = True
                        break
                    done |= ins.rflags_modified
                _fl_live[b.bid] = v
            return v

        _fl_touch = {}

        def _flags_touched(b):
            # any flag write, or a call (the callee clobbers them)
            v = _fl_touch.get(b.bid)
            if v is None:
                v = any(ins.rflags_modified or ins.flow_control in (
                    FlowControl.CALL, FlowControl.INDIRECT_CALL)
                    for ins in b.insns)
                _fl_touch[b.bid] = v
            return v

        def _top_call(t):
            # `recv.M(args)` / `T.M<A, B>(args)`: the whole text is one call
            t = t.strip() if t else ''
            if not t.endswith(')') or t[0] in '*(!-~&':
                return False
            depth = 0
            for j in range(len(t) - 1, -1, -1):
                c = t[j]
                if c == ')':
                    depth += 1
                elif c == '(':
                    depth -= 1
                    if depth == 0:
                        break
            head = re.sub(r'<[^<>]*>|\[[^\[\]]*\]', '', t[:j])
            return bool(head) and ' ' not in head and '(' not in head \
                and (head[-1].isalnum() or head[-1] == '_')

        def _restored_pair(fl):
            # fix 131: the successor gets private copies of the operands, so
            # its reads (bounds checks, `jae` after `cmp; jge`) never count
            # toward binding the predecessor's Expr -- a loop-header bound
            # bound that way landed in the body (`for (i = 0; i < objN;
            # ...)` with objN assigned inside).  A whole-call operand stays
            # shared: re-rendering it would duplicate the call, and binding
            # it once is the honest render (`int num1 = Compare(...); ...
            # return num1 > 0;`).  Predecessors agreeing on "no pair"
            # (math.uint2(float): both arms of `comiss; jbe` end without a
            # flag write) restore None.
            if not fl:
                return None
            return tuple((e if (e is None or _top_call(e.text))
                          else Expr(e.text, e.ty, e.kind)) for e in fl)

        def open_flags(b, preds, ends):
            # Both passes must restore the same setter, lane width and operands.
            # Missing edges (including a loop latch) prove no incoming flags.
            L.flags = None
            L._carried_flags = None
            if b.is_entry or not preds or len(preds) != len(b.preds):
                return None
            states = [ends.get(p.bid) for p in preds]
            first = states[0]
            if first is None or not first[0]:
                return None
            for state in states[1:]:
                if not state or not state[0] or state[1:] != first[1:]:
                    return None
                if any((a.text, a.ty, a.kind) != (b.text, b.ty, b.kind)
                       if a and b else a is not b for a, b in zip(first[0], state[0])):
                    return None
            if _flags_live_in(b):
                L.flags = _restored_pair(first[0])
                L._flags_mn, L._flags_width, L._flags_inputs = first[1:]
                L._carried_flags = L.flags
            return first

        def close_flags(b, incoming):
            if incoming and not _flags_touched(b) and not _flags_live_in(b):
                return incoming
            return L._jcc_flags or flag_state()

        for bid in dry_order:
            b = blocks[bid]
            if not b.is_entry and not b.preds and bid not in self._pad_bids:
                continue
            preds_done = [blocks[p] for p in b.preds if blocks[p].end_state is not None]
            if b.is_entry or not preds_done:
                L.regs = dict(entry_state)
            else:
                states = [p.end_state for p in preds_done]
                single = len(states) == 1
                keys = states[0] if single else set().union(*states)
                remaining = states[1:]
                L.regs = {}
                aliases = {}
                for k in sorted(keys):
                    first = states[0].get(k)
                    if first is None:
                        L.regs[k] = Expr('?', None, '?')
                        continue
                    # Keep copies of a reference identical within this dry
                    # block. Splitting them loses loop-cursor proofs on the
                    # latch and can give the real index a pointer type.
                    if single and first in aliases:
                        L.regs[k] = aliases[first]
                        continue
                    # Most blocks have one predecessor. Copy the same facts
                    # without building a set or list per register in that case.
                    rest = () if single else [state.get(k) for state in remaining]
                    if rest and not all(v and v.text == first.text for v in rest):
                        L.regs[k] = Expr('?', None, '?')
                        continue
                    e = Expr(first.text)
                    if single or all(v.ty == first.ty and v.kind == first.kind for v in rest):
                        e.ty, e.kind, e._prec = first.ty, first.kind, first._prec
                        e._unk = first._unk and (single or all(v._unk for v in rest))
                        if (e.kind in ('klass', 'sfblob') and first.recv is None and
                                getattr(first, '_td', None) is not None and (single or all(
                                v.recv is None and getattr(v, '_td', None) == first._td for v in rest))):
                            e._td = first._td
                    # Losing a frame copy would give a reload a different
                    # home on the dry latch and the real loop header.
                    if first._stack_offset is not None and (single or all(
                            v._stack_offset == first._stack_offset for v in rest)):
                        e._stack_offset = first._stack_offset
                    if k.startswith('!mem:') and first._slice:
                        tk = getattr(L.il, '_closed_type_key', lambda t: t)
                        if _tile_proof_for([first, *rest], tk) is not None:
                            e._slice = first._slice
                            if getattr(first, '_bytes', None) is not None:
                                e._bytes = first._bytes
                    if first._newarr or first._dry_proof:
                        proof = _merge_arr_proof(first)
                        if (proof and L.il._type_enum(proof) in (0x1d, 0x14) and
                                (single or all(_merge_arr_proof(v) == proof for v in rest))):
                            e._dry_proof = (proof, True)
                    L.regs[k] = e
                    if single and e.kind in ('arr', 'obj', 'str'):
                        aliases[first] = e
            incoming = open_flags(b, preds_done, end_flags1)
            narrow_null_edge(b, preds_done)
            exec_block(b, dry=True)
            b.end_state = dict(L.regs)
            end_flags1[b.bid] = close_flags(b, incoming)
            b.stmts = []
            b.cond = b.ret = None

        # ---- pass 2 (real): emit with stable phi vars
        saved_values.clear()
        narrowed.clear()
        fresh_regs()
        L.var_n = 1000
        if capture:
            snapshot = L.new_var()
            L._var_types[snapshot] = capture[2]
        entry_state = dict(L.regs)
        phi: Dict[Tuple[int, str], str] = {}
        # fix 131: the flags pair each pass-2 block ended with.  `L.flags`
        # is lifter-global, so without a per-edge restore a block opened
        # with whatever block rpo executed last -- a `setg al` after
        # `test eax,eax; jne` read a sibling path's `shr eax,1Fh`
        # (Computer.ShouldRankBefore 0x18069C7A0: `return num1 >> 31 > 0`
        # for `return Compare(a, b) > 0`).
        end_flags = {}
        # fix 141b: blocks whose pass-2 merge and body already ran. A phi
        # is marked `_unk` only when every predecessor is in here; a loop
        # header's latch still holds its dry end_state at merge time.
        emitted = set()
        provisional = {}
        # A jump to the entry IP merges the caller's arguments with the latch.
        # The virtual caller participates only in SSA, never in the native CFG.
        if blocks[0].preds:
            caller = Block(-1, [])
            caller.end_state = entry_state
            blocks = blocks + [caller]
            blocks[0].preds.insert(0, -1)
            emitted.add(-1)

        for bid in rpo:
            b = blocks[bid]
            if not b.is_entry and not b.preds and bid not in self._pad_bids:
                b.stmts = []
                continue
            b.stmts = []
            preds_done = [blocks[p] for p in b.preds if blocks[p].end_state is not None]
            if not preds_done:
                L.regs = L._new_regs(entry_state)
            elif (len(preds_done) == len(b.preds) == 1 and preds_done[0].bid in emitted and
                  not L._ref_array_elements and None not in preds_done[0].end_state.values()):
                # No join, missing value, or array identity to reconcile.
                L.regs = L._new_regs(dict(sorted(preds_done[0].end_state.items())))
            else:
                pending = tuple(p for p in b.preds if p not in emitted)
                merged = {}
                keys = set()
                for p in preds_done:
                    keys |= set(p.end_state)
                # sorted: set order is hash-seeded, and iterating it in
                # creation order would number the phis differently on every
                # run
                for k in sorted(keys):
                    vals = [p.end_state.get(k) for p in preds_done]
                    first = vals[0]
                    agreed = first is not None and all(same_value(first, v) for v in vals[1:])
                    if not agreed and narrowed and not pending:
                        # Testing a parameter does not assign to it. Rejoin its
                        # unchanged zero edge only at the original value itself.
                        original = next((v for v in vals if v and v not in narrowed), None)
                        if original and all(v is original or not pred.stmts and narrowed.get(v) == (original, pred)
                                            for v, pred in zip(vals, preds_done)):
                            first, agreed = original, True
                    # a register that some pred never carried is not "the
                    # same value on every path" -- it is missing evidence
                    # (VOLATILE pops, paths that never defined it). Naming
                    # it a phi, not collapsing to None, keeps the later
                    # read honest (objN) instead of rendering `?`.
                    # Two loads can print the same array expression but
                    # denote separate native values. A later use may bind
                    # only one Expr to a temp; preserve both with a phi.
                    separate_defs = (agreed and '[' in first.text and ']' in first.text
                        and all(v.kind == 'obj' and isinstance(v.ty, tuple) for v in vals)
                        and len({v._defpos for v in vals}) > 1
                        and any(v._uses for v in vals))
                    array_input = (next((v for v in vals if v in L._ref_array_elements), None)
                                   if L._ref_array_elements else None)
                    # A new array-element proof applies to this phi only when
                    # *all* paths carry the same class reference. Scope this
                    # to the recovered source; text-only dry states for
                    # unrelated phis are not counterexamples to their types.
                    array_agrees = (array_input is None or (array_input.ty is not None and len(vals) == len(b.preds) and
                        all(v and not v._unk and v.kind == 'obj' and v.ty and
                            L.il._closed_type_key(v.ty) == (0x12, array_input.ty[0], 0) for v in vals)))
                    key = (bid, k)
                    if agreed and not separate_defs and key not in forced and array_agrees:
                        merged[k] = first
                        if pending:
                            provisional[key] = first, pending
                    else:
                        if key not in phi:
                            phi[key] = next_value_name(L)
                        typed = [v for v in vals if isinstance(v, Expr) and isinstance(v.ty, tuple)]
                        kinds = {(v.kind if isinstance(v, Expr) else None) for v in vals}
                        # a phi whose preds mix a type with unknowns takes
                        # the type: the unknown pred is missing evidence,
                        # not contradicting it (a loop header's entry edge
                        # is often an untyped load, its back edge the typed
                        # arithmetic that updates the counter)
                        nn = list(dict.fromkeys(v.ty for v in typed))
                        if len(nn) > 1 and all(v.kind == 'int' and not v.ty[1] & (1 << 29) and
                                               L.il._type_enum(v.ty) in range(3, 12) for v in typed):
                            # XOR r32,r32 supplies an exact zero even on a 64-bit index edge.
                            nn = list(dict.fromkeys(v.ty for v in typed if v.text != '0')) or nn
                        if len(nn) <= 1:
                            pty = nn[0] if nn else forced.get(key)
                        else:
                            type_key = getattr(L.il, '_closed_type_key', lambda t: t)
                            type_keys = {type_key(t) for t in nn}
                            pty = nn[0] if len(type_keys) == 1 and None not in type_keys else None
                        if len(kinds) == 1:
                            pkind = next(iter(kinds))
                        else:
                            nnk = {k for k in kinds if k not in ('?', None)}
                            pkind = next(iter(nnk)) if len(nnk) == 1 else '?'
                        if pkind == '?' and any(v and v.text == '0' for v in vals):
                            # XOR-zero can retain the overwritten register's
                            # unrelated type. Here it is a null reference.
                            live = [v for v in vals if v and v.text != '0']
                            if (live and live[0].ty and L._is_ref_elem(live[0].ty) and
                                    all(not v._unk and v.ty == live[0].ty and v.kind == live[0].kind for v in live)):
                                pty, pkind = live[0].ty, live[0].kind
                        if not array_agrees:
                            pty, pkind = None, '?'
                        if pty is not None:
                            self._var_types.setdefault(phi[key], pty)
                        L._aggregate_phi_sources[phi[key]] = vals
                        merged[k] = Expr(phi[key], pty, pkind)
                        # fix 141: a phi whose every incoming value is
                        # unknown (missing or explicitly `_unk`) is itself
                        # unknown, exactly like the entry seed / post-call
                        # clobber. The call argument builder drops unknown
                        # slots, so a stale `vN`/`objN` no longer sprays
                        # into every call that follows a guard join.
                        if self._phi_all_unknown(vals) \
                                and all(p in emitted for p in b.preds):
                            merged[k]._unk = True
                        if first and (first._newarr or first._dry_proof):
                            proof = _merge_arr_proof(first)
                            if (proof and L.il._type_enum(proof) in (0x1d, 0x14) and
                                    all(_merge_arr_proof(v) == proof for v in vals[1:])):
                                merged[k]._newarr = True
                        if k.startswith('!mem:'):
                            width = int(k.rsplit(':', 1)[1])
                            if (pty is not None and L.il._sf_field_size(pty, 0) == width or
                                    width == 16 and all(v and not v._unk and v._slice and v._slice[1:] == (0, 16)
                                                        for v in vals)):
                                merged[k] = L._fragment(merged[k], 0, width)
                    if array_input is not None:
                        L._ref_array_elements.add(merged[k])
                # Kill-on-write across phi copies: a copy on an in-edge
                # assigns the phi var, so any register whose text reads that
                # var would re-render with the post-copy value inside this
                # block. Bind it to a temp now; _build_phi_copies prepends
                # `temp = text;` to the copies on every in-edge.
                names_here = {phi[bid, k] for k in merged if (bid, k) in phi}
                if names_here:
                    pre = []
                    for k in list(merged):
                        if (bid, k) in phi:
                            continue
                        v = merged[k]
                        if isinstance(v, Expr) and v.text and v.text != '?':
                            if not names_here.isdisjoint(self._TOKRX.findall(mask_literals(v.text, False)[0])):
                                tmp = next_value_name(L)
                                if isinstance(v.ty, tuple):
                                    self._var_types.setdefault(tmp, v.ty)
                                pre.append((tmp, v.text))
                                merged[k] = Expr(tmp, v.ty, v.kind)
                                if getattr(v, '_newarr', False):
                                    merged[k]._newarr = True
                                if getattr(v, '_arr_klass', None) is not None:
                                    merged[k]._arr_klass = v._arr_klass
                                if getattr(v, '_dry_proof', None) is not None:
                                    merged[k]._dry_proof = v._dry_proof
                    if pre:
                        self.phi_pre.setdefault(bid, []).extend(pre)
                L.regs = L._new_regs(merged)
            incoming = open_flags(b, preds_done, end_flags)
            narrow_null_edge(b, preds_done)
            exec_block(b, dry=False)
            b.end_state = dict(L.regs)
            emitted.add(bid)
            end_flags[b.bid] = close_flags(b, incoming)

        retry = {}
        for key, (value, preds) in provisional.items():
            actual = [(blocks[p].end_state or {}).get(key[1]) for p in preds if p in emitted]
            if any(not same_value(value, v) for v in actual):
                types = {v.ty for v in actual if v and v.ty and not v._unk}
                retry[key] = next(iter(types)) if len(types) == 1 else None
        if not retry:
            # RPO visits loop headers before their latches. Confirm the frame
            # facts used to name slots against those late incoming edges too.
            for header, pred, rsp, rbp, dynamic in frame_edges:
                if pred not in frames:
                    continue
                late = frames[pred]
                if not dynamic and (rsp != late[0] or late[6]):
                    raise IncompleteLift('inconsistent stack depth at %#x' % header.insns[0].ip)
                if rbp is not None and late[1] != rbp:
                    raise IncompleteLift('inconsistent frame pointer at %#x' % header.insns[0].ip)
            # Delay edge removal until all late loop facts have been verified.
            for bid in success_only:
                branch = blocks[bid]
                _, miss, check = branch.term
                blocks[miss].preds.remove(bid)
                branch.term, branch.succs, branch.cond = ('jmp', check), [check], None
            for bid, (_, _, miss, hit) in class_checks.items():
                check = blocks[bid]
                blocks[miss].preds.remove(bid)
                check.term, check.succs, check.cond = ('jmp', hit), [hit], None
            if L._init_effects and not self._pad_bids:
                from il2cpp.initguard import merge_class_guards
                merge_class_guards(L, blocks)
            if phi:
                phi = self._live_phis(blocks, phi)
            self._finish_int_copies(blocks, phi)
            self._build_phi_copies(blocks, phi, _FLAGS_KEY)
        if blocks[-1].bid == -1:
            blocks[0].preds.pop(0)
        return retry

    # ------------------------------------------------------------------
    _TOKRX = re.compile(r'(?<![\w.])(v\d+)(?![\w])')

    def _live_phis(self, blocks, phi):
        """Drop unread copies before they affect joins, loops and expression binding."""
        live = set(self.L._aggregate_phi_types)
        inputs = {}

        def read(text, uses):
            if text and 'v' in text:
                uses.update(self._TOKRX.findall(mask_literals(text, False)[0]))

        for block in blocks:
            for stmt in block.stmts:
                read(stmt, live)
            read(block.cond, live)
            read(block.ret, live)
            read(block.switch_idx, live)
        for copies in self.phi_pre.values():
            for _, expr in copies:
                read(expr, live)
        for (bid, key), name in phi.items():
            if key == _FLAGS_KEY:
                continue
            for pred in blocks[bid].preds:
                value = (blocks[pred].end_state or {}).get(key)
                if not value or value._unk or not value.text or value.text in (name, '?'):
                    continue
                text = value.text
                if text.isidentifier():
                    if text.startswith('v'):
                        inputs.setdefault(name, set()).add(text)
                    continue
                # LEA of the length header doesn't touch array storage.
                if name not in live and value.kind != 'lengthptr' and not self._discardable(mask_literals(text, False)[0]):
                    live.add(name)
                if 'v' in text:
                    read(text, inputs.setdefault(name, set()))
        live = reachable(inputs, live)
        return {key: name for key, name in phi.items() if name in live or key[1] == _FLAGS_KEY}

    def _finish_int_copies(self,blocks,phi):
        """An initially untyped merge may copy two later-typed Int32s.
        Use final edge states (never the dry latch), without casting values
        or inferring their types from the destination's printed name."""
        il=self.L.il;hints=self.L._type_hints
        for (bid,reg),dest in phi.items():
            if dest in self._var_types or dest in hints or not re.fullmatch(r'R(?:[A-D]X|SI|DI|BP|[89]|1[0-5])',reg):continue
            preds=blocks[bid].preds
            if len(preds)<2:continue
            for p in preds:
                v=(blocks[p].end_state or {}).get(reg)
                if not v or v._unk or v.kind!='int' or not re.fullmatch(r'v\d+',v.text) or v.text==dest:break
                types=[t for t in (v.ty,self._var_types.get(v.text),hints.get(v.text)) if t is not None]
                if not types or any(il._closed_type_key(t)!=(8,0) for t in types):break
            else:self._var_types[dest]=_INT_TY

    def _build_phi_copies(self, blocks, phi, FLAGS):
        """A phi at block B for location k means "the value differs per path".
        Emit `phi = <value at end of P>;` on every edge P->B so the variable has
        a visible definition instead of appearing out of nowhere."""
        perblk: Dict[int, Dict[str, Dict[int, str]]] = {}
        L = self.L
        L._cur_ip = -1
        unknown = self._unknown_phis(blocks, phi, FLAGS)
        for (bid, k), name in phi.items():
            if k == FLAGS:
                continue
            vals = {}
            for p in blocks[bid].preds:
                pb = blocks[p]
                if pb.end_state is None:
                    continue
                v = pb.end_state.get(k)
                txt = v.text if isinstance(v, Expr) else None
                if not txt or txt == '?':
                    continue
                # fix 126: an edge whose value is an unknown register (never
                # written / clobbered, `_unk`) or an all-unknown phi carries
                # no value, so it gets no copy. The copy `phi = vN;` read a
                # name nothing defines (CS0103) and only moved the unknown one
                # hop; leaving the edge uncopied keeps the phi var unassigned
                # on that path, which the compiler reports honestly (CS0165)
                # if -- and only if -- a later read can actually see it.
                if getattr(v, '_unk', False) or txt in unknown:
                    continue
                # the copy renders the value once more: count it, so a
                # value already rendered in a cond or stmt (the call
                # tested by test/jcc, batch 37) binds to its temp here
                # instead of re-rendering the whole text. When the bind
                # fires it rewrites the earlier sites via e._sites and
                # lands the declaration at the value's defpos; the sink
                # is neutralized so the site this records is a dud --
                # the copy text below then reads the temp name directly.
                save_out = L.out
                L.out = []
                try:
                    L._note_use(v)
                finally:
                    L.out = save_out
                ty = self._var_types.get(name)
                vals[p] = 'null' if v.text == '0' and ty and L._is_ref_elem(ty) else v.text
                aggregate_ty = L._aggregate_phi_types.get(name)
                if aggregate_ty is not None:
                    size = L.il._sf_field_size(aggregate_ty, 0)
                    typed = L._piece_value(v, 0, size, aggregate_ty)
                    if typed is not None:
                        vals[p] = typed.text
                        self._var_types[name] = aggregate_ty
            if vals:
                perblk.setdefault(bid, {})[name] = vals
        alias = self._coalesce_phis(perblk)
        self.phi_alias = alias
        self.phi_names = {n for names in perblk.values() for n in names
                          if n not in alias}
        groups = {}
        for bid, names in perblk.items():
            for nm, vals in names.items():
                if nm in alias:
                    continue
                for p, txt in vals.items():
                    if txt != nm:
                        groups.setdefault((p, bid), []).append((nm, txt))
        self.phi_copies = {}
        for key, cps in groups.items():
            self.phi_copies[key] = self._order_copies(cps)
        # Prepend the kill-on-write materializations: they must run before
        # any copy assigns the phi var they read, and must exist on every
        # in-edge, since the successor's body references the temp on every
        # path -- including edges that carry no copies at all. The temps
        # join phi_names here because the assignment above replaced the set.
        for bid, pre in self.phi_pre.items():
            self.phi_names.update(t for t, _ in pre)
            for p in blocks[bid].preds:
                if blocks[p].end_state is None:
                    continue
                cps = self.phi_copies.setdefault((p, bid), [])
                cps[:0] = ['%s = %s;' % (t, x) for t, x in pre]

    @staticmethod
    def _phi_all_unknown(vals):
        """True when every incoming phi value is missing or `_unk`.

        fix 141: such a phi is itself unknown (the merge marks it `_unk`),
        so the call argument builder drops it as a stale slot. Mirrors the
        per-edge test `_unknown_phis` applies, without needing the fixed
        point: a merge-time unknown that is later fed by a real value is
        simply no longer all-unknown.
        """
        return all(v is None or getattr(v, '_unk', False) for v in vals)

    @staticmethod
    def _unknown_phis(blocks, phi, FLAGS):
        """Only a real seed makes a cycle of phi copies known."""
        names = {name for (_, key), name in phi.items() if key != FLAGS}
        users, seeds = {}, set()
        for (bid, key), name in phi.items():
            if key == FLAGS:
                continue
            for pred in blocks[bid].preds:
                value = (blocks[pred].end_state or {}).get(key)
                if not value or value._unk or not value.text or value.text == '?':
                    continue
                if value.text not in names:
                    seeds.add(name)
                    break
                if value.text != name:
                    users.setdefault(value.text, []).append(name)
        return names - reachable(users, seeds)

    def _coalesce_phis(self, perblk):
        """Unify same-typed phis with identical inputs on every edge."""
        alias = {}
        while True:
            added = {}
            for names in perblk.values():
                seen = {}
                for name in sorted(names, key=lambda s: int(s[1:])):
                    if name in alias:
                        continue
                    key = (self._var_types.get(name), frozenset(names[name].items()))
                    canon = seen.setdefault(key, name)
                    if name != canon:
                        added[name] = canon
            if not added:
                return alias
            for name, target in alias.items():
                alias[name] = added.get(target, target)
            alias.update(added)
            for names in perblk.values():
                for vals in names.values():
                    for pred, text in vals.items():
                        vals[pred] = sub_code(self._TOKRX, lambda m: added.get(m[1], m[1]), text)

    def _order_copies(self, cps):
        """Write each destination after all reads of its old value. Spill cycles."""
        if len(cps) < 2:
            return ['%s = %s;' % (n, r) for n, r in cps]
        pending = dict(cps)
        order = {name: i for i, name in enumerate(pending)}
        users = {name: set() for name in pending}
        reads = {}
        for name, rhs in cps:
            refs = set(self._TOKRX.findall(mask_literals(rhs, False)[0])) & pending.keys()
            refs.discard(name)
            reads[name] = refs
            for ref in refs:
                users[ref].add(name)
        ready = [name for name in pending if not users[name]]
        out = []
        while pending:
            if not ready:
                name = next(iter(pending))
                tmp = next_value_name(self.L)
                self.phi_names.add(tmp)
                if name in self._var_types:
                    self._var_types[tmp] = self._var_types[name]
                out.append('%s = %s;' % (tmp, name))
                for user in users[name]:
                    pending[user] = sub_code(self._TOKRX, lambda m: tmp if m[1] == name else m[1], pending[user])
                    reads[user].remove(name)
                ready.append(name)
            batch, ready = ready, []
            for name in sorted(batch, key=order.get):
                out.append('%s = %s;' % (name, pending.pop(name)))
                for ref in reads[name]:
                    users[ref].remove(name)
                    if not users[ref]:
                        ready.append(ref)
        return out

    def _scan_jump_table_leaders(self):
        """Split blocks at all table destinations found in the reachability walk."""
        return {target for targets, _, _ in getattr(self, '_switch_info', {}).values() for target in targets}

    @staticmethod
    def _recomputed_bound(seq, pos, jump):
        """Check the same bias on both sides of the guard, including its inputs."""
        op = seq[pos]
        if op.mnemonic == Mnemonic.LEA:
            if (op.memory_base in (IReg.RIP, IReg.EIP) or op.has_segment_prefix or
                    not RegisterExt.is_gpr32(op.op0_register)):
                return None, None
            inputs = {RegisterExt.full_register(r) for r in (op.memory_base, op.memory_index) if r}
            seed = pos
        elif (pos >= 4 and RegisterExt.is_gpr32(op.op0_register) and
              (op.mnemonic == Mnemonic.DEC or op.mnemonic == Mnemonic.SUB and op.op1_kind in IMM_OPS)):
            seed = pos - 1
            # MSVC schedules the table's LEA between the extension and bias.
            if seq[seed].mnemonic == Mnemonic.LEA:
                if reg_name(seq[seed].op0_register) == reg_name(op.op0_register):
                    return None, None
                seed -= 1
            load = seq[seed]
            if (load.mnemonic != Mnemonic.MOVZX or load.op1_kind != OpKind.REGISTER or
                    load.op0_register != op.op0_register):
                return None, None
            inputs = {RegisterExt.full_register(load.op1_register)}
        else:
            return None, None
        dst = RegisterExt.full_register(op.op0_register)
        if dst in inputs or seed < 3:
            return None, None
        cmp, branch = seq[seed-2:seed]
        if (branch.mnemonic not in (Mnemonic.JA, Mnemonic.JAE) or branch.ip <= branch.near_branch_target <= jump.ip or
                cmp.mnemonic != Mnemonic.CMP or cmp.op0_register != op.op0_register or cmp.op1_kind not in IMM_OPS):
            return None, None
        if seed != pos:
            start = seed - 4
            if start < 0 or seq[start] != seq[seed] or seq[start+1] != op:
                return None, None
        else:
            # Unrelated register saves do not change a pure LEA. Any
            # intervening write to its inputs or the checked value does.
            for start in range(seed - 3, max(-1, seed - 10), -1):
                other = seq[start]
                if other == op:
                    break
                if other.mnemonic == Mnemonic.MOV and other.op0_kind == OpKind.MEMORY:
                    continue
                writes = _gpr_writes(other)
                if other.flow_control != FlowControl.NEXT or writes is None or writes & (inputs | {dst}):
                    return None, None
            else:
                return None, None
        if any(seq[k].next_ip != seq[k + 1].ip for k in range(start, pos)):
            return None, None
        return imm_of(cmp) + (branch.mnemonic == Mnemonic.JA), start

    @staticmethod
    def _switch_count(insns, before, index, jump):
        """Trace full-width copies to an unsigned bound on this exact index."""
        branch = home = None
        for pos in range(before - 1, max(-1, before - 24), -1):
            ins = insns[pos]
            if ins.next_ip != insns[pos + 1].ip:
                break
            if not branch and ins.mnemonic in (Mnemonic.JA, Mnemonic.JAE):
                if ins.ip <= ins.near_branch_target <= jump.ip:
                    break
                branch = ins
                continue
            if ins.flow_control != FlowControl.NEXT:
                break
            if branch and ins.rflags_modified:
                if ins.mnemonic != Mnemonic.CMP or ins.op1_kind not in IMM_OPS:
                    break
                if home is not None:
                    if (ins.op0_kind != OpKind.MEMORY or ins.memory_base != IReg.RSP or
                            ins.memory_index or ins.has_segment_prefix or ins.memory_displacement != home or
                            MemorySizeExt.size(ins.memory_size) != 4):
                        break
                elif (ins.op0_kind != OpKind.REGISTER or RegisterExt.size(ins.op0_register) < 4 or
                      reg_name(ins.op0_register) != index):
                    break
                return imm_of(ins) + (branch.mnemonic == Mnemonic.JA), pos
            writes = _gpr_writes(ins)
            if writes is None:
                break
            if home is not None or index not in map(reg_name, writes):
                continue
            if ins.mnemonic == Mnemonic.CDQE and index == 'RAX':
                continue  # small, unsigned-bounded EAX is unchanged by sign extension
            if (not branch and ins.mnemonic == Mnemonic.MOVSXD and ins.memory_base == IReg.RSP and
                    not ins.memory_index and not ins.has_segment_prefix and MemorySizeExt.size(ins.memory_size) == 4):
                home = ins.memory_displacement
                continue
            if not branch and ins.mnemonic in (Mnemonic.LEA, Mnemonic.SUB, Mnemonic.DEC):
                return _AnalyzeMixin._recomputed_bound(insns, pos, jump)
            if (ins.mnemonic not in (Mnemonic.MOV, Mnemonic.MOVSXD) or
                    ins.op1_kind != OpKind.REGISTER or RegisterExt.size(ins.op1_register) < 4 or
                    reg_name(ins.op0_register) != index):
                break
            index = reg_name(ins.op1_register)
        return None, None

    def _saved_table_base(self, seq, load, base, entry):
        """Trace a nonvolatile table register through calls and loop edges."""
        from il2cpp.array_origin import _definitions, _SAVED
        if base not in _SAVED:
            return None
        by_ip = {i.ip: i for i in seq}
        pred = {ip: [] for ip in by_ip}
        switches = getattr(self, '_switch_info', {})
        for i in seq:
            fc = i.flow_control
            if i.next_ip in pred and fc in (FlowControl.NEXT, FlowControl.CALL,
                                            FlowControl.INDIRECT_CALL, FlowControl.CONDITIONAL_BRANCH):
                pred[i.next_ip].append(i.ip)
            if fc in (FlowControl.CONDITIONAL_BRANCH, FlowControl.UNCONDITIONAL_BRANCH):
                if i.near_branch_target in pred:
                    pred[i.near_branch_target].append(i.ip)
            if i.ip in switches:
                for target in set(switches[i.ip][0]):
                    if target in pred:
                        pred[target].append(i.ip)
        roots = {ip for ip, sources in pred.items() if not sources}
        roots.update((getattr(self, 'eh', None) or {}).get('pads') or ())
        address = None
        for ip, reg in _definitions(by_ip, pred, entry, load.ip, base, other_entries=roots):
            i = by_ip[ip]
            if (i.mnemonic != Mnemonic.LEA or i.op0_register != reg or i.memory_base != IReg.RIP or
                    i.has_segment_prefix or address is not None and i.ip_rel_memory_address != address):
                return None
            address = i.ip_rel_memory_address
        return address

    def _jump_table(self, insns, j, lo, hi):
        """Guarded absolute or base-relative table, optionally indexed by a byte map.

        A nonempty sample IP with no targets marks an incomplete local dispatch.
        Treating one as a tail call would lose all the unvisited arms.
        """
        none = (None, None, None)
        jump = insns[j]
        add_base = reloaded = None
        if jump.op0_kind == OpKind.MEMORY:
            k, load = j, jump
        else:
            dst = jump.op0_register
            for k in range(j - 1, max(j - 8, -1), -1):
                load = insns[k]
                if load.flow_control != FlowControl.NEXT or load.next_ip != insns[k + 1].ip:
                    return none
                writes = _gpr_writes(load)
                if writes is None:
                    return none
                if add_base in writes:
                    # The table load can overwrite its own base. The subsequent
                    # LEA must independently recover that very same address.
                    if (reloaded is not None or load.mnemonic != Mnemonic.LEA or load.memory_base != IReg.RIP
                            or load.op0_register != add_base or dst == add_base or load.has_segment_prefix):
                        return none
                    reloaded = load.ip_rel_memory_address
                    continue
                if dst not in writes:
                    continue
                if RegisterExt.full_register(load.op0_register) != dst:
                    return none
                if (load.mnemonic == Mnemonic.ADD and load.op0_register == dst and
                        load.op1_kind == OpKind.REGISTER and add_base is None):
                    add_base = load.op1_register
                    continue
                if load.mnemonic not in (Mnemonic.MOV, Mnemonic.MOVSXD) or load.op1_kind != OpKind.MEMORY:
                    return none
                break
            else:
                return none
        base, index, width = load.memory_base, load.memory_index, load.memory_index_scale
        if (load.has_segment_prefix or not RegisterExt.is_gpr64(base) or not RegisterExt.is_gpr64(index)
                or width not in (4, 8) or MemorySizeExt.size(load.memory_size) != width
                or width == 4 and (add_base == jump.op0_register or add_base != base and reloaded is None)
                or width == 8 and add_base is not None):
            return none
        # A distant LEA in another arm is not evidence for this dispatch.
        sample = k
        group = None
        look_for_map = True
        base_va = None
        for pos in range(k - 1, max(-1, k - 64), -1):
            ins = insns[pos]
            if (ins.next_ip != insns[pos + 1].ip or ins.flow_control != FlowControl.NEXT and
                    ins.mnemonic not in (Mnemonic.JA, Mnemonic.JAE)):
                break
            writes = _gpr_writes(ins)
            if writes is None:
                break
            if base in writes:
                if ins.mnemonic != Mnemonic.LEA or ins.op0_register != base or ins.memory_base != IReg.RIP:
                    return none
                base_va = ins.ip_rel_memory_address
                break
            if look_for_map and index in writes:
                look_for_map = False
                if ins.mnemonic == Mnemonic.MOVZX and ins.op1_kind == OpKind.MEMORY:
                    if (ins.has_segment_prefix or MemorySizeExt.size(ins.memory_size) != 1 or
                            ins.memory_index_scale != 1 or not RegisterExt.is_gpr64(ins.memory_index) or
                            RegisterExt.size(ins.op0_register) < 4 or ins.memory_base != base):
                        return none
                    index, sample = ins.memory_index, pos
                    group = sdisp(ins.memory_displacement)
        if base_va is None:
            base_va = self._saved_table_base(insns, load, base, lo)
            if base_va is None:
                return none
            pos = sample
        index = reg_name(index)
        count, cmp_pos = self._switch_count(insns, sample, index, jump)
        incomplete = (None, index, insns[sample].ip)
        if count is None or not 2 <= count <= 4096 or reloaded is not None and reloaded != base_va:
            return incomplete
        first = insns[min(cmp_pos, pos)].ip
        entries = (getattr(self, 'eh', None) or {}).get('pads', ())
        if (any(first < t <= jump.ip for t in entries) or
                any(first < t <= jump.ip for t in self._scan_jump_table_leaders()) or
                any(first < ins.near_branch_target <= jump.ip for ins in insns
                    if ins.flow_control in (FlowControl.CONDITIONAL_BRANCH, FlowControl.UNCONDITIONAL_BRANCH))):
            return incomplete
        b = self.L.bin
        table = base_va + sdisp(load.memory_displacement)
        slots = count
        if group is not None:
            group += base_va
            mapping = b.read(group, count)
            if not mapping or len(mapping) != count:
                return incomplete
            slots = max(mapping) + 1
            if group < table + width * slots and group + count > table:
                return incomplete
        raw = b.read(table, width * slots)
        if not raw or len(raw) != width * slots:
            return incomplete
        fmt = '<Q' if width == 8 else '<i' if load.mnemonic == Mnemonic.MOVSXD else '<I'
        targets = [v if width == 8 else base_va + v for v, in struct.iter_unpack(fmt, raw)]
        if group is not None:
            targets = [targets[i] for i in mapping]
        if any(not lo <= t < hi or first < t <= jump.ip for t in targets):
            return incomplete
        return targets, index, insns[sample].ip

    def _returns_value(self, m):
        try:
            t = self.L.il.types[m.return_type]
            return bool(t) and ((t[1] >> 16) & 0xFF) != 0x01
        except Exception:
            return True

    # ------------------------------------------------------------------
    @staticmethod
    def _dominance_masks(blocks, order, reach, roots, reverse=False):
        from collections import deque
        full = sum(1 << bid for bid in reach)
        masks = {bid: (1 << bid if bid in roots else full) for bid in reach}
        work = deque(bid for bid in order if bid in reach and bid not in roots)
        pending = set(work)
        while work:
            bid = work.popleft()
            pending.remove(bid)
            block = blocks[bid]
            inputs = block.succs if reverse else block.preds
            value = None
            for pred in inputs:
                if pred in reach:
                    value = masks[pred] if value is None else value & masks[pred]
            value = (value or 0) | (1 << bid)
            if masks[bid] == value:
                continue
            masks[bid] = value
            for dst in (block.preds if reverse else block.succs):
                if dst in reach and dst not in roots and dst not in pending:
                    work.append(dst)
                    pending.add(dst)
        return masks

    def _dominators(self, blocks, rpo, reach):
        return self._dominance_masks(blocks, rpo, reach, {0})

    def _postdominators(self, blocks, rpo, reach):
        # A closed loop never reaches a sibling's return. Keep the loop and
        # conservatively give its blocks no strict postdominator.
        exits = {bid for bid in reach if not blocks[bid].succs}
        reaches_exit = reachable({bid: blocks[bid].preds for bid in reach}, exits)
        exits.update(reach - reaches_exit)
        return self._dominance_masks(blocks, reversed(rpo), reach, exits, reverse=True)

    def _ipdom(self, bid, pdom):
        """The nearest join is itself postdominated by all the other joins."""
        strict = pdom.get(bid, 0) & ~(1 << bid)
        rest = strict
        while rest:
            bit = rest & -rest
            candidate = bit.bit_length() - 1
            if pdom.get(candidate, 0) & strict == strict:
                return candidate
            rest ^= bit
        return -1

    # ------------------------------------------------------------------
    def _loops(self, blocks, dom, reach):
        loops = []
        for b in blocks:
            if b.bid not in reach:
                continue
            for s in b.succs:
                if s in reach and (dom[b.bid] >> s) & 1:
                    body = {s, b.bid}
                    # A self edge is already closed at the header. Walking
                    # its predecessors pulls in the preheader (and even
                    # sibling switch arms), manufacturing loop exits.
                    stack = [b.bid] if b.bid!=s else []
                    while stack:
                        x = stack.pop()
                        for p in blocks[x].preds:
                            if p in reach and p not in body and (dom[p] >> s) & 1:
                                body.add(p)
                                stack.append(p)
                    loops.append((s, body, b.bid))
        loops.sort(key=lambda t: len(t[1]))
        hdr = {}
        for h, body, latch in loops:
            # several back edges to one header are one loop: union the bodies,
            # otherwise the outer back edge degenerates into a goto
            if h in hdr:
                hdr[h] = (hdr[h][0] | body, hdr[h][1])
            else:
                hdr[h] = (body, latch)
        return hdr

    # ------------------------------------------------------------------
