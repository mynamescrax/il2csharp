"""A wide native copy must account for every field and preserve source values."""
from dataclasses import replace

import pytest

from dotnet_case import execute
from il2cpp import Expr, FieldDef, Lifter, ParamDef, demo
from test_computed_values import native


def vector(native, names, *, numeric=12):
    il, meta = native.il, native.il.meta
    td = meta.typedefs[2]
    td.name, td.field_count, td.method_count = 'Vector', len(names), 0
    td.bitfield, td.flags = 1, 9
    ti = len(il.types)
    il.types.append((0, (numeric << 16) | 6))
    meta.fields[td.field_start:] = [FieldDef(name, ti, 0x4000002+i) for i, name in enumerate(names)]
    il.type_sizes[2] = 4 * len(names)
    il.field_offsets[2] = list(range(16, 16+4*len(names), 4))
    ty = il.types[2] = (2, 17<<16)
    meta.fields[0].type = 2
    il.type_sizes[1] = il.type_sizes[2]
    return ty, (2, ty[1] | 1<<29)


def test_sixteen_byte_moves_keep_all_four_fields(native, tmp_path):
    ty, ref = vector(native, 'ABCD', numeric=8)
    echo = native('0f1002 488bc1 0f1101 c3', ret=ty, types=[ty])
    copy = native('0f1002 0f1101 c3', ret=1, types=[ref, ref])
    clear = native('0f57c0 0f1101 c3', ret=1, types=[ref])
    field = native('0f104210 488bc1 0f1101 c3', ret=ty, instance=True)
    swap = native('0f1001 0f100a 0f1109 0f1102 c3', ret=1, types=[ref,ref])
    for body in (echo, copy, clear, field, swap):
        assert not any(x in body for x in ('unsafe', 'unknown', '0f;', 'byte*')), body
    execute(tmp_path, '''namespace Demo {
        struct Vector { public int A,B,C,D; }
        class T { Vector score;
        static Vector Echo(Vector x){''' + echo + '''}
        static void Copy(ref Vector x,ref Vector y){''' + copy + '''}
        static void Clear(ref Vector x){''' + clear + '''}
        Vector Field(){''' + field + '''}
        static void Swap(ref Vector x,ref Vector y){''' + swap + '''}
        static void Main(){
            var a=new Vector {A=int.MinValue,B=-5,C=11,D=123};
            var b=new Vector {A=7,B=8,C=9,D=10};
            var t=new T {score=a};
            if (!a.Equals(Echo(a)) || !a.Equals(t.Field()))throw new Exception("sret");
            var x=a;var y=b;
            Swap(ref x,ref y);
            if (!x.Equals(b) || !y.Equals(a))throw new Exception("swap");
            Swap(ref y,ref y);
            Copy(ref x,ref y);
            if (!x.Equals(a) || !y.Equals(a))throw new Exception("alias");
            Clear(ref x);
            if (!x.Equals(default(Vector)))throw new Exception("clear");
        }
    }}''')


def test_hidden_return_buffer_does_not_shadow_a_metadata_parameter(native):
    ty, _ = vector(native, 'ABCD', numeric=8)
    body = native('8911 4889c8 c3', ret=ty, names=('__ret', 'arg1'))
    assert 'Demo.Vector __ret = default;' in body
    assert '__ret.A = arg1_;' in body, body


def test_array_index_includes_scale_and_header_bias_before_the_sib(native, tmp_path):
    ty, _ = vector(native, 'ABCD', numeric=8)
    native.il.type_from_ptr = lambda p: ty if p == 0x7000 else None
    args = [(0x7000, 0x1d << 16)]
    read = native('4963c0 4883c002 4803c0 0f1004c2 488bc1 0f1101 c3', ret=ty, types=args)
    write = native('4863c2 4883c002 4803c0 c744c1082a000000 c3', ret=1, types=args)
    for body in (read, write):
        assert 'x[' in body and 'unsafe' not in body and 'unknown' not in body, body
    execute(tmp_path, '''namespace Demo {
        struct Vector { public int A,B,C,D; }
        class T {
        static Vector Read(Vector[] x,int y){''' + read + '''}
        static void Write(Vector[] x,int y){''' + write + '''}
        static void Main(){
            var a=new Vector[30];
            for(int i=0;i<a.Length;i++)a[i]=new Vector {A=i*5,B=i*7,C=i*-3,D=i+1};
            for(int i=0;i<a.Length;i++){
                if(!a[i].Equals(Read(a,i)))throw new Exception("read");
                Write(a,i);
                if(!a[i].Equals(new Vector {A=i*5,B=i*7,C=42,D=i+1}))throw new Exception("write");
            }
            try{Read(a,-1);throw new Exception("bounds");}catch(IndexOutOfRangeException){}
        }
    }}''')


@pytest.mark.parametrize('setup', [
    '4963c0 4883c001 4803c0',       # header bias only 16 bytes
    '4963c0 4883c002 03c0',         # 32-bit wrap between the two scales
    '4963c0 4883c002 4803c2',       # distinct operands
    '4963c0 4883c002 4803c0 30c0',  # clobbered low byte
])
def test_array_index_requires_full_width_terms(native, setup):
    ty, _ = vector(native, 'ABCD', numeric=8)
    native.il.type_from_ptr = lambda p: ty if p == 0x7000 else None
    body = native(setup + ' 0f1004c2 488bc1 0f1101 c3', ret=ty, types=[(0x7000, 0x1d << 16)])
    assert 'x[' not in body, body


def test_long_expression_binding_cannot_replace_the_native_index_bias(native):
    name = 'position_' * 20
    body = native('488bc1 4883c002 c3', ret=10, arg=10, names=(name, 'y'))
    assert name in body and '+ 2' in body and 'unknown' not in body, body


