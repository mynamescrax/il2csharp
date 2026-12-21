"""Execute C# recovered from original Win64 examples, including GCC -O2 idioms."""
from copy import copy
from struct import pack

import pytest

from dotnet_case import execute
from il2cpp import Decompiler, Lifter, demo
from il2cpp.cli import _load_runtime, find_game_files
from il2cpp.prelude import IncompleteLift
from synth_x64 import Asm


@pytest.fixture
def native(tmp_path):
    demo.write_demo(tmp_path)
    meta, il = _load_runtime(*find_game_files(tmp_path), False)
    dec = Decompiler(Lifter(il))
    base = demo.BASE + 0x10000
    a = meta.methods[6]
    b = copy(a)
    b.index, b.name, b.addr = len(meta.methods), 'Boost', a.addr + 0x1000
    meta.methods.append(b)
    il.addr_candidates[b.addr] = [('method', b.index)]
    il.addr_to_method[b.addr] = ('method', b.index)
    il.eh_regions = lambda va: None
    il.bin.is_exec_va = lambda va: va in (a.addr, b.addr)

    def lift(text, *, instance=False, ret=8, arg=8, name='A', array=None, names=None, byref=False,
             types=None, probe=None, rank=1):
        a.name = name
        method = copy(meta.methods[5 if instance else 1])
        method.addr, method.name = base, 'Example'
        method.return_type = len(il.types)
        il.types.extend([ret if isinstance(ret, tuple) else (0, ret << 16), (0, arg << 16)])
        for p, n in zip(meta.method_params(method), names or ('y' if instance else 'xy')):
            p.type, p.name = method.return_type + 1, n
        if array is not None:
            meta.method_params(method)[0].type = len(il.types)
            il.types.append((0x7000, (0x1d if rank == 1 else 0x14) << 16))
            il.type_from_ptr = lambda p: (0, array << 16) if p == 0x7000 else None
            il._array_element_rank = lambda p: (il.type_from_ptr(p), rank)
        if byref:
            meta.method_params(method)[0].type = len(il.types)
            il.types.append((0, (arg << 16) | (1 << 29)))
        for p, ty in zip(meta.method_params(method), types or ()):
            p.type = len(il.types)
            il.types.append(ty)
        code = bytearray()
        for token in text.split():
            if token in ('A', 'B', 'PROBE'):
                va = base + 0x1000 if token == 'PROBE' else (a if token == 'A' else b).addr
                code.extend(b'\xe8' + pack('<i', va - base - len(code) - 5))
            elif token == 'JNE_A':
                code.extend(b'\x0f\x85' + pack('<i', a.addr - base - len(code) - 6))
            else:
                code.extend(bytes.fromhex(token))
        def read(va, n):
            if probe and va == base + 0x1000:
                return probe[:n]
            return bytes(code[va - base:va - base + n]) if va >= base else None
        il.bin.read = read
        if probe:
            il.bin.is_exec_va = lambda va: va in (base, base + 0x1000)
        il.next_method_start = lambda va: base + len(code)
        return '\n'.join(dec.lift_method(method, meta.typedefs[method.declaring]))

    lift.il = il
    return lift


def test_conditional_copy_of_the_tested_reference_retains_its_type(native, tmp_path):
    ty = (0, 14 << 16)
    keep = native('31c0 4885c9 480f44c8 4889c8 c3', ret=ty, types=[ty])
    take = native('31c0 4885c9 480f45c1 c3', ret=ty, types=[ty])
    fallback = native('4889c8 4885c9 480f44c2 c3', ret=ty, types=[ty, ty])
    different = native('4889c8 4885d2 480f44c2 c3', ret=ty, types=[ty, ty])
    for body in (keep, take):
        assert body == 'return x;', body
    execute(tmp_path, '''class Test {
        static string Fallback(string x,string y){''' + fallback + '''}
        static string Different(string x,string y){''' + different + '''}
        static void Main(){
            foreach(string x in new string[]{null,"","a"})
                foreach(string y in new string[]{null,"b"}){
                    if(!ReferenceEquals(x??y,Fallback(x,y)))throw new Exception();
                    if(!ReferenceEquals(y==null?null:x,Different(x,y)))throw new Exception();
                }
        }
    }''')


def test_unmodified_null_arm_does_not_replace_the_reference_after_the_join(native):
    ty = (0, 14 << 16)
    # RDX is only observed, never written, while selecting its length.
    body = native('31c0 4885d2 7403 8b4210 4889d0 c3', ret=ty, types=[ty, ty])
    assert 'return y;' in body, body
    changed = native('4885d2 7503 4889ca 4889d0 c3', ret=ty, types=[ty, ty])
    assert 'return y;' not in changed and 'x' in changed, changed


def test_lea_keeps_bitwise_precedence_and_partial_destination(native, tmp_path):
    # Two join points feed the same (value ^ 31) - 12 expression.
    loop = native('8d045201c885d2744f89d183c00783e10783c101f6c2107433'
                  '4189c04129d04183f8f27d3bc3662e0f1f84000000000083f20583f8f27d19'
                  '4189c04183f01fa8017425418d40f4f6c21074cd83e90173df01d0c30f1f4000'
                  'b901000000ebed904489c0ebe70f1f00428d0402c3')
    scaled = native('89c8 83f01f 8d0445f4ffffff c3')
    bias = native('89c8 83f01f 8d0405f4ffffff c3')
    short = native('89c8 668d42f4 c3')
    execute(tmp_path, 'class Test { static int Loop(int x,int y){unchecked{' + loop + '''
        }}
        static int Scaled(int x){unchecked{''' + scaled + '''
        }}
        static int Bias(int x){unchecked{''' + bias + '''
        }}
        static int Short(int x,int y){''' + short + '''
        }
        static void Main(){
            if(Loop(int.MinValue,2)!=int.MinValue+1) throw new Exception("join");
            foreach(int x in new[]{int.MinValue,-654321,0,42,int.MaxValue}){
                if(Scaled(x)!=unchecked((x^31)*2-12)) throw new Exception("scale");
                if(Bias(x)!=unchecked((x^31)-12)) throw new Exception("bias");
                if(Short(x,-7)!=((x & ~65535) | 65517)) throw new Exception("short");
            }
        }
    }''')


def test_call_order_count_and_saved_field_survive_name_changes(native, tmp_path):
    cases = {
        'discard': ('534883ec2089d3 A 89d84883c4205bc3', 7, 6),
        'twice': ('56534883ec284889cb89d6 A 4889d9 A 89f04883c4285b5ec3', 7, 7),
        'reverse': ('56534883ec284889cb A 4889d989c6 B 29f04883c4285b5ec3', 9, 15),
        'reuse': ('4883ec28 A 01c04883c428c3', 12, 6),
        'old': ('534883ec208b5910 A 89d84883c4205bc3', 5, 6),
        'snapshot': ('534883ec208b5910 A 01d84883c4205bc3', 11, 6),
        'store': ('534883ec204889cb A c743104d0000004883c4205bc3', 6, 77),
        'conditional': ('4883ec2885d275088b41104883c428c348894c2430 A 488b4c24308b41104883c428c3', 6, 6),
    }
    declarations, checks = [], []
    for name in ('A', 'AdvanceX', 'AdvanceXX'):
        declarations.append(f'int {name}() => ++score;')
        for k, (code, expected, field) in cases.items():
            body = native(code, name=name, instance=True)
            assert body.count('this.' + name + '()') == code.split().count('A'), body
            declarations.append(f'int {k}_{name}(int y) {{ {body} }}')
            checks.append(f's.score = 5; if (s.{k}_{name}(7) != {expected} || s.score != {field}) '
                          f'throw new Exception("{k}_{name}");')
    execute(tmp_path, 'class ScoreBoard { int score; int Boost() => score = score*2+3;\n' +
            '\n'.join(declarations) + '\nstatic void Main(){var s = new ScoreBoard();\n' +
            '\n'.join(checks) + '}}')


def test_getter_side_effects_execute_at_the_call_even_when_unused(native, tmp_path):
    discard = native('534883ec2089d3 A 89d84883c4205bc3', name='get_Advance', instance=True)
    twice = native('4883ec28 A 01c0 4883c428 c3', name='get_Advance', instance=True)
    reverse = native('56534883ec284889cb A 4889d989c6 B 29f04883c4285b5ec3',
                     name='get_Advance', instance=True)
    assert all(s.count('Advance') == 1 for s in (discard, twice, reverse))
    execute(tmp_path, '''class ScoreBoard {
        int score;
        int Advance => ++score;
        int Boost() => score = score*2+3;
        int Discard(int y) {''' + discard + '''
        }
        int Twice(int y) {''' + twice + '''
        }
        int Reverse(int y) {''' + reverse + '''
        }
        static void Main(){
            var s = new ScoreBoard();
            if (s.Discard(4)!=4 || s.score!=1) throw new Exception("discard");
            if (s.Twice(4)!=4 || s.score!=2) throw new Exception("twice");
            if (s.Reverse(4)!=6 || s.score!=9) throw new Exception("reverse");
        }
    }''')


def test_old_values_survive_writes_and_calls_through_aliases(native, tmp_path):
    board = (1, 0x12 << 16)
    ref_int = (0, (8 << 16) | (1 << 29))
    pair = [(0x7000, 0x1d << 16)] * 2
    arrays = native('8b4120 c742200b000000 c3', array=8, types=pair)
    refs = native('8b01 c7020b000000 c3', types=[ref_int, ref_int])
    fields = native('8b4110 c742100b000000 c3', types=[board, board])
    flags = native('31c0 833910 c7020b000000 0f94c0 c3', types=[ref_int, ref_int])
    call = native('53 4883ec20 8b5910 A 01d8 4883c420 5b c3', types=[board])
    expr = native('53 4883ec20 8b5910 01d3 A 01d8 4883c420 5b c3', types=[board])
    spill = native('4883ec38 8b4110 89442428 A 03442428 4883c438 c3', types=[board])
    execute(tmp_path, '''class ScoreBoard {
        int score = 16; int A() => ++score;
        static int Arrays(int[] x,int[] y) {''' + arrays + '''}
        static int Refs(ref int x,ref int y) {''' + refs + '''}
        static int Fields(ScoreBoard x,ScoreBoard y) {''' + fields + '''}
        static int Flags(ref int x,ref int y) {''' + flags + '''}
        static int Call(ScoreBoard x,int y) {''' + call + '''}
        static int Expr(ScoreBoard x,int y) {''' + expr + '''}
        static int Spill(ScoreBoard x,int y) {''' + spill + '''}
        static void Main(){
            var a = new[]{16}; var b = new ScoreBoard(); int n = 16;
            if (Arrays(a,a)!=16 || a[0]!=11) throw new Exception("array");
            if (Refs(ref n,ref n)!=16 || n!=11) throw new Exception("ref");
            n=16;
            if (Flags(ref n,ref n)!=1 || n!=11) throw new Exception("flags");
            if (Fields(b,b)!=16 || b.score!=11) throw new Exception("field");
            if (Call(b,5)!=23 || b.score!=12) throw new Exception("call");
            if (Expr(b,5)!=30 || b.score!=13) throw new Exception("expr");
            if (Spill(b,5)!=27 || b.score!=14) throw new Exception("spill");
        }
    }''')


def test_boolean_return_uses_only_the_low_byte(native, tmp_path):
    methods, checks = [], []
    for i, (code, expected) in enumerate([
        ('89c8 c3', '(x & 255) != 0'),
        ('89c8 83e001 c3', '(x & 1) != 0'),
        ('b800010000 c3', 'false'),
        ('b801010000 c3', 'true'),
        ('88c8 0fb6c0 c3', '(x & 255) != 0'),
        ('89c8 39d1 0f94c0 c3', 'x == y'),
    ]):
        body = native(code, ret=2)
        methods.append(f'static bool B{i}(int x,int y) {{ {body} }}')
        checks.append(f'if (B{i}(x,y) != ({expected})) throw new Exception("{i}");')
    execute(tmp_path, 'class T {' + '\n'.join(methods) + '''
        static void Main() {
            foreach(int x in new [] {0, 1, 127, 128, 255, 256, 257, -1, -256, int.MinValue})
            foreach(int y in new [] {x, x+1}) {
        ''' + '\n'.join(checks) + '}}}')


def test_ref_parameters_named_like_locals_keep_their_writes(native, tmp_path):
    methods, checks = [], []
    for i, name in enumerate(('num1', 'v1', 'obj1', 't0', 'flag1', 'real2', 's_10')):
        body = native('8911 c3', ret=1, byref=True, names=(name, 'num2'))
        clear = native('c70100000000 c3', ret=1, byref=True, names=(name, 'num2'))
        methods.append(f'static void F{i}(ref int {name}, int num2) {{ {body} }}')
        methods.append(f'static void C{i}(ref int {name}, int num2) {{ {clear} }}')
        checks.append(f'F{i}(ref x,{i+1}); if(x!={i+1}) throw new Exception("{name}");')
        checks.append(f'C{i}(ref x,1); if(x!=0) throw new Exception("{name} clear");')
    execute(tmp_path, 'class T {' + '\n'.join(methods) + 'static void Main(){int x=0;' + '\n'.join(checks) + '}}')


def test_bool_predicates_use_managed_values_in_all_consumers(native, tmp_path):
    pred = native('84c9 0f94c0 c3', arg=2, ret=2)
    choose = native('b802000000 ba03000000 84c9 0f44c2 c3', arg=2, ret=8)
    branch = native('84c9 7506 b803000000 c3 b802000000 c3', arg=2)
    execute(tmp_path, '''class Program {
        static bool Pred(bool x) {''' + pred + '''}
        static int Choose(bool x) {''' + choose + '''}
        static int Branch(bool x) {''' + branch + '''}
        static void Main() {
            foreach (var x in new[]{false,true})
                if (Pred(x)==x || Choose(x)!=(x?2:3) || Branch(x)!=(x?2:3)) throw new Exception();
        }
    }''')


def test_frame_homes_push_pop_and_stack_updates(native, tmp_path):
    cases = [
        ('51 31c9 58 c3', 'x'),
        ('51 89d1 51 58 5a 01d0 c3', 'x+y'),
        ('55 4889e5 4883ec20 894df8 8b442418 4883c420 5d c3', 'x'),
        ('55 4883ec38 488d6c2420 895508 8b442428 4883c438 5d c3', 'y'),
        ('894c2408 b820000000 4829c4 8b442428 4883c420 c3', 'x'),
        ('89542408 4989e3 4883ec20 4c89dc 8b442408 c3', 'y'),
        ('894c2408 4883ec20 4c8d5c2420 4c89dc 8b442408 c3', 'x'),
        ('89542408 55 4889e5 4883ec20 c9 8b442408 c3', 'y'),
        ('894c2408 55 4989e3 4c89dd 4883ec20 8b4510 c9 c3', 'x'),
        ('89542408 55 4989e3 4883ec20 498d6bf0 8b4520 4883c420 5d c3', 'y'),
        ('4883ec28 894c2420 ff442420 8b442420 4883c428 c3', 'x+1'),
        ('4883ec28 894c2420 01542420 8b442420 4883c428 c3', 'x+y'),
        ('4883ec28 894c2420 85d2 7409 8b442420 4883c428 c3 8b442420 4883c428 c3', 'x'),
    ]
    funcs, checks = [], []
    for i, (code, expected) in enumerate(cases):
        body = native(code)
        assert 'unknown' not in body, body
        funcs.append(f'static int F{i}(int x,int y) {{ unchecked {{ {body} }} }}')
        checks.append(f'if (F{i}(x,y) != ({expected})) throw new Exception("{i}");')
    execute(tmp_path, 'class Program {\n' + '\n'.join(funcs) + '''
        static void Main() {unchecked {
            foreach (int x in new[]{0,3,-123,int.MinValue,int.MaxValue})
            foreach (int y in new[]{-1,0,145}) {
    ''' + '\n'.join(checks) + '}}}}')


