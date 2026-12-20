"""Recover checked value-type operations without changing identity or exceptions."""
import pytest

from il2cpp import Decompiler, Lifter, demo
from il2cpp.cli import _load_runtime, find_game_files
from synth_x64 import Asm
from test_computed_values import execute
from test_runtime_helpers import ENTRY, HELPER, OTHER, SLOT, sample


def example(tmp_path, seq, name, ty, *, export='il2cpp_object_unbox'):
    demo.write_demo(tmp_path)
    meta, template = _load_runtime(*find_game_files(tmp_path), False)
    il = sample(seq.assemble(), exports={HELPER: export})
    il.meta, il.types, il.field_offsets = meta, template.types + [(0, 0x1c << 16)], template.field_offsets
    if ty == (1, 17 << 16):
        meta.typedefs[1].bitfield |= 1
    method = meta.methods[3]
    method.addr = ENTRY
    param = meta.method_params(method)[0]
    param.name, param.type = 'x', len(il.types)-1
    il.decode_slot = lambda va: (dict(kind=1, type=ty, text=f'typeof({name})') if va == SLOT else None)
    return il, method


def test_exact_type_selection_preserves_box_identity_and_null(tmp_path):
    seq = (Asm(ENTRY).raw('31d2 4885c9').je('done').mov_rax_rip(SLOT)
           .raw('483901 480f44d1').label('done').raw('4889d0 c3'))
    cases = []
    for ty, name in [((0, 8 << 16), 'int'), ((0, 14 << 16), 'string'), ((1, 17 << 16), 'Demo.ScoreBoard')]:
        il, method = example(tmp_path / str(len(cases)), seq, name, ty)
        method.return_type = len(il.types)-1
        body = '\n'.join(Decompiler(Lifter(il)).lift_method(method, il.meta.typedefs[0]))
        assert 'getClass' not in body, body
        cases.append(f'static object Test{len(cases)}(object x){{{body}}}')
    execute(tmp_path, 'namespace Demo { struct ScoreBoard {} } class T {' + '\n'.join(cases) + '''
        static void Main(){
            foreach(object v in new object[]{null, 13, (short)13, 13u, "abc", new Demo.ScoreBoard(), new object()}){
                if(!ReferenceEquals(Test0(v), v is int ? v:null) ||
                   !ReferenceEquals(Test1(v), v as string) ||
                   !ReferenceEquals(Test2(v), v is Demo.ScoreBoard ? v:null))throw new Exception();
            }
        }
    }''')


@pytest.mark.parametrize('change', ['', 'other export', 'unproven failure', 'other argument', 'other receiver',
                                    'wrong offset', 'other load', 'narrow', 'inverted', 'side entry',
                                    'extra effect', 'reference target', 'managed', 'other class', 'missing guard', 'other ABI'])
def test_check_then_unbox_requires_the_same_object_class_helper_and_load(tmp_path, change):
    a = Asm(ENTRY).raw('4889cb')
    a.items.append(('rip', (bytes.fromhex('488b0d'), SLOT, b'')))
    if change == 'side entry':
        a.raw('4585c0').jne('read')
    if change != 'missing guard':
        a.raw('4885db').je('empty')
    a.raw('498b10' if change == 'other receiver' else '488b13')
    a.raw('488b4140').raw('48394238' if change == 'wrong offset' else '48394240')
    (a.je if change == 'inverted' else a.jne)('fail')
    a.label('read').raw('4c89c1' if change == 'other argument' else '4889d9').call(HELPER)
    a.raw({'other load': '8b08', 'narrow': '0fb600'}.get(change, '8b00')).ret()
    a.label('empty').raw('b8f7ffffff').ret()
    a.label('fail').raw('4889da' if change == 'other class' else '4889ca').raw('4889d9')
    if change == 'extra effect':
        a.raw('894310')
    a.call(OTHER).raw('cc')
    name, ty = ('Demo.ScoreBoard', (1, 18 << 16)) if change == 'reference target' else ('int', (0, 8 << 16))
    il, method = example(tmp_path, a, name, ty, export='different' if change == 'other export' else 'il2cpp_object_unbox')
    if change == 'managed':
        il.addr_candidates[HELPER] = [('method', 6)]
    if change == 'other ABI':
        il.bin._add_export(HELPER, 'il2cpp_array_new_specific')
    l = Lifter(il)
    if change != 'unproven failure':
        l.rt_names[OTHER] = 'raise_InvalidCastException'
    body = '\n'.join(Decompiler(l).lift_method(method, il.meta.typedefs[0]))
    if change:
        assert '(int)(x)' not in body, body
        return
    assert '(int)(x)' in body and 'object_unbox' not in body and 'getClass' not in body, body
    execute(tmp_path, 'class T { static int Read(object x){' + body + '''}
        static void Main(){
            if(Read(null)!=-9 || Read(1)!=1 || Read(-27)!=-27)throw new Exception();
            try{ Read("1"); throw new Exception(); } catch (InvalidCastException) {}
        }
    }''')