def test_struct_array_cursor_reads_all_fields_of_unrolled_and_remainder_loops(native, tmp_path):
    ty, _ = vector(native, 'XYZ')
    native.il.type_from_ptr = lambda p: ty if p == 0x7000 else None
    code = ('48635118 4533c9 0f57d2 4883fa04 7c64 4c8d42fc 49c1e802 488d4120 49ffc0 '
            '4e8d0c8500000000 660f1f840000000000 f30f104814 f30f58480c f30f104008 f30f5800 '
            'f30f58c2 0f28d1 f30f10482c f30f584824 f30f58d0 f30f104020 f30f584018 4883c030 '
            'f30f58d0 f30f58d1 4983e801 75bc 4c3bca 7d26 4b8d0449 488d0c81 4883c120 492bd1 '
            'f30f104908 f30f5809 4883c10c f30f58d1 4883ea01 75e9 0f28c2 c3')
    body = native(code, ret=12, types=[(0x7000, 0x1d << 16)])
    assert 'unsafe' not in body and '].X' in body and '].Z' in body and '].Y' not in body, body
    execute(tmp_path, '''namespace Demo {
        struct Vector { public float X,Y,Z; }
        class T {
        static float Rows(Vector[] x){''' + body + '''}
        static void Main(){
            var r=new Random(11);
            for(int n=0;n<170;n++){
                var a=new Vector[n]; float sum=0;
                for(int i=0;i<n;i++){
                    a[i]=new Vector{X=(float)(r.NextDouble()-.5),Y=999,Z=(float)(r.NextDouble()-.5)};
                    sum+=a[i].X+a[i].Z;
                }
                if(Rows(a)!=sum)throw new Exception("rows: "+n);
            }
        }
    }}''')


def packet(native):
    vector(native, 'ABCD', numeric=8)
    il, meta = native.il, native.il.meta
    td = replace(meta.typedefs[2], name='Packet', index=3, field_start=len(meta.fields), field_count=3)
    meta.typedefs.append(td)
    il.type_sizes.append(40)
    il.field_offsets.append([16, 32, 48])
    ti = len(il.types)
    il.types.extend([(2, (17 << 16) | 6), (0, (10 << 16) | 6), (3, (17 << 16) | 6)])
    meta.fields[0].type = ti + 2
    meta.fields.extend([FieldDef('First', ti, 42), FieldDef('Last', ti, 43), FieldDef('Id', ti+1, 44)])
    callee = meta.methods[6]
    callee.flags |= 0x10
    callee.parameter_start, callee.param_count = len(meta.params), 1
    meta.params.append(ParamDef('p', 42, ti+2))
    return td


def test_stack_spills_of_nested_struct_fields_are_snapshots(native, tmp_path):
    packet(native)
    # Snapshot both 16-byte vectors and the serial number. Change the source
    # before passing the copy to another method through a hidden pointer.
    code = ('4883ec48 0f104110 0f104920 488b4130 0f29442420 0f294c2430 4889442440 '
            'ff412c 48ff4130 488d4c2420 A 4883c448 c3')
    body = native(code, instance=True, name='Inspect')
    assert 'object ' not in body and 'unsafe' not in body and body.count('Inspect(') == 1, body
    assert body.count('this.score.First') == 1 and body.count('this.score.Last;') == 1, body
    execute(tmp_path, '''namespace Demo {
        struct Vector { public int A,B,C,D; }
        struct Packet { public Vector First,Last; public long Id; }
        class ScoreBoard {
        Packet score;
        static int Inspect(Packet p)=>p.First.A + p.Last.B + 3*p.Last.D + (int)p.Id;
        int Run(int y){''' + body + '''}
        static void Main(){
            var b=new ScoreBoard{score=new Packet{First=new Vector{A=14},Last=new Vector{B=2,D=-1},Id=100}};
            for(int i=0;i<30;i++){
                int expected=Inspect(b.score);
                if(b.Run(0)!=expected || b.score.Last.D!=i || b.score.Id!=101+i)throw new Exception("spill");
            }
        }
    }}''')


def test_typed_by_value_spill_does_not_reread_fields_before_call(native):
    ty, _ = vector(native, 'ABCD', numeric=8)
    meta = native.il.meta
    callee = meta.methods[6]
    callee.flags |= 0x10
    callee.parameter_start, callee.param_count = len(meta.params), 1
    meta.params.append(ParamDef('p', 42, 2))
    body = native('4883ec38 0f1001 0f29442420 488d4c2420 31d2 A 4883c438 c3',
                  types=[ty], name='Inspect')
    assert body.count('Inspect(') == 1 and 'x.' not in body, body
    assert 'new Demo.Vector' not in body and 'object ' not in body, body


@pytest.mark.parametrize('width,store,load', [(4, '894c2420', '8b442420'), (8, '48894c2420', '488b442420')])
def test_enum_spill_never_reads_the_runtime_backing_field(native, width, store, load):
    ty, _ = vector(native, ['value__'], numeric=8 if width == 4 else 10)
    il = native.il
    owner = il.meta.typedefs[2]
    owner.bitfield |= 2
    owner.element = il.meta.fields[owner.field_start].type
    il.type_sizes[2] = width
    il.meta.methods[6].flags |= 0x10
    body = native(f'4883ec38 {store} A {load} 4883c438 c3', ret=ty, types=[ty])
    assert 'value__' not in body and body.count('.A(') == 1 and 'return x;' in body, body