def test_partial_stores_preserve_every_other_byte_of_fields_and_stack_homes(native, tmp_path):
    cases = [
        ('8851', '885424', 0, '(x & ~255) | (byte)y'),
        ('8851', '885424', 1, '(x & ~65280) | (byte)y << 8'),
        ('8851', '885424', 3, '(x & 0xffffff) | y << 24'),
        ('668951', '66895424', 0, '(x & ~65535) | (ushort)y'),
        ('668951', '66895424', 2, '(ushort)x | y << 16'),
        ('fe41', 'fe4424', 0, '(x & ~255) | (byte)(x+1)'),
        ('660151', '66015424', 0, '(x & ~65535) | (ushort)(x+y)'),
        ('8871', '887424', 1, '(x & ~65280) | (y & 65280)'),  # DH
    ]
    methods, checks = [], []
    for i, (field, stack, disp, expected) in enumerate(cases):
        f = native(field + f'{16+disp:02x}' + '8b4110c3', instance=True)
        s = native('4883ec28 894c2420 ' + stack + f'{32+disp:02x}' + ' 8b442420 4883c428 c3')
        assert 'unsafe' not in f + s and 'unknown' not in f + s, (f, s)
        methods += [f'int F{i}(int y) {{ unchecked {{ {f} }} }}', f'static int S{i}(int x,int y) {{ unchecked {{ {s} }} }}']
        checks.append(f'b.score=x; if (b.F{i}(y)!=({expected}) || b.score!=({expected}) || S{i}(x,y)!=({expected})) '
                      f'throw new Exception($"{i}: {{x}},{{y}}");')
    mid = native('0fb74111 c3', instance=True)
    shifted = native('4883ec28 894c2420 0fbe442422 4883c428 c3')
    constant = native('4883ec28 c7442420ffffffff 8b442420 4883c428 c3')
    execute(tmp_path, 'class ScoreBoard { int score;\n' + '\n'.join(methods) +
            '\nint Mid() {' + mid + '}\nstatic int Shifted(int x) {' + shifted +
            '}\nstatic int Constant() {' + constant + '''}
        static void Main() { unchecked {
            var b = new ScoreBoard();
            if (Constant()!=-1) throw new Exception("constant");
            var v = new[]{0, 1, 255, -1, 65535, int.MinValue, int.MaxValue, 0x3578a823};
            foreach (int x in v) foreach (int y in v) {
                b.score=x;
                if (b.Mid()!=(ushort)(x>>8) || Shifted(x)!=(sbyte)(x>>16)) throw new Exception("offset");
        ''' + '\n'.join(checks) + '}}}}')


def test_stack_allocation_paths_rejoin_only_after_a_proved_frame_reset(native, tmp_path):
    head = '55 4883ec20 488d6c2410 894d04 85d2 7404 4883ec10 '
    tail = ' 488d6510 5d c3'
    body = native(head + '8b4504' + tail)
    assert 'unknown' not in body and 'unsafe' not in body
    execute(tmp_path, 'class Program { static int F(int x,int y) {' + body + '''
        }
        static void Main() {
            if (F(12,0)!=12 || F(-39,1)!=-39) throw new Exception();
        }
    }''')
    for bad in ('8b442414', '8b4504', '488bed'):
        with pytest.raises(IncompleteLift, match='stack depth'):
            native(head + bad + (' 5d c3' if bad == '8b4504' else tail))


@pytest.mark.parametrize('code', [
    '4889cc',                    # unrelated value replaces RSP
    '4883e4e0',                  # unproved alignment
    '488d640c08',                # indexed RSP
    '4887d4',                    # exchange with RSP
    '89ec',                      # truncated ESP
    'c9',                        # no frame for LEAVE
    '4883ec08 ffc9 75f8',        # stack depth changes on each entry backedge
    '90 4883ec08 ffc9 75f8',     # same problem on an internal backedge
])
def test_unproved_stack_pointer_does_not_reuse_the_previous_home(native, code):
    with pytest.raises(IncompleteLift, match='stack|frame'):
        native(code + ' 8b442408 c3')


STACK_PROBE = ('4883ec10 4c891424 4c895c2408 4d33db 4c8d542418 4c2bd0 4d0f42d3 '
               '654c8b1c2510000000 4d3bd3 7316 664181e200f0 4d8d9b00f0ffff '
               '41c60300 4d3bd3 75f0 4c8b1424 4c8b5c2408 4883c410 c3')


def test_probed_variable_stack_buffer_is_separate_from_fixed_homes(native, tmp_path):
    code = ('55 4883ec30 488d6c2420 895508 89c8 PROBE 4829c4 4c8d542420 '
            '41c70207000000 418b02 034508 488d6510 5d c3')
    body = native(code, probe=bytes.fromhex(STACK_PROBE))
    assert 'stackalloc byte[' in body and 'unknown' not in body, body
    execute(tmp_path, 'class Test { static int Run(int x,int y){' + body + '''
        }
        static void Main() {
            if(Run(32,3)!=10 || Run(128,-1)!=6) throw new Exception();
        }
    }''')


@pytest.mark.parametrize('change', ['early return', 'overwrite length', 'no restore', 'wrong page', 'wrong branch'])
def test_stack_probe_cannot_hide_an_unrelated_call(native, change):
    probe = {
        'early return': 'c3' + STACK_PROBE,
        'overwrite length': STACK_PROBE.replace('4d33db', '4833c0'),
        'no restore': STACK_PROBE.partition('4c8b1424')[0] + 'c3',
        'wrong page': STACK_PROBE.replace('00f0ffff', '00f8ffff'),
        'wrong branch': STACK_PROBE.replace('75f0', '7500'),
    }[change]
    with pytest.raises(IncompleteLift, match='stack'):
        native('55 4883ec30 488d6c2420 89c8 PROBE 4829c4 4c8d542420 488d6510 5d c3',
               probe=bytes.fromhex(probe))


def test_setcc_memory_preserves_flags_and_adjacent_bytes(native, tmp_path):
    stack = native('4883ec28 39d1 0f9f442420 0fb6442420 4883c428 c3')
    fields = native('395110 0f944111 8b4110 c3', instance=True)
    ref = native('83fa00 0f9401 0f94c0 c3', arg=2, ret=2, types=[(0,(2<<16)|(1<<29)),(0,8<<16)])
    execute(tmp_path, '''class ScoreBoard {
        int score;
        static int Stack(int x,int y) {''' + stack + '''}
        int Update(int y) {''' + fields + '''}
        static bool Flag(ref bool x,int y) {''' + ref + '''}
        static void Main() {
            var b = new ScoreBoard();
            foreach (int x in new[]{int.MinValue, -1,0,1,256,int.MaxValue})
            foreach (int y in new[]{-1,0,1,256}) {
                b.score=x;
                if (Stack(x,y)!=(x>y?1:0)) throw new Exception("stack");
                if (b.Update(y)!=((x & ~65280) | (x==y?256:0))) throw new Exception("field");
                bool value=y!=0;
                if (Flag(ref value,y)!=(y==0) || value!=(y==0)) throw new Exception("flag");
            }
        }
    }''')


@pytest.mark.parametrize('mode', ['std', 'unresolved'])
def test_unsupported_repeat_directions_or_destinations_decline(native, mode):
    code = '57 4889cf 89d1 b878563412 fd f3ab fc 5fc3' if mode == 'std' else 'f3ab c3'
    with pytest.raises(IncompleteLift):
        native(code)


def test_forward_rep_stores_cover_the_requested_range_and_leave_zero_count(native, tmp_path):
    ptr = [(0x7000, 0x0f << 16)]
    methods, checks = [], []
    for width, store in [(1, 'f3aa'), (2, 'f366ab'), (4, 'f3ab'), (8, 'f348ab')]:
        body = native('57 4889cf 89d1 48b878563412aabbccdd ' + store + ' 89c8 5f c3', types=ptr)
        methods.append(f'static int Fill{width}(byte* x,int y) {{ unchecked {{ {body} }} }}')
        checks.append(f'''
            for(int j=0;j<80;j++) x[j]=0;
            if (Fill{width}(x+1,n)!=0) throw new Exception("count");
            for(int j=0;j<80;j++) {{
                int expected = j>0 && j<=n*{width} ? (byte)(0xddccbbaa12345678UL >> (8*((j-1)%{width}))) : 0;
                if (x[j]!=expected) throw new Exception($"{width}: {{j}}");
            }}''')
    execute(tmp_path, 'unsafe class Program {\n' + '\n'.join(methods) + '''
        static void Main() { unchecked {
            byte* x = stackalloc byte[80];
            for (int n=0;n<10;n++) {
        ''' + '\n'.join(checks) + '}}}}')


def test_temporaries_never_capture_parameter_names(native, tmp_path):
    call = native('53 89d3 A 01d8 5b c3', instance=True, names=['t1000'])
    entry = native('01ca ffc9 85c9 7ff8 8bc2 c3', names=['v32', 'v33'])
    execute(tmp_path, '''class ScoreBoard {
        int A() => 3;
        int Add(int t1000) {''' + call + '''
        }
        static int Sum(int v32, int v33) {''' + entry + '''
        }
        static void Main(){
            if (new ScoreBoard().Add(4)!=7 || Sum(5,17)!=32) throw new Exception();
        }
    }''')


def test_ref_argument_loads_writes_and_live_old_values(native, tmp_path):
    exchange = native('8b01 8911 c3', byref=True)
    increment = native('0111 8b01 c3', byref=True)
    replace = native('488b01 488911 c3', byref=True, arg=14, ret=14)
    clear = native('488b01 48c70100000000 c3', byref=True, arg=28, ret=28)
    for body in (exchange, increment, replace, clear):
        assert 'unsafe' not in body and 'unknown' not in body, body
    execute(tmp_path, '''class Program {
        static int Swap(ref int x, int y) {''' + exchange + '''
        }
        static int Add(ref int x, int y) {''' + increment + '''
        }
        static string Replace(ref string x, string y) {''' + replace + '''
        }
        static object Clear(ref object x) {''' + clear + '''
        }
        static void Main(){
            int i=42; string s="hello"; object o=new object(), first=o;
            if (Swap(ref i, 3)!=42 || i!=3 || Add(ref i, 4)!=7 || i!=7) throw new Exception();
            if (Replace(ref s,"yes")!="hello" || s!="yes") throw new Exception();
            if (!ReferenceEquals(first,Clear(ref o)) || o!=null) throw new Exception();
        }
    }''')


def test_high_byte_writes_preserve_an_existing_low_predicate(native, tmp_path):
    loaded = native('0fb6c1 b47f c3', types=[(0, 2 << 16)])
    predicate = native('31c0 39d1 0f94c0 b47f c3')
    execute(tmp_path, 'class T { static int Loaded(bool x){' + loaded +
            '} static int Predicate(int x,int y){' + predicate + '''}
        static void Main(){
            if(Loaded(false)!=0x7f00 || Loaded(true)!=0x7f01 ||
               Predicate(1,2)!=0x7f00 || Predicate(2,2)!=0x7f01)throw new Exception();
        }
    }''')


def test_word_logic_keeps_only_requested_lanes_and_avoids_sign_extended_or(native, tmp_path):
    rotate = native('0fb7c1 66c1e103 66c1e80d 660bc1 c3', arg=7, ret=7)
    wide = native('89c8 660bc2 c3')
    high = native('89c8 0ae6 c3')
    assert len(rotate) < 200, rotate
    (tmp_path / 'Directory.Build.props').write_text(
        '<Project><PropertyGroup><WarningsAsErrors>CS0675</WarningsAsErrors></PropertyGroup></Project>')
    execute(tmp_path, 'class T { static ushort Rotate(ushort x){' +
            rotate + '} static int Wide(int x,int y){' + wide + '} static int High(int x,int y){' + high + '''}
        static void Main(){unchecked{
            for(int i=0;i<65536;i++){
                if(Rotate((ushort)i)!=(ushort)((i<<3)|(i>>13)))throw new Exception("rotate");
                int a=(i*345791)^int.MinValue, b=i*12345;
                if(Wide(a,b)!=(a|(b&65535)) || High(a,b)!=(a|(b&0xff00)))throw new Exception("partial");
            }
        }}
    }''')


def test_movd_and_movq_reinterpret_scalar_bits_in_both_directions(native, tmp_path):
    single = native('660f6ec1 c3', ret=12)
    bits = native('660f7ec0 c3', arg=12)
    double = native('66480f6ec1 c3', arg=10, ret=13)
    wide = native('66480f7ec0 c3', arg=13, ret=10)
    add = native('660f6ec1 f30f58c1 c3', ret=12, types=[(0,8<<16),(0,12<<16)])
    sum_bits = native('f20f58c1 66480f7ec0 c3', arg=13, ret=10)
    low = native('660f7ec0 c3', arg=13, ret=10)
    execute(tmp_path, 'class T { static float Single(int x){' + single +
            '} static int Bits(float x){' + bits + '} static double Double(long x){' + double +
            '} static long Wide(double x){' + wide + '} static float Add(int x,float y){' + add +
            '} static long SumBits(double x,double y){' + sum_bits + '} static long Low(double x){' + low + '''}
        static void Main(){unchecked{
            foreach(int x in new[]{0,1,-1, int.MinValue,0x3f800000,0x7fc01002,0x7f800000,0x4c001234}){
                float f=BitConverter.Int32BitsToSingle(x);
                if(BitConverter.SingleToInt32Bits(Single(x))!=x || Bits(f)!=x || !Add(x,3.25f).Equals(f+3.25f))
                    throw new Exception("single "+x);
            }
            foreach(long x in new[]{0L,1L,-1L,long.MinValue,0x3ff0000000000000L,0x7ff8123456789abcL,0x7ff0000000000000L}){
                double d=BitConverter.Int64BitsToDouble(x);
                if(BitConverter.DoubleToInt64Bits(Double(x))!=x || Wide(d)!=x || Low(d)!=(uint)x ||
                   SumBits(d,2.5)!=BitConverter.DoubleToInt64Bits(d+2.5))throw new Exception("double "+x);
            }
        }}
    }''')