def box_method(root, mode):
    seq = Asm(ENTRY).raw('53 4883ec30 894c2420')
    def box():
        seq.items.append(('rip', (bytes.fromhex('488b0d'), SLOT, b'')))
        seq.raw('488d5424'+('21' if mode == 'offset' else '20')).call(HELPER)
    box()
    if mode in ('one', 'two', 'saved'):
        seq.raw('488bd8')
        if mode == 'saved':
            seq.raw('c74424207b000000')
        if mode == 'two':
            box()
        seq.raw('488bc8 488bd3').call(OTHER)
    seq.raw('4883c430 5b c3')
    typ = {'uint': (0,9<<16), 'long': (0,10<<16), 'reference': (0,14<<16)}.get(mode,(0,8<<16))
    name = {'uint':'uint', 'long':'long', 'reference':'string'}.get(mode,'int')
    il, method = example(root, seq, name, typ, export='il2cpp_value_box')
    meta = il.meta
    meta.method_params(method)[0].type = demo.INT
    consume = meta.methods[1]
    consume.name, consume.addr = 'Observe', OTHER
    for param in meta.method_params(consume):
        param.type = len(il.types)-1
    il.addr_to_method[OTHER] = 'method', consume.index
    il.addr_candidates[OTHER] = [('method',consume.index)]
    if mode not in ('one', 'two', 'saved'):
        method.return_type = len(il.types)-1
    if mode == 'managed':
        il.addr_to_method[HELPER] = ('method',consume.index)
        il.addr_candidates[HELPER] = [('method',consume.index)]
    if mode == 'unknown':
        il.decode_slot = lambda va: None
    return '\n'.join(Decompiler(Lifter(il)).lift_method(method, meta.typedefs[0]))


def test_each_box_is_one_allocation_of_its_actual_runtime_type(tmp_path):
    funcs = []
    for mode in ('one', 'two', 'saved', 'uint'):
        body = box_method(tmp_path / mode, mode)
        assert body.count('(object)') == (2 if mode=='two' else 1), body
        result = 'object' if mode=='uint' else 'int'
        funcs.append(f'static {result} Test{mode}(int x) {{ {body} }}')
    execute(tmp_path, '''namespace Demo {
        class ScoreRules {
            public static int Observe(object a, object b){
                if(a is not int x||b is not int y||x!=y)throw new System.Exception("value");
                return ReferenceEquals(a,b)?x:~x;
            }
            ''' + '\n'.join(funcs) + '''
            static void Main(){
                foreach(int x in new[]{0,-1,123,17,int.MinValue,int.MaxValue}){
                    if(Testone(x)!=x || Testtwo(x)!=~x || Testsaved(x)!=x)throw new System.Exception("identity");
                    if(Testuint(x) is not uint v || v!=unchecked((uint)x))throw new System.Exception("type");
                }
            }
        }
    }''')


@pytest.mark.parametrize('mode', ['managed','unknown','offset','long','reference'])
def test_boxing_requires_the_actual_export_type_and_complete_stack_storage(tmp_path, mode):
    body = box_method(tmp_path, mode)
    assert '(object)' not in body, body


def box_scalar(root, store, result_name, result_type, input_type=None):
    a = Asm(ENTRY).sub_rsp(40).raw(store)
    a.items.append(('rip', (bytes.fromhex('488b0d'), SLOT, b'')))
    a.raw('488d542420').call(HELPER).raw('4883c428 c3')
    il, method = example(root, a, result_name, result_type, export='il2cpp_value_box')
    method.return_type = len(il.types)-1
    if input_type is None:
        input_type = il.types[demo.INT]
    il.meta.method_params(method)[0].type = len(il.types)
    il.types.append(input_type)
    if result_name == 'Demo.Mode' or input_type[0] == 1:
        td = il.meta.typedefs[1]
        td.name, td.bitfield, td.element = 'Mode', 3, demo.INT
        il.type_sizes = [None, 4, None]
        il.meta.fields[td.field_start].name = 'value__'
    return '\n'.join(Decompiler(Lifter(il)).lift_method(method,il.meta.typedefs[0]))


