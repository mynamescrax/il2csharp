"""Synthetic Win64 EH4 filters and continuation control flow."""
from struct import pack, pack_into

import pytest

from il2cpp import Decompiler, Lifter, demo
from il2cpp.cli import _load_runtime, find_game_files
from synth_x64 import Asm
from test_loop_headers import _block, _decompiler
from test_runtime_helpers import ENTRY, EXPORT, HELPER, OTHER, SLOT, sample


def filtered(change=''):
    init, throw = OTHER, ENTRY + 0x500
    descriptor, info = SLOT + 16, SLOT + 80
    caught = 0x28 if change != 'wrong slot' else 0x20
    filter_code = (Asm(HELPER).raw('4889542410 53 55 57 4883ec20 488bea')
                   .raw('488b7d%02x 488b07 488b18' % caught).lea_rcx(SLOT)
                   .call(init if change != 'initializer' else throw)
                   .raw('488bd3 488bc8').call(EXPORT).raw('84c0')
                   .raw('750c' if change == 'branch' else '740c')
                   .raw('48b8 0000000000000000 eb18 488b07 48894520 488d15')
                   .data(pack('<i', info - HELPER - 78))
                   .raw('488d4d20').call(throw)
                   .raw('90 4883c420 5f 5d 5b c3 cc').assemble())
    assert len(filter_code) == 97
    il = sample(bytes.fromhex('4883ec38 448bc2 8bc1 99 41f7f8 eb02 33c0 4883c438 c3'),
                helper=filter_code, exports={EXPORT: 'il2cpp_class_is_assignable_from'})
    b = il.bin
    raw = bytearray(b.d)
    name = b'.?AUIl2CppExceptionWrapper@@\0'
    off = b.va2off(descriptor) + 16
    raw[off:off+len(name)] = name
    pack_into('<4I2I2I', raw, b.va2off(info), 0, 0, 0, info + 16, 1, info + 24, 0,
              descriptor if change != 'throw type' else descriptor + 1)
    cxx = bytes.fromhex('bf20059319 b963736de0 ff1500000000 c3')
    if change == 'skip code':
        cxx = cxx[:5] + b'\xeb\x05' + cxx[5:]
    elif change == 'clobber code':
        cxx = cxx[:10] + b'\x31\xc9' + cxx[10:]
    elif change == 'skip magic':
        cxx = b'\xeb\x05' + cxx
    raw[throw-ENTRY:throw-ENTRY+len(cxx)] = cxx
    b.d = bytes(raw)
    if change == 'assignability':
        b.exports.clear()
    sizes = {HELPER: len(filter_code), throw: len(cxx)}
    il.function_extent = lambda a: (a, a + sizes.get(a, 0))
    il.typedef_full = lambda n: ('System.DivideByZeroException', 'System.Exception')[n]
    il.base_chain_tds = lambda n: (0,) if change == 'not exception' else (0, 1)
    il.type_name = lambda ty: il.typedef_full(0)
    handler = dict(try_index=0, address=HELPER, adjectives=8, type_descriptor=descriptor,
                   catch_object=40, continuations=[ENTRY + 15])
    lift = Lifter(il)
    lift.rt_init_value = init
    return lift, handler


@pytest.mark.parametrize('change', [
    '', 'wrong slot', 'throw type', 'not exception', 'branch', 'initializer', 'assignability',
    'skip code', 'clobber code', 'skip magic',
])
def test_external_filter_requires_the_entire_catch_and_rethrow_chain(change):
    from il2cpp.runtime.eh import catch_filter
    lift, handler = filtered(change)
    assert catch_filter(lift, handler) == (None if change else 'System.DivideByZeroException')


@pytest.mark.parametrize('type_name', ['Demo.Other', 'System.InvalidOperationException'])
def test_unrelated_type_test_after_a_handler_cannot_select_the_catch(type_name):
    pad = ENTRY + 16
    code = Asm(pad).ret()
    code.items.append(('rip', (bytes.fromhex('488b15'), SLOT, b'')))
    code.raw('4c8b06 0fb68230010000 41388030010000')
    code.items.append(('rel32', (bytes.fromhex('0f82'), 'miss')))
    code.raw('4d8b80c8000000 493954c0f8').jne('miss').ret().label('miss').ret()
    il = sample(bytes(16) + code.assemble())
    il.decode_slot = lambda va: {'kind': 1, 'td': 0, 'type': (0, 18 << 16),
                                  'text': 'typeof(' + type_name + ')'} if va == SLOT else None
    d = Decompiler(Lifter(il))
    blocks = [_block(0, term=('ret',)), _block(1, term=('ret',))]
    d._catch_filters = {}
    d.eh = {'pads': [pad], 'handlers': []}
    region = d._seh_build_region([pad], blocks, {ENTRY: 0, pad: 1}, {0}, 0)
    assert region['catch_type'] is None