def test_wide_consumers_use_the_written_dword_and_zero_upper_bits(native, tmp_path):
    high = native('8bc1 48f7e2 488bc2 c3', ret=10, types=[(0,8<<16), (0,10<<16)])
    quotient = native('8bc1 4c8bc2 31d2 49f7f0 c3', ret=10, types=[(0,8<<16), (0,10<<16)])
    signed = native('8bc1 4c8bc2 4899 49f7f8 c3', ret=10, types=[(0,8<<16), (0,10<<16)])
    transfer = native('660f6ec1 66480f7ec0 c3', ret=10)
    shift = native('b801000000 48d3e0 c3', ret=10)
    shift64 = native('48c7c001000000 48d3e0 c3', ret=10)
    for body in (high, quotient, signed, transfer, shift, shift64):
        assert 'unknown' not in body, body
    execute(tmp_path, '''class T {
        static long High(int x,long y){''' + high + '''}
        static long Divide(int x,long y){''' + quotient + '''}
        static long DivideSigned(int x,long y){''' + signed + '''}
        static long Move(int x){''' + transfer + '''}
        static long Shift(int x){''' + shift + '''}
        static long Shift64(int x){''' + shift64 + '''}
        static void Main(){unchecked{
            foreach(int x in new[]{0,1,-1,0x3f800000,0x7fc04001,int.MinValue,int.MaxValue}){
                if(Move(x)!=(uint)x)throw new Exception("MOVD followed by MOVQ");
                foreach(long y in new[]{2L,3,-7,long.MaxValue,long.MinValue}){
                    long hi=(long)(((System.Numerics.BigInteger)(uint)x*(ulong)y)>>64);
                    if(High(x,y)!=hi || Divide(x,y)!=(long)((uint)x/(ulong)y) || DivideSigned(x,y)!=(uint)x/y)
                        throw new Exception("wide operand "+x+","+y);
                }
            }
            for(int i=0;i<129;i++)if(Shift(i)!=(1L<<i)||Shift64(i)!=(1L<<i))throw new Exception("SHL "+i);
        }}
    }''')


def test_subtraction_immediates_use_signed_lane_and_self_sub_clears_carry(native, tmp_path):
    less8 = native('80e9ff 0f9cc0 c3', ret=2)
    less16 = native('6681e9ff80 0f9cc0 c3', ret=2)
    adc = native('29c0 83d100 8bc1 c3')
    sbb = native('4829c0 83d900 8bc1 c3')
    for body in (less8, less16, adc, sbb):
        assert 'unknown' not in body, body
    execute(tmp_path, '''class T {
        static bool Byte(int x){''' + less8 + '''}
        static bool Word(int x){''' + less16 + '''}
        static int Adc(int x){''' + adc + '''}
        static int Sbb(int x){''' + sbb + '''}
        static void Main(){unchecked{
            for(int x=0;x<=65535;x++){
                if(Byte(x)!=((sbyte)x < -1) || Word(x)!=((short)x < (short)0x80ff) ||
                   Adc(x)!=x || Sbb(x)!=x)throw new Exception("sub "+x);
            }
        }}
    }''')


def test_floating_call_result_survives_an_unrelated_accumulator_definition(native, tmp_path):
    # Two arguments, a scalar XMM0 result and a separately computed dividend.
    code = '4883ec28 PROBE 48c7c02a000000 f2480f2cc8 4899 48f7f9 4883c428 c3'
    helper = bytes.fromhex('f20f58c1 c3')
    native.il.function_extent = lambda va: (va, va + len(helper)) if va == demo.BASE + 0x11000 else (va, va+4096)
    body = native(code, arg=13, ret=10, probe=helper)
    name = 'sub_%x' % (demo.BASE + 0x11000)
    assert body.count(name) == 1 and 'unknown' not in body, body
    execute(tmp_path, '''class Test {
        static int calls;
        static double ''' + name + '''(double a,double b){calls++;return a+b;}
        static long Run(double x,double y){''' + body + '''}
        static void Main(){
            if(Run(1.25,1.75)!=14 || Run(-2.25,-1.5)!=-14 || calls!=2)throw new Exception();
            try{Run(1,-1);throw new Exception();}catch(DivideByZeroException){}
        }
    }''')


def test_truncating_sse_conversions_use_integer_indefinite_on_invalid_input(native, tmp_path):
    f32 = native('f30f2cc0 c3', arg=12)
    f64 = native('f3480f2cc0 c3', arg=12, ret=10)
    d32 = native('f20f2cc0 c3', arg=13)
    d64 = native('f2480f2cc0 c3', arg=13, ret=10)
    execute(tmp_path, '''class T {
        static int F32(float x){checked{''' + f32 + '''}}
        static long F64(float x){checked{''' + f64 + '''}}
        static int D32(double x){checked{''' + d32 + '''}}
        static long D64(double x){checked{''' + d64 + '''}}
        static int I(double x)=>x>=-2147483648d&&x<2147483648d?(int)x:int.MinValue;
        static long L(double x)=>x>=-9223372036854775808d&&x<9223372036854775808d?(long)x:long.MinValue;
        static void Main(){
            foreach(double x in new[]{double.NaN,double.NegativeInfinity,double.PositiveInfinity,0,-0d,1.85,-2.75,
                2147483648d,2147483647.875,-2147483648.25,-2147483649d,Math.BitDecrement(9223372036854775808d),
                9223372036854775808d,-9223372036854775808d,double.MaxValue,double.MinValue}){
                float f=(float)x;
                if(F32(f)!=I(f)||F64(f)!=L(f)||D32(x)!=I(x)||D64(x)!=L(x))throw new Exception("CVTT "+x);
            }
        }
    }''')


def test_boolean_bits_are_numbers_when_used_by_arithmetic(native, tmp_path):
    cases = [
        ('0fb6c1 83f001 83c003 c3', 'x ? 3 : 4'),
        ('0fb6c1 01d0 c3', 'y + (x ? 1 : 0)'),
        ('0fb6c1 0fafc2 c3', 'x ? y : 0'),
        ('0fb6c1 8d4003 c3', 'x ? 4 : 3'),
        ('0fb6c1 6bc007 c3', 'x ? 7 : 0'),
        ('0fb6c1 ffc0 c3', 'x ? 2 : 1'),
        ('0fb6c1 f7d8 c3', 'x ? -1 : 0'),
    ]
    methods, checks = [], []
    for i, (code, expected) in enumerate(cases):
        body = native(code, types=[(0, 2 << 16)])
        methods.append(f'static int F{i}(bool x,int y) {{ unchecked {{ {body} }} }}')
        checks.append(f'if (F{i}(x,y) != ({expected})) throw new Exception("{i}");')
    execute(tmp_path, 'class Program {\n' + '\n'.join(methods) + '''
        static void Main(){ unchecked {
            foreach(bool x in new[]{false,true}) foreach(int y in new[]{-12,0,7,int.MaxValue}){
    ''' + '\n'.join(checks) + '}}}}')


def test_registered_conditional_tail_has_a_real_return_on_each_path(native, tmp_path):
    body = native('85d2 JNE_A 8bc2 c3', instance=True)
    assert body.count('this.A()') == 1 and 'goto ' not in body
    execute(tmp_path, 'class ScoreBoard { int count; int A() => ++count; int F(int y) {' + body + '''
        }
        static void Main() {
            var s = new ScoreBoard();
            if (s.F(0)!=0 || s.F(5)!=1 || s.F(2)!=2 || s.count!=2) throw new Exception();
        }
    }''')


def test_branch_into_a_nonreturning_call_keeps_the_call(native):
    body = native('85d2 7406 A cc b807000000 c3', instance=True)
    assert 'this.A()' in body and 'if (' in body and 'return 7;' in body
    assert body.index('this.A()') < body.index('throw ') < body.index('Native trap')


def test_converging_empty_paths_preserve_the_memory_access_in_the_test(native, tmp_path):
    body = native('83792000 7401 90 b809000000 c3', array=8)
    assert 'x[' in body
    execute(tmp_path, 'class Program { static int F(int[] x) {' + body + '''
        }
        static void Main(){
            if (F(new[]{0})!=9 || F(new[]{1})!=9) throw new Exception();
            try { F(null); throw new Exception(); } catch (NullReferenceException) {}
            try { F(new int[0]); throw new Exception(); } catch (IndexOutOfRangeException) {}
        }
    }''')


@pytest.mark.parametrize('code', ['cc', '0f0b'])
def test_unidentified_trap_cannot_become_fallthrough(native, code):
    body = native(f'85d2 7506 b807000000 c3 {code}', instance=True)
    assert 'Native trap' in body and 'return 7;' in body
    assert native(code).startswith('throw ')


def test_branch_into_a_closed_loop_preserves_its_effects(native):
    body = native('85d2 7406 ff4110 ebfb 90 b807000000 c3', instance=True)
    assert 'this.score' in body and 'if (' in body and 'while (' in body and 'return 7;' in body
    assert body.index('while (') < body.index('this.score')
    assert 'while (true)' in native('ebfe')


def test_loop_starting_at_entry_uses_the_carried_value(native, tmp_path):
    # The first block has two inputs: the caller's arguments and its own back edge.
    body = native('01ca ffc9 85c9 7ff8 8bc2 c3')
    assert ('while (' in body or 'for (' in body) and 'goto ' not in body
    execute(tmp_path, 'class Program { static int Sum(int x, int y) {\n' + body + '''
    }
    static void Main(){
        for (int i = -10; i <= 200; i++) {
            int expected = 31 + (i <= 1 ? i : i*(i+1)/2);
            if (Sum(i, 31) != expected) throw new Exception(i.ToString());
        }
    }}''')


def test_loop_exits_reach_their_own_returns_and_edge_copies(native, tmp_path):
    def search():
        return (Asm().label('head').raw('85c9').je('miss').raw('39d1').je('hit')
                .raw('ffc9').jmp('head'))

    cases = [
        (search().label('miss').raw('b80b000000c3').label('hit').raw('b815000000c3'),
         'x >= y && y > 0 ? 21 : 11'),
        (search().label('miss').raw('8d4201').jmp('end').label('hit').raw('8d4207').label('end').ret(),
         'y + (x >= y && y > 0 ? 7 : 1)'),
        # A break and an exhausted header reach the same return with different values.
        (Asm().label('head').raw('89c885c9').je('end').raw('83c00639d1').je('end')
         .raw('ffc9').jmp('head').label('end').ret(), 'x >= y && y > 0 ? y + 6 : 0'),
        (Asm().raw('90').label('head').raw('ffc939d1').je('hit').raw('85c9').jne('head')
         .raw('b80b000000c3').label('hit').raw('b815000000c3'), 'x > y && y >= 0 ? 21 : 11'),
    ]
    funcs, checks = [], []
    for i, (asm, expected) in enumerate(cases):
        body = native(asm.assemble().hex())
        funcs.append(f'static int F{i}(int x,int y) {{ {body} }}')
        checks.append(f'if (F{i}(x, y) != ({expected})) throw new Exception($"{i}: {{x}},{{y}}");')
    execute(tmp_path, 'class Program {\n' + '\n'.join(funcs) + '''
    static void Main(){
        for (int x = 1; x < 20; x++)
            for (int y = -2; y < 25; y++) {
    ''' + '\n'.join(checks) + '}}}')


def test_indexed_lea_returns_the_element_before_the_write(native, tmp_path):
    deferred = native('4863c2 488d1481 8b448120 8d4801 894a20 c3', array=8)
    direct = native('4863c2 488d548120 8b02 8d4801 890a c3', array=8)
    for body in (deferred, direct):
        assert 'x[' in body and 'unsafe' not in body and 'unknown' not in body, body
    execute(tmp_path, 'class Program { static int Deferred(int[] x,int y){unchecked{' + deferred + '''
        }}
        static int Direct(int[] x,int y){unchecked{''' + direct + '''
        }}
        static void Main(){
            var a=new[]{10,31,4};
            if(Deferred(a,1)!=31 || Direct(a,1)!=32 || a[1]!=33 || a[0]!=10 || a[2]!=4) throw new Exception();
        }
    }''')


def test_rectangular_array_uses_the_same_bounds_record_as_the_data(native, tmp_path):
    code = ('41b802000000 4c8b4910 4863c2 4963d0 490faf4110 4801d0 '
            '488d4c8120 8b01 c7014d000000 c3')
    body = native(code, array=8, rank=2)
    assert 'x[' in body and 'unsafe' not in body and 'unknown' not in body, body
    execute(tmp_path, 'class Program { static int Change(int[,] x, int y) {' + body + '''
        }
        static void Main(){
            var a=new int[3,5]; a[1,2]=93; a[0,2]=28;
            if(Change(a,1)!=93 || a[1,2]!=77 || a[0,2]!=28) throw new Exception();
            try{Change(new int[2,2],0); throw new Exception();}catch(IndexOutOfRangeException){}
        }
    }''')


@pytest.mark.parametrize('save', [False, True])
def test_pair_unrolled_array_cursor_uses_element_offsets_and_64_bit_counter(native, tmp_path, save):
    # Two independent accumulators, a pointer to the second int in each
    # pair and a conditional final load for an odd number of elements.
    code = ('48895c2408 48635918 4533c0 458bc8 458bd8 458bd0 4883fb02 7c26 '
            '488d53fe 48d1ea 488d4124 48ffc2 4c8d1412 0f1f00 '
             '440340fc 440308 488d4008 4883ea01 75ef 4c3bd3 7d0f '
             '66660f1f840000000000 468b5c9120 488b5c2408 438d0401 4103c3 c3')
    if save:
        code = code.replace('7c26', '7c2b').replace('488d4124', '488d4124 48897c2410')
    body = native(code, array=8)
    assert 'unsafe' not in body and 'unknown' not in body and 'x[' in body, body
    execute(tmp_path, 'class Program { static int Sum(int[] x) { unchecked {\n' + body + '''
        }}
        static void Main() {
            var r = new Random(879);
            for (int n=0; n<200; n++) {
                var values = new int[n]; int sum = 0;
                for (int i=0;i<n;i++) { values[i] = r.Next() ^ (i << 29); sum = unchecked(sum + values[i]); }
                if (sum != Sum(values)) throw new Exception("Length " + n);
            }
            try { Sum(null); throw new Exception(); } catch (NullReferenceException) {}
        }
    }''')