def test_zeroed_private_struct_constructor_is_a_single_value(native, tmp_path):
    vector(native, 'ABCD', numeric=8)
    meta = native.il.meta
    ctor = meta.methods[6]
    ctor.declaring, ctor.return_type, ctor.flags = 2, demo.VOID, 6
    ctor.param_count, ctor.parameter_start = 1, len(meta.params)
    meta.params.append(ParamDef('number', 0, meta.fields[1].type))
    owner = meta.typedefs[2]
    owner.method_start, owner.method_count = ctor.index, 1
    body = native('4883ec38 0f57c0 0f11442420 8bd1 488d4c2420 4531c0 A 8b442424 4883c438 c3',
                  name='.ctor')
    assert body.count('new Demo.Vector(') == 1 and '.ctor(' not in body, body
    for seed in ('', '31c0 89442420', '0f57c0 0f11442420 c644242901'):
        prior = native(f'4883ec38 {seed} 8bd1 488d4c2420 4531c0 A 8b442424 4883c438 c3',
                       name='.ctor')
        assert 'new Demo.Vector(' not in prior, prior
    execute(tmp_path, '''namespace Demo {
        struct Vector {
            public int A,B,C,D;
            public static int Calls;
            public Vector(int n) { Calls++; A=0; B=n+5; C=1; D=2; }
        }
        class Test {
            static int Pass(int x) {''' + body + '''}
            static void Main() {
                if(Pass(-42)!=-37 || Vector.Calls!=1)throw new Exception();
            }
        }
    }''')


def test_small_value_spill_is_one_snapshot_and_can_reload_a_field(native, tmp_path):
    ty, _ = vector(native, 'AB', numeric=8)
    native.il.meta.methods[6].flags |= 0x10
    body = native('4883ec38 48894c2420 A 8b442424 4883c438 c3', types=[ty])
    assert 'x.A' not in body and body.count('.B') == 1 and 'unknown' not in body, body
    execute(tmp_path, '''namespace Demo {
        struct Vector { public int A,B; }
        class ScoreBoard { public static int A(){return 9;} }
        class Test {
            static int Pass(Vector x) {''' + body + '''}
            static void Main() {
                if(Pass(new Vector {A=7,B=-31})!=-31)throw new Exception();
            }
        }
    }''')


@pytest.mark.parametrize('zero', ['31c0', '4833c0', 'b800000000'])
def test_zero_in_the_whole_return_register_is_a_default_struct(native, zero):
    ty, _ = vector(native, 'AB', numeric=8)
    assert native(zero + ' c3', ret=ty) == 'return default;'
    for op in ('b000', '6631c0', 'b801000000', '31c0 ffc0'):
        assert 'return default;' not in native(op + ' c3', ret=ty)


def test_stack_constructor_zeros_require_a_complete_argument_write(native):
    vector(native, 'AB', numeric=8)
    meta = native.il.meta
    target = meta.methods[6]
    target.return_type, target.parameter_start, target.param_count = demo.VOID, len(meta.params), 5
    for j, ti in enumerate((demo.INT, demo.INT, demo.INT, 2, 1)):
        meta.params.append(ParamDef('arg' + str(j), 0, ti))
    def body(op):
        return native('4883ec38 4531c0 4531c9 31c0 ' + op + ' 4889442428 A 4883c438 c3',
                      name='.ctor', ret=1, instance=True)
    full = body('4889442420')
    assert 'default(Demo.Vector)' in full and '(Demo.ScoreBoard)null' in full, full
    for partial in ('89442420', '4889442420 c644242601', '88442420', '488944241f'):
        assert 'default(Demo.Vector)' not in body(partial)


def test_struct_ctor_does_not_consume_a_larger_simd_clear(native):
    vector(native, 'AB', numeric=8)
    meta = native.il.meta
    ctor = meta.methods[6]
    ctor.declaring, ctor.return_type, ctor.flags = 2, demo.VOID, 6
    ctor.param_count, ctor.parameter_start = 1, len(meta.params)
    meta.params.append(ParamDef('value', 0, demo.INT))
    owner = meta.typedefs[2]
    owner.method_start, owner.method_count = ctor.index, 1
    body = native('4883ec38 0f57c0 0f11442420 8bd1 488d4c2420 4531c0 A 488b442428 4883c438 c3',
                  ret=10, name='.ctor')
    assert 'new Demo.Vector(' not in body, body


def test_high_byte_moves_address_the_second_struct_field_once(native, tmp_path):
    ty, _ = vector(native, 'AB', numeric=5)
    il = native.il
    il.type_sizes[2], il.field_offsets[2] = 2, [16, 17]
    u = native('0fb6c5 c3', types=[ty])
    s = native('0fbec5 c3', types=[ty])
    copy = native('31c0 88e8 c3', types=[ty])
    for body in (u, s, copy):
        assert 'x.B' in body and 'x.A' not in body and '>> 8' not in body, body
    execute(tmp_path, '''namespace Demo {
        struct Vector { public byte A,B; }
        class Test {
            static int Unsigned(Vector x){''' + u + '''}
            static int Signed(Vector x){''' + s + '''}
            static int Copy(Vector x){''' + copy + '''}
            static void Main(){
                for(int n=0;n<256;n++){
                    var v=new Vector{A=(byte)(255-n),B=(byte)n};
                    if(Unsigned(v)!=n||Signed(v)!=unchecked((sbyte)n)||Copy(v)!=n)throw new Exception();
                }
            }
        }
    }''')


