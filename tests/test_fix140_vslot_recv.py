"""An inlined class test narrows the exact receiver only on its successful edge."""
import pytest

from il2cpp.prelude import HAVE_ICED

pytestmark = pytest.mark.skipif(not HAVE_ICED, reason='iced_x86 required')


def inline_test(tmp_path, change='', captures=None):
    from il2cpp import Decompiler, Lifter, demo
    from il2cpp.cli import _load_runtime, find_game_files
    from synth_x64 import Asm
    from test_runtime_helpers import ENTRY, HELPER, SLOT, sample
    # The first branch guards the hierarchy array's length. The second
    # compares the actual entry. Both have to select the same miss edge.
    a = Asm(ENTRY)
    if change in ('field', 'repeat', 'repeat wrong index', 'null join', 'null field', 'return cast',
                  'cast argument', 'object argument', 'cast tail', 'unregistered tail', 'live tail'):
        a.raw('4989c9')  # keep the original receiver in r9
    if change == 'side entry':
        a.raw('4585c0').jne('check')
    a.raw({'compare null': '4883f900', 'compare one': '4883f901',
           'move gap': '4885c9 4989d2', 'overwrite in gap': '4885c9 4889d1',
           'flag gap': '4885c9 85d2', 'partial guard': '85c9'}.get(change, '4885c9'))
    if change in ('return cast', 'null field'):
        a.jne('nonnull').raw('498bc1' if change == 'return cast' else '418b4110').ret().label('nonnull')
    elif change == 'null join':
        a.je('hit')
    elif change == 'branch to nonnull':
        a.jne('nonnull').raw('31c0').ret().label('nonnull')
    else:
        (a.jne if change == 'no null guard' else a.je)('miss')
    a.items.append(('rip', (bytes.fromhex('488b15'), SLOT, b'')))
    a.raw('4c8b01 0fb68230010000 41388030010000')
    a.items.append(('rel32', (bytes.fromhex('0f83' if change == 'inverted depth' else '0f82'), 'miss')))
    a.label('check').raw('0fb6cc' if change == 'high byte' else '0fb6c8')
    a.raw('498b8038010000' if change == 'vtable' else '498b80c8000000')
    a.raw({'displacement': '483954c8f0', 'scale': '48395488f8',
           'other target': '48395cc8f8'}.get(change, '483954c8f8'))
    if change == 'clobber flags':
        a.raw('85c0')
    if change == 'branch to hit':
        a.je('hit').label('miss').raw('31c0').ret()
    else:
        (a.je if change == 'inverted match' else a.jne)('other' if change == 'different miss' else 'miss')
    if change == 'index live':
        a.raw('890b')
    if change == 'flags live':
        a.raw('0f94c1')
    if change == 'flags live after jump':
        a.jmp('later').label('later').raw('0f94c1')
    if change.startswith('repeat'):
        if change.startswith('repeat copy'):
            a.raw('0fb68230010000')
            a.raw({'repeat copy partial':'458bd0', 'repeat copy other':'4c8bd3',
                   'repeat copy flags':'4d03d0'}.get(change,'4d8bd0'))
            a.raw('41388030010000')
        else:
            a.raw('0fb68230010000 41388030010000')
        a.items.append(('rel32', (bytes.fromhex('0f82'), 'other')))
        if change.startswith('repeat copy'):
            a.raw('440fb6c0 498b82c8000000 4a3954c0f8')
        else:
            a.raw('0fb6c8 498b80c8000000').raw('483954c8f8' if change == 'repeat' else '483954c8f0')
        a.jne('other')
    short = change in ('byte result', 'wide result', 'upper byte live')
    a.label('hit')
    if change == 'low byte then read':
        a.raw('31c0 0f94c1 0fb6c1')
    elif change == 'higher byte still live':
        a.raw('31c0 0f94c1 0fb6c5')
    elif change in ('field', 'repeat', 'repeat wrong index', 'null join'):
        a.raw('4183791000 0f95c0')
    elif change == 'return cast':
        a.raw('498bc1')
    elif change == 'null field':
        a.raw('418b4110')
    elif change in ('cast tail', 'unregistered tail', 'live tail'):
        if change != 'live tail':
            a.raw('498bc9')
        a.raw('31d2').jmp(HELPER)
    elif change in ('cast argument', 'object argument'):
        a.raw('498bc9 31d2').call(HELPER)
    else:
        a.raw('b001' if short else 'b801000000')
    if change == 'upper byte live':
        a.raw('8823')
    if change == 'merge':
        a.jmp('join').label('miss').raw('31c0').label('join').raw('0fb6c0').ret()
    else:
        a.ret()
        if change != 'branch to hit':
            a.label('miss').raw('30c0' if short else '31c0').ret()
    a.label('other').raw('b802000000').ret()
    il = sample(a.assemble())
    demo.write_demo(tmp_path)
    meta, runtime = _load_runtime(*find_game_files(tmp_path), False)
    il.meta, il.types = meta, runtime.types + [(0, 0x1c << 16)]
    il.field_offsets = runtime.field_offsets
    if change == 'interface':
        meta.typedefs[1].flags |= 0x20
    raw = bytearray(il.bin.d)
    offset = il.bin.va2off(SLOT)
    raw[offset:offset+8] = (0 if change == 'untyped' else 0x20000003).to_bytes(8, 'little')
    il.bin.d = bytes(raw)
    caller = meta.methods[2]
    caller.addr = ENTRY
    param = meta.method_params(caller)[0]
    param.name, param.type = 'value', len(il.types)-1
    if change == 'unrelated':
        param.type = 2
    if change == 'wide result':
        caller.return_type = demo.INT
    if change == 'return cast':
        caller.return_type = 1
    if change == 'null field':
        caller.return_type = demo.INT
    if change in ('cast argument', 'object argument', 'cast tail', 'live tail'):
        target = meta.methods[3]
        target.name, target.addr, target.return_type = 'Accept', HELPER, demo.BOOL
        meta.method_params(target)[0].type = param.type if change == 'object argument' else 1
        il.addr_to_method[HELPER] = 'method', target.index
        il.addr_candidates[HELPER] = [('method', target.index)]
    dec = Decompiler(Lifter(il))
    if captures is not None:
        original = dec.L._insn
        def inspect(ins, *args):
            if not dec.L.dry:
                for label in (('hit', 'miss', 'join') if change == 'merge' else ('hit', 'miss')):
                    if ins.ip == a.addr_of(label):
                        captures[label] = [(v.text, ty) for v, ty in dec.L._cast_narrow.items()]
            return original(ins, *args)
        dec.L._insn = inspect
    return '\n'.join(dec.lift_method(caller, meta.typedefs[0]))