def test_private_cursors_support_reverse_order_skipped_elements_and_paired_arrays(native, tmp_path):
    reverse = native('448b4118 4183e801 4963c0 7819 488d0c81 4883c120 3911 7413 '
                     '41ffc8 4883e904 4883e801 79ef b8ffffffff c3 418bc0 c3', array=8)
    skip = native('448b4918 4533c0 418bd0 4585c9 7e1a 4883c120 8b01 85c0 7405 '
                  '780e 4403c0 ffc2 4883c104 413bd1 7cea 418bc0 c3', array=8)
    total = native('48895c2410 8b4118 33d2 83e801 488bd9 4c63d8 448bc2 448bd2 7857 '
                   '4983fb01 7c34 4d8d4b01 4883c11c 49d1e9 4a8d0c99 4b8d0409 4c2bd8 '
                   '660f1f840000000000 035104 440301 488d49f8 4983e901 75f0 4d85db 7810 '
                   '6666660f1f840000000000 468b549b20 418d0410 4103c2 488b5c2410 c3 488b5c2410 8bc2 c3',
                   array=8)
    pair = native('4883ec08 48634118 4533c0 4c8bd9 85c0 7e52 48895c2410 4c8d5220 48635a18 458bc8 '
                  '48893c24 4c2bda 488bf8 0f1f4000 4c3bcb 7d1e 438b0413 418d4801 413b02 410f45c8 '
                  '49ffc1 4983c204 448bc1 4c3bcf 7cdd 488b5c2410 418bc0 488b3c24 4883c408 c3 '
                  '418bc0 4883c408 c3', array=8, types=[(0x7000, 0x1d << 16)] * 2)
    for body in (reverse, skip, total, pair):
        assert 'unsafe' not in body and 'unknown' not in body and 'x[' in body, body
    assert 'y[' in pair
    execute(tmp_path, 'class Program { static int Last(int[] x,int y){' + reverse + '''
        }
        static int Sum(int[] x){unchecked{''' + total + '''}}
        static int Skip(int[] x){''' + skip + '''}
        static int Equal(int[] x,int[] y){''' + pair + '''}
        static void Main(){
            var r = new Random(173);
            for (int n = 0; n < 129; n++) {
                var a = new int[n]; var b = new int[(n * 3) % 73]; int same=0, sum=0, prefix=0;
                for(int i=0;i<n;i++){
                    a[i] = r.Next(-2,6);
                    sum+=a[i];
                    if(i<b.Length && (b[i]=r.Next(-2,6))==a[i])same++;
                }
                foreach(int x in a){ if(x<0)break; prefix+=x; }
                if(Sum(a)!=sum || Skip(a)!=prefix || Equal(a,b)!=same || Equal(a,a)!=n)
                    throw new Exception("length "+n);
                for(int k=-3;k<=6;k++) if(Last(a,k)!=Array.LastIndexOf(a,k)) throw new Exception("reverse");
            }
            if(Equal(new int[0], null)!=0)throw new Exception("early exit");
        }
    }''')


def test_paired_array_cursor_accepts_precomputed_deltas_and_offset_writes(native, tmp_path):
    args = dict(array=8, types=[(0x7000, 0x1d << 16)]*2)
    # r9=x-y before RDX becomes the cursor. MOVSXD must keep negative elements.
    a = Asm().raw('448b4118 4533d2 4585c0').je('exit')
    a.raw('4c8bc9 4c2bca 4883c220').label('loop')
    a.raw('49630c11 486302 482bc8 4c03d1 488d5204 4183e801').jne('loop')
    diff = native(a.label('exit').raw('498bc2').ret().assemble().hex(), ret=10, **args)
    # r8=y-x after the seed, reading y[i], then writing y[i+1].
    a = Asm().raw('4533c9 44394918').je('exit')
    a.raw('4c8bc2 488d4120 4c2bc1').label('loop')
    a.raw('428b1400 41ffc1 0310 4289540004 488d4004 443b4918').jne('loop')
    prefix = native(a.label('exit').ret().assemble().hex(), ret=1, **args)
    for body in (diff, prefix):
        assert 'x[' in body and 'y[' in body and 'unsafe' not in body and 'unknown' not in body, body
    execute(tmp_path, '''class T {
        static long Diff(int[] x,int[] y){''' + diff + '''}
        static void Prefix(int[] x,int[] y){unchecked{''' + prefix + '''}}
        static void Main(){unchecked{
            var r=new Random(412);
            for(int n=0;n<127;n++){
                var x=new int[n];var y=new int[n+1];long sum=0;
                for(int i=0;i<n;i++){x[i]=r.Next()^int.MinValue;y[i]=r.Next();sum+=(long)x[i]-y[i];}
                if(Diff(x,y)!=sum||Diff(x,x)!=0)throw new Exception("delta");
                y[0]=10;Prefix(x,y);
                int v=10;for(int i=0;i<n;i++){v+=x[i];if(y[i+1]!=v)throw new Exception("prefix");}
            }
        }}
    }''')


def test_cursor_from_an_array_field_snapshots_the_reference_once(native, tmp_path):
    il = native.il
    il.meta.fields[0].type = len(il.types)
    il.types.append((0x7050, 0x1d << 16))
    il.type_from_ptr = lambda ptr: (0, 8 << 16) if ptr == 0x7050 else None
    code = ('4863d2 488b4110 4883c020 41b801000000 '
            '440faf00 488d4004 4883ea01 75f2 418bc0 c3')
    body = native(code, instance=True)
    assert body.count('this.score') == 1 and 'unsafe' not in body and 'unknown' not in body, body
    execute(tmp_path, '''class ScoreBoard {
        int[] score;
        int Product(int y){unchecked{''' + body + '''}}
        static void Main(){
            var b=new ScoreBoard {score=new[]{-4,20,33,101,70000}};
            int expected=1;
            for(int n=1;n<=b.score.Length;n++){
                expected=unchecked(expected*b.score[n-1]);
                if(b.Product(n)!=expected)throw new Exception("product");
            }
        }
    }''')


def test_character_and_string_cursors_recover_element_types_and_nulls(native, tmp_path):
    chars = native('4c634118 b815000000 4d85c0 7e24 488d5120 0f1f4000 66660f1f840000000000 '
                   '0fb70a 488d5202 6bc01f 03c1 4983e801 75ee c3', array=3)
    strings = native('4c634118 33c0 4d85c0 7e1a 4883c120 90 488b11 4885d2 7403 034210 '
                     '4883c108 4983e801 75eb c3', array=14)
    for body in (chars, strings):
        assert 'unsafe' not in body and 'unknown' not in body and 'x[' in body, body
    assert chars.count('x[') == strings.count('x[') == 1 and '.Length' in strings
    execute(tmp_path, 'class Program { static int Hash(char[] x) { unchecked {' + chars + '''}}
        static int Total(string[] x){''' + strings + '''}
        static void Main(){unchecked{
            for(int n=0;n<101;n++){
                int sum=0, hash=21;
                var chars=new char[n];var strings=new string[n];
                for(int i=0;i<n;i++){
                    chars[i]=(char)(i*27017);hash=hash*31+chars[i];
                    if(i%3!=1){ strings[i]=new string(chars[i],i%8); sum+=i%8; }
                }
                if(Total(strings)!=sum || Hash(chars)!=hash)throw new Exception("length "+n);
            }
            try{ Total(null); throw new Exception(); }catch(NullReferenceException){}
        }}
    }''')


def test_zero_and_a_wide_array_index_join_without_boxing(native, tmp_path):
    # XOR EAX writes all of RAX, including the upper half. The other arm
    # sign-extends a real index, and the common load consumes the full register.
    body = native('31c0 85d2 7e03 4863c2 8b448120 c3', array=8)
    assert 'object ' not in body and 'unsafe' not in body, body
    execute(tmp_path, 'class Test { static int Read(int[] x, int y){' + body + '''
        }
        static void Main(){
            int[] a = {9, 21, 33};
            if (Read(a,-1)!=9 || Read(a,0)!=9 || Read(a,2)!=33) throw new Exception();
        }
    }''')


def test_equal_calculations_in_sibling_blocks_do_not_share_a_local(native, tmp_path):
    # The first use after the join can trigger a binding at just one definition.
    body = native('89c8 31d0 01d0 85d2 7405 8d0480 eb03 8d0480 8d4801 01c8 c3')
    execute(tmp_path, 'class Program { static int F(int x,int y){ unchecked {' + body + '''
        }}
        static void Main(){ unchecked {
            foreach(int x in new[]{7,-1,0,int.MinValue,int.MaxValue})
            foreach(int y in new[]{0,-11,5})
                if(F(x,y)!=((x^y)+y)*10+1) throw new Exception();
        }}
    }''')


def test_bitwise_combinations_of_setcc_and_partially_overwritten_registers(native, tmp_path):
    methods, checks = [], []
    # DL receives a bit; EDX retains the other three bytes of y. EAX is
    # zero-extended from AL before the final dword operation.
    for i, (op, symbol) in enumerate([('21d0', '&'), ('09d0', '|'), ('31d0', '^')]):
        body = native('89d0 85c9 0f95c2 85c0 0f95c0 0fb6c0 ' + op + ' c3')
        methods.append(f'static int F{i}(int x,int y) {{ unchecked {{ {body} }} }}')
        checks.append(f'if (F{i}(x,y) != (a {symbol} b)) throw new Exception("{i}");')
    execute(tmp_path, 'class Program {\n' + '\n'.join(methods) + '''
        static void Main(){
            foreach(int x in new[]{0,1,-1}) foreach(int y in new[]{0,-1,3,257,int.MinValue}){
                int a=y!=0?1:0, b=(y&~255)|(x!=0?1:0);
    ''' + '\n'.join(checks) + '}}}')


def test_variable_shifts_distinguish_preserved_flags_from_shifted_results(native, tmp_path):
    methods, checks = [], []
    # EDX is shifted by CL. With a zero masked count, the preceding CMP
    # still supplies the condition, even if the result register is nonzero.
    for i, (code, expected) in enumerate([
        ('d3e2 0f94c0', 'n==0 ? x==y : (y<<n)==0'),
        ('d3fa 0f98c0', 'n==0 ? x-y<0 : (y>>n)<0'),
        ('d3ea 0f92c0', 'n==0 ? (uint)x<(uint)y : ((y>>(n-1))&1)!=0'),
        ('d3e2 0f97c0', 'n==0 ? (uint)x>(uint)y : ((y>>(32-n))&1)==0 && (y<<n)!=0'),
        ('d3ca 0f93c0', 'n==0 ? (uint)x>=(uint)y : ((y>>(n-1))&1)==0'),
        ('d2c2 0f92c0', 'n==0 ? (uint)x<(uint)y : ((y>>((-n)&7))&1)!=0'),
        ('66d3ca 0f92c0', 'n==0 ? (uint)x<(uint)y : ((y>>((n-1)&15))&1)!=0'),
        ('d3c2 0f94c0', 'x==y'),
    ]):
        body = native('31c0 39d1 ' + code + ' c3')
        assert 'unknown' not in body, (i, body)
        methods.append(f'static int F{i}(int x,int y){{unchecked{{{body}}}}}')
        checks.append(f'if(F{i}(x,y)!=(({expected})?1:0))throw new Exception($"{i}: {{x}}/{{y}}");')
    execute(tmp_path, 'class Test {' + '\n'.join(methods) + '''
        static void Main(){unchecked{
            foreach(int x in new[]{int.MinValue,-1,0,1,4,7,8,15,16,24,31,32,33,64})
            foreach(int y in new[]{int.MinValue,-65537,-1,0,1,2,128,256,65535,int.MaxValue}){
                int n=x&31;
    ''' + '\n'.join(checks) + '}}}}')


def test_movd_integer_lane_to_float_and_double_uses_the_actual_low_dword(native, tmp_path):
    single = native('660f6ec1 0f5bc0 c3', ret=12)
    double = native('660f6ec1 f30fe6c0 c3', arg=10, ret=13)
    wide = native('f2480f2cc0 c3', arg=13, ret=10)
    assert 'unknown' not in single + double + wide
    execute(tmp_path, 'class Test { static float F(int x){' + single + '''
        }
        static double D(long x){''' + double + '''}
        static long Truncate(double x){''' + wide + '''}
        static void Main(){ unchecked {
            foreach(long x in new[]{long.MinValue, -4294967297L, int.MinValue,-1L,0,1,123456789L, long.MaxValue}){
                if (F((int)x)!=(float)(int)x || D(x)!=(double)(int)x) throw new Exception("convert");
            }
            if (Truncate(123456789012.75)!=123456789012L) throw new Exception("truncate");
        }}
    }''')


def pair_layout(native):
    from il2cpp.metadata import FieldDef
    il, meta = native.il, native.il.meta
    pair = meta.typedefs[2]
    pair.name, pair.field_count, pair.method_count, pair.bitfield = 'Pair', 2, 0, 1
    meta.fields[pair.field_start:] = [FieldDef('A', demo.INT, 1), FieldDef('B', demo.INT, 2)]
    il.type_sizes[2], il.field_offsets[2] = 8, [16, 20]
    ty = il.types[2] = (2, 0x11 << 16)
    meta.fields[0].type = 2
    il.type_sizes[1] = 8
    return ty


def test_small_struct_registers_and_spills_keep_both_fields(native, tmp_path):
    from il2cpp import ParamDef
    ty = pair_layout(native)
    low = native('8bc1 c3', types=[ty])
    high = native('48c1e920 8bc1 c3', types=[ty])
    dot = native('4c8bc2 488bc1 48c1e820 49c1e820 4d63c0 4898 490fafc0 '
                 '4c63c2 4863d1 4c0fafc2 4903c0 c3', types=[ty, ty], ret=10)
    make = native('894c2420 89542424 488b442420 c3', ret=ty)
    combine = native('488bc1 48c1e820 8d0441 c3', types=[ty])
    change = native('448b4110 015110 8b4114 034110 4103c0 c3', instance=True)
    update = native('4863c2 89442408 8d0400 8944240c 488b442408 48894110 c3', instance=True, ret=1)
    meta = native.il.meta
    callee = meta.methods[6]
    callee.flags |= 0x10
    callee.parameter_start, callee.param_count = len(meta.params), 1
    meta.params.append(ParamDef('p', 42, 2))
    passed = native('4883ec28 89542424 894c2420 488b4c2420 A 4883c428 c3', name='Combine')
    assert '.A' in low and '.B' in high and '.A' in change and '.B' in change
    assert all('new Demo.Pair' in b for b in (make, passed, update)), (make, passed, update)
    execute(tmp_path, '''namespace Demo {
        struct Pair { public int A,B; }
        class ScoreBoard {
            Pair score;
            static int Low(Pair x){''' + low + '''}
            static int High(Pair x){''' + high + '''}
            static long Dot(Pair x,Pair y){unchecked{''' + dot + '''}}
            static Pair Make(int x,int y){''' + make + '''}
            public static int Combine(Pair x){unchecked{''' + combine + '''}}
            static int Pass(int x,int y){''' + passed + '''}
            int Change(int y){unchecked{''' + change + '''}}
            void Update(int y){unchecked{''' + update + '''}}
            static void Main(){unchecked{
                foreach(int a in new[]{int.MinValue,-1024,-1,0,123,int.MaxValue})
                foreach(int b in new[]{-1,0,1,193,int.MaxValue}){
                    Pair x=Make(a,b), y=Make(b,a);
                    if (Low(x)!=a || High(x)!=b || Dot(x,y)!=2L*a*b ||
                        Combine(x)!=a+2*b || Pass(a,b)!=a+2*b)throw new Exception("register pair");
                    var item = new ScoreBoard{score=x};
                    if(item.Change(3)!=a+a+3+b || item.score.A!=a+3 || item.score.B!=b)throw new Exception("field");
                    item.Update(a);
                    if(item.score.A!=a || item.score.B!=a*2)throw new Exception("spill");
                }
            }}
        }
    }''')


