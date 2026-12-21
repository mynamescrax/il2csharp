"""The Win64 span length and pointer have distinct offsets and access widths."""
from copy import copy

import pytest

from dotnet_case import execute
from il2cpp import FieldDef
from synth_x64 import Asm
from test_computed_values import native


def span_type(lift, change='', *, element=3, writable=False):
    il = lift.il
    meta = il.meta
    span, ref = meta.typedefs[1:]
    meta.images[0].name = 'User.dll' if change == 'assembly' else 'mscorlib.dll'
    meta.images[0].type_count = 3
    meta.images[1].type_count = 0
    meta.generic_containers = [(1, 1, 0, 0), (2, 1, 0, 1)]
    meta.generic_parameters = [(i, 'T', 0, 0, 0, 0) for i in range(2)]
    for i, td in enumerate((span, ref)):
        td.namespace = 'System'
        td.generic_container = i
        td.bitfield, td.flags = 0x10c01, 0x100109
    span.name = 'Span`1' if writable else 'ReadOnlySpan`1'
    ref.name = 'Reference`1' if change == 'pointer class' else 'ByReference`1'
    span.field_start, span.field_count = 0, 2
    ref.field_start, ref.field_count = 2, 1
    if change == 'explicit layout':
        span.flags = 0x100111
    if change == 'owner':
        span.namespace = 'User'
    elem = (0, element << 16)
    target = il._synthetic_inst((1, 17 << 16), (elem,))
    reference = il._synthetic_inst((2, 17 << 16), ((0, 8 << 16) if change == 'wrong T' else elem,))
    index = len(il.types)
    il.types.extend([reference, (0, 8 << 16), (0, (8 if change == 'short address' else 24) << 16),
                     (0, (19 << 16) | (1 << 29))])
    meta.fields = [FieldDef('_pointer', index, 1), FieldDef('_length', index+1, 2),
                   FieldDef('_value', index+2, 3)]
    if change == 'reordered':
        meta.fields[:2] = meta.fields[1::-1]
    il.field_offsets = [[], [0, 0], [0]]
    il.type_sizes = [None, None, None]
    if change == 'recorded offset':
        il.field_offsets[1] = [16, 28]
    if change == 'recorded size':
        il.type_sizes[1] = 20
    if change == 'pointer width':
        il.type_sizes[2] = 4
    # The native fixture owns method 6 as a separate call target.
    span.method_start = len(meta.methods)
    item, length = copy(meta.methods[5]), copy(meta.methods[6])
    item.index, length.index = span.method_start, span.method_start + 1
    meta.methods.extend((item, length))
    length.name, length.flags, length.return_type = 'get_Length', 0x886, index+1
    item.name, item.flags, item.return_type = 'get_Item', 0x886, index+3
    if change == 'no length':
        length.name = 'Other'
    if change == 'wrong element':
        item.return_type = index+1
    return target


def indexed(change=''):
    a = Asm()
    if change == 'side':
        a.raw('85d2').je('load')
    a.raw('3b510c' if change == 'wrong length' else '3b5108')
    a.items.append(('rel32', (bytes.fromhex('0f82' if change == 'inverted' else '0f83'), 'miss')))
    a.label('load').raw('498b00' if change == 'wrong span' else '488b01')
    a.raw('4963c8' if change == 'other index' else '4863ca')
    a.raw({'scale': '0fb70408', 'width': '8b0448', 'offset': '0fb7444802'}.get(change, '0fb70448'))
    return a.ret().label('miss').raw('b8ffffffff').ret().assemble().hex()


@pytest.mark.parametrize('writable', [False, True])
def test_checked_span_reads_match_utf16_code_units_and_exits(native, tmp_path, writable):
    ty = span_type(native, writable=writable)
    length = native('8b4108 c3', types=[ty])
    item = native(indexed(), types=[ty])
    first = native('83790800 7607 488b01 0fb700 c3 b8ffffffff c3', types=[ty])
    a = Asm().raw('4889cb 837b0800')
    a.items.append(('rel32', (bytes.fromhex('0f86'), 'miss')))
    a.raw('8b4b08 8d41ff 3b4308')
    a.items.append(('rel32', (bytes.fromhex('0f83'), 'miss')))
    last = native(a.raw('488b03 0fb74448fe').ret().label('miss').raw('b8ffffffff').ret().assemble().hex(),
                  types=[ty])
    a = Asm().raw('4889cf 4863da 8b4708 ffc8 39c3')
    a.items.append(('rel32', (bytes.fromhex('0f8d'), 'miss')))
    a.raw('8d4301 3b4708')
    a.items.append(('rel32', (bytes.fromhex('0f83'), 'miss')))
    following = native(a.raw('488b07 0fb7445802').ret().label('miss').raw('b8ffffffff').ret().assemble().hex(),
                       types=[ty])
    for body in (length, item, first, last, following):
        assert 'x.Length' in body and 'unsafe' not in body and 'unknown' not in body, body
    for body in (item, first, last, following):
        assert body.count('x[') == 1, body
    typ = 'Span<char>' if writable else 'ReadOnlySpan<char>'
    execute(tmp_path, 'class Program {' + f'''
        static int Length({typ} x){{{length}}}
        static int At({typ} x,int y){{{item}}}
        static int First({typ} x){{{first}}}
        static int Following({typ} x,int y){{{following}}}
        static int Last({typ} x){{{last}}}''' + '''
        static void Main(){
            var a=new char[]{'a', 'Z', (char)0xffff, (char)0, (char)0xd800};
            for(int n=0;n<=a.Length;n++)for(int low=0;low+n<=a.Length;low++){
                var part=a.AsSpan(low,n);
                if(Length(part)!=n || First(part)!=(n==0?-1:part[0]) ||
                   Last(part)!=(n==0?-1:part[n-1]))throw new Exception("range");
                foreach(int i in new[]{int.MinValue,-2,-1,0,1,2,3,4,5,int.MaxValue}){
                    if(At(part,i)!=(i<0||i>=n?-1:part[i]))throw new Exception("at");
                    if(Following(part,i)!=(i < -1 || i>=n-1?-1:part[i+1]))throw new Exception("next");
                }
            }
        }
    }''')