def test_both_native_conditions_prove_one_class_test(tmp_path):
    from test_computed_values import execute
    methods, checks = [], []
    for i, change in enumerate(('', 'branch to nonnull', 'branch to hit', 'byte result', 'merge', 'field',
                                'low byte then read', 'compare null', 'move gap')):
        captures = {}
        body = inline_test(tmp_path / str(i), change, captures)
        assert 'value is Demo.ScoreBoard' in body and 'typeHierarchy' not in body, (change, body)
        if change == 'merge':
            assert captures.pop('join') == []
        if change == 'field':
            assert '((Demo.ScoreBoard)value).score' in body, body
            checks.append(f'if (IsBoard{i}(new Demo.ScoreBoard {{ score=0 }})) throw new Exception("field");')
        assert captures == {'hit': [('value', (1, 0x12 << 16))], 'miss': []}, change
        methods.append(f'static bool IsBoard{i}(object value){{{body}}}')
        checks.append(f'''if (IsBoard{i}(null) || IsBoard{i}(new object()) ||
            !IsBoard{i}(new Demo.ScoreBoard()) || !IsBoard{i}(new Demo.Child())) throw new Exception("{i}");''')
    execute(tmp_path, '''namespace Demo { class ScoreBoard { public int score=7; } class Child : ScoreBoard {} }
    class Program {''' + '\n'.join(methods) + 'static void Main(){' + '\n'.join(checks) + '}}')


@pytest.mark.parametrize('change', ['no null guard', 'inverted depth', 'high byte', 'scale', 'displacement',
                                    'other target', 'inverted match', 'different miss', 'index live',
                                    'flags live', 'interface', 'vtable', 'untyped', 'clobber flags',
                                    'side entry', 'flags live after jump', 'unrelated', 'wide result',
                                    'upper byte live', 'higher byte still live', 'compare one',
                                    'overwrite in gap', 'flag gap', 'partial guard',
                                    'live tail', 'unregistered tail'])