@pytest.mark.parametrize('change', ['explicit', 'readonly', 'gap', 'missing', 'overlap', 'byref'])
def test_register_struct_initialization_requires_complete_writable_unaliased_storage(native, change):
    ty = pair_layout(native)
    il = native.il
    if change == 'explicit':
        il.meta.typedefs[2].flags |= 0x10
    elif change == 'readonly':
        il.types[demo.INT] = (0, (8 << 16) | 0x26)
    elif change == 'gap':
        il.field_offsets[2][1] = 22
    elif change == 'overlap':
        il.field_offsets[2][1] = 16
    elif change == 'byref':
        ty = ty[0], ty[1] | (1 << 29)
    store = '89542424' if change != 'missing' else ''
    assert 'new Demo.Pair' not in native('894c2420 ' + store + ' 488b442420 c3', ret=ty)


def test_multiple_loop_entries_do_not_turn_a_provisional_value_into_an_invariant(native, tmp_path):
    # The second entry reaches the latch after the first symbolic traversal.
    # RDX still looks like y on that traversal, but it can change at 'bump'.
    code = (Asm().raw('89c8 41b803000000 85c9').je('add').jmp('bump')
            .label('add').raw('01d0 41ffc8').je('done')
            .label('check').raw('f6c201').je('add')
            .label('bump').raw('ffc2').jmp('check')
            .label('done').ret().assemble())
    body = native(code.hex())
    execute(tmp_path, 'class Program { static int F(int x,int y) { unchecked {' + body + '''
        }}
        static void Main(){ unchecked {
            foreach (int x in new[]{0, 1, -1, int.MinValue, int.MaxValue})
            foreach (int y in new[]{0, 1, -1, 12, -59, int.MinValue, int.MaxValue}) {
                int v = x, input = y;
                if (x!=0) input += 1;
                for (int i=0;i<3;i++) {
                    if ((x!=0 || i!=0) && (input & 1)!=0) input++;
                    v += input;
                }
                if (F(x,y)!=v) throw new Exception($"{x},{y}");
            }
        }}
    }''')


def test_array_search_and_fill_keep_all_exits_and_stores(native, tmp_path):
    search = native('4c635118 4533c9 4d85d2 7e1a 458bc1 488d4120 3910 7415 '
                    '41ffc1 49ffc0 4883c004 4d39d0 7ced b8ffffffff c3 418bc1 c3', array=8)
    fill = native('4531c9 85d2 7e17 4c8d4120 438d0409 41ffc1 418900 4d8d4004 413bd1 7fed c3',
                  array=8, ret=1)
    for body in (search, fill):
        assert 'x[' in body and 'unsafe' not in body and 'unknown' not in body, body
    execute(tmp_path, 'class Program { static int Find(int[] x,int y) {' + search + '''
        }
        static void Fill(int[] x,int y) {''' + fill + '''}
        static void Main() {
            for (int n=0;n<32;n++) {
                var a = new int[n];
                Fill(a,n);
                for (int i=0;i<n;i++) if (a[i]!=2*i) throw new Exception("fill");
                for (int j=-1;j<66;j++) if (Find(a,j)!=Array.IndexOf(a,j)) throw new Exception("find");
            }
        }
    }''')


@pytest.mark.parametrize('seed,read,advance,end', [
    ('488d4122', '440300', '488d4004', '4489c0c3'),  # misaligned start
    ('488d4120', '440340f8', '488d4004', '4489c0c3'),  # first read is array length
    ('488d4124', '440340f8', '488d4004', '4489c0c3'),  # first read is in the header
    ('488d4120', '440300', '488d4002', '4489c0c3'),  # half-element step
    ('488d4120', '44034002', '488d4004', '4489c0c3'),  # partial read
    ('488d4120', '4c0300', '488d4004', '4489c0c3'),  # reads two ints
    ('488d4120', '440300', '488d4004', 'c3'),  # address escapes on return
    ('488d4120', '4403004889c3', '488d4004', '4489c0c3'),  # another use
    ('488d4120', '440300', '4883c0040f92c2', '4489c0c3'),  # carry consumed after the step
    ('488d4120', '440300', '488d4004440300', '4489c0c3'),  # access after the update
])
def test_cursor_conversion_requires_every_use_to_be_an_element(native, seed, read, advance, end):
    code = (Asm().raw('4531c0' + seed).label('loop').raw(read + advance + 'ffca')
            .jne('loop').raw(end).assemble())
    assert 'x[' not in native(code.hex(), array=8)


def test_exhaustive_dispatch_keeps_case_to_case_edges(native, tmp_path):
    # The first switch adds 1 and then enters case 1. The second has disjoint arms.
    base = demo.BASE + 0x10000
    cases = [
        ('83c201 8d4203c3 8d4206c3', (21, 24, 28), (4, 3, 6)),
        ('8d4201c3 8d4203c3 8d4206c3', (21, 25, 29), (1, 3, 6)),
        ('8d4203c3 8d4206c3', (21, 21, 25), (3, 3, 6)),
    ]
    methods, checks = [], []
    for i, (arms, offsets, expected) in enumerate(cases):
        code = bytes.fromhex('ff24c8 b85a000000c3 ' + arms)
        table = pack('<3Q', *(base + off for off in offsets))
        body = native('83f902 770a 488d05' + (pack('<i', len(code)) + code + table).hex())
        assert 'switch (' in body and 'unknown' not in body
        methods.append(f'static int F{i}(int x,int y) {{ {body} }}')
        for x in (-2, -1, 0, 1, 2, 3, 20):
            value = expected[x] + 13 if 0 <= x < 3 else 90
            checks.append(f'if (F{i}({x}, 13) != {value}) throw new Exception("{i}:{x}");')
    execute(tmp_path, 'class Program {\n' + '\n'.join(methods) + '\nstatic void Main(){' +
            '\n'.join(checks) + '}}')


def test_dispatch_register_does_not_escape_into_a_shared_default_return(native, tmp_path):
    # The guard and the hole at index 1 both return -1 at the same native address.
    base = demo.BASE + 0x10000
    tail = bytes.fromhex('488b04c8 ffe0 b8ffffffff c3 b809000000 c3 b814000000 c3')
    table = pack('<3Q', base + 30, base + 24, base + 36)
    code = '8d4101 83f802 7710 4863c8 488d05' + (pack('<i', len(tail)) + tail + table).hex()
    body = native(code)
    assert 'switch (' in body and 'data_' not in body and 'goto ' not in body, body
    execute(tmp_path, 'class Program { static int F(int x) { unchecked {' + body + '''
        }}
        static void Main() {
            foreach (int x in new[]{int.MinValue, -3,-2,-1,0,1,2,3,int.MaxValue})
                if (F(x) != (x == -1 ? 9 : x == 1 ? 20 : -1)) throw new Exception();
        }
    }''')


def test_indexed_pointer_operations_keep_byte_addresses_and_native_widths(native, tmp_path):
    # Check the bytes on both sides of an unaligned write as well as its result.
    cases = [
        ('int', '8b44910c', '*(int*)(x + 12 + y*4)'),
        ('long', '488b44d10c', '*(long*)(x + 12 + y*8)'),
        ('int', '0fb744510c', '*(ushort*)(x + 12 + y*2)'),
        ('int', '0fbe44110c', '*(sbyte*)(x + 12 + y)'),
        ('float', 'f30f1044910c', '*(float*)(x + 12 + y*4)'),
        ('double', 'f20f1044d10c', '*(double*)(x + 12 + y*8)'),
        ('int', 'b805000000 0344910c', 'unchecked(5 + *(int*)(x + 12 + y*4))'),
        ('int', '31c0 837c910c80 0f9cc0', '*(int*)(x + 12 + y*4)<-128 ? 1 : 0'),
        ('int', '31c0 85d2 660f45410c', 'y != 0 ? *(ushort*)(x + 12) : 0'),
        ('int', '31c0 85d2 0f45410c', 'y != 0 ? *(int*)(x + 12) : 0'),
        ('long', '31c0 85d2 480f4544d10c', 'y != 0 ? *(long*)(x + 12 + y*8) : 0'),
        ('long', '488b410c', '*(long*)(x + 12)'),
        ('int', '8b0425fc000000', None),  # absolute address; inspect only
        ('int', '8b049500100000', None),   # no base register, four-byte scale
    ]
    methods, checks = [], []
    ptr = [(0x7000, 0x0f << 16)]
    for i, (ty, code, expected) in enumerate(cases):
        body = native('4863d2 ' + code + ' c3', types=ptr, ret={'int':8,'long':10,'float':12,'double':13}[ty])
        if expected is None:
            assert 'int*' in body and 'mem_' not in body, body
            if '0495' in code:
                assert '*4' in body and '0x1000' in body, body
            continue
        methods.append(f'static {ty} Read{i}(byte* x,int y) {{ unchecked {{ {body} }} }}')
        checks.append(f'if (!Read{i}(x,y).Equals({expected})) throw new Exception("{i}");')
    inc = native('4863d2 668344510d01 0fb744510d c3', types=ptr)
    execute(tmp_path, 'unsafe class Program {\n' + '\n'.join(methods) +
            '\nstatic int Inc(byte* x,int y) {' + inc + '''}
        static void Main() { unchecked {
            byte* x = stackalloc byte[64];
            for(int i=0;i<64;i++) x[i]=unchecked((byte)(219+i*37));
            for(int y=-1;y<6;y++) {
        ''' + '\n'.join(checks) + '''
            }
            for(int i=12;i<=16;i++) x[i]=255;
            if (Inc(x,0)!=0 || x[12]!=255 || x[13]!=0 || x[14]!=0 || x[15]!=255)
                throw new Exception("width");
        }}
    }''')


def test_copied_loop_backedge_targets_its_own_label(native, tmp_path):
    # int n=0; for (int i=1;i<=y;i++) n+=i; s->score=n; return n;
    code = ('85d27e4483fa0241b801000000b802000000448d4aff7c244183e101741283fa03'
            '41b803000000b8030000007c0e6690458d44400183c00239c27df44489c044894110'
            'c30f1f40004531c04489c044894110c3')
    body = native(code, instance=True)
    assert len(body.splitlines()) < 60
    execute(tmp_path, 'class ScoreBoard { int score; int Sum(int y) {\n' + body + '''
    }
    static void Main(){
        var s = new ScoreBoard();
        for (int i = -100; i <= 1000; i++) {
            int expected = i < 0 ? 0 : i*(i+1)/2;
            s.score = -1;
            if (s.Sum(i) != expected || s.score != expected) throw new Exception(i.ToString());
        }
    }}''')


def test_materialization_never_substitutes_zero(native, tmp_path):
    funcs, checks = [], []
    for n in (61, 62, 63, 200, 202):
        body = native('89c8' + '83c001' * n + 'c3')
        assert ' = 0; //' not in body
        funcs.append(f'static int F{n}(int x) {{ {body} }}')
        checks.append(f'if (F{n}(3) != {n + 3}) throw new Exception("{n}");')
    execute(tmp_path, 'class Program {\n' + '\n'.join(funcs) + '\nstatic void Main(){' + '\n'.join(checks) + '}}')