def test_division_with_an_external_filter_and_empty_state_map(tmp_path):
    from test_computed_values import execute
    lift, handler = filtered()
    demo.write_demo(tmp_path)
    meta, _ = _load_runtime(*find_game_files(tmp_path), False)
    m = meta.methods[1]
    m.addr = ENTRY
    il = lift.il
    il.meta = lift.meta = meta
    for p, name in zip(meta.method_params(m), ('x', 'y')):
        p.name = name
    il.types += [None] * (demo.INT - len(il.types)) + [(0, 8 << 16)]
    il.type_name = lambda ty: 'int' if ty == il.types[demo.INT] else 'System.DivideByZeroException'
    il.eh_regions = lambda _: dict(pads=handler['continuations'], ntry=1, nhandlers=1,
                                    handlers=[handler], states=[], trys=[(0, 0, 1)])
    dec = Decompiler(lift)
    body = '\n'.join(dec.lift_method(m, meta.typedefs[m.declaring]))
    assert 'catch (System.DivideByZeroException)' in body, body
    assert body.count(' / ') == 1
    execute(tmp_path, 'class Program { static int Divide(int x,int y) {\n' + body + '''
        }
        static void Main() {
            if (Divide(-17,3) != -5 || Divide(12,0) != 0) throw new Exception();
            try { Divide(int.MinValue,-1); throw new Exception(); }
            catch (OverflowException) {}
        }
    }''')


def two_filters(tmp_path, change=''):
    lift, handler = filtered()
    il = lift.il
    demo.write_demo(tmp_path)
    meta, _ = _load_runtime(*find_game_files(tmp_path), False)
    il.meta = lift.meta = meta
    method = meta.methods[1]
    method.addr, method.param_count = ENTRY, 3
    for p, name in zip(meta.method_params(method), ('x', 'y', 'fallback')):
        p.name = name
    il.types = [(0, 0x12 << 16), (1, 0x12 << 16), None, (0, 8 << 16)]
    names = ['System.DivideByZeroException', 'System.OverflowException', 'System.Exception']
    il.typedef_full = lambda td: names[td]
    il.type_name = lambda ty: 'int' if ty == il.types[demo.INT] else names[ty[0]]
    il.base_chain_tds = lambda td: (td, 2)
    a = Asm(HELPER).raw('4889542410 53 55 57 4883ec20 488bea 488b7d28')
    for i in range(2):
        a.raw('488b07 488b18').lea_rcx(SLOT + (0 if change == 'same type' else i * 8))
        a.call(OTHER).raw('488bd3 488bc8').call(EXPORT).raw('84c0')
        a.je('reject' if not i and change == 'skip next' else f'next{i}')
        a.raw('48b8').data(pack('<Q', 0 if change == 'repeat' else 2 if change == 'outside' else i))
        a.jmp('end').label(f'next{i}')
    a.label('reject').raw('488b07 48894520 488d15').label('info').data(bytes(4))
    a.raw('488d4d20').call(ENTRY + 0x500).raw('90').label('end').raw('4883c420 5f 5d 5b c3 cc')
    code = bytearray(a.assemble())
    pack_into('<i', code, a.addr_of('info')-HELPER, SLOT + 80 - a.addr_of('info') - 4)
    old_extent = il.function_extent
    il.function_extent = lambda ip: (ip, ip + len(code)) if ip == HELPER else old_extent(ip)
    body = bytes.fromhex('4489442418 4883ec38 448bc2 8bc1 99 41f7f8 eb0e '
                         '8b442450 4883c438 c3 b8ffffffff 4883c438 c3')
    raw = bytearray(il.bin.d)
    raw[:len(body)] = body
    raw[HELPER-ENTRY:HELPER-ENTRY+len(code)] = code
    pack_into('<Q', raw, il.bin.va2off(SLOT+8), 0x20000003)
    il.bin.d = bytes(raw)
    il.method_starts = [ENTRY, ENTRY+len(body)]
    handler['continuations'] = [ENTRY+20, ENTRY+(20 if change == 'aliased' else 29)]
    il.eh_regions = lambda _: dict(pads=handler['continuations'], ntry=1, nhandlers=1,
                                   handlers=[handler], states=[], trys=[(0, 0, 1)])
    return lift, handler, method


@pytest.mark.parametrize('change', ['same type', 'skip next', 'repeat', 'outside', 'aliased'])
def test_two_filters_need_separate_types_and_a_complete_dispatch(tmp_path, change):
    from il2cpp.runtime.eh import catch_filters
    lift, handler, _ = two_filters(tmp_path, change)
    assert not catch_filters(lift, handler)


def test_two_catches_share_a_try_and_keep_distinct_saved_and_literal_returns(tmp_path):
    from test_computed_values import execute
    lift, _, m = two_filters(tmp_path)
    body = '\n'.join(Decompiler(lift).lift_method(m, lift.meta.typedefs[m.declaring]))
    assert body.count('try\n') == 1 and body.count('catch (') == 2, body
    assert body.index('DivideByZeroException') < body.index('OverflowException')
    execute(tmp_path, 'class Test { static int Divide(int x, int y, int fallback) {' + body + '''
        }
        static void Main() {
            if (Divide(-17, 3, 77) != -5 || Divide(4, 0, 95) != 95 ||
                Divide(int.MinValue, -1, 44) != -1) throw new Exception();
        }
    }''')


def test_independent_try_and_catch_calls_and_return_survive():
    blocks = [_block(0, stmts=['Use(v1);'], term=('jmp', 2), succs=(2,)),
              _block(1, stmts=['Use(v2);'], term=('ret',)), _block(2, term=('ret',), preds=(0,))]
    blocks[1].ret, blocks[2].ret = '2', '1'
    dec = _decompiler(blocks, 0, set(), 0)
    dec.reach, dec._pad_bids = {0, 2}, {1}
    dec._seh_regions = [dict(kind='catch', open=0, close=2, opened=False, closed=False,
                             pad=1, catch_type='System.Exception')]
    raw = []
    dec._seq(blocks, 0, set(), set(), raw, 0)
    assert 'Use(v1);' in raw and 'Use(v2);' in raw
    assert raw.index('return 2;') < raw.index('return 1;')