def test_class_test_requires_both_branches_the_exact_class_and_dead_scratch(tmp_path, change):
    captures = {}
    assert 'value is Demo.ScoreBoard' not in inline_test(tmp_path, change, captures)
    assert not any(captures.values())


def test_repeated_test_and_nullable_cast_results_are_scoped_by_their_inputs(tmp_path):
    from test_computed_values import execute
    again = inline_test(tmp_path/'repeat', 'repeat')
    mixed = inline_test(tmp_path/'mixed', 'repeat wrong index')
    nullable = inline_test(tmp_path/'cast', 'return cast')
    member = inline_test(tmp_path/'member', 'null field')
    join = inline_test(tmp_path/'join', 'null join')
    assert '((Demo.ScoreBoard)value).score' in again and 'typeHierarchy' not in again, again
    assert again.count('value is Demo.ScoreBoard') == 1, again
    assert 'typeHierarchy' in mixed
    assert '((Demo.ScoreBoard)value).score' in join and 'typeHierarchy' not in join, join
    assert 'return null;' in nullable and '(Demo.ScoreBoard)value' in nullable, nullable
    assert 'NullReferenceException' in member and 'byte*' not in member, member
    execute(tmp_path, '''namespace Demo { class ScoreBoard { public int score; } }
    class Program {
        static Demo.ScoreBoard Cast(object value){''' + nullable + '''}
        static int Read(object value){''' + member + '''}
        static bool Check(object value){''' + again + '''}
        static bool Joined(object value){''' + join + '''}
        static void Main(){
            var b=new Demo.ScoreBoard {score=4};
            if (Cast(null)!=null || Cast(b)!=b || Read(b)!=4 || !Check(b) || Check(new object()) ||
                !Joined(b) || Joined(new object())) throw new Exception();
            try { Read(null); throw new Exception(); } catch (NullReferenceException) {}
            try { Joined(null); throw new Exception(); } catch (NullReferenceException) {}
        }
    }''')


def test_successful_class_test_types_only_the_matching_call_argument(tmp_path):
    from test_computed_values import execute
    proven = inline_test(tmp_path/'cast', 'cast argument')
    tail = inline_test(tmp_path/'tail', 'cast tail')
    broad = inline_test(tmp_path/'object', 'object argument')
    assert 'Demo.ScoreRules.Accept((Demo.ScoreBoard)value)' in proven, proven
    assert 'Demo.ScoreRules.Accept((Demo.ScoreBoard)value)' in tail, tail
    assert 'Demo.ScoreRules.Accept(value)' in broad, broad
    execute(tmp_path, '''namespace Demo {
        class ScoreBoard {}
        class ScoreRules {
            public static bool Accept(ScoreBoard b) => true;
            public static bool Accept(object other) => false;
        }
    }
    class Program {
        static bool Narrow(object value){''' + proven + '''}
        static bool Tail(object value){''' + tail + '''}
        static bool Broad(object value){''' + broad + '''}
        static void Main(){
            var b=new Demo.ScoreBoard();
            if(!Narrow(b)||Broad(b)||Narrow(null)||Narrow(new object()))throw new Exception();
            if(!Tail(b)||Tail(null)||Tail(new object()))throw new Exception("tail");
        }
    }''')