def test_integer_lanes_flags_and_compiler_strength_reduction(native, tmp_path):
    cases = [
        ('8d444905c3', 'x*3+5'),
        ('89c889d1d3e8c3', '(int)((uint)x >> y)'),
        ('89c8d1e8c3', '(int)((uint)x >> 1)'),
        ('01d189c8c1e81f01c8d1f8c3', '(x+y)/2'),
        ('4863c1c1f91f4869c06766666648c1f82229c8c3', 'x/10'),
        ('4863c1c1f91f4869c05655555548c1e82029c8c3', 'x/3'),
        ('baabaaaaaa89c8480fafc248c1e821c3', '(int)((uint)x/3)'),
        ('bacdcccccc89c8480fafc248c1e823c3', '(int)((uint)x/10)'),
        ('4863c189ca4869c067666666c1fa1f48c1f82229d08d148089c801d229d0c3', 'x%10'),
        ('89c889d199f7f9c3', 'x/y'),
        ('89c889d199f7f989d0c3', 'x%y'),
        ('89c889d131d2f7f1c3', '(int)((uint)x/(uint)y)'),
        ('89c889d131d2f7f189d0c3', '(int)((uint)x%(uint)y)'),
        ('89c8f7e2c3', 'x*y'),
        ('89c8f7e289d0c3', '(int)(((ulong)(uint)x*(uint)y)>>32)'),
        ('89c8f7ea89d0c3', '(int)(((long)x*y)>>32)'),
        ('0fb6c1c3', '(byte)x'), ('89c80fb6c0c3', '(byte)x'),
        ('0fb7c1c3', '(ushort)x'), ('0fb6c5c3', '(byte)(x>>8)'),
        ('0fbec1c3', '(sbyte)x'), ('0fbfc1c3', '(short)x'),
        ('31c0f6c1040f95c0c3', '(x&4)!=0 ? 1 : 0'),
        ('31c085d10f94c0c3', '(x&y)==0 ? 1 : 0'),
        ('31c083f9090f96c0c3', '(uint)x<=9 ? 1 : 0'),
        ('31c039d10f92c0c3', '(uint)x<(uint)y ? 1 : 0'),
        ('39ca89c80f46c2c3', '(uint)y<=(uint)x ? y : x'),
        ('89c883e0040f45c2c3', '(x&4)!=0 ? y : 0'),
        ('31c083c10383f9080f96c0c3', 'x>=-3 && x<=5 ? 1 : 0'),
        ('89c8c1c005c3', '(x<<5) | (int)((uint)x>>27)'),
        ('89c8c1c807c3', '(x<<25) | (int)((uint)x>>7)'),
        ('89c887d0c3', 'y'),
        ('89c883f909760289d0c3', '(uint)x<=9 ? x : y'),
        ('31c038d10f94c0c3', '(byte)x==(byte)y ? 1 : 0'),
        ('31c080f9ff0f94c0c3', '(byte)x==255 ? 1 : 0'),
        ('31c06683f9ff0f94c0c3', '(short)x==-1 ? 1 : 0'),
        ('31c038d10f9dc0c3', '(sbyte)x>=(sbyte)y ? 1 : 0'),
        ('31c06639d10f9cc0c3', '(short)x<(short)y ? 1 : 0'),
        ('31c084c90f95c0c3', '(byte)x!=0 ? 1 : 0'),
        ('31c06685c90f94c0c3', '(ushort)x==0 ? 1 : 0'),
        ('31c021d184c90f95c0c3', '(byte)(x&y)!=0 ? 1 : 0'),
        ('31c080e5ff0f94c0c3', '(x&0xff00)==0 ? 1 : 0'),
        ('31c084ed0f98c0c3', '(x&0x8000)!=0 ? 1 : 0'),
        ('30c90fb6d289c809d0c3', '(x&~255)|(byte)y'),
        ('6631c90fb7d289c809d0c3', '(x&~65535)|(ushort)y'),
        ('c1e20830ed0fb7c209c8c3', '(x&~65280)|((y&255)<<8)'),
        ('89c8b07fc3', '(x&~255)|127'),
        ('89c866b823f1c3', '(x&~65535)|0xf123'),
        ('89c888d4c3', '(x&~65280)|((y&255)<<8)'),
        ('89c830ec80cc77c3', '(x&~65280)|0x7700'),
        ('89c884d20f94c0c3', '(x&~255)|((byte)y==0 ? 1 : 0)'),
        ('89c880c407c3', '(x&~65280)|((x+0x700)&65280)'),
        ('89c866c1c008c3', '(x&~65535)|((x>>8)&255)|((x&255)<<8)'),
        ('89c866ffc0c3', '(x&~65535)|(ushort)(x+1)'),
        ('69c111111181c3', 'x*(int)0x81111111'),
        ('8d8100000080c3', 'x+int.MinValue'),
        ('31c081f9000000800f94c0c3', 'x==int.MinValue ? 1 : 0'),
        ('31c001d10f92c0c3', '(uint)(x+y)<(uint)x ? 1 : 0'),
        ('89d001c889c80f43c2c3', '(uint)(x+y)<(uint)x ? x : y'),
        ('31c001d10f90c0c3', '(long)x+y!=x+y ? 1 : 0'),
        ('31c029d10f90c0c3', '(long)x-y!=x-y ? 1 : 0'),
        ('31c00fafca0f90c0c3', '(long)x*y!=x*y ? 1 : 0'),
        ('89c8f7e20f90c00fb6c0c3', '(ulong)(uint)x*(uint)y>uint.MaxValue ? 1 : 0'),
        ('39d119c0c3', '(uint)x<(uint)y ? -1 : 0'),
        ('f7d919c0c3', 'x!=0 ? -1 : 0'),
        ('8d04110fc8c3', 'System.Buffers.Binary.BinaryPrimitives.ReverseEndianness(x+y)'),
        ('baffffffff0fbcc185c90f44c2c3', 'x==0 ? -1 : System.Numerics.BitOperations.TrailingZeroCount(x)'),
        ('baffffffff0fbdc185c90f44c2c3', 'x==0 ? -1 : System.Numerics.BitOperations.Log2((uint)x)'),
        ('89c886c4c3', '(x & ~65535) | ((x >> 8) & 255) | ((x & 255) << 8)'),
        ('89c86687d0c3', '(x & ~65535) | (ushort)y'),
        ('89c80fabd0c3', 'x | (1 << y)'),
        ('89c80fbbd0c3', 'x ^ (1 << y)'),
        ('31c00fa3d10f92c0c3', '(x >> y) & 1'),
        ('31c038d174030f92c0c3', '(byte)x<(byte)y ? 1 : 0'),
        ('31c001d174030f92c0c3', 'x+y!=0 && (uint)(x+y)<(uint)x ? 1 : 0'),
        ('31c039d10f98c0c3', 'x-y<0 ? 1 : 0'),
        ('31c039d10f90c0c3', '(long)x-y != x-y ? 1 : 0'),
        ('31c039d10f9ac0c3', '(System.Numerics.BitOperations.PopCount((byte)(x-y)) & 1)==0 ? 1 : 0'),
        ('31c039d1ffc10f92c0c3', '(uint)x < (uint)y ? 1 : 0'),
        ('31c039d1ffc90f96c0c3', '(uint)x < (uint)y || x==1 ? 1 : 0'),
        ('31c0d1e10f9cc0c3', 'x < 0 ? 1 : 0'),
        ('31c0d1e90f9fc0c3', 'x > 1 ? 1 : 0'),
        ('31c0d1f90f92c0c3', 'x & 1'),
        ('31c0d1e10f90c0c3', '(long)x*2!=x*2 ? 1 : 0'),
        ('31c039d1d1c10f94c0c3', 'x==y ? 1 : 0'),
        ('31c039d1d1c90f96c0c3', 'x==y || (x&1)!=0 ? 1 : 0'),
        ('31c039d1c1e1200f94c0c3', 'x==y ? 1 : 0'),
        ('39d111d189c8c3', 'x+y+((uint)x<(uint)y ? 1 : 0)'),
        ('39d119d189c8c3', 'x-y-((uint)x<(uint)y ? 1 : 0)'),
        ('31c039d111d10f92c0c3', '(ulong)(uint)x+(uint)y+((uint)x<(uint)y ? 1UL : 0UL)>uint.MaxValue ? 1 : 0'),
        ('31c039d119d10f90c0c3', '(long)x-y-((uint)x<(uint)y ? 1 : 0) != x-y-((uint)x<(uint)y ? 1 : 0) ? 1 : 0'),
        ('31c000d10f90c0c3', '(sbyte)x+(sbyte)y != (sbyte)(x+y) ? 1 : 0'),
        ('31c06601d10f96c0c3', '(ushort)(x+y)<(ushort)x || (ushort)(x+y)==0 ? 1 : 0'),
    ]
    funcs, checks = [], []
    for idx, (code, expected) in enumerate(cases):
        body = native(code)
        funcs.append(f'static int F{idx}(int x, int y) {{ unchecked {{ {body} }} }}')
        checks.append(f'if (F{idx}(x,y) != ({expected})) throw new Exception("{idx}: " + x + ", " + y);')
    execute(tmp_path, 'class Program {\n' + '\n'.join(funcs) + '''
    static void Main(){ unchecked {
      foreach (int x in new[]{int.MinValue,-1000000001,-65535,-257,-2,-1,0,1,2,3,4,5,10,127,128,255,257,65536,int.MaxValue})
      foreach (int y in new[]{1,2,3,7,31,32,-5,65536,int.MaxValue}) {
    ''' + '\n'.join(checks) + '\n}}}}')


def test_nan_parity_equality_and_unordered_comparisons(native, tmp_path):
    cases = [
        ('31c00f2ec10f94c00f9bc220d0c3', 'x==y'),
        ('0f2ec10f92c0c3', '!(x>=y)'),
        ('0f2ec10f97c0c3', 'x>y'),
        ('0f2ec10f9ac0c3', 'float.IsNaN(x) || float.IsNaN(y)'),
        ('0f2ec10f9bc0c3', '!float.IsNaN(x) && !float.IsNaN(y)'),
    ]
    funcs, checks = [], []
    for idx, (code, expected) in enumerate(cases):
        body = native(code, ret=2, arg=12)
        funcs.append(f'static bool F{idx}(float x, float y) {{ {body} }}')
        checks.append(f'if (F{idx}(x,y) != ({expected})) throw new Exception("{idx}: " + x + ", " + y);')
    execute(tmp_path, 'class Program {\n' + '\n'.join(funcs) + '''
    static void Main(){
        float[] inputs = { 0f, -0f, 1f, -1f, float.NaN, float.NegativeInfinity, float.PositiveInfinity };
        foreach (float x in inputs) foreach (float y in inputs) {
    ''' + '\n'.join(checks) + '\n}}}')


def test_wide_math_and_partial_register_writes(native, tmp_path):
    cases = [
        ('8bc10fc8c3', 8, '(uint)Swap((int)x)'),
        ('8bc1480fc8c3', 10, 'Swap((long)(uint)x)'),
        ('480fc98bc1c3', 10, '(uint)Swap(x)'),
        ('8bc10fc890c3', 8, '(uint)Swap((int)x)'),
        ('4889c8b403c3', 10, '(x&~0xff00L)|0x300L'),
        ('4889c848f7e24889d0c3', 10, '(long)(ulong)(((BigInteger)(ulong)x*(ulong)y)>>64)'),
        ('4889c848f7ea4889d0c3', 10, '(long)(((BigInteger)x*y)>>64)'),
        ('4889c84889d1489948f7f9c3', 10, 'x/y'),
        ('4889c84889d1489948f7f94889d0c3', 10, 'x%y'),
        ('4889c84889d131d248f7f1c3', 10, '(long)((ulong)x/(ulong)y)'),
        ('4889c84889d131d248f7f14889d0c3', 10, '(long)((ulong)x%(ulong)y)'),
        ('488d444905c3', 10, 'x*3+5'),
        ('488d0411c3', 10, 'x+y'),
        ('4889c84889d148d3e8c3', 10, '(long)((ulong)x>>(int)y)'),
        ('4889c84889d148d3f8c3', 10, 'x>>(int)y'),
        ('4889c84889d148d3e0c3', 10, 'x<<(int)y'),
        ('4889c848d1c8c3', 10, '(long)BitOperations.RotateRight((ulong)x,1)'),
        ('31c04839d10f92c0c3', 10, '(ulong)x<(ulong)y ? 1L:0L'),
        ('31c04801d10f92c0c3', 10, '(ulong)(x+y)<(ulong)x ? 1L:0L'),
        ('31c04801d10f90c0c3', 10, '(BigInteger)x+y!=x+y ? 1L:0L'),
        ('4889c8480fbaf03fc3', 10, 'x & long.MaxValue'),
        ('4889c8480fbae83fc3', 10, 'x | long.MinValue'),
        ('4889ca48c1fa3f48c1ea3d488d041183e0074829d0c3', 10, 'x%8'),
        ('48c1e20830ed0fb7c24809c8c3', 10, '(x & ~0xff00L) | ((y & 255) << 8)'),
        ('4885c989c80f44c2c3', 10, '(uint)(x == 0 ? y : x)'),
        ('48b8341234123412e05e4801c8c3', 10, 'x+0x5ee0123412341234L'),
        ('48b8fe894523f1ff80ff4821c8c3', 10, 'x & (long)0xff80fff1234589feUL'),
        ('48c1e12089d24889c84809d0c3', 10, '(x << 32) | (uint)y'),
        ('48ba000000000100000089c84801d0c3', 10, '(uint)x+4294967296L'),
        ('48b800000000ffffffff4809c8c3', 10, '(uint)x-4294967296L'),
        ('b8ffffffff4839c80f92c00fb6c0c3', 10, '(ulong)x > uint.MaxValue ? 1L : 0L'),
        ('48c7c2ffffffff480fbcc14885c989c0480f44c2c3', 10, 'x==0 ? -1 : BitOperations.TrailingZeroCount(x)'),
        ('b8000000804801c8c3', 10, 'x+0x80000000L'),
        ('31c04839d174030f92c0c3', 10, '(ulong)x<(ulong)y ? 1L:0L'),
    ]
    funcs, checks = [], []
    for idx, (code, arg, expected) in enumerate(cases):
        body = native(code, ret=10, arg=arg)
        ty = 'int' if arg == 8 else 'long'
        funcs.append(f'static long F{idx}({ty} x, {ty} y) {{ unchecked {{ {body} }} }}')
        checks.append(f'if (F{idx}(({ty})x,({ty})y) != ({expected})) throw new Exception("{idx}: " + x + ", " + y);')
    execute(tmp_path, '''using System.Numerics;
    using static System.Buffers.Binary.BinaryPrimitives;
    class Program {
    ''' + '\n'.join(funcs) + '''
    static void Main(){ unchecked {
        foreach (long x in new[]{long.MinValue, -65535, -257, -1, 0, 1, 127, 255, 65536, 0x0123456789abcdef, long.MaxValue})
        foreach (long y in new[]{1L, 7L, -3L, 32L, 63L, 64L, 0x0123456789abcdef, long.MaxValue}) {
    ''' + '\n'.join(checks).replace('Swap(', 'ReverseEndianness(') + '\n}}}}')


def test_a_native_load_is_sampled_once_across_branches_and_merges(native, tmp_path):
    choice = native('8b4110 85c0 7502 89d0 c3', instance=True)
    dead = native('8b4110 85c0 7402 31c0 89d0 c3', instance=True)
    add = native('8b4110 01c0 c3', instance=True)
    twice = native('8b4110 85c0 7403 8b4110 c3', instance=True)
    elem = native('4863c2 8b448120 85c0 7502 89d0 c3', array=8)
    for body in (choice, dead, add):
        assert body.count('this.score') == 1, body
    assert elem.count('x[') == 1 and 'byte*' not in elem, elem
    assert twice.count('this.score') == 2, twice
    execute(tmp_path, '''class ScoreBoard {
        int count, initial;
        int score {get {count++; return initial+count-1;}}
        int Choice(int y){''' + choice + '''}
        int Dead(int y){''' + dead + '''}
        int Add(int y){''' + add + '''}
        int Twice(int y){''' + twice + '''}
        static int Element(int[] x,int y){''' + elem + '''}
        static void Main(){
            foreach(int v in new[]{-5,0,9}){
                var b=new ScoreBoard{initial=v};
                if(b.Choice(5)!=(v==0?5:v) || b.count!=1)throw new Exception("choice");
                b.count=0;
                if(b.Dead(5)!=5 || b.count!=1)throw new Exception("dead");
                b.count=0;
                if(b.Add(5)!=v+v || b.count!=1)throw new Exception("add");
                b.count=0;
                if(b.Twice(5)!=(v==0?0:v+1) || b.count!=(v==0?1:2))throw new Exception("twice");
                if(Element(new[]{9,v},1)!=(v==0?1:v))throw new Exception("element");
            }
            try{ Element(null,1); throw new Exception("null"); }catch(NullReferenceException){}
            try{ Element(new int[1],1); throw new Exception("bounds"); }catch(IndexOutOfRangeException){}
        }
    }''')


def test_unused_or_delayed_native_load_faults_before_later_stores(native, tmp_path):
    timer = (2, 18 << 16)
    saved = native('8b4210 c7411009000000 c3', instance=True, types=[timer])
    unused = native('8b4210 31c0 c7411009000000 c3', instance=True, types=[timer])
    for body in (saved, unused):
        assert 'y.remaining' in body and body.index('y.remaining') < body.index('this.score ='), body
    execute(tmp_path, '''namespace Demo {
        class RoundTimer {public int remaining=77;}
        class ScoreBoard {
            int score;
            int Saved(RoundTimer y){''' + saved + '''}
            int Unused(RoundTimer y){''' + unused + '''}
            static void Main(){
                var b=new ScoreBoard();
                try{b.Saved(null);throw new Exception();}catch(NullReferenceException){}
                try{b.Unused(null);throw new Exception();}catch(NullReferenceException){}
                if(b.score!=0||b.Saved(new RoundTimer())!=77||b.score!=9) throw new Exception();
            }
        }
    }''')


def test_reference_field_reads_fault_before_later_stores(native, tmp_path):
    timer = (2, 18 << 16)
    native.il.meta.fields[1].type = 2
    unused = native('488b4210 c7411009000000 31c0 c3', instance=True, types=[timer])
    compared = native('48837a1000 c7411009000000 31c0 c3', instance=True, types=[timer])
    saved = native('488b4210 c7411009000000 c3', instance=True, types=[timer], ret=timer)
    for body in (unused, compared, saved):
        assert body.count('y.remaining') == 1 and body.index('y.remaining') < body.index('this.score ='), body
    execute(tmp_path, '''namespace Demo {
        class RoundTimer { public RoundTimer remaining; }
        class ScoreBoard {
            int score;
            int Unused(RoundTimer y){''' + unused + '''}
            int Compared(RoundTimer y){''' + compared + '''}
            RoundTimer Saved(RoundTimer y){''' + saved + '''}
            static void Main(){
                var b = new ScoreBoard();
                try { b.Unused(null); throw new Exception(); } catch(NullReferenceException) {}
                try { b.Compared(null); throw new Exception(); } catch(NullReferenceException) {}
                try { b.Saved(null); throw new Exception(); } catch(NullReferenceException) {}
                if (b.score != 0) throw new Exception("store before fault");
                var t = new RoundTimer { remaining = new RoundTimer() };
                if (!ReferenceEquals(b.Saved(t), t.remaining) || b.score != 9) throw new Exception();
            }
        }
    }''')