def test_shared_catch_returns_on_both_paths_before_a_later_normal_call(tmp_path):
    from test_computed_values import execute
    blocks = [
        _block(0, stmts=['Step(1);'], term=('fall', 1), succs=(1,)),
        _block(1, stmts=['Step(2);'], term=('fall', 2), succs=(2,), preds=(0,)),
        _block(2, stmts=['Step(3);'], term=('jmp', 5), succs=(5,), preds=(1,)),
        _block(3, term=('fall', 4), succs=(4,)),
        _block(4, term=('fall', 5), succs=(5,), preds=(3,)),
        _block(5, term=('ret',), preds=(2, 4)),
    ]
    blocks[5].ret = 'result'
    d = _decompiler(blocks, -1, set(), -1)
    d.reach, d._pad_bids = {0, 1, 2, 5}, {3}
    d._seh_regions = [dict(kind='catch', open=a, close=b, opened=False, closed=False, pad=3)
                      for a, b in [(0, 1), (2, 5)]]
    d.phi_copies = {(4, 5): ['result = -1;'], (2, 5): ['result = 7;']}
    raw = []
    d._seq(blocks, 0, set(), set(), raw, 0)
    body = '\n'.join(d._resolve_labels(raw))
    assert body.count('result = -1;') == 2 and 'goto' not in body, body
    execute(tmp_path, '''class Program {
        static int count, fail;
        static void Step(int n) { count++; if (n == fail) throw new Exception(); }
        static int Run(){ int result;
    ''' + body + '''
        }
        static void Main(){
            foreach (int i in new[]{0,1,3}) {
                fail=i; count=0;
                if(Run()!=(i==0?7:-1) || count!=(i==1?1:3)) throw new Exception();
            }
            fail=2;
            try { Run(); } catch (Exception) { return; }
            throw new Exception("middle call is outside both protected ranges");
        }
    }''')


@pytest.mark.parametrize('change', ['', 'ctor', 'descriptor', 'throw', 'forwarder', 'registered'])
def test_rethrow_does_not_fall_through_into_a_second_handler(change):
    from iced_x86 import Mnemonic
    lift, _ = filtered()
    il = lift.il
    core, ctor, throw = ENTRY + 0x700, ENTRY + 0x800, ENTRY + 0x500
    target = Asm(OTHER).sub_rsp(40).call(core).raw('c3' if change == 'forwarder' else 'cc')
    routine = (Asm(core).raw('4883ec28 488bd1 488d4c2438').call(ctor).raw('488d15')
               .data(pack('<i', SLOT + 80 - core - 24)).raw('488d4c2438')
               .call(ctor if change == 'throw' else throw).raw('cc'))
    caller = Asm(ENTRY).call(OTHER).raw('90').call(OTHER).ret()
    data = bytearray(il.bin.d)
    for item in [caller, target, routine,
                 Asm(ctor).raw('488919 488bc1 c3' if change == 'ctor' else '488911 488bc1 c3')]:
        code = item.assemble()
        data[item.base-ENTRY:item.base-ENTRY+len(code)] = code
    if change == 'descriptor':
        data[il.bin.va2off(SLOT + 32)] ^= 1
    if change == 'registered':
        il.addr_candidates[core] = [('method', 0)]
    il.bin.d = bytes(data)
    il.method_starts = [ENTRY, ENTRY + len(caller.assemble())]
    il.eh_regions = lambda _: {'pads': [ENTRY + 6]}
    dec = Decompiler(Lifter(il))
    seq, skip = dec._decode(il.meta.methods[0])
    if change:
        assert seq[-1].mnemonic == Mnemonic.RET
    else:
        assert [i.ip for i in seq] == [ENTRY, ENTRY + 6]
        dec.entry_ip, dec.last_ip = ENTRY, seq[-1].next_ip
        blocks, _ = dec._make_blocks(seq, skip)
        assert [b.term for b in blocks] == [('stop',), ('stop',)]
        assert all(not b.succs for b in blocks)