def test_partial_enum_store_preserves_other_bits_and_reads(native, tmp_path):
    ty, _ = vector(native, ['value__'], numeric=8)
    il = native.il
    td = il.meta.typedefs[2]
    td.bitfield |= 2
    td.element = il.meta.fields[td.field_start].type
    low = native('c6411001 8b4110 c3', ret=ty, instance=True)
    high = native('66895112 0fb74111 c3', instance=True)
    increment = native('fe4111 8b4110 c3', instance=True, ret=ty)
    for body in (low, high, increment):
        assert 'unsafe' not in body and 'unknown' not in body and 'value__' not in body, body
    execute(tmp_path, '''namespace Demo {
        enum Vector:int { Zero }
        class Test { Vector score;
            Vector Low(){''' + low + '''}
            int High(int y){''' + high + '''}
            Vector Increment(){''' + increment + '''}
            static void Main(){
                var t=new Test{score=(Vector)0x1234ff00};
                if((int)t.Low()!=0x1234ff01)throw new Exception("low");
                if((int)t.Increment()!=0x12340001)throw new Exception("increment");
                if(t.High(-2)!=0xfe00 || (int)t.score!=unchecked((int)0xfffe0001))throw new Exception("high");
            }
        }
    }''')


def test_an_overlapping_stack_store_updates_the_fifth_argument(native, tmp_path):
    meta = native.il.meta
    target = meta.methods[6]
    target.flags, target.param_count, target.parameter_start = 0x16, 5, len(meta.params)
    meta.params.extend(ParamDef('a' + str(i), 0, demo.INT) for i in range(5))
    functions = []
    for i, clear in enumerate(('48c744242000000000', '31c0 4889442420', 'c744242000000000',
                               '0f57c0 0f11442420')):
        body = native(f'4883ec38 {clear} c644242101 4531c0 4531c9 A 4883c438 c3', name='Take')
        assert 'x, y, 0, 0, 0)' not in body, body
        functions.append('static int F%d(int x,int y){%s}' % (i, body))
    execute(tmp_path, 'namespace Demo { class ScoreBoard {' + ''.join(functions) + '''
        public static int Take(int x,int y,int a,int b,int value){return value;}
        static void Main(){
            if(F0(1,2)!=256||F1(1,2)!=256||F2(1,2)!=256||F3(1,2)!=256)throw new Exception();
        }
    }}''')


def test_integer_reload_reassembles_the_written_bytes_of_a_vector_spill(native, tmp_path):
    prefix = '4883ec38 0f57c0 0f11442420 '
    tail = ' 4883c438 c3'
    lo = native(prefix + 'c644242101 8b442420' + tail)
    hi = native(prefix + 'c644242f80 488b442428' + tail, ret=10)
    crossing = native(prefix + '66c74424270102 8b442426' + tail)
    execute(tmp_path, '''class Test {
        static int Lo(){''' + lo + '''}
        static long Hi(){''' + hi + '''}
        static int Crossing(){''' + crossing + '''}
        static void Main(){
            if(Lo()!=256 || Hi()!=long.MinValue || Crossing()!=0x020100)throw new Exception();
        }
    }''')


@pytest.mark.parametrize('change', ['valid', 'ctor', 'readonly', 'private', 'explicit', 'overlap',
                                    'missing', 'byref', 'generic', 'unknown', 'overwritten'])
def test_stack_initializer_requires_complete_writable_fields_and_no_ctor(native, change):
    td = packet(native)
    il, meta = native.il, native.il.meta
    ty = il.types[meta.fields[0].type]
    ti = meta.fields[td.field_start].type
    if change == 'ctor':
        td.method_start, td.method_count = len(meta.methods), 1
        meta.methods.append(replace(meta.methods[6], index=td.method_start, declaring=td.index,
                                    name='.ctor', param_count=0, parameter_start=-1, flags=6))
    elif change == 'readonly':
        il.types[ti] = (2, (17 << 16) | 0x26)
    elif change == 'private':
        il.types[ti] = (2, (17 << 16) | 1)
    elif change == 'explicit':
        td.flags = 0x11
    elif change == 'overlap':
        il.field_offsets[td.index][1] = 16
    elif change == 'byref':
        ty = (ty[0], ty[1] | 1 << 29)
    elif change == 'generic':
        td.generic_container = 0
    lift = Lifter(il)
    lift.regs, lift.stack_map = {}, {32: 's_20', 48: 's_30', 64: 's_40'}
    lift._current_td = meta.typedefs[1]
    lift._stack_store(32, 16, Expr('s_20', il.types[ti], 'obj'))
    if change != 'missing':
        lift._stack_store(48, 16, Expr('s_30', il.types[ti], 'obj'))
    value = Expr('s_40', il.types[ti+1], 'int')
    value._unk = change == 'unknown'
    lift._stack_store(64, 8, value)
    if change == 'overwritten':
        lift._stack_store(55, 1, None)
    init = lift._stack_struct(32, ty)
    if change == 'valid':
        assert init == 'new Demo.Packet { First = s_20, Last = s_30, Id = s_40 }'
    else:
        assert init is None