@pytest.mark.parametrize('mutate', [False, True])
def test_field_receiver_of_inline_class_test_is_loaded_once(tmp_path, mutate):
    from il2cpp import Decompiler, Lifter, demo
    from il2cpp.cli import _load_runtime, find_game_files
    from synth_x64 import Asm
    from test_computed_values import execute
    from test_runtime_helpers import ENTRY, SLOT, sample

    # The load is before the null check. The hierarchy lookup uses that same
    # value even if another write changes the backing field in between.
    code = Asm(ENTRY).raw('488b4110 4885c0').je('miss')
    if mutate:
        code.raw('48c7411000000000')
    code.raw('4c8b00')
    code.items.append(('rip', (bytes.fromhex('488b15'), SLOT, b'')))
    code.raw('0fb68230010000 41388030010000')
    code.items.append(('rel32', (bytes.fromhex('0f82'), 'miss')))
    code.raw('0fb6c8 498b80c8000000 483954c8f8').jne('miss')
    code.raw('b801000000').ret().label('miss').raw('31c0').ret()
    il = sample(code.assemble())
    demo.write_demo(tmp_path)
    meta, original = _load_runtime(*find_game_files(tmp_path), False)
    il.meta, il.types, il.field_offsets = meta, original.types, original.field_offsets
    meta.fields[0].type = len(il.types)
    il.types.append((0, 0x1c<<16))
    raw = bytearray(il.bin.d)
    offset = il.bin.va2off(SLOT)
    raw[offset:offset+8] = (0x20000005).to_bytes(8, 'little')
    il.bin.d = bytes(raw)
    caller = meta.methods[6]
    caller.addr, caller.return_type = ENTRY, demo.BOOL
    body = '\n'.join(Decompiler(Lifter(il)).lift_method(caller, meta.typedefs[1]))
    assert body.count('this.score') == 1 + int(mutate) and ' is Demo.RoundTimer' in body, body
    assert 'typeHierarchy' not in body and 'getClass()' not in body, body
    execute(tmp_path, '''namespace Demo {
        class RoundTimer {}
        class ScoreBoard {
            object field;
            int reads;
            object score {get {reads++;return field;} set {field=value;}}
            bool Check(){''' + body + '''}
            static void Main(){
                foreach(var v in new object[]{null,new object(),new RoundTimer()}){
                    var b = new ScoreBoard {score=v};
                    if(b.Check()!=(v is RoundTimer) || b.reads!=1)throw new Exception();
                    if(''' + str(mutate).lower() + ''' && b.field!=null)throw new Exception();
                }
            }
        }
    }''')


def selected_value(tmp_path, change=''):
    from il2cpp import Decompiler, Lifter, demo
    from il2cpp.cli import _load_runtime, find_game_files
    from synth_x64 import Asm
    from test_runtime_helpers import ENTRY, SLOT, sample
    a = Asm(ENTRY).raw('4889cb')
    a.raw('41b903000000' if change == 'fallback' else '4531c9')
    a.raw('4885db').je('join')
    a.items.append(('rip', (bytes.fromhex('488b15'), SLOT, b'')))
    a.raw('4c8b03 0fb68230010000 41388030010000')
    a.items.append(('rel32', (bytes.fromhex('0f82'), 'miss')))
    a.raw('0fb6c8 498b80c8000000 483954c8f8')
    a.raw({'zero': '31c0', 'store': '894310', 'wrong bit': 'b800000000'}.get(change, 'b801000000'))
    a.je('select').label('miss')
    if change == 'live':
        a.raw('894310')
    a.raw('4489c8').label('select').raw('85c0')
    a.raw({'reverse': '4c0f44cb', 'other object': '4c0f45cd'}.get(change, '4c0f45cb'))
    a.label('join').raw('4c89c8').ret()
    il = sample(a.assemble())
    demo.write_demo(tmp_path)
    meta, runtime = _load_runtime(*find_game_files(tmp_path), False)
    il.meta, il.types, il.field_offsets = meta, runtime.types + [(0, 0x1c << 16)], runtime.field_offsets
    il.decode_slot = lambda p: dict(kind=1, td=1, type=il.types[1], text='typeof(Demo.ScoreBoard)') if p == SLOT else None
    m = meta.methods[2]
    m.addr, m.return_type = ENTRY, 1
    arg = meta.method_params(m)[0]
    arg.name, arg.type = 'x', len(runtime.types)
    return '\n'.join(Decompiler(Lifter(il)).lift_method(m, meta.typedefs[0]))


def test_zero_or_one_select_materializes_the_original_reference(tmp_path):
    from test_computed_values import execute
    body = selected_value(tmp_path)
    assert 'x as Demo.ScoreBoard' in body and 'typeHierarchy' not in body, body
    execute(tmp_path, '''namespace Demo { class ScoreBoard {} class Child : ScoreBoard {} }
    class T { static Demo.ScoreBoard F(object x){''' + body + '''}
        static void Main(){
            var a=new Demo.ScoreBoard(); var b=new Demo.Child();
            if(F(null)!=null || F(new object())!=null || F(a)!=a || F(b)!=b)throw new Exception();
        }
    }''')


@pytest.mark.parametrize('change', ['zero', 'wrong bit', 'store', 'reverse', 'other object', 'live', 'fallback'])
def test_a_mismatched_selection_never_becomes_as(tmp_path, change):
    assert 'x as Demo.ScoreBoard' not in selected_value(tmp_path, change)