def pushed_exception(tmp_path, change=''):
    """One filtered catch stores the exception for a later bare rethrow."""
    lift, handler = filtered()
    il = lift.il
    demo.write_demo(tmp_path)
    meta, template = _load_runtime(*find_game_files(tmp_path), False)
    il.meta = lift.meta = meta
    il.types, il.field_offsets = template.types, template.field_offsets
    meta.typedefs[0].namespace, meta.typedefs[0].name = 'System', 'DivideByZeroException'
    meta.typedefs[2].namespace, meta.typedefs[2].name = 'System', 'Exception'
    il.typedef_full, il.type_name = template.typedef_full, template.type_name
    il.base_chain_tds = lambda n: (0, 2) if n == 0 else (n,)
    method, read = meta.methods[5:7]
    method.addr, method.return_type = ENTRY, demo.INT
    forward, thrown, ctor, rethrow, push, pop = (ENTRY + j*0x100 for j in range(4, 10))
    read.addr = ENTRY + 0xa00
    il.addr_to_method[read.addr] = ('method', read.index)
    il.addr_candidates[read.addr] = [('method', read.index)]
    f = (Asm(HELPER).raw('4889542410 53 55 57 4883ec20 488bea 488b7d28 488b07 488b18')
         .lea_rcx(SLOT).call(OTHER).raw('488bd3 488bc8').call(EXPORT).raw('84c0').je('miss')
         .raw('488b17 488d4d30').call(push).raw('90 48b80000000000000000').jmp('end')
         .label('miss').raw('488b07 48894520 488d15').label('fixup').data(bytes(4))
         .raw('488d4d20').call(thrown).raw('90').label('end').raw('4883c420 5f 5d 5b c3 cc'))
    filter_body = bytearray(f.assemble())
    pack_into('<i', filter_body, f.addr_of('fixup')-HELPER, SLOT+80-f.addr_of('fixup')-4)
    entry = (Asm(ENTRY).raw('48894c2408 4883ec48 c7442438')
             .raw('01000000' if change=='count' else '00000000')
             .raw('33d2').label('try').call(read.addr).raw('90 4883c448 c3')
             .label('pad').raw('488b442450 c74010ffffffff')
             .raw({'frame alias': '488bd4 c7423802000000', 'indexed slot': 'c744043801000000',
                   'pop alias': '488bd4 488b5230'}.get(change, ''))
             .raw('488d4c2438' if change=='slot' else '488d4c2430').call(pop)
             .raw('488bd0' if change=='copy' else '488bc8').label('end').call(forward).raw('cc'))
    core = (Asm(rethrow).raw('4883ec28 488bd1 488d4c2438').call(ctor).raw('488d15')
            .data(pack('<i', SLOT+80-rethrow-24)).raw('488d4c2438').call(thrown).raw('cc'))
    chunks = {ENTRY:entry.assemble(), HELPER:filter_body, forward:Asm(forward).sub_rsp(40).call(rethrow).raw('cc').assemble(),
              rethrow:core.assemble(), ctor:bytes.fromhex('488911 488bc1 c3'), read.addr:bytes.fromhex('8b4110 c3'),
              push:bytes.fromhex('48634108 488914c1 ff4108 c3'), pop:bytes.fromhex('48635108 8d42ff 894108 488b44d1f8 c3')}
    if change in ('push', 'pop'):
        addr = push if change == 'push' else pop
        chunks[addr] = chunks[addr][:-1] + b'\x90\xc3'
    data = bytearray(il.bin.d)
    for addr, chunk in chunks.items():
        data[addr-ENTRY:addr-ENTRY+len(chunk)] = chunk
    il.bin.d = bytes(data)
    handler['continuations'] = [entry.addr_of('pad')]
    old = il.function_extent
    il.function_extent = lambda va: (va, va + len(chunks[va])) if va in chunks else old(va)
    il.method_starts = [ENTRY, ENTRY + len(chunks[ENTRY]), read.addr]
    start, end = entry.addr_of('try'), entry.addr_of('end')
    il.eh_regions = lambda va: dict(pads=handler['continuations'], ntry=1, nhandlers=1, handlers=[handler],
        trys=[(0,0,1)], states=[(start,0), (end,-1)], try_ranges=[(0,0,1,[(start,end)])],
        regions=[dict(start=start, end=end, end1=end, pads=handler['continuations'])]) if va == ENTRY else None
    lift.rt_names[forward] = 'il2cpp_codegen_rethrow_exception'
    return '\n'.join(Decompiler(lift).lift_method(method, meta.typedefs[1]))


def test_native_exception_stack_rethrows_the_same_object_and_preserves_the_filter(tmp_path):
    from test_computed_values import execute
    body = pushed_exception(tmp_path)
    assert 'catch (System.DivideByZeroException)' in body and 'sub_' not in body and 'throw;' in body, body
    execute(tmp_path, '''namespace Demo { class ScoreBoard {
        int score; Exception failure;
        int ReadScore(){if(failure!=null)throw failure;return 7;}
        int Run(int points){''' + body + '''}
        static void Main(){
            var b=new ScoreBoard();
            if(b.Run(0)!=7)throw new Exception();
            b.failure=new InvalidOperationException();
            try{b.Run(0);throw new Exception();}catch(InvalidOperationException){if(b.score!=0)throw new Exception();}
            b.failure=new DivideByZeroException();
            try{b.Run(0);throw new Exception();}catch(DivideByZeroException e){
                if(!ReferenceEquals(e,b.failure)||b.score!=-1)throw new Exception();
            }
        }
    }}''')


@pytest.mark.parametrize('change', ['slot', 'push', 'pop', 'count', 'copy', 'frame alias',
                                    'indexed slot', 'pop alias'])
def test_exception_stack_requires_matching_push_pop_and_initial_count(tmp_path, change):
    assert 'sub_' in pushed_exception(tmp_path, change)


def test_consumed_epilogue_after_a_try_replays_only_its_own_value_copies():
    blocks = [_block(0), _block(1, term=('jmp', 2), succs=(2,)),
              _block(2, term=('ret',), preds=(1,)), _block(3)]
    blocks[1].consumed = blocks[2].consumed = True
    blocks[2].ret = 'v2'
    d = _decompiler(blocks, -1, set(), -1)
    d.reach, d._pad_bids = {0, 1, 2}, {3}
    d._seh_regions = [dict(kind='finally', open=0, close=2, opened=True, closed=True, pad=3)]
    d.phi_copies = {(1, 2): ['v2 = v1;']}
    out = []
    d._seq(blocks, 1, set(), set(), out, 0)
    assert out == ['v2 = v1;', 'return v2;']
    for copies, active in [(['v2 = Read();'], []), (['v2 = v1;'], ['try'])]:
        out = []
        d.phi_copies[1, 2] = copies
        d._bstack = active
        d._seq(blocks, 1, set(), set(), out, 0)
        assert out == ['goto L_1010;']