@pytest.mark.parametrize('change', ['assembly', 'owner', 'pointer class', 'short address', 'wrong T',
                                    'explicit layout', 'reordered', 'no length', 'wrong element',
                                    'recorded offset', 'recorded size', 'pointer width'])
def test_span_shape_requires_library_metadata_and_matching_layout(native, change):
    ty = span_type(native, change)
    body = native(indexed(), types=[ty])
    assert 'x[' not in body and 'x.Length' not in body


@pytest.mark.parametrize('change', ['side', 'wrong length', 'inverted', 'wrong span', 'other index',
                                    'offset', 'scale', 'width'])
def test_span_index_requires_matching_width_stride_and_dominating_check(native, change):
    ty = span_type(native)
    assert 'x[' not in native(indexed(change), types=[ty])


def array_span_call(native, change=''):
    from il2cpp import ParamDef, demo
    ty = span_type(native, element=5)
    il, meta = native.il, native.il.meta
    span = meta.typedefs[1]
    ctor = copy(meta.methods[5])
    ctor.index, ctor.flags, ctor.return_type = len(meta.methods), 0x1886, demo.VOID
    ctor.name = '.ctor' if change != 'no ctor' else 'Other'
    ctor.parameter_start = len(meta.params)
    meta.methods.append(ctor)
    span.method_count += 1
    meta.params.append(ParamDef('source', 0, len(il.types)))
    il.types.append((0x7010, 0x1d << 16))
    il.type_from_ptr = lambda p: {0x7000: (0, (4 if change == 'element' else 5) << 16),
                                 0x7010: (int(change == 'wrong T'), 0x13 << 16)}.get(p)
    target = meta.methods[6]
    target.flags, target.declaring = 0x16, 0
    target.param_count, target.parameter_start = 1, len(meta.params)
    meta.params.append(ParamDef('data', 0, len(il.types)))
    il.types.append(ty)
    lea = '488d4121' if change == 'offset' else '488d4120'
    length = '8b4218' if change == 'other array' else '8b4118'
    store = '6689442428' if change == 'partial' else '89442428'
    extra = {'shorter': 'ffc8', 'overlap': 'c644242001'}.get(change, '')
    reload = '8b442428' if change == 'later use' else ''
    return native(f'4883ec38 c744242c00000000 {lea} 4889442420 {length} {extra} 488d4c2420 '
                  f'{store} 0f28442420 660f7f442420 31d2 A {reload} 4883c438 c3',
                  types=[(0x7000, 0x1d << 16)]*2, name='Size')


def test_array_backed_span_checks_length_before_the_call(native, tmp_path):
    body = array_span_call(native)
    assert 'new System.ReadOnlySpan_1<byte>(' in body and '0x20' not in body, body
    execute(tmp_path, '''namespace System {
        public readonly ref struct ReadOnlySpan_1<T> {
            private readonly ReadOnlySpan<T> data;
            public ReadOnlySpan_1(T[] array){data=new ReadOnlySpan<T>(array);}
            public int Length => data.Length;
        }
    }
    namespace Demo {
        class ScoreRules {
            static int calls;
            public static int Size(ReadOnlySpan_1<byte> data){calls++;return data.Length;}
            static int Read(byte[] x){''' + body + '''}
            static void Main(){
                if(Read(new byte[3])!=3 || Read(new byte[0])!=0)throw new Exception();
                try{Read(null);throw new Exception();}catch(NullReferenceException){}
                if(calls!=2)throw new Exception("order");
            }
        }
    }''')


@pytest.mark.parametrize('change', ['no ctor', 'element', 'wrong T', 'offset', 'other array', 'partial',
                                    'shorter', 'overlap', 'later use'])
def test_array_backed_span_requires_one_complete_matching_array(native, change):
    assert 'new System.ReadOnlySpan_1<byte>(' not in array_span_call(native, change)


@pytest.mark.parametrize('change', ['', 'other receiver', 'extra effect', 'other exception', 'byref'])
def test_constructor_retains_the_array_guard_exception(native, change):
    from il2cpp import Emitter
    from il2cpp.prelude import IncompleteLift
    il, meta = native.il, native.il.meta
    ctor = meta.methods[5]
    ctor.name = '.ctor'
    meta.method_params(ctor)[0].type = len(il.types)
    il.types.append((0x7000, 0x1d << 16 | (1 << 29 if change == 'byref' else 0)))
    il.type_from_ptr = lambda p: (0, 5 << 16)
    code = ['if (points == null)', '{', 'System.ArgumentNullException ex = new System.ArgumentNullException("points");',
            'throw ex;', '}', 'this..ctor(new Demo.Sequence(points ?? throw new System.NullReferenceException()));']
    if change == 'other receiver':
        code[-1] = code[-1].replace('points', 'other')
    elif change == 'extra effect':
        code.insert(3, 'Log();')
    elif change == 'other exception':
        code[3] = 'throw another;'
    e = Emitter(il, 'unused')
    if change:
        with pytest.raises(IncompleteLift, match='initializer'):
            e._ctor_body(code, meta.typedefs[1], ctor)
    else:
        init, rest = e._ctor_body(code, meta.typedefs[1], ctor)
        assert not rest and init == 'this(new Demo.Sequence(points ?? throw new System.ArgumentNullException("points")))'