def virtual_read(tmp_path, load, dispatch, *, params=0, method_flags=0x1c6):
    from il2cpp import Decompiler, Lifter, demo
    from il2cpp.cli import _load_runtime, find_game_files
    from test_runtime_helpers import ENTRY, sample
    il = sample(bytes.fromhex('488b4910 ' + load + ' ' + dispatch))
    demo.write_demo(tmp_path)
    meta, runtime = _load_runtime(*find_game_files(tmp_path), False)
    il.meta, il.types, il.field_offsets = meta, runtime.types, runtime.field_offsets
    field = meta.fields[0]
    field.name, field.type = 'timer', 2
    owner = meta.typedefs[2]
    owner.vtable_start, owner.vtable_count = 0, 1
    meta.vtable_methods = [0x6000000f]
    target = meta.methods[7]
    target.flags, target.slot = method_flags, 0
    if params:
        target.parameter_start, target.param_count = 0, params
    method = meta.methods[6]
    method.addr = ENTRY
    return '\n'.join(Decompiler(Lifter(il)).lift_method(method, meta.typedefs[1]))


def test_virtual_call_reads_the_original_field_receiver_once(tmp_path):
    from test_computed_values import execute
    methods, checks = [], []
    for i, ins in enumerate(['ffa038010000', 'ff9038010000 c3', '488b8038010000 ffd0 c3',
                             '4c8b9838010000 488b9040010000 41ffe3']):
        prefix = '488b01' if i == 3 else '488b01 488b9040010000'
        result = virtual_read(tmp_path/str(i), prefix, ins)
        assert result.count('this.timer') == 1 and 'SecondsLeft()' in result, result
        assert 'getClass' not in result and 'byte*' not in result, result
        methods.append(f'int Call{i}(){{{result}}}')
        checks.append(f'''var c{i}=new ScoreBoard();
            if(c{i}.Call{i}()!=17 || c{i}.reads!=1)throw new Exception("read {i}");
            c{i}.value=null;
            try{{c{i}.Call{i}();throw new Exception("null {i}");}}catch(NullReferenceException){{}}
            if(c{i}.reads!=2)throw new Exception("twice {i}");''')
    execute(tmp_path, '''namespace Demo {
        class RoundTimer { public virtual int SecondsLeft()=>11; }
        class Timer:RoundTimer { public override int SecondsLeft()=>17; }
        class ScoreBoard {
            int reads;
            RoundTimer value=new Timer();
            RoundTimer timer {get{reads++;return value;}}
            '''+'\n'.join(methods)+'static void Main(){'+'\n'.join(checks)+'}}}')


@pytest.mark.parametrize('load,call', [
    ('8b01', 'ffa038010000'),                       # truncated klass
    ('488b01', '8b8038010000 ffe0'),               # truncated method pointer
    ('488b01', '4c8b9838010000 4831c9 41ffe3'),    # changed receiver
    ('488b01', '4831c9 ffa038010000'),             # changed receiver, direct slot
    ('488b01', 'ff942838010000 c3'),               # indexed address
    ('488b01', '488b8038010000 89c0 ffe0'),        # truncated copy of a method pointer
    ('488b01', '67ffa038010000'),                  # truncated dispatch base
    ('488b01', '65ffa038010000'),                  # thread-relative address
])
def test_virtual_dispatch_requires_complete_pointers_and_the_same_receiver(tmp_path, load, call):
    from il2cpp.prelude import IncompleteLift
    try:
        result = virtual_read(tmp_path, load, call)
    except IncompleteLift:
        return
    assert 'SecondsLeft(' not in result, result


@pytest.mark.parametrize('flags', [0x16, 0x06])
def test_virtual_dispatch_rejects_static_and_nonvirtual_rows(tmp_path, flags):
    result = virtual_read(tmp_path, '488b01', 'ffa038010000', method_flags=flags)
    assert 'SecondsLeft(' not in result, result