def cleanup_method(tmp_path, change='', mapped='', *, returning=False, helper=False):
    # A single call, with the same final increment on the normal and exceptional paths.
    lift, handler = filtered()
    il = lift.il
    rethrow, constructor, read, unwind = ENTRY + 0x700, ENTRY + 0x800, ENTRY + 0x900, ENTRY + 0xa00
    flush = ENTRY + 0xb00
    code = Asm(ENTRY).raw('48894c2408 53 4883ec40 488bd9 33d2')
    if returning or helper:
        code.raw('31c0 4889442428 488d442450 4889442430 4533c0 488b4c2450')
    code.label('protected').call(read).raw('894310')
    if returning:
        code.raw('8bd8')
        code.raw('89542458' if change == 'different result' else '89442458')
        if change == 'result changed':
            code.raw('ffc3')
        if change == 'save overlap':
            code.raw('c644245b00')
        if change == 'save alias':
            code.raw('488d542458 c60200')
    code.label('normal')
    if helper:
        code.raw('33d2 488b4c2450').call(flush)
    elif returning:
        code.raw('488b4c2450 ff4110')
    else:
        code.raw('ff4310')
    code.jmp('end').label('pad')
    if helper:
        code.raw('33d2 488b4c2450').call(flush)
    else:
        code.raw('488b4c2450').raw('ff4910' if change == 'cleanup' else 'ff4110')
    code.raw('488b4c2428 4885c9').jne('raise')
    if returning:
        code.raw('8b5c2454' if change == 'other reload' else '8b5c2458')
    code.label('end').raw('8bc3' if returning else '').raw('4883c440 5b c3').label('raise').call(OTHER).raw('cc')
    pad = code.addr_of('pad')
    handler.update(continuations=[pad], catch_object=32)
    funclet = bytes.fromhex('4889542410 55 4883ec20 488bea 488b4520 488b08 48894d' +
                            ('30' if change == 'slot' else '28') + ' 48b80000000000000000 4883c420 5d c3 cc')
    info = SLOT + 80
    core = (Asm(rethrow).raw('4883ec28 488bd1 488d4c2438').call(constructor).raw('488d15')
            .data(pack('<i', info - rethrow - 24)).raw('488d4c2438').call(ENTRY+0x500).raw('cc'))
    chunks = {ENTRY: code.assemble(), HELPER: funclet, OTHER: Asm(OTHER).raw('4883ec28').call(rethrow).raw('cc').assemble(),
               rethrow: core.assemble(), read: bytes.fromhex('8b4110 c3'), flush: bytes.fromhex('ff4110 c3'),
              constructor: bytes.fromhex('488911 488bc1 c3' if change != 'wrapper' else '488919 488bc1 c3'),
              unwind: bytes.fromhex('190a0200 0a72 0630')}
    data = bytearray(il.bin.d)
    for addr, chunk in chunks.items():
        data[addr-ENTRY:addr-ENTRY+len(chunk)] = chunk
    il.bin.d = bytes(data)
    demo.write_demo(tmp_path)
    meta, original = _load_runtime(*find_game_files(tmp_path), False)
    il.meta = lift.meta = meta
    il.types, il.field_offsets = original.types, original.field_offsets
    il.type_name, il.typedef_full = original.type_name, original.typedef_full
    m = meta.methods[5]
    m.addr = ENTRY
    if returning:
        m.return_type = demo.INT
    meta.methods[6].addr = read
    il.addr_candidates = {read: [('method', 6)]}
    il.addr_to_method = {read: ('method', 6)}
    if helper:
        from dataclasses import replace
        f = replace(m, index=len(meta.methods), name='Finish', param_count=0, parameter_start=-1,
                    addr=flush, return_type=demo.VOID)
        meta.methods.append(f)
        il.addr_candidates[flush] = [('method', f.index)]
        il.addr_to_method[flush] = ('method', f.index)
    il._eh4_begins, il._eh4_entries = [ENTRY], [(ENTRY, ENTRY + len(chunks[ENTRY]), unwind)]
    il.method_starts = [ENTRY, ENTRY + len(chunks[ENTRY]), read]
    extent = il.function_extent
    il.function_extent = lambda va: (va, va + len(chunks[va])) if va in chunks else extent(va)
    end = code.addr_of('normal') if mapped == 'separate' else code.addr_of('raise') if returning or helper else pad
    start = code.addr_of('protected')
    spans = [(start, end)] if mapped else []
    regions = [dict(start=start, end=end, end1=end, pads=[pad], spans=spans)] if mapped else []
    il.eh_regions = lambda va: (dict(pads=[pad], ntry=1, nhandlers=1, handlers=[handler], trys=[(1,1,2)],
                                     states=[(code.insns()[-2].ip, -1)], try_ranges=[(1,1,2,spans)], regions=regions)
                                if va == ENTRY else None)
    return '\n'.join(Decompiler(lift).lift_method(m, meta.typedefs[m.declaring]))