def test_narrow_and_enum_boxes_keep_exact_types_and_low_bytes(tmp_path):
    funcs,checks = [], []
    for j,(store,name,te,expected) in enumerate([
        ('884c2420','bool',2,'(byte)x!=0'),
        ('66894c2420','char',3,'(char)x'),
        ('884c2420','sbyte',4,'(sbyte)x'),
        ('884c2420','byte',5,'(byte)x'),
        ('66894c2420','short',6,'(short)x'),
        ('66894c2420','ushort',7,'(ushort)x'),
        ('894c2420','Demo.Mode',17,'(Mode)x'),
    ]):
        body = box_scalar(tmp_path/str(j), store, name, (int(te==17),te<<16))
        assert 'value_box' not in body and body.count('(object)')==1, body
        funcs.append(f'static object F{j}(int x){{ {body} }}')
        checks.append(f'if(!object.Equals(F{j}(x),{expected}))throw new Exception("{name}");')
    body = box_scalar(tmp_path/'int', '894c2420', 'int', (0,8<<16), (1,17<<16))
    assert 'value_box' not in body and body.count('(object)')==1, body
    execute(tmp_path, '''namespace Demo { enum Mode{A=1,B=2} class T {
        static object Number(Mode x){''' + body + '''}
        ''' + '\n'.join(funcs) + '''
        static void Main(){unchecked{
            foreach(int x in new[]{0,1,2,127,128,255,256,65535,-1,int.MinValue,int.MaxValue}){
                if(!object.Equals(Number((Mode)x),x))throw new Exception("enum to int");
                ''' + '\n'.join(checks) + '''
            }
        }}
    }}''')


@pytest.mark.parametrize('store', ['884c2420', '66894c2420', '894c2421'])
def test_a_partial_store_cannot_box_a_wider_value(tmp_path, store):
    body = box_scalar(tmp_path, store, 'int', (0,8<<16))
    assert 'il2cpp_value_box(' in body and '(object)' not in body, body


@pytest.mark.parametrize('tail', [False, True])
@pytest.mark.parametrize('name,arity', [('il2cpp_value_box',2), ('il2cpp_object_unbox',1),
                                         ('il2cpp_class_get_type',1), ('il2cpp_get_exception_argument_null',1)])
def test_unresolved_runtime_api_keeps_its_exact_argument_count(tmp_path, tail, name, arity):
    seq = Asm(ENTRY).raw('ba11000000 41b822000000 41b933000000')
    if tail:
        seq.jmp(HELPER)
    else:
        seq.call(HELPER).ret()
    il, method = example(tmp_path, seq, 'int', (0,8<<16), export=name)
    method.return_type = len(il.types)-1
    body = '\n'.join(Decompiler(Lifter(il)).lift_method(method, il.meta.typedefs[0]))
    assert name+'(x'+(', 17' if arity==2 else '')+')' in body, body