@pytest.mark.parametrize('change', ['', 'call', 'other slot', 'other argument', 'overwritten', 'read after'])
def test_hidden_virtual_argument_must_match_the_slot_and_abi_position(tmp_path, change):
    tail = change not in ('call', 'read after')
    alloc = '' if tail else '4883ec28 '
    # r10 = method; rax = corresponding MethodInfo; three visible arguments.
    prefix = alloc + '488b01 4c8b9038010000'
    prefix += ' 488b8050010000' if change == 'other slot' else ' 488b8040010000'
    prefix += ' 48894424' + ('30' if change == 'other argument' else '28' if tail else '20')
    if change == 'overwritten':
        prefix += ' c644242900'
    if tail:
        end = '41ffe2'
    else:
        end = '41ffd2 ' + ('488b442420 ' if change == 'read after' else '') + '4883c428 c3'
    body = virtual_read(tmp_path, prefix + ' ba01000000 41b802000000 41b903000000', end, params=3)
    assert 'SecondsLeft(1, 2, 3)' in body, body
    if change in ('', 'call'):
        assert body.count('this.timer') == 1 and 'getClass()' not in body and 'byte*' not in body, body
    else:
        assert 'getClass()' in body or 'byte*' in body, body


@pytest.mark.parametrize('change', ['repeat copy', 'repeat copy partial', 'repeat copy other', 'repeat copy flags'])
def test_a_copied_klass_requires_the_original_pointer_at_the_exact_position(tmp_path, change):
    body = inline_test(tmp_path, change)
    if change == 'repeat copy':
        assert body.count('value is Demo.ScoreBoard')==1 and 'typeHierarchy' not in body, body
    else:
        assert 'typeHierarchy' in body, body


@pytest.mark.parametrize('change', ['', 'reclaim', 'indexed', 'partial', 'reuse', 'wrong slot', 'observed'])
def test_terminal_methodinfo_can_reuse_a_saved_incoming_argument(tmp_path, change):
    from il2cpp import Decompiler, Lifter, ParamDef, demo
    from il2cpp.cli import _load_runtime, find_game_files
    from test_runtime_helpers import ENTRY, sample
    from test_computed_values import execute
    # RCX is replaced by this.timer. Load the fifth argument before the
    # tail call reuses its stack position for the hidden method pointer.
    frame = '4883ec28' if change=='reclaim' else '53'
    off = '50' if change=='reclaim' else '30'
    store = '38' if change=='wrong slot' else off
    extra = {'partial':'c644243101', 'observed':'488b542430'}.get(change,'')
    epilogue = '4883c428' if change=='reclaim' else '5b'
    slot = '50010000' if change=='reuse' else '40010000'
    load = '488b4110 4863da 488b4cd820' if change == 'indexed' else '488b4910'
    raw = bytes.fromhex(f'{frame} {load} 448b4c24{off} 488b01 4c8b9038010000 488b80{slot} '
                        f'48894424{store} {extra} {epilogue} 41ffe2')
    il = sample(raw)
    demo.write_demo(tmp_path)
    meta, template = _load_runtime(*find_game_files(tmp_path), False)
    il.meta, il.types, il.field_offsets = meta, template.types, template.field_offsets
    meta.fields[0].name, meta.fields[0].type = 'timer', 2
    field = 'RoundTimer timer = new RoundTimer();'
    if change == 'indexed':
        meta.fields[0].type = len(il.types)
        il.types.append((0x7700, 0x1d << 16))
        il.type_from_ptr = lambda p: il.types[2] if p == 0x7700 else None
        field = 'RoundTimer[] timer = { null, new RoundTimer() };'
    meta.typedefs[2].vtable_start, meta.typedefs[2].vtable_count = 0, 1
    meta.vtable_methods = [0x6000000f]
    caller, callee = meta.methods[6:8]
    caller.addr = ENTRY
    callee.flags, callee.slot = 0x1c6, 0
    for m, names in ((caller,'abcd'),(callee,'xyz')):
        m.parameter_start, m.param_count = len(meta.params), len(names)
        meta.params.extend(ParamDef(ch, n, demo.INT) for n,ch in enumerate(names))
    body = '\n'.join(Decompiler(Lifter(il)).lift_method(caller,meta.typedefs[1]))
    if change not in ('','reclaim','indexed'):
        assert 'getClass()' in body or 'byte*' in body, body
        return
    assert 'getClass()' not in body and 'unsafe' not in body, body
    execute(tmp_path, '''namespace Demo {
        class RoundTimer { public virtual int SecondsLeft(int x,int y,int z)=>x+2*y-3*z; }
        class ScoreBoard {
            ''' + field + '''
            int ReadScore(int a,int b,int c,int d){''' + body + '''}
            static void Main(){ if(new ScoreBoard().ReadScore(1,2,3,4)!=-7)throw new Exception(); }
        }
    }''')