@pytest.mark.parametrize('mapped', ['', 'same block', 'separate'])
def test_finally_recovers_normal_and_exceptional_updates_exactly_once(tmp_path, mapped):
    from test_computed_values import execute
    body = cleanup_method(tmp_path, mapped=mapped)
    assert 'finally' in body and body.count('this.score += 1;') == 1, body
    execute(tmp_path, '''class ScoreBoard {
        int score; bool fail;
        int ReadScore() => fail ? throw new InvalidOperationException() : 41;
        void Update(int points) {''' + body + '''}
        static void Main() {
            var b = new ScoreBoard();
            b.Update(0);
            if (b.score != 42) throw new Exception("normal");
            b.fail = true;
            try { b.Update(0); throw new Exception("lost exception"); }
            catch (InvalidOperationException) { if (b.score != 43) throw new Exception("finally"); }
        }
    }''')


@pytest.mark.parametrize('returning,helper', [(True, False), (False, True), (True, True)])
def test_return_through_cleanup_and_saved_receiver_keep_both_exits(tmp_path, returning, helper):
    from test_computed_values import execute
    body = cleanup_method(tmp_path, mapped='same block', returning=returning, helper=helper)
    assert body.count('finally') == 1 and body.count('this.Finish();' if helper else 'this.score += 1;') == 1, body
    receiver = 'int' if returning else 'void'
    call = 'if (b.Update(0)!=41)throw new Exception("return value");' if returning else 'b.Update(0);'
    execute(tmp_path, '''class ScoreBoard {
        int score; bool fail;
        int ReadScore() => fail ? throw new InvalidOperationException() : 41;
        void Finish(){score++;}
        ''' + receiver + ''' Update(int points) {''' + body + '''}
        static void Main() {
            var b = new ScoreBoard();
            ''' + call + '''
            if (b.score != 42) throw new Exception("normal");
            b.fail = true;
            try { b.Update(0); throw new Exception("lost exception"); }
            catch (InvalidOperationException) { if (b.score != 43) throw new Exception("finally"); }
        }
    }''')


@pytest.mark.parametrize('change', ['different result', 'result changed', 'save overlap', 'save alias', 'other reload'])
def test_finally_needs_the_same_return_value_on_the_resume_edge(tmp_path, change):
    body = cleanup_method(tmp_path, change, mapped='same block', returning=True)
    assert 'finally' not in body and 'this.score += 1;' in body, body


def catch_with_cleanup(tmp_path, change=''):
    """The division has no IP state. Its handler and another exception share cleanup."""
    lift, inner = filtered()
    il = lift.il
    handler, core, ctor, helper, init, forward = (ENTRY + k for k in (0x600, 0x700, 0x800, 0x900, 0xa00, 0xb00))
    klass = SLOT + 0x90
    offset = 0xe0
    update = '488b82b8000000 8b08 ffc1 8908'

    def guarded(a, other=False):
        def read():
            a.items.append(('rip', (bytes.fromhex('488b15'), klass + (8 if other else 0), b'')))
        read()
        a.raw('83bae000000000').jne('ready').raw('488bca').call(init)
        read()
        return a.label('ready')

    a = Asm(ENTRY).raw('53 4883ec50 8bd9 48c744243800000000 b848000000 99 f7fb 8bd8 89442460')
    guarded(a).raw(update).jmp('done')
    a.label('catch').raw('bbf9ffffff 895c2460 488d4c2440').label('call').call(helper).jmp('done')
    a.label('finally').raw('488d4c2440').call(init if change == 'target' else helper)
    a.raw('488b4c2438 4885c9').jne('raise').raw('8b5c2460').label('done').raw('8bc3 4883c450 5b c3')
    a.label('raise').call(forward).raw('cc')
    entry = a.assemble()
    inner.update(continuations=[a.addr_of('catch')])
    outer = dict(inner, try_index=1, address=handler, catch_object=48, continuations=[a.addr_of('finally')])
    funclet = bytes.fromhex('4889542410 55 4883ec20 488bea 488b4530 488b08 48894d' +
                            ('40' if change == 'save' else '38') + ' 48b80000000000000000 4883c420 5d c3 cc')
    info = SLOT + 80
    rethrow = (Asm(core).raw('4883ec28 488bd1 488d4c2438').call(ctor).raw('488d15')
               .data(pack('<i', info - core - 24)).raw('488d4c2438').call(ENTRY + 0x500).raw('cc'))
    action = guarded(Asm(helper).sub_rsp(40), change == 'slot')
    action.raw(update if change != 'operation' else update.replace('ffc1', 'ffc9'))
    if change == 'extra call':
        action.call(init)
    chunks = {ENTRY: entry, handler: funclet, core: rethrow.assemble(), ctor: bytes.fromhex('488911488bc1c3'),
              helper: action.raw('4883c428c3').assemble(), init: b'\xc3',
              forward: Asm(forward).sub_rsp(40).call(core).raw('cc').assemble()}
    raw = bytearray(il.bin.d)
    for address, code in chunks.items():
        raw[address - ENTRY:address - ENTRY + len(code)] = code
    il.bin.d = bytes(raw)
    demo.write_demo(tmp_path)
    meta, original = _load_runtime(*find_game_files(tmp_path), False)
    il.meta = lift.meta = meta
    il.types, il.field_offsets = original.types, original.field_offsets
    il.cctor_offset = offset
    original_name = il.type_name
    il.type_name = lambda ty: original_name(ty) if ty == il.types[0] else original.type_name(ty)
    original_slot = il.decode_slot
    il.decode_slot = lambda va: (dict(kind=1, idx=1, td=1, type=il.types[1], text='typeof(ScoreBoard)')
                                 if va in (klass, klass+8) else original_slot(va))
    il.static_off_path = lambda td, pos, ty=None: ('Count', il.types[demo.INT]) if td == 1 and pos == 0 else None
    lift.rt_names[init] = 'il2cpp_runtime_class_init'
    lift._runtime_checked.discard(forward)
    lift._probe_va_cache = {}
    extent = il.function_extent
    il.function_extent = lambda va: (va, va+len(chunks[va])) if va in chunks else extent(va)
    il.method_starts = [ENTRY, ENTRY+len(entry)]
    m = meta.methods[3]
    m.addr = ENTRY
    meta.method_params(m)[0].name = 'n'
    p, q, z = a.addr_of('catch'), a.addr_of('finally'), a.addr_of('call')
    if change == 'handler':
        inner['adjectives'] = 0
    region = dict(start=p, end=z, end1=z, spans=[(p,z)], pads=[q], tlow=1, thigh=3, chigh=4)
    eh = dict(ntry=2, nhandlers=2, pads=[p,q], handlers=[inner,outer], trys=[(2,2,3),(1,3,4)],
              try_ranges=[(2,2,3,[]),(1,3,4,[(p,z)])], regions=[region], try_pads=[[p],[q]])
    if change == 'range':
        eh['try_ranges'][0][3].append((ENTRY, p))
    il.eh_regions = lambda va: eh if va == ENTRY else None
    return '\n'.join(Decompiler(lift).lift_method(m, meta.typedefs[m.declaring]))