def readonly_box(root, change):
    from dataclasses import replace
    from il2cpp import FieldDef, ParamDef
    demo.write_demo(root)
    meta, template = _load_runtime(*find_game_files(root), False)
    code = Asm(ENTRY).sub_rsp(56).raw('48894c2420')
    code.raw('89542428' if change=='partial' else '4889542428')
    code.items.append(('rip', (bytes.fromhex('488b0d'), SLOT, b'')))
    code.raw('488d542420').call(HELPER).raw('4883c438 c3')
    stores = {'wrong argument':'488911 48895108', 'wrong offset':'488911 4c894109',
              'extra effect':'488911 4c894108 ff01', 'truncated':'488911',
              'other register':'488917 4c894108'}.get(change, '488911 4c894108')
    ctor_body = bytes.fromhex(stores+' c3')
    il = sample(code.assemble(), other=ctor_body, exports={HELPER:'il2cpp_value_box'})
    il.meta, il.types, il.field_offsets = meta, template.types, template.field_offsets
    td = meta.typedefs[2]
    td.name, td.flags, td.bitfield = 'Entry', 9, 9 if change=='cctor' else 1
    td.field_count, td.method_count = 2, 1
    il.type_sizes = [0, 0, 16]
    il.field_offsets[td.index] = [16, 24]
    il.types[2] = (2, 17<<16)
    i = len(il.types)
    il.types.extend([(0,(14<<16)|0x21),(0,(28<<16)|0x21)])
    meta.fields[td.field_start:] = [FieldDef('label',i,0x4000002),FieldDef('value',i+1,0x4000003)]
    method,ctor = meta.methods[1],meta.methods[td.method_start]
    method.addr,method.return_type = ENTRY,i+1
    p,q = meta.method_params(method)
    p.type,p.name,q.type,q.name = i,'label',i+1,'value'
    ctor.name,ctor.flags,ctor.return_type = '.ctor', 0x1881 if change=='private' else 0x1883,demo.VOID
    ctor.addr,ctor.param_count,ctor.parameter_start = OTHER,2,len(meta.params)
    ctor.image = method.image + (1 if change=='other assembly' else 0)
    meta.params.extend([ParamDef('a',0,i),ParamDef('b',1,i if change=='wrong type' else i+1)])
    il.addr_candidates[OTHER] = [('method',ctor.index)]
    if change == 'ambiguous':
        td.method_count = 2
        meta.methods[ctor.index+1] = replace(ctor, index=ctor.index+1)
        il.addr_candidates[OTHER].append(('method',ctor.index+1))
    il.decode_slot = lambda va: (dict(kind=1, type=il.types[2], text='typeof(Demo.Entry)') if va==SLOT else None)
    return '\n'.join(Decompiler(Lifter(il)).lift_method(method,meta.typedefs[0]))


@pytest.mark.parametrize('change', ['', 'wrong argument','wrong offset','extra effect','partial','wrong type',
                                    'private','other assembly','ambiguous','truncated','other register','cctor'])
def test_readonly_struct_uses_only_an_exact_accessible_field_copy_constructor(tmp_path, change):
    body = readonly_box(tmp_path, change)
    if change:
        assert 'new Demo.Entry(' not in body, body
        return
    assert 'new Demo.Entry(' in body and 'value_box' not in body, body
    execute(tmp_path, '''namespace Demo {
        struct Entry {
            internal readonly string label; internal readonly object value;
            internal Entry(string label,object value){this.label=label;this.value=value;}
        }
        class Program {
            static object Box(string label,object value){''' + body + '''}
            static void Main(){
                var a=new object();
                if(Box("v",a) is not Entry e || e.label!="v" || !ReferenceEquals(e.value,a))throw new Exception();
                if(Box(null,null) is not Entry empty || empty.label!=null || empty.value!=null)throw new Exception();
            }
        }
    }''')


def scalar_unbox(root, name, te, op, *, result=None, extra=''):
    a = Asm(ENTRY).raw('4889cb')
    a.items.append(('rip', (bytes.fromhex('488b15'), SLOT, b'')))
    a.raw('4885db').je('empty').raw('488b0b 488b4240 48394140 488bcb').jne('fail')
    a.call(HELPER).raw(op+' '+extra).ret().label('empty')
    a.raw('0f57c0' if te in (12,13) else '31c0').ret().label('fail').call(OTHER).raw('cc')
    il, method = example(root,a,name,(0,te<<16))
    method.return_type = len(il.types)
    il.types.append((0,(result or te)<<16))
    lift = Lifter(il)
    lift.rt_names[OTHER] = 'raise_InvalidCastException'
    return '\n'.join(Decompiler(lift).lift_method(method,il.meta.typedefs[0]))