def test_split_struct_copy_snapshots_both_lanes_before_aliasing_store(native, tmp_path):
    ty, ref = vector(native, 'XYZ')
    echo = native('488b02 488901 8b4208 894108 488bc1 c3', ret=ty, types=[ty])
    copy = native('488b02 488901 8b4208 894108 c3', ret=1, types=[ref,ref])
    clear = native('31c0 488901 894108 c3', ret=1, types=[ref])
    swap = native('4c8b01 448b4908 488b02 448b5208 488901 44895108 4c8902 44894a08 c3',
                  ret=1, types=[ref,ref])
    for body in (echo, copy, clear, swap):
        assert not any(x in body for x in ('unsafe', 'unknown', 'byte*')), body
    execute(tmp_path, '''namespace Demo {
        struct Vector { public float X,Y,Z; }
        class T {
        static Vector Echo(Vector x){''' + echo + '''}
        static void Copy(ref Vector x,ref Vector y){''' + copy + '''}
        static void Clear(ref Vector x){''' + clear + '''}
        static void Swap(ref Vector x,ref Vector y){''' + swap + '''}
        static bool Same(Vector a,Vector b) =>
            BitConverter.SingleToInt32Bits(a.X)==BitConverter.SingleToInt32Bits(b.X) &&
            BitConverter.SingleToInt32Bits(a.Y)==BitConverter.SingleToInt32Bits(b.Y) &&
            BitConverter.SingleToInt32Bits(a.Z)==BitConverter.SingleToInt32Bits(b.Z);
        static void Main(){
            var a=new Vector{X=-0.0f,Y=BitConverter.Int32BitsToSingle(0x7fc12345),Z=99.25f};
            var b=new Vector{X=55.75f,Y=-22.5f,Z=7.25f};
            if (!Same(Echo(a),a))throw new Exception("echo");
            var x=a;var y=b;
            Swap(ref x,ref y);
            if (!Same(x,b) || !Same(y,a))throw new Exception("swap");
            Swap(ref y,ref y);
            Copy(ref x,ref y);
            if (!Same(x,a) || !Same(y,a))throw new Exception("alias");
            Clear(ref x);
            if (!Same(x,default(Vector)))throw new Exception("clear");
        }
    }}''')


def padded(native):
    ty, ref = vector(native, ('Head', 'Code', 'Tail'), numeric=8)
    il, meta = native.il, native.il.meta
    td = meta.typedefs[2]
    ti = len(il.types)
    il.types.append((0, (10 << 16) | 6))
    meta.fields[td.field_start].type = meta.fields[td.field_start+2].type = ti
    il.type_sizes[1] = il.type_sizes[2] = 24
    il.field_offsets[2] = [16, 24, 32]
    return ty, ref


def test_complete_padded_struct_copies_pass_the_value_once(native, tmp_path):
    ty, ref = padded(native)
    echo = native('0f1002 f20f104a10 488bc1 0f1101 f20f114910 c3', ret=ty, types=[ty])
    get = native('0f104210 488bc1 0f1101 f20f104220 f20f114110 c3', ret=ty, instance=True)
    put = native('0f1002 0f114110 f20f104210 f20f114120 c3', ret=1, instance=True, types=[ty])
    copy = native('0f1002 0f1101 f20f104210 f20f114110 c3', ret=1, types=[ref, ref])
    zero = native('0f57c0 31c0 0f1101 48894110 c3', ret=1, types=[ref])
    meta = native.il.meta
    callee = meta.methods[6]
    callee.flags |= 0x10
    callee.parameter_start, callee.param_count = len(meta.params), 1
    meta.params.append(ParamDef('p', 42, 2))
    spill = native('4883ec38 488d442420 0f1001 0f1100 f20f104110 f20f114010 '
                   '488bc8 A 4883c438 c3', types=[ty], name='Check')
    for body in (echo, get, put, copy, zero, spill):
        assert 'unsafe' not in body and 'object ' not in body and 'unknown' not in body, body
    execute(tmp_path, '''namespace Demo {
        struct Vector { public long Head; public int Code; public long Tail; }
        class ScoreBoard {
        Vector score;
        static Vector Echo(Vector x){''' + echo + '''}
        Vector Get(){''' + get + '''}
        void Put(Vector y){''' + put + '''}
        static void Copy(ref Vector x, ref Vector y){''' + copy + '''}
        static void Clear(ref Vector x){''' + zero + '''}
        static int Check(Vector x)=>unchecked((int)(x.Head+x.Code+x.Tail));
        static int Pass(Vector x){''' + spill + '''}
        static void Main(){
            var t=new ScoreBoard();
            var r=new Random(5527);
            for(int i=0;i<120;i++){
                var x=new Vector {Head=r.NextInt64(),Code=r.Next(),Tail=-r.NextInt64()};
                t.Put(x);
                if(!Echo(x).Equals(x) || !t.score.Equals(x) || !t.Get().Equals(x) || Pass(x)!=Check(x))
                    throw new Exception("value");
                var y=default(Vector);
                Copy(ref y,ref x); Copy(ref y,ref y);
                if(!y.Equals(x))throw new Exception("alias");
                Clear(ref y);
                if(!y.Equals(default(Vector)))throw new Exception("clear");
            }
        }
    }}''')


def test_wide_read_before_a_nested_store_keeps_the_original_value(native, tmp_path):
    ty, _ = padded(native)
    get = native('0f104210 f20f104a20 ff4218 488bc1 0f1101 f20f114910 c3', ret=ty, instance=True)
    assert 'unsafe' not in get and 'unknown' not in get, get
    execute(tmp_path, '''namespace Demo {
        struct Vector { public long Head; public int Code; public long Tail; }
        class ScoreBoard {
        Vector score;
        Vector Get(){''' + get + '''}
        static void Main(){
            var box=new ScoreBoard{score=new Vector{Head=3,Code=5,Tail=7}};
            if(box.Get().Code!=5 || box.score.Code!=6)throw new Exception("stale value");
        }
    }}''')