def test_result_catch_and_finally_rejoin_after_one_update(tmp_path):
    from test_computed_values import execute
    body = catch_with_cleanup(tmp_path)
    assert body.count('finally') == body.count('catch (System.DivideByZeroException)') == 1, body
    assert body.count('ScoreBoard.Count += 1;') == 1, body
    assert body.count('RunClassConstructor') == 1
    assert body.index('finally') < body.index('RunClassConstructor') < body.index('ScoreBoard.Count += 1;')
    execute(tmp_path, 'class ScoreBoard { static int Count; static int Divide(int n){' + body + '''
        }
        static void Main(){
            if (Divide(2)!=36 || Count!=1 || Divide(0)!=-7 || Count!=2 || Divide(-8)!=-9 || Count!=3)
                throw new Exception();
        }
    }''')


@pytest.mark.parametrize('change', ['handler', 'target', 'save', 'slot', 'operation', 'extra call', 'range'])
def test_result_cleanup_requires_the_same_effect_on_all_three_paths(tmp_path, change):
    body = catch_with_cleanup(tmp_path, change)
    assert 'finally' not in body and 'ScoreBoard.Count += 1;' in body


@pytest.mark.parametrize('change', ['slot', 'cleanup', 'wrapper'])
def test_incomplete_cleanup_evidence_cannot_delete_the_normal_update(tmp_path, change):
    body = cleanup_method(tmp_path, change)
    assert 'finally' not in body and 'this.score += 1;' in body


def test_exception_only_cleanup_cannot_run_on_normal_completion(tmp_path):
    from test_computed_values import execute
    body = cleanup_method(tmp_path, 'cleanup', 'separate')
    assert 'finally' not in body and 'catch' in body, body
    execute(tmp_path, '''class ScoreBoard {
        int score; bool fail;
        int ReadScore() => fail ? throw new InvalidOperationException() : 41;
        void Update(int points) {''' + body + '''}
        static void Main() {
            var b = new ScoreBoard();
            b.Update(0);
            if (b.score != 42) throw new Exception("normal");
            b.fail = true;
            try { b.Update(0); throw new Exception("lost exception"); }
            catch (InvalidOperationException) { if (b.score != 41) throw new Exception("exceptional"); }
        }
    }''')


@pytest.mark.parametrize('loop', [False, True])
def test_adjacent_regions_close_before_opening_the_next_clause(tmp_path, loop):
    from test_computed_values import execute
    blocks = [
        _block(0, stmts=['Step(1);'], term=('fall', 1), succs=(1,)),
        _block(1, stmts=['Step(2);'], term=('jcc', 5, 2) if loop else ('fall', 2),
               cond='again' if loop else None, succs=(5, 2) if loop else (2,), preds=(0, 5) if loop else (0,)),
        _block(2, term=('ret',), preds=(1,)),
        _block(3, term=('ret',)),
        _block(4, term=('ret',)),
    ]
    if loop:
        blocks.append(_block(5, stmts=['again = false;'], term=('jmp', 1), succs=(1,), preds=(1,)))
    blocks[2].ret, blocks[3].ret, blocks[4].ret = '0', '1', '2'
    d = _decompiler(blocks, 1 if loop else -1, {1, 5} if loop else set(), 5 if loop else -1)
    d.reach = {0, 1, 2, 5} if loop else {0, 1, 2}
    d._pad_bids = {3, 4}
    d._seh_regions = [dict(kind='catch', open=p, close=p+1, opened=False, closed=False, pad=p+3,
                           catch_type=name) for p, name in enumerate(('System.Exception', 'System.ArgumentException'))]
    out = []
    d._seq(blocks, 0, set(), set(), out, 0)
    body = '\n'.join(d._resolve_labels(out))
    assert body.index('catch (System.Exception)') < body.rindex('try') < body.index('Step(2);'), body
    execute(tmp_path, """class T {
        static int fail;
        static void Step(int n){
            if(fail==n)throw new ArgumentException();
            if(fail==3 && n==2)throw new InvalidOperationException();
        }
        static int Run(bool again){""" + body + """}
        static void Main(){
            for(fail=0;fail<3;fail++)if(Run(true)!=fail)throw new Exception("wrong catch");
            try { Run(false); } catch(InvalidOperationException){ return; }
            throw new Exception("sibling caught a later exception");
        }
    }""")