def test_reference_field_keeps_live_this_receivers_and_discarded_reads(native):
    field = native.il.meta.fields[0]
    field.name, field.type = 'other', 1
    used = native('4883ec28 488b4910 31d2 A 4883c428 c3', instance=True, name='ReadScore')
    unused = native('488b4110 31c0 c3', instance=True)
    assert 'this.other.ReadScore()' in used, used
    assert unused.count('this.other') == 1, unused


def test_conditional_move_reads_memory_even_when_the_destination_is_kept(native, tmp_path):
    timer = (2, 18 << 16)
    params = [(0, 8 << 16), timer]
    pick = native('89c8 85c9 0f454210 c3', types=params)
    twice = native('31c0 837a1000 0f454210 c3', types=params)
    word = native('89d0 85d2 660f454112 c3', types=[timer])
    element = native('31c0 85d2 0f45449120 c3', array=8)
    addressed = native('4863d2 4c8d449120 31c0 85d2 410f4500 c3', array=8)
    length = native('31c0 85d2 480f454118 c3', array=8, ret=10)
    assert pick.count('y.remaining') == 1 and twice.count('y.remaining') == 2
    assert word.count('x.remaining') == 1 and 'unsafe' not in word
    assert element.count('x[y]') == 1 and element.index('x[y]') < element.index('return ')
    execute(tmp_path, '''namespace Demo {
        class RoundTimer {
            public int value, calls;
            public int remaining => value + calls++;
            static int Pick(int x, RoundTimer y){''' + pick + '''}
            static int Twice(int x, RoundTimer y){''' + twice + '''}
            static int Word(RoundTimer x, int y){''' + word + '''}
            static int Element(int[] x, int y){''' + element + '''}
            static int Addressed(int[] x, int y){''' + addressed + '''}
            static long Length(int[] x, int y){''' + length + '''}
            static void Main(){
                try { Pick(0, null); throw new Exception("null field"); } catch(NullReferenceException) {}
                try { Length(null, 0); throw new Exception("null length"); } catch(NullReferenceException) {}
                if (Length(new int[4], 1) != 4) throw new Exception("length");
                foreach(var read in new Func<int[],int,int>[] { Element, Addressed }) {
                    try { read(null, 0); throw new Exception("null array"); } catch(NullReferenceException) {}
                    try { read(new int[0], 0); throw new Exception("bounds"); } catch(IndexOutOfRangeException) {}
                    if (read(new[]{4, 5}, 0) != 0 || read(new[]{4, 5}, 1) != 5) throw new Exception();
                }
                foreach(int n in new[]{0, 5}) {
                    var t = new RoundTimer { value = n };
                    if(Pick(1, t) != n || t.calls != 1) throw new Exception("selected");
                    if(Pick(0, t) != 0 || t.calls != 2) throw new Exception("kept");
                    t.calls = 0;
                    if(Twice(0, t) != (n == 0 ? 0 : n + 1) || t.calls != 2) throw new Exception("two reads");
                }
                var high = new RoundTimer { value = 0x12345678 };
                if (Word(high, 0x43210001) != 0x43211234 || high.calls != 1) throw new Exception("word");
            }
        }
    }''')


def test_conditional_reference_load_preserves_null_and_object_identity(native, tmp_path):
    timer = (2, 18 << 16)
    native.il.meta.fields[1].type = 2
    field = native('31c0 4885c9 480f454210 c3', types=[timer, timer], ret=timer)
    element = native('31c0 85d2 480f454120 c3', array=14, ret=14)
    for body in (field, element):
        assert ': null' in body and 'unsafe' not in body, body
    execute(tmp_path, '''namespace Demo {
        class RoundTimer {
            public RoundTimer remaining;
            static RoundTimer Select(RoundTimer x, RoundTimer y){''' + field + '''}
            static string First(string[] x, int y){''' + element + '''}
            static void Main(){
                var a = new RoundTimer(); var b = new RoundTimer { remaining = a };
                if (Select(null, b) != null || !ReferenceEquals(Select(b, b), a)) throw new Exception();
                try { Select(null, null); throw new Exception("field"); } catch(NullReferenceException) {}
                if (First(new[]{"s"}, 0) != null || First(new[]{"s"}, 1) != "s") throw new Exception();
                try { First(new string[0], 0); throw new Exception("array"); } catch(IndexOutOfRangeException) {}
            }
        }
    }''')


def test_conditional_qword_load_cannot_name_only_the_first_dword(native):
    with pytest.raises(IncompleteLift, match='width'):
        native('31c0 85d2 480f454110 c3', types=[(2, 18 << 16)], ret=10)


def test_integer_memory_operands_fault_before_a_later_store(native, tmp_path):
    timer = (2, 18 << 16)
    cases = [
        ('6b421000', '', 0),                    # imul eax,[y+16],0
        ('31c0 0faf4210', '', 0),               # imul with zero accumulator
        ('b803000000 034210', '', 10),          # deferred add
        ('31c0 034210 31c0', '', 0),            # overwritten add
        ('837a1000 b803000000', '', 3),         # unused comparison
        ('31c0 837a1000', '0f95c0', 1),         # compare memory on the left
        ('31c0 3b4210', '0f95c0', 1),           # compare memory on the right
        ('31c0 f7421001000000', '0f95c0', 1),   # test a field bit
    ]
    methods, checks = [], []
    for i, (before, after, expected) in enumerate(cases):
        body = native(f'{before} c7411009000000 {after} c3', instance=True, types=[timer])
        assert body.count('y.remaining') == 1 and body.index('y.remaining') < body.index('this.score ='), body
        methods.append(f'int F{i}(RoundTimer y) {{ {body} }}')
        checks.append(f'''score=0;
            try {{ F{i}(null); throw new Exception("missing fault {i}"); }} catch(NullReferenceException) {{}}
            if(score!=0 || F{i}(new RoundTimer())!={expected} || score!=9) throw new Exception("order {i}");''')
    execute(tmp_path, '''namespace Demo {
        class RoundTimer { public int remaining = 7; }
        class ScoreBoard {
            int score;
            ''' + '\n'.join(methods) + '''
            void Check(){''' + '\n'.join(checks) + '''}
            static void Main(){ new ScoreBoard().Check(); }
        }
    }''')


def test_integer_results_share_only_their_own_memory_read(native, tmp_path):
    timer = (2, 18 << 16)
    remainder = native('89d0 99 f77910 89d0 c3', types=[timer])
    halves = native('89d0 f76910 01d0 c3', types=[timer])
    flags = native('31c0 83791000 0f95c2 0f95c0 0fb6d2 01d0 c3', types=[timer])
    branch = native('83791000 7407 0f9fc0 0fb6c0 c3 31c0 c3', types=[timer])
    loads = native('8b4110 8b5110 01d0 c3', types=[timer])
    for body in (remainder, halves, flags, branch):
        assert body.count('x.remaining') == 1, body
    assert loads.count('x.remaining') == 2, loads
    execute(tmp_path, '''namespace Demo {
        class RoundTimer {
            int reads;
            int remaining => 3 + reads++;
            static int Rem(RoundTimer x, int y){''' + remainder + '''}
            static int Both(RoundTimer x, int y){unchecked{''' + halves + '''}}
            static int Flags(RoundTimer x, int y){''' + flags + '''}
            static int Branch(RoundTimer x, int y){''' + branch + '''}
            static int Reads(RoundTimer x, int y){''' + loads + '''}
            static void Main(){
                var t = new RoundTimer();
                if(Rem(t, 11)!=2 || t.reads!=1) throw new Exception("remainder");
                t.reads=0;
                if(Both(t, -7)!=-22 || t.reads!=1) throw new Exception("halves");
                t.reads=0;
                if(Flags(t, 0)!=2 || t.reads!=1) throw new Exception("flags");
                t.reads=0;
                if(Branch(t, 0)!=1 || t.reads!=1) throw new Exception("branch");
                t.reads=0;
                if(Reads(t, 0)!=7 || t.reads!=2) throw new Exception("separate loads");
            }
        }
    }''')


def test_stack_out_slot_is_declared_for_first_call_and_for_both_branches(native, tmp_path):
    from il2cpp import ParamDef
    il = native.il
    method = il.meta.methods[6]
    method.parameter_start, method.param_count = len(il.meta.params), 1
    method.flags |= 0x10
    method.return_type = demo.VOID
    il.meta.params.append(ParamDef('number', 1, len(il.types)))
    il.types.append((0, (8 << 16) | (1 << 29) | 2))
    direct = native('4883ec28 488d4c2420 31d2 A 8b442420 4883c428 c3')
    branch = native('4883ec28 85c9 740e 488d4c2420 31d2 A eb08 c744242009000000 8b442420 4883c428 c3')
    saved = native('4883ec28 89542420 488d4c2420 31d2 A 8b442420 4883c428 c3')
    for body in (direct, branch, saved):
        assert 'out num' in body and 'int num' in body and 'unknown' not in body, body
        assert ' = default;' not in body, body
    execute(tmp_path, '''namespace Demo {
        class ScoreBoard {
            public static void A(out int number){ number=73; }
            static int Direct(int x,int y){''' + direct + '''}
            static int Branch(int x,int y){''' + branch + '''}
            static int Saved(int x,int y){''' + saved + '''}
            static void Main(){
                if(Direct(0,1)!=73||Branch(1,0)!=73||Branch(0,1)!=9||Saved(1,11)!=73)throw new Exception();
            }
        }
    }''')


def test_returned_arrays_and_strings_retain_their_own_layout(native, tmp_path):
    il = native.il
    producer = il.meta.methods[6]
    producer.flags |= 0x10
    il.type_from_ptr = lambda p: (0, 8<<16) if p==0x7140 else None

    def read(name, ty, access):
        producer.return_type = len(il.types)
        il.types.append(ty)
        return native('4883ec28 A '+access+' 4883c428 c3', name=name)

    arr = (0x7140, 0x1d << 16)
    string = (0, 0xe << 16)
    length = read('Numbers', arr, '8b4018')
    second = read('Numbers', arr, '8b4024')
    empty = read('Label', string, '83781000 0f94c0 0fb6c0')
    first = read('Label', string, '0fb74014')
    for name, body in [('Numbers',length),('Numbers',second),('Label',empty),('Label',first)]:
        assert body.count(name+'()') == 1 and 'unknown' not in body and 'unsafe' not in body, body
    assert '.Length' in length and '.Length' in empty
    execute(tmp_path, '''namespace Demo {
        class ScoreBoard {
            static int calls;
            static int[] numbers;
            static string word;
            public static int[] Numbers(){calls++;return numbers;}
            public static string Label(){calls++;return word;}
            static int Count(){''' + length + '''}
            static int Second(){''' + second + '''}
            static int Empty(){''' + empty + '''}
            static int First(){''' + first + '''}
            static void Main(){
                try{Count();throw new Exception();}catch(NullReferenceException){}
                try{Empty();throw new Exception();}catch(NullReferenceException){}
                numbers=new[]{9,-8,7}; word="\\u03bb";
                if(Count()!=3||Second()!=-8||Empty()!=0||First()!=955)throw new Exception("contents");
                word="";
                if(Empty()!=1||calls!=7)throw new Exception("evaluation");
            }
        }
    }''')


def row_array(native):
    native.il.type_from_ptr = lambda p: (1, 0x12 << 16) if p==0x7140 else None
    return 0x7140, 0x1d << 16


def test_reference_array_cursors_load_each_original_element_once(native, tmp_path):
    rows = row_array(native)
    a = Asm().raw('31c0 448b4118 4585c0')
    a.items.append(('rel32', (bytes.fromhex('0f8e'), 'end')))
    a.raw('4883c120').label('read').raw('4c8b09 4d85c9').je('next')
    a.raw('41034110').label('next').raw('4883c108 4983e801').jne('read')
    code = a.label('end').ret().assemble().hex()
    body = native(code,types=[rows])
    assert 'byte*' not in body and body.count('x[')==1 and 'score' in body, body
    execute(tmp_path, '''namespace Demo {
        class ScoreBoard { public int score; }
        class Test {
            static int Sum(ScoreBoard[] x){''' + body + '''}
            static void Main(){
                var a=new ScoreBoard{score=10};var b=new ScoreBoard{score=-4};
                if(Sum(new ScoreBoard[]{null,a,b,b,null,a})!=12||Sum(new ScoreBoard[0])!=0)throw new Exception();
                try{Sum(null);throw new Exception();}catch(NullReferenceException){}
            }
        }
    }''')


@pytest.mark.parametrize('access', ['448b09', '4c8909', '4c8b4901', '4c8b49f8'])
def test_reference_cursor_rejects_partial_unaligned_header_and_write_access(native, access):
    rows = row_array(native)
    a = Asm().raw('31c0 448b4118 4585c0').je('end').raw('4883c120')
    a.label('read').raw(access+' 4883c108 4983e801').jne('read')
    body = native(a.label('end').ret().assemble().hex(),types=[rows])
    assert 'x[' not in body, body


def dynamic_rows(native, change=''):
    il = native.il
    il.meta.fields[0].type = len(il.types)
    il.types.append(row_array(native))
    il.meta.fields[0].name = 'items'
    il.meta.typedefs[1].vtable_start, il.meta.typedefs[1].vtable_count = 0, 1
    il.meta.vtable_methods = [0x6000000d]
    method = il.meta.methods[6]
    method.flags, method.slot = 0x1c6,0
    a = Asm().raw('53 55 56 57 4883ec28 488be9 488b4110 31db 31f6 395818')
    a.items.append(('rel32',(bytes.fromhex('0f8e'),'end')))
    if change == 'side entry':
        a.je('body')
    a.raw('bf'+('21' if change=='offset' else '20')+'000000').label('body')
    a.raw({'scale':'488b0c47', 'short':'8b0c07', 'displacement':'488b4c0701'}.get(change, '488b0c07'))
    a.raw('488b11 4c8b8238010000 488b9240010000 41ffd0 01c3')
    if change == 'clobber':
        a.raw('40b701')
    a.raw('488d7f'+('04' if change=='step' else '08')+' 488b4510 ffc6 3b7018')
    a.items.append(('rel32',(bytes.fromhex('0f8c'),'body')))
    a.label('end').raw('89d8 4883c428 5f 5e 5d 5b c3')
    return native(a.assemble().hex(), instance=True, name='Value')


def test_offset_counter_uses_the_current_array_on_each_iteration(native, tmp_path):
    body = dynamic_rows(native)
    assert 'byte*' not in body and body.count('.Value()') == 1, body
    execute(tmp_path, '''namespace Demo {
        class ScoreBoard {
            public ScoreBoard[] items;
            public int n, count;
            public ScoreBoard replace;
            public virtual int Value(){
                count++;
                if(replace!=null)replace.items=items;
                return n;
            }
            public int Sum(int unused){''' + body + '''}
            static void Main(){
                var a=new ScoreBoard{n=2};var b=new ScoreBoard{n=5};var c=new ScoreBoard{n=11};
                var owner=new ScoreBoard{items=new[]{a,b}};
                if(owner.Sum(0)!=7)throw new Exception("plain");
                a.replace=owner;a.items=new[]{a,c};
                if(owner.Sum(0)!=13 || a.count!=2 || b.count!=1 || c.count!=1)throw new Exception("replacement");
                a.items=new ScoreBoard[0];
                if(owner.Sum(0)!=2 || owner.Sum(0)!=0)throw new Exception("length");
                owner.items=new ScoreBoard[]{null};
                try{owner.Sum(0);throw new Exception("null");}catch(NullReferenceException){}
            }
        }
    }''')