def test_by_value_parameter_address_survives_updates_and_pointer_spills(native, tmp_path):
    ty, _ = padded(native)
    direct = native('44894208 0f1002 f20f104a10 0f1101 f20f114910 488bc1 c3',
                    ret=ty, types=[ty])
    spilled = native('4889542410 44894208 4c8b542410 410f1002 f2410f104a10 0f1101 f20f114910 488bc1 c3',
                     ret=ty, types=[ty])
    before = native('0f1002 f20f104a10 44894208 0f1101 f20f114910 488bc1 c3',
                    ret=ty, types=[ty])
    for body in (direct, spilled, before):
        assert 'unsafe' not in body and 'unknown' not in body, body
    execute(tmp_path, '''namespace Demo {
        struct Vector { public long Head; public int Code; public long Tail; }
        class T {
        static Vector Set(Vector x,int y){''' + direct + '''}
        static Vector Restore(Vector x,int y){''' + spilled + '''}
        static Vector Old(Vector x,int y){''' + before + '''}
        static void Main(){
            var x=new Vector{Head=9,Code=4,Tail=-7};
            var y=x; y.Code=-555;
            if(!Set(x,-555).Equals(y)||!Restore(x,-555).Equals(y)||!Old(x,-555).Equals(x)||x.Code!=4)
                throw new Exception("by-value storage");
        }
    }}''')


def test_early_destination_read_prevents_moving_later_store(native):
    _, ref = padded(native)
    body = native('0f1002 f20f104a10 0f1101 f20f105110 f20f114910 66480f7ed0 c3',
                  ret=10, types=[ref, ref])
    # The read of x.Tail precedes the write of y.Tail.
    assert 'x.Tail' in body, body
    assert 'x = ' not in body or body.index('x.Tail') < body.rindex('x = '), body


def test_register_swap_copies_the_field_next_to_padding(native, tmp_path):
    _, ref = padded(native)
    body = native('0f100a 0f1019 f20f105110 f20f104210 0f1109 f20f114110 0f111a f20f115210 c3',
                  ret=1, types=[ref, ref])
    assert 'unsafe' not in body and 'unknown' not in body, body
    execute(tmp_path, '''namespace Demo {
        struct Vector { public long Head; public int Code; public long Tail; }
        class T {
        static void Swap(ref Vector x,ref Vector y){''' + body + '''}
        static void Main(){
            var left=new Vector{Head=132,Code=9,Tail=-149};
            var right=new Vector{Head=3,Code=5,Tail=7};
            var a=left;var b=right;
            Swap(ref a,ref b);
            if(!a.Equals(right)||!b.Equals(left))throw new Exception("swap");
            Swap(ref b,ref b);
            if(!b.Equals(left))throw new Exception("alias");
        }
    }}''')


def shared_sum(native, change=''):
    ty, _ = padded(native)
    il, meta = native.il, native.il.meta
    target = demo.BASE + 0x11000
    tag = len(il.types)
    il.types.append((0, 10 << 16))
    arg, first = len(meta.params), len(meta.methods)
    meta.params.append(ParamDef('p', 19, demo.INT if change == 'param' else 2))
    static = replace(meta.methods[6], index=first, name='Inspect', addr=target, param_count=1,
                     parameter_start=arg, flags=0x16, return_type=tag)
    instance = replace(static, index=first+1, declaring=2, name='Sum', param_count=0,
                       parameter_start=-1, flags=6, return_type=demo.INT if change == 'return' else tag)
    meta.methods.extend((static, instance))
    il.addr_candidates[target] = [('method', first), ('method', first+1)]
    leaf = '48634108 48034110 480301 c3'
    if change == 'writes':
        leaf = leaf.replace('480301', '488901')
    elif change == 'padding':
        leaf = leaf.replace('48634108', '4863410c')
    elif change == 'indexed':
        leaf = leaf.replace('480301', '48030411')
    elif change == 'private':
        il.types[tag-1] = (0, (10 << 16) | 1)
    elif change == 'explicit':
        meta.typedefs[2].flags = 0x11
    elif change == 'generic':
        instance.generic_container = 0
    elif change == 'wrong extension':
        leaf = leaf.replace('48634108', '8b4108')
    elif change == 'early branch':
        leaf = '7404 ' + leaf
    ctx = '31d2' if change != 'context' else 'ba01000000'
    code = ('4883ec38 488d442420 0f1001 0f1100 f20f104110 f20f114010 '
            '488bc8 ' + ctx + ' PROBE 4883c438 c3')
    return native(code, ret=10, types=[ty], probe=bytes.fromhex(leaf))


def test_shared_static_and_instance_sum_uses_only_the_proved_native_reads(native, tmp_path):
    body = shared_sum(native)
    assert all('.' + name in body for name in ('Code', 'Head', 'Tail')), body
    assert 'sub_' not in body and '.Inspect(' not in body and '.Sum(' not in body, body
    execute(tmp_path, '''namespace Demo {
        struct Vector { public long Head; public int Code; public long Tail; }
        class T {
        static long Test(Vector x){checked{''' + body + '''}}
        static void Main(){
            foreach(long x in new[]{long.MinValue,-1L,0,3,long.MaxValue})
            foreach(long y in new[]{-73L,14,long.MaxValue}){
                var v=new Vector{Head=x,Code=-351,Tail=y};
                if(Test(v)!=unchecked(x+y-351))throw new Exception("sum");
            }
        }
    }}''')


@pytest.mark.parametrize('change', ['return', 'param', 'writes', 'padding', 'indexed', 'private',
                                   'explicit', 'generic', 'wrong extension', 'early branch', 'context'])
def test_ambiguous_struct_leaf_declines_missing_evidence(native, change):
    body = shared_sum(native, change)
    assert '.Code +' not in body and '/*shared body,' in body, body


# Save the destination, fill R8 bytes with DL, restore RDI and return RCX's old value.
FILL = bytes.fromhex('4c8bc9 57 8bc2 488bf9 498bc8 f3aa 498bc1 5f c3')