def test_checked_unboxing_reads_exact_signed_unsigned_and_float_lanes(tmp_path):
    funcs,checks = [],[]
    for te,name,op,values in [
        (2,'bool','0fb600','true,false'),
        (3,'char','0fb700',r"'\u0000','\ufffe'"),
        (4,'sbyte','0fbe00','(sbyte)-128,(sbyte)127'),
        (5,'byte','0fb600','(byte)0,(byte)255'),
        (6,'short','0fbf00','(short)-30000,(short)32767'),
        (7,'ushort','0fb700','(ushort)13,(ushort)65535'),
        (12,'float','f30f1000','-0f,float.NaN,1.2f'),
        (13,'double','f20f1000','-0d,double.NaN,0.125d'),
    ]:
        body = scalar_unbox(tmp_path/name,name,te,op)
        assert 'getClass' not in body and 'unbox' not in body and 'unsafe' not in body, body
        funcs.append(f'static {name} F{te}(object x){{{body}}}')
        checks.append(f'''
            foreach({name} value in new[]{{{values}}})
                if(!F{te}(value).Equals(value))throw new Exception("{name}");
            if(!F{te}(null).Equals(default({name})))throw new Exception("null {name}");
            try{{F{te}("wrong");throw new Exception("cast {name}");}}catch(InvalidCastException){{}}
        ''')
    for i,(te,name,op,value,expected) in enumerate([
            (6,'short','0fb700','(short)-2','65534'),
            (5,'byte','0fbe00','(byte)255','-1'),
            (4,'sbyte','0fb610','(sbyte)-3','253'),
    ]):
        body = scalar_unbox(tmp_path/str(i),name,te,op,result=8,extra='89d0' if op=='0fb610' else '')
        assert 'unbox' not in body and 'unsafe' not in body, body
        funcs.append(f'static int G{i}(object x){{{body}}}')
        checks.append(f'if(G{i}({value})!={expected})throw new Exception("extension {i}");')
    execute(tmp_path,'class T {'+'\n'.join(funcs)+'static void Main(){'+'\n'.join(checks)+'}}')


@pytest.mark.parametrize('name,te,op,extra', [
    ('int',8,'0fb600',''), ('float',12,'f20f1000',''), ('double',13,'f30f1000',''),
    ('float',12,'f30f1000','8908'), ('float',12,'f30f1000','8b08'),
    ('short',6,'0fb710','895010'), ('short',6,'0fb710','4889c1 89d0'),
    ('string',14,'488b00',''), ('bool',2,'0fb700',''),
])
def test_unbox_load_rejects_unproved_width_type_or_escaping_pointer(tmp_path,name,te,op,extra):
    body = scalar_unbox(tmp_path,name,te,op,extra=extra)
    assert 'il2cpp_object_unbox(' in body, body


def unbox_source(root, change):
    a = Asm(ENTRY)
    if change=='field':
        a.raw('488b4910')
    if change in ('reversed','clobbered'):
        a.raw('488bc1')
    a.items.append(('rip',(bytes.fromhex('4c8b05'),SLOT,b'')))
    if change in ('reversed','clobbered'):
        a.raw('4885c0').je('empty').raw('498b4840 488b10 48394a40')
        a.raw('488bc8' if change=='reversed' else '488bca').jne('fail')
    else:
        a.raw('4885c9').je('empty').raw('488b11 498b4040 48394240').jne('fail')
    a.call(HELPER)
    a.raw({'restore':'488b5c2428', 'comparison':'', 'overwrite':'488b442428',
           'write':'8908'}.get(change,''))
    a.raw('833811 0f94c0 0fb6c0' if change=='comparison' else '8b00')
    a.ret().label('empty').raw('b8f7ffffff c3').label('fail')
    a.raw('498bd1' if change=='wrong class' else '498bd0')
    if change=='failure effect':
        a.raw('ff4110')
    a.call(OTHER).raw('cc')
    il,method=example(root,a,'int',(0,8<<16))
    if change=='field':
        method=il.meta.methods[6]
        method.addr=ENTRY
        il.meta.fields[0].name,il.meta.fields[0].type='data',len(il.types)-1
    lift=Lifter(il)
    lift.rt_names[OTHER]='raise_InvalidCastException'
    return '\n'.join(Decompiler(lift).lift_method(method,il.meta.typedefs[method.declaring]))


def test_ordinary_unboxing_tracks_the_checked_reference_and_argument_moves(tmp_path):
    methods=[]
    for name in ('receiver','reversed','field','restore','comparison'):
        body=unbox_source(tmp_path/name, name)
        assert 'il2cpp_object_unbox' not in body and 'unsafe' not in body and 'getClass' not in body, body
        if name=='field':
            assert body.count('this.data')==1, body
        methods.append(f'int {name}(object x){{{body}}}')
    execute(tmp_path,'''namespace Demo { class ScoreBoard {
        public object data;
        ''' + '\n'.join(methods) + '''
        static void Main(){
            var s=new ScoreBoard();
            foreach(object x in new object[]{null,17,0,int.MinValue,-5,"17",4.0f}){
                s.data=x;
                foreach(var read in new Func<object,int>[]{s.receiver,s.reversed,s.field,s.restore,s.comparison}){
                    if(x!=null && !(x is int)){
                        try{read(x);throw new Exception("type");}catch(InvalidCastException){}
                    }else if(read(x)!=(x==null?-9:read==s.comparison?((int)x==17?1:0):(int)x)){
                        throw new Exception(read.Method.Name);
                    }
                }
            }
        }
    }}''')