@pytest.mark.parametrize('change', ['offset','scale','short','displacement','side entry','step','clobber'])
def test_an_unproved_offset_counter_does_not_claim_a_virtual_receiver(native, change):
    assert '.Value()' not in dynamic_rows(native, change)


def test_memory_arithmetic_keeps_the_whole_register_operand(native, tmp_path):
    subtract = native('89d0 83e807 294110 8b4110 c3', instance=True)
    combine = native('89d0 83c801 214110 8b4110 c3', instance=True)
    twice = native('89d0 01c0 294110 c3', instance=True)
    execute(tmp_path, '''class Test {
        public int score;
        int Sub(int y){unchecked{''' + subtract + '''}}
        int And(int y){unchecked{''' + combine + '''}}
        int Twice(int y){unchecked{''' + twice + '''}}
        static void Main(){unchecked{
            foreach(int y in new[]{0,1,-7,12,int.MinValue,int.MaxValue}){
                var t=new Test{score=22};
                if(t.Sub(y)!=22-(y-7))throw new Exception("sub");
                t.score=4;
                if(t.And(y)!=(4 & (y | 1)))throw new Exception("mask");
                t.score=1;
                if(t.Twice(y)!=2*y || t.score!=1-2*y)throw new Exception("twice");
            }
        }}
    }''')


def test_memory_flags_use_the_native_value_even_after_a_store(native, tmp_path):
    cases = [
        ('015110 895110 0f92c0', 'y', '(uint)(x+y)<(uint)x'),
        ('015110 eb02 cccc 0f92c0', 'x+y', '(uint)(x+y)<(uint)x'),
        ('295110 895110 0f9cc0', 'y', 'x<y'),
        ('295110 895110 0f90c0', 'y', '(long)x-y!=x-y'),
        ('d17910 0f92c0', 'x>>1', '(x&1)!=0'),
        ('d16110 0f94c0', 'x<<1', 'x<<1==0'),
        ('d16910 0f90c0', '(int)((uint)x>>1)', 'x<0'),
        ('d16110 895110 0f92c0', 'y', 'x<0'),
        ('c1611021 0f92c0', 'x<<1', 'x<0'),
        ('d06910 0f92c0', '(x&~255)|((byte)x>>1)', '(x&1)!=0'),
        ('66d16110 0f92c0', '(x&~65535)|(ushort)(x<<1)', '(x&32768)!=0'),
        ('0fbae200 0f92c0', 'x', '(y&1)!=0'),
    ]
    methods, checks = [], []
    for index, (code, score, result) in enumerate(cases):
        body = native(code + ' c3', instance=True, ret=2)
        assert 'unknown' not in body, (code, body)
        methods.append(f'bool F{index}(int y) {{ unchecked {{ {body} }} }}')
        checks.append(f't.score=x;if(t.F{index}(y)!=({result})||t.score!=({score}))'
                      f'throw new Exception("{code} "+x+" "+y);')
    execute(tmp_path, 'class T { public int score;\n' + '\n'.join(methods) + '''
        static void Main(){unchecked{
            var t=new T();
            foreach(int x in new[]{0,1,-1,0x12347568,32768,65535,int.MinValue,int.MaxValue})
            foreach(int y in new[]{0,1,-1,100,-37,int.MinValue,int.MaxValue}){
                ''' + '\n'.join(checks) + '''
            }
        }}
    }''')


def test_field_updates_use_the_original_carry_and_keep_unwritten_bits(native, tmp_path):
    cases = [
        ('ff4110', 'x+1', '92', '(uint)x<(uint)y'),
        ('ff4910', 'x-1', '96', '(uint)x<(uint)y || x==1'),
        ('115110', 'x+y+c', '92', '(ulong)(uint)x+(uint)y+(uint)c>uint.MaxValue'),
        ('195110', 'x-y-c', '90', '(long)x-y-c!=x-y-c'),
        ('f75910', '-x', '90', 'x==int.MinValue'),
        ('f75110', '~x', '9c', 'x<y'),
        ('105111', '(x&~0xff00)|((byte)((x>>8)+y+c)<<8)', '94', '(byte)((x>>8)+y+c)==0'),
        ('66195112', '(x&65535)|(((x>>16)-y-c)<<16)', '92', '(ushort)(x>>16)<(ushort)y+c'),
        ('66f75912', '(x&65535)|(-(x>>16)<<16)', '92', '(x>>16)!=0'),
        ('f65111', 'x^0xff00', '94', 'x==y'),
        ('4989c8 89d1 41d36810', '(int)((uint)x>>y)', '94', '(y&31)==0?x==y:((uint)x>>y)==0'),
        ('4989c8 89d1 41d36010', 'x<<y', '92', '(y&31)==0?c!=0:(x & (1<<(-y&31)))!=0'),
    ]
    methods, checks = [], []
    for i,(update, after, condition, expected) in enumerate(cases):
        body = native('395110 '+update+' 0f'+condition+'c0 c3', instance=True, ret=2)
        assert 'unknown' not in body, (update, body)
        methods.append(f'bool F{i}(int y) {{ unchecked {{ {body} }} }}')
        checks.append(f't.score=x;if(t.F{i}(y)!=({expected})||t.score!=({after}))'
                      f'throw new Exception("{update} "+x+" "+y);')
    execute(tmp_path, 'class T { public int score;\n' + '\n'.join(methods) + '''
        static void Main(){unchecked{
            var t=new T();
            foreach(int x in new[]{0,1,-1,0x12347568,255,65535,int.MinValue,int.MaxValue})
            foreach(int y in new[]{0,1,2,-1,-32,32,41,-37,int.MinValue,int.MaxValue}){
                int c=(uint)x<(uint)y?1:0;
                ''' + '\n'.join(checks) + '''
            }
        }}
    }''')


@pytest.mark.parametrize('op', ['f0115110','f0195110','f0f75910','f0f75110'])
def test_memory_operators_do_not_drop_an_unhandled_lock_prefix(native, op):
    with pytest.raises(IncompleteLift):
        native('395110 '+op+' 8b4110 c3', instance=True)


def test_saved_reference_array_call_retains_its_layout_across_a_register_copy(native, tmp_path):
    il = native.il
    producer = il.meta.methods[6]
    producer.flags |= 0x10
    producer.return_type = len(il.types)
    il.types.append(row_array(native))
    body = native('53 4883ec20 A 488bd8 488b4328 8b4010 4883c420 5b c3', name='Items')
    assert 'byte*' not in body and body.count('Items()')==1 and '[0x1]' in body, body
    execute(tmp_path, '''namespace Demo { class ScoreBoard {
        int score;
        static int calls;
        public static ScoreBoard[] Items(){
            calls++;
            return new ScoreBoard[]{null, new ScoreBoard{score=42}};
        }
        static int Sample(){''' + body + '''}
        static void Main(){if(Sample()!=42||calls!=1)throw new Exception();}
    }}''')


def test_length_address_is_a_read_only_full_dword_reference(native, tmp_path):
    ty = row_array(native)
    length = native('4c8d4118 418b00 c3', types=[ty])
    compare = native('4c8d4118 31c0 413b10 0f9cc0 c3', types=[ty])
    for b in (length, compare):
        assert '.Length' in b and 'unsafe' not in b and '&x.Length' not in b, b
    for use in ('410fb600', '410fb700', '498b00', '418b4001', '418910 31c0'):
        bad = native('4c8d4118 '+use+' c3', types=[ty])
        assert 'return x.Length;' not in bad and 'x.Length = y;' not in bad, bad
    execute(tmp_path, '''namespace Demo {class ScoreBoard {}
        class Program {
            static int Len(ScoreBoard[] x){''' + length + '''}
            static int Under(ScoreBoard[] x,int y){''' + compare + '''}
            static void Main(){
                var a=new ScoreBoard[2];
                if(Len(a)!=2 || Under(a,1)!=1 || Under(a,2)!=0)throw new Exception();
                try{Len(null);throw new Exception("null");}catch(NullReferenceException){}
            }
        }
    }''')


@pytest.mark.parametrize('change', ['', 'partial', 'later change', 'nonzero', 'straddle'])
def test_reference_cursor_may_clear_whole_elements_only_with_a_proven_null(native, tmp_path, change):
    a = Asm().raw('41b801000000' if change=='nonzero' else '4531c0')
    a.raw('31d2 395118').je('exit').raw('488d4120').label('loop')
    a.raw({'partial':'448900', 'straddle':'4c894001'}.get(change,'4c8900'))
    if change == 'later change':
        a.raw('41b001')
    a.raw('488d4008 ffc2 3b5118').jne('loop').label('exit').ret()
    body = native(a.assemble().hex(), types=[row_array(native)],ret=1)
    if change:
        assert '] = null;' not in body, body
        return
    assert 'unsafe' not in body and '] = null;' in body, body
    execute(tmp_path, '''namespace Demo {class ScoreBoard {}
        class Program {
            static void Reset(ScoreBoard[] x){''' + body + '''}
            static void Main(){
                for(int n=0;n<16;n++){
                    var a=new ScoreBoard[n];
                    for(int i=0;i<n;i++)a[i]=new ScoreBoard();
                    Reset(a);
                    foreach(var x in a)if(x!=null)throw new Exception();
                }
            }
        }
    }''')


def test_an_unused_length_address_does_not_read_the_header_at_a_join(native, tmp_path):
    a = Asm().raw('31c0 85d2').je('done').raw('4c8d4118 418b00')
    body = native(a.label('done').ret().assemble().hex(),types=[row_array(native)])
    assert '&x.Length' not in body and body.count('x.Length')==1, body
    execute(tmp_path, '''namespace Demo {class ScoreBoard {}
        class Program {
            static int Maybe(ScoreBoard[] x,int y){''' + body + '''}
            static void Main(){
                if(Maybe(null,0)!=0||Maybe(new ScoreBoard[4],1)!=4)throw new Exception();
                try{Maybe(null,1);throw new Exception("null");}catch(NullReferenceException){}
            }
        }
    }''')


def test_saved_reference_array_reads_keep_order_even_if_later_overwritten(native, tmp_path):
    arr = row_array(native)
    body = native('4c8b4128 4c8b4920 4c894120 4c894928 498bc1 c3', types=[arr],ret=(1,18<<16))
    dead = native('4c8b4128 4989d0 31c0 c3', types=[arr])
    assert body.count('x[0x1]') == body.count('x[0x0]') == 2, body
    assert body.index('x[0x1]')<body.index('x[0x0]') and dead.count('x[0x1]')==1, (body,dead)
    execute(tmp_path, '''namespace Demo {class ScoreBoard {}
        class Program {
            static ScoreBoard Swap(ScoreBoard[] x){''' + body + '''}
            static int Read(ScoreBoard[] x){''' + dead + '''}
            static void Main(){
                var a=new ScoreBoard();var b=new ScoreBoard();var arr=new[]{a,b};
                if(Swap(arr)!=a||arr[0]!=b||arr[1]!=a||Read(arr)!=0)throw new Exception();
                try{Read(null);throw new Exception("null");}catch(NullReferenceException){}
                try{Read(new ScoreBoard[1]);throw new Exception("bounds");}catch(IndexOutOfRangeException){}
            }
        }
    }''')


def test_only_late_predecessors_need_a_provisional_lift(native, monkeypatch):
    from collections import Counter
    from il2cpp import Lifter

    original = Lifter._insn
    calls = Counter()
    def count(lift, ins, *args):
        calls[lift.dry, ins.ip] += 1
        return original(lift, ins, *args)

    monkeypatch.setattr(Lifter, '_insn', count)
    native('85c9 7404 89d0 eb02 89c8 c3')
    assert calls and not any(dry for dry, _ in calls)
    assert max(calls.values()) == 1
    calls.clear()
    native('31c0 85c9 7406 01c8 ffc9 75fa c3')
    assert {dry for dry, _ in calls} == {True,False}


def test_returned_managed_references_alias_exact_storage_and_keep_call_effects(native, tmp_path):
    ref = (0, (8<<16)|(1<<29))
    first = native('488bc1 c3', ret=ref, types=[ref])
    field = native('488d4110 c3', instance=True, ret=ref)
    at = native('4863d2 488d449120 c3', ret=ref, array=8)
    element = native('488d4120 c3', ret=ref, array=8)
    pick = native('488bc2 833900 480f45c1 c3', ret=ref, types=[ref,ref])
    il = native.il
    callee = il.meta.methods[6]
    callee.flags |= 0x10
    callee.return_type = len(il.types)
    il.types.append(ref)
    forward = native('4883ec28 A 4883c428 c3', ret=ref, name='Cell')
    mutate = native('4883ec28 A ff00 8b00 4883c428 c3', name='Cell')
    discard = native('4883ec28 A 4883c428 c3', ret=1, name='Cell')
    for body in (first,field,at,element,pick,forward):
        assert 'return ref ' in body and '&' not in body and 'unknown' not in body,body
    for body in (forward,mutate,discard):
        assert body.count('Cell()')==1 and 'byte*' not in body,body
    execute(tmp_path,'''namespace Demo {
        class ScoreBoard {
            int score;
            static int calls, other;
            public static ref int Cell(){calls++;return ref other;}
            static ref int First(ref int x){''' + first + '''}
            ref int Field(){''' + field + '''}
            static ref int At(int[] x,int y){''' + at + '''}
            static ref int Head(int[] x){''' + element + '''}
            static ref int Pick(ref int x, ref int y){''' + pick + '''}
            static ref int Forward(){''' + forward + '''}
            static int Inc(){''' + mutate + '''}
            static void Drop(){''' + discard + '''}
            static void Main(){
                int x=0,y=5;
                Pick(ref x,ref y)=3;
                if(x!=0||y!=3)throw new Exception("right");
                First(ref x)=1;Pick(ref x,ref y)=2;
                if(x!=2||y!=3)throw new Exception("left");
                var board=new ScoreBoard();
                board.Field()=77;
                if(board.score!=77)throw new Exception("field");
                var a=new[]{9,11};
                At(a,1)=21;Head(a)=4;
                if(a[0]!=4||a[1]!=21)throw new Exception("array");
                try{At(a,-1)=2;throw new Exception("bounds");}catch(IndexOutOfRangeException){}
                try{Head(null)=3;throw new Exception("null");}catch(NullReferenceException){}
                Forward()=15;
                if(Inc()!=16 || other!=16 || calls!=2)throw new Exception("call");
                Drop();if(calls!=3)throw new Exception("discard");
            }
        }
    }''')


@pytest.mark.parametrize('code', ['488d442408 c3','488bc1 c3','488d4114 c3','8bc1 c3'])
def test_a_ref_return_does_not_make_a_private_home_or_plain_value_escapable(native,code):
    body = native(code, ret=(0,(8<<16)|(1<<29)))
    assert 'return ref ' not in body,body