def test_native_fill_clears_exact_returns_byrefs_and_copied_frame_values(native, tmp_path):
    ty, ref = vector(native, 'ABCDEFGH', numeric=8)
    prefix = '4883ec28 31d2 41b820000000 PROBE 4883c428 c3'
    clear = native(prefix, ret=1, types=[ref], probe=FILL)
    make = native(prefix, ret=ty, probe=FILL)
    frame = native('53 4883ec40 488bd9 31d2 488d4c2420 41b820000000 PROBE 488d442420 '
                   '0f1000 0f104810 0f1103 0f114b10 4883c440 5b c3', ret=1, types=[ref], probe=FILL)
    for body in (make, clear, frame):
        assert 'sub_' not in body and 'unknown' not in body and 'unsafe' not in body, body
    execute(tmp_path, '''namespace Demo {
        struct Vector { public int A,B,C,D,E,F,G,H; }
        class T {
        static Vector Empty(){''' + make + '''}
        static void Direct(ref Vector x){''' + clear + '''}
        static void ViaStack(ref Vector x){''' + frame + '''}
        static void Main(){
            var a=new Vector{A=10,B=1,C=3,D=-2,E=int.MinValue,F=100,G=7,H=-1};
            var b=a;
            Direct(ref a);
            ViaStack(ref b);
            if(!a.Equals(default(Vector))||!b.Equals(a)||!Empty().Equals(a))throw new Exception("clear");
        }
    }}''')


@pytest.mark.parametrize('change', ['count', 'fill', 'short', 'reverse', 'extra', 'wrong frame', 'hole', 'indexed'])
def test_native_fill_requires_a_complete_implementation_and_a_typed_destination(native, change):
    _, ref = vector(native, 'ABCDEFGH', numeric=8)
    code = '4883ec28 31d2 41b820000000 PROBE 4883c428 c3'
    helper = FILL
    if change == 'count':
        code = code.replace('b820', 'b818')
    elif change == 'fill':
        code = code.replace('31d2', 'ba01000000')
    elif change == 'short':
        helper = helper[:-1]
    elif change == 'reverse':
        helper = helper.replace(b'\xf3\xaa', b'\xfd\xf3\xaa')
    elif change == 'extra':
        helper = helper[:-1] + bytes.fromhex('ff01 c3')
    else:
        code = ('53 4883ec50 488bd9 31d2 488d4c2420 41b820000000 PROBE 488d442420 '
                '0f1000 0f104810 0f1103 0f114b10 4883c450 5b c3')
        if change == 'wrong frame':
            code = code.replace('488d442420', '488d442430')
        elif change == 'hole':
            code = code.replace('0f114b10', '')
        else:
            code = code.replace('0f114b10', '0f114c1310')
    body = native(code, ret=1, types=[ref], probe=helper)
    assert 'sub_' in body, body


@pytest.mark.parametrize('code', [
    '0f1002 0f1101',                                 # tail missing
    '0f1002 0f1101 f20f104208 f20f114110',            # wrong source
    '0f1002 0f1101 f20f104210 f20f114108',            # overlapping destinations
    '0f1002 0f1101 f20f104210 f20f114910',            # different register
    '0f1002 0f57c0 0f1101 f20f104210 f20f114110',     # clobbered
    '0f1002 0f1101 ff4208 f20f104210 f20f114110',     # possible alias
    '0f1002 0f1101 f20f104210 f20f11441010',          # indexed destination
    '0f57c0 0f1101 48895110',                         # nonzero tail
])
def test_partial_or_shuffled_writes_cannot_become_a_whole_struct(native, code):
    _, ref = padded(native)
    body = native(code+' c3', ret=1, types=[ref, ref])
    assert 'x = y;' not in body and 'x = default;' not in body, body


def test_fifth_parameter_is_still_an_indirect_by_value_argument(native, tmp_path):
    ty, _ = padded(native)
    meta = native.il.meta
    caller = meta.methods[1]
    caller.parameter_start, caller.param_count = len(meta.params), 5
    meta.params.extend(ParamDef(name, i+1, demo.INT) for i, name in enumerate('abcde'))
    body = native('488b442428 894808 8b4008 c3', names='abcde', types=[(0, 8 << 16)] * 4 + [ty])
    assert 'unsafe' not in body and 'unknown' not in body, body
    execute(tmp_path, """namespace Demo {
        struct Vector { public long Head; public int Code; public long Tail; }
        class T {
        static int Set(int a,int b,int c,int d,Vector e){""" + body + """}
        static void Main(){
            var v=new Vector{Head=9,Code=12,Tail=33};
            if(Set(-1,0,0,0,v)!=-1 || v.Code!=12)throw new Exception("indirect stack argument");
        }
    }}""")


@pytest.mark.parametrize('clear', [False, True])
def test_aggregate_writes_cannot_move_over_an_aliased_destination_read(native, clear):
    ty, _ = padded(native)
    setup = '0f57c0 31c0' if clear else '0f1002 f20f104a10'
    store = '48894110' if clear else 'f20f114910'
    body = native('4c8bc1 ' + setup + ' 0f1101 f2410f105010 ' + store + ' 66480f7ed0 c3',
                  ret=10, types=[ty, ty])
    assert 'x.Tail' in body and ('x = ' not in body or body.index('x.Tail') < body.index('x = ')), body