@pytest.mark.parametrize('change', ['clobbered','wrong class','failure effect','overwrite','write'])
def test_unbox_preserves_conflicting_arguments_writes_and_failure_effects(tmp_path, change):
    body=unbox_source(tmp_path, change)
    assert 'il2cpp_object_unbox(' in body, body


@pytest.mark.parametrize('api,alias', [('il2cpp_object_unbox','mono_object_unbox_internal'),
                                       ('il2cpp_class_get_type','mono_class_get_type')])
@pytest.mark.parametrize('reverse', [False,True])
def test_mono_and_il2cpp_exports_can_share_one_verified_abi(api, alias, reverse):
    il = sample(b'\xc3', exports={HELPER: alias if reverse else api})
    il.bin._add_export(HELPER,api if reverse else alias)
    assert Lifter(il)._api_arities.get(HELPER)==1
    il.bin._add_export(HELPER,'il2cpp_array_new_specific')
    assert HELPER not in Lifter(il)._api_arities


@pytest.mark.parametrize('mode', ['', 'before', 'after'])
def test_boxing_a_whole_private_struct_copy_reuses_the_source_value(tmp_path, mode):
    from il2cpp import FieldDef
    demo.write_demo(tmp_path)
    meta, template = _load_runtime(*find_game_files(tmp_path), False)
    # Call sret getter into [rsp+30h], copy 16 bytes via movups to [rsp+20h],
    # optionally overwrite the source before copy or destination before boxing.
    code = Asm(ENTRY).sub_rsp(64).raw('488d4c2430').call(OTHER)
    if mode == 'before':
        code.raw('48c744243000000000')
    code.raw('0f1000 0f11442420')
    if mode == 'after':
        code.raw('48c744242000000000')
    code.items.append(('rip', (bytes.fromhex('488b0d'), SLOT, b'')))
    code.raw('488d542420').call(HELPER).raw('4883c440 c3')
    il = sample(code.assemble(), other=bytes.fromhex('488bc1 c3'),
                exports={HELPER: 'il2cpp_value_box'})
    il.meta, il.types, il.field_offsets = meta, template.types, template.field_offsets
    td = meta.typedefs[2]
    td.name, td.flags, td.bitfield = 'Pair', 9, 1
    td.field_count, td.method_count = 2, 1
    il.type_sizes = [0, 0, 16]
    il.field_offsets[td.index] = [16, 24]
    il.types[2] = (2, 17 << 16)
    i = len(il.types)
    il.types.extend([(0, (28 << 16) | 0x21), (0, (28 << 16) | 0x21)])
    meta.fields[td.field_start:] = [FieldDef('_a', i, 0x4000002), FieldDef('_b', i + 1, 0x4000003)]
    method, getter = meta.methods[1], meta.methods[td.method_start]
    method.addr, method.return_type, method.param_count = ENTRY, i, 0
    getter.name, getter.flags, getter.return_type = 'Make', 0x16, 2
    getter.addr, getter.param_count = OTHER, 0
    il.addr_to_method[OTHER] = ('method', getter.index)
    il.addr_candidates[OTHER] = [('method', getter.index)]
    il.decode_slot = lambda va: (dict(kind=1, type=il.types[2], text='typeof(Demo.Pair)') if va == SLOT else None)
    body = '\n'.join(Decompiler(Lifter(il)).lift_method(method, meta.typedefs[0]))
    if mode:
        assert '(object)(pair' not in body, body
        return
    assert '._a' not in body and '._b' not in body and '(object)(' in body and 'value_box' not in body, body
    execute(tmp_path, '''namespace Demo {
        struct Pair {
            private readonly object _a, _b;
            public Pair(object a, object b) { _a = a; _b = b; }
            public static Pair Make() => new Pair("k", 42);
            public bool Same(object k, object v) => Equals(_a, k) && Equals(_b, v);
        }
        class Program {
            static object Box() {''' + body + '''}
            static void Main() {
                if (Box() is not Pair p || !p.Same("k", 42)) throw new Exception("box");
            }
        }
    }''')