@pytest.mark.parametrize('extra', ['', 'call', 'store', 'unrelated', 'branch'])
def test_adjacent_catches_share_only_the_straight_line_argument_setup(tmp_path, extra):
    from iced_x86 import Decoder
    from test_computed_values import execute
    blocks = [
        _block(0, stmts=['Step(1);'], term=('jmp', 2), succs=(2,)),
        _block(1, stmts=['value = -1;'], term=('fall', 2), succs=(2,)),
        _block(2, stmts=['snapshot = value;'], term=('fall', 3), succs=(3,), preds=(0, 1)),
        _block(3, stmts=['Step(2);'], term=('jmp', 5), succs=(5,), preds=(2,)),
        _block(4, stmts=['snapshot -= 100;'], term=('fall', 5), succs=(5,)),
        _block(5, term=('ret',), preds=(3, 4)),
    ]
    blocks[-1].ret = 'snapshot'
    more = {'call': 'e801020000', 'store': '897318', 'branch': '7401'}.get(extra, '')
    setup = bytes.fromhex('8b7318 4531c0 8bd7 488bcb ' + more)
    blocks[2].insns = list(Decoder(64, setup, ip=0x1030-len(setup)))
    d = _decompiler(blocks, -1, set(), -1)
    d.reach = {0, 2, 3, 5}
    d._pad_bids = {1, 4}
    d.eh = {'regions': [{'start': 0x1000}, {'start': 0x1040 if extra == 'unrelated' else 0x1030}]}
    d._catch_filters = {0x1010: 'System.InvalidOperationException'}
    first = d._seh_build_region([0x1010], blocks, d.ip2bid, d.reach, 0, 0x1030, 0x1030)
    if extra:
        assert first['close'] == 3
        return
    assert first['close'] == 2
    d._seh_regions = [first, dict(kind='catch', open=3, close=5, opened=False, closed=False, pad=4,
                                  catch_type='System.InvalidOperationException')]
    lines = []
    d._seq(blocks, 0, set(), set(), lines, 0)
    body = '\n'.join(d._resolve_labels(lines))
    assert body.index('value = -1;') < body.index('snapshot = value;') < body.rindex('try'), body
    execute(tmp_path, '''class Program {
        static int fail;
        static void Step(int n){if ((fail & n)!=0)throw new InvalidOperationException();}
        static int Run(){int value=7;int snapshot;''' + body + '''}
        static void Main(){
            for(fail=0;fail<4;fail++)
                if(Run()!=((fail%2==1?-1:7)-(fail>1?100:0)))throw new Exception();
        }
    }''')


@pytest.mark.parametrize('nested', [False, True])
def test_a_try_opening_at_the_join_does_not_protect_either_input_arm(tmp_path, nested):
    from test_computed_values import execute
    blocks = [
        _block(0, term=('jcc', 2, 1), succs=(2, 1), cond='skip'),
        _block(1, term=('fall', 2), succs=(2,), preds=(0,), stmts=['Before();']),
        _block(2, term=('fall', 3), succs=(3,), preds=(0,1), stmts=['Work();']),
        _block(3, term=('ret',), preds=(2,)),
        _block(4, term=('ret',)),
        _block(5, term=('ret',)),
    ]
    blocks[3].ret, blocks[4].ret, blocks[5].ret = '0','1','2'
    d = _decompiler(blocks, -1, set(), -1)
    d.reach, d._pad_bids = {0,1,2,3},{4,5}
    d._seh_regions = [dict(kind='catch',open=2,close=3,opened=False,closed=False,pad=4,
                           catch_type='System.InvalidOperationException')]
    if nested:
        d._seh_regions.insert(0, dict(kind='catch',open=2,close=3,opened=False,closed=False,pad=5,
                                      catch_type='System.Exception'))
    lines = []
    d._seq(blocks,0,set(),set(),lines,0)
    body = '\n'.join(d._resolve_labels(lines))
    assert body.index('Before();') < body.index('try') < body.index('Work();'), body
    assert not d._bstack and not d._pclose
    execute(tmp_path, '''class T {
        static int fail;
        static void Before(){if(fail==1)throw new InvalidOperationException();}
        static void Work(){if(fail==2)throw new InvalidOperationException();}
        static int Run(bool skip){''' + body + '''}
        static void Main(){
            fail=1;
            try {Run(false);throw new Exception("earlier exception swallowed");}
            catch(InvalidOperationException){}
            if(Run(true)!=0)throw new Exception("branch");
            fail=2;
            if(Run(true)!=1||Run(false)!=1)throw new Exception("handler");
        }
    }''')