def cleared_call(native, use, change=''):
    ty, ref = padded(native)
    il, meta = native.il, native.il.meta
    method = meta.methods[6]
    method.param_count, method.parameter_start = 1, len(meta.params)
    method.return_type = demo.VOID
    if use == 'out':
        param = ref[0], ref[1] | 2
        method.flags = 0x16
        name = 'Fill'
        setup = '31d2'
    else:
        method.flags, method.declaring = 6, 2
        owner = meta.typedefs[2]
        owner.method_start, owner.method_count = method.index, 1
        param = (0, (8<<16) | (1<<29))
        name = '.ctor'
        setup = '4531c0 488d5424' + ('28' if change == 'overlap' else '40')
    meta.params.append(ParamDef('arg', 1, len(il.types)))
    il.types.append(param)
    if change == 'ambiguous':
        il.addr_candidates[method.addr].append(('method', 7))
    if change == 'bad flag':
        setup = '41b801000000 488d542440'
    insert = {'store':'c644242800', 'read':'488b18'}.get(change, '')
    size = '20' if change == 'wide' else '10' if change == 'short' else '18'
    home = '28' if change == 'wrong address' else '20'
    code = (f'4883ec58 894c2440 31d2 488d4c2420 41b8{size}000000 PROBE ' +
            f'{insert} {setup} 488d4c24{home} A 8b442428 4883c458 c3')
    return native(code, name=name, probe=FILL)


@pytest.mark.parametrize('use', ['out', 'constructor'])
def test_full_frame_clear_takes_its_type_from_the_following_call(native, tmp_path, use):
    body = cleared_call(native, use)
    assert 'sub_' not in body and 'unsafe' not in body and '.ctor(' not in body, body
    if use == 'out':
        assert 'Fill(out ' in body, body
        check = '!=53'
    else:
        assert body.count('new Demo.Vector(ref ') == 1, body
        check = '!=18'
    execute(tmp_path, '''namespace Demo {
        struct Vector {
            public long Head; public int Code; public long Tail;
            public Vector(ref int n){ Head=1; Code=++n+10; Tail=2; }
        }
        class ScoreBoard {
            public static void Fill(out Vector result){result=new Vector{Code=53};}
            static int Read(int x,int y){''' + body + '''}
            static void Main(){if(Read(7,0)''' + check + ''') throw new Exception();}
        }
    }''')


@pytest.mark.parametrize('change', ['short', 'wide', 'store', 'read', 'overlap',
                                    'ambiguous', 'bad flag', 'wrong address'])
def test_frame_clear_requires_one_layout_and_the_exact_private_home(native, change):
    body = cleared_call(native, 'constructor', change)
    assert 'sub_' in body and 'new Demo.Vector(ref ' not in body, body


@pytest.mark.parametrize('te,size,cs', [(8,4,'int'), (9,4,'uint'), (10,8,'long'), (11,8,'ulong')])
def test_enum_masks_use_the_actual_storage_bits_for_results_and_branches(native, tmp_path, te, size, cs):
    ty, _ = vector(native, ['value__'], numeric=te)
    il = native.il
    td = il.meta.typedefs[2]
    td.bitfield |= 2
    td.element = il.meta.fields[td.field_start].type
    il.type_sizes[2] = size
    w = '48' if size==8 else ''
    has = native(w+'f7c102000000 0f95c0 c3', types=[ty], ret=2)
    neg = native(w+'85c9 0f98c0 c3', types=[ty], ret=2)
    below = native(w+'83f909 0f9cc0 c3', types=[ty], ret=2)
    narrow = native('89c8 83e00f c3', types=[ty])
    keep = native(w+'89c8 '+w+'83e0f7 c3', types=[ty], ret=ty)
    add = native(w+'89c8 '+w+'83c808 c3', types=[ty], ret=ty)
    combine = native(w+'89c8 '+w+'31d0 c3', types=[ty,ty], ret=ty)
    raw = native(w+'89c8 c3', types=[ty], ret=te)
    flags = native(w+'f7411008000000 0f95c0 c3', instance=True, ret=2)
    toggle = native(w+'83711008 '+w+'8b4110 c3', instance=True, ret=ty)
    for body in (has, neg, below, narrow, keep, add, combine, raw, flags, toggle):
        assert 'value__' not in body and 'unknown' not in body and 'byte*' not in body, body
    execute(tmp_path, '''namespace Demo {
        [Flags] enum Vector:''' + cs + ''' { Zero=0, A=1, B=2 }
        class T{
            Vector score;
            static bool Has(Vector x){''' + has + '''}
            static bool Negative(Vector x){''' + neg + '''}
            static bool Below(Vector x){''' + below + '''}
            static int Low(Vector x){''' + narrow + '''}
            static Vector Keep(Vector x){''' + keep + '''}
            static Vector Add(Vector x){''' + add + '''}
            static Vector Combine(Vector x,Vector y){''' + combine + '''}
            static ''' + cs + ''' Bits(Vector x){''' + raw + '''}
            bool Check(){''' + flags + '''}
            Vector Toggle(){''' + toggle + '''}
            static void Main(){unchecked{
                foreach(long n in new long[]{long.MinValue,int.MinValue,-7,-1,0,1,2,3,9,27,int.MaxValue,long.MaxValue}){
                    Vector v=(Vector)n, mask=(Vector)8;
                    var t=new T{score=v};
                    if(Has(v)!=((n&2)!=0) || t.Check()!=((n&8)!=0))throw new Exception("test");
                    if(Negative(v)!=(''' + ('n' if size==8 else '(int)n') + '''<0))throw new Exception("sign");
                    if(Below(v)!=(''' + ('n' if size==8 else '(int)n') + '''<9)||Low(v)!=(int)(n&15))throw new Exception("lane");
                    if(Keep(v)!=(v&~mask)||Add(v)!=(v|mask)||Combine(v,mask)!=(v^mask))throw new Exception("bits");
                    if(Bits(v)!=(''' + cs + ''')n||t.Toggle()!=(v^mask)||t.score!=(v^mask))throw new Exception("store");
                }
            }}
        }
    }''')
