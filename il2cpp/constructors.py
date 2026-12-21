"""Promote proved Win64 constructor calls without moving their observable effects."""
import re
from typing import List

from il2cpp.prelude import HAVE_ICED, IncompleteLift
from il2cpp.cfg import _match_brace, _split_args
from il2cpp.metadata import parameter_modifier, source_params
from il2cpp.names import safe_ident
from il2cpp.text import mask_literals, rename_tokens

if HAVE_ICED:
    from il2cpp.prelude import Decoder, IReg, Mnemonic, OpKind


class _ConstructorMixin:
    _CTORCALL_RX = re.compile(r'^(this|base)\.\.ctor\s*\((.*?)\)\s*;(?:\s*return\s*;)?\s*$')

    _CTOR_ARG_DEF = re.compile(r'([\w.<>[\], ]+) ([A-Za-z_]\w*) = (.+);')

    @staticmethod
    def _trim_return(lines):
        while lines and lines[-1].strip() == 'return;':
            previous = next((s.strip() for s in reversed(lines[:-1]) if s.strip() and
                             not s.lstrip().startswith('//')), '')
            if previous.endswith(':') or previous.startswith(('if (', 'while (', 'for (', 'else')):
                break
            lines.pop()
        return lines

    _FIELD_SET = re.compile(r'this\.(\w+) = (.+);')
    _FIELD_VALUE = re.compile(
        r'(?:true|false|null|[+-]?(?:0x[\da-fA-F]+|\d+)(?:[uUlL]{1,2}|[fFdD])?|'
        r'(?:new [\w.]+|[A-Za-z_]\w*(?:\.\w+)+)\((?:[+-]?\d+|true|false)?\))')

    def _parameter_types(self, method):
        if method is None:
            return {}
        return {safe_ident(p.name): self.il.type_name(self.il.types[p.type])
                for p in source_params(self.meta, method) if 0 <= p.type < len(self.il.types)
                and self.il.types[p.type] and not parameter_modifier(self.il.types[p.type])
                and self.il._type_enum(self.il.types[p.type]) != 0x10}

    @staticmethod
    def _first_code(body):
        return next((i for i, line in enumerate(body) if line.strip() and not line.lstrip().startswith('//')),
                    len(body))

    def _parent_template(self, parent, ctor):
        """Compare the parent's unpromoted statements, including its exact
        ancestor call. The probe never counts as an emitted method.
        """
        cache = self.__dict__.setdefault('_parent_templates', {})
        if ctor.index not in cache:
            cache[ctor.index] = (None, ())
            if not self.il.eh_regions(ctor.addr):
                try:
                    body = self.decompiler.lift_method(ctor, parent)
                except IncompleteLift:
                    return cache[ctor.index]
                if self.lifter._current_method is ctor:
                    code = self._trim_return(body[self._first_code(body):])
                    if code and code[-1] == 'base..ctor(); return;':
                        code[-1] = 'base..ctor();'
                    if len(code) <= 16 and code.count('base..ctor();') == 1:
                        cache[ctor.index] = code, tuple(self.lifter._initializer_targets or ())
        return cache[ctor.index]

    def _inline_parent(self, m, td, body, target):
        """Recover a nontrivial parent inlined around the same ancestor call.
        Match every inherited write in order, including fields set before the
        call. A name match alone cannot identify the field or constructor.
        """
        chain = self.il.base_chain_tds(td.index)
        called = self.meta.methods[target]
        if (len(chain) < 3 or called.declaring not in chain[2:] or called.param_count or
                td.generic_container != -1 or td.flags & 0x18 == 16 or
                not any(s.startswith('base..ctor();') for s in body)):
            return body
        parent = self.meta.typedefs[chain[1]]
        if (parent.generic_container != -1 or parent.flags & 0x18 == 16 or
                not self.il._inst_field_ks(parent)):
            return body
        choices = [self.meta.methods[k] for k in self.meta.type_methods(parent)
                   if self.meta.methods[k].name == '.ctor']
        if len(choices) != 1:
            return body
        ctor = choices[0]
        if (not ctor.addr or ctor.is_static or ctor.generic_container != -1 or ctor.flags & 7 < 3 or
                ctor.flags & 7 == 3 and (m.image < 0 or ctor.image != m.image) or
                ('method', ctor.index) not in self.il.addr_candidates.get(ctor.addr, ()) or
                self.il._closed_type_key(self.il.types[ctor.return_type]) != (1, 0)):
            return body
        pattern, calls = self._parent_template(parent, ctor)
        if not pattern or calls != (target,):
            return body
        start = self._first_code(body)
        lines = body[start:]
        if lines and lines[-1] == 'base..ctor(); return;':
            lines[-1] = 'base..ctor();'
        if lines.count('base..ctor();') != 1:
            return body
        pos = lines.index('base..ctor();') - pattern.index('base..ctor();')
        if pos < 0 or pos + len(pattern) > len(lines):
            return body
        if parent.has_cctor:
            guard = self._CLASS_TRIGGER.fullmatch(lines[pos-1]) if pos else None
            if not guard or guard[1] != self.il.type_name((parent.index, 0x12 << 16)):
                return body
        if not m.param_count and not ctor.param_count and m.addr == ctor.addr and lines == pattern:
            return body[:start] + ['base..ctor();']
        fields = self.il.instance_field_chain(parent.index) or {}
        inherited = self.il.instance_field_chain(td.index) or {}
        formals = {safe_ident(p.name): self.il._closed_type_key(self.il.types[p.type])
                   for p in source_params(self.meta, ctor)}
        inputs = {safe_ident(p.name): self.il._closed_type_key(self.il.types[p.type])
                  for p in source_params(self.meta, m)}
        args = {}
        for wanted, actual in zip(pattern, lines[pos:]):
            if wanted in ('base..ctor();', 'System.Threading.Thread.MemoryBarrier();') or self._CLASS_TRIGGER.fullmatch(wanted):
                if actual != wanted:
                    return body
                continue
            a, b = self._FIELD_SET.fullmatch(wanted), self._FIELD_SET.fullmatch(actual)
            if not a or not b or a[1] != b[1]:
                return body
            hits = [(off, f) for off, f in fields.items() if f[0] == a[1]]
            if len(hits) != 1:
                return body
            off, field = hits[0]
            if (inherited.get(off) != field or (td.index, off) in getattr(self.il, '_hidden_fields', {}) or
                    sum(f[0] == field[0] for f in inherited.values()) != 1):
                return body
            if a[2] not in formals:
                if wanted != actual or not self._SIMPLE_ARG.fullmatch(a[2]):
                    return body
                continue
            key = formals[a[2]]
            if (not key or key[-1] or key != self.il._closed_type_key(self.il.types[field[1]]) or
                    not (inputs.get(b[2]) == key or key == (2, 0) and b[2] in ('true', 'false')) or
                    args.setdefault(a[2], b[2]) != b[2]):
                return body
        if len(args) != ctor.param_count:
            return body
        call = 'base..ctor(%s);' % ', '.join(args[name] for name in formals)
        return body[:start+pos] + [call] + body[start+pos+len(pattern):]

    def _sibling_initializers(self, ctors):
        """An inlined this(...) can leave a computed argument before an
        effectful base(). Require a unique overload with the entire same body.
        """
        if len(ctors) < 2 or not getattr(self, '_ctor_targets', None):
            return
        for _, m, body in ctors:
            start = self._first_code(body)
            lines = body[start:]
            targets = self._ctor_targets.get(m.index, ())
            if (len(targets) != 1 or len(lines) < 4 or not self._CLASS_TRIGGER.fullmatch(lines[1]) or
                    lines[2] != 'base..ctor();' or not (value := self._CTOR_ARG_DEF.fullmatch(lines[0])) or
                    not (store := self._FIELD_SET.fullmatch(lines[3])) or store[2] != value[2]):
                continue
            own = self._parameter_types(m)
            matches = []
            for _, other, code in ctors:
                if (other is m or not other.param_count or other.generic_container != -1 or
                        self._ctor_targets.get(other.index) != targets):
                    continue
                types = self._parameter_types(other)
                if len(types) != other.param_count:
                    continue
                first, *rest = types
                if types[first] != value[1] or any(types[p] != own.get(p) for p in rest):
                    continue
                suffix = code[self._first_code(code):]
                if len(suffix) == len(lines)-1 and all(
                        rename_tokens(s, mask_literals(s, False)[0], {first: value[2]}) == line
                        for s, line in zip(suffix, lines[1:])):
                    matches.append([value[2], *rest])
            if len(matches) == 1:
                body[start+1:] = ['this..ctor(%s);' % ', '.join(matches[0])]

    def _field_value(self, value, locals_):
        if not self._FIELD_VALUE.fullmatch(value):
            return False
        if '(' not in value or value.startswith('new '):
            return True
        # A dotted call can also be a call on a saved parameter. Only a
        # static method on an unambiguous type is in scope at the field.
        receiver, _, member = value.partition('(')[0].rpartition('.')
        if receiver.partition('.')[0] in locals_:
            return False
        index = self.decompiler._eq_typedef_map().get(receiver) if self.decompiler else None
        if index is None or self.il.type_name((index, 0x12 << 16)) != receiver:
            return False
        arity = int(not value.endswith('()'))
        rows = [self.meta.methods[i] for i in self.meta.type_methods(self.meta.typedefs[index])
                if self.meta.methods[i].name == member and self.meta.methods[i].param_count == arity]
        return len(rows) == 1 and rows[0].is_static and rows[0].generic_container == -1

    def _field_initializers(self, ctors, fields, out):
        """Move a common prefix of independent stores to field declarations.

        C# runs these once before evaluating base arguments, in declaration
        order. A constructor delegating to this(...) does not run them again.
        """
        direct = []
        for _, method, body in ctors:
            calls = [(i, m) for i, line in enumerate(body) if '..ctor' in line and
                     (m := self._CTORCALL_RX.fullmatch(line.strip()))]
            if not calls or len({call[1] for _, call in calls}) != 1:
                return
            pos, call = calls[0]
            if call[1] == 'this':
                continue
            locals_ = {safe_ident(p.name) for p in source_params(self.meta, method)}
            copies = self._parameter_types(method)
            code = [(i, s.strip()) for i, s in enumerate(body[:pos]) if s.strip() and not s.lstrip().startswith('//')]
            if [s for _, s in code[:2]] == ['unsafe', '{']:
                code = code[2:]
            plan = []
            j = 0
            while j < len(code):
                at, line = code[j]
                if decl := self._CTOR_DECL.fullmatch(line):
                    locals_.add(decl[1])
                    j += 1
                    continue
                assign = self._CTOR_ARG_DEF.fullmatch(line)
                if assign:
                    locals_.add(assign[2])
                if assign and copies.get(assign[3]) == assign[1]:
                    j += 1
                    continue
                k = j + int(bool(assign))
                store = self._FIELD_SET.fullmatch(code[k][1]) if k < len(code) else None
                if not store or store[1] not in fields:
                    break
                index, ty = fields[store[1]]
                value = store[2]
                if assign:
                    if (assign[1] not in (ty, 'var') or value != assign[2] or
                            re.search(r'(?<![\w.])' + re.escape(value) + r'\b',
                                      mask_literals('\n'.join(body[code[k][0]+1:]), False)[0])):
                        break
                    value = assign[3]
                if not self._field_value(value, locals_) or plan and index <= plan[-1][0]:
                    break
                plan.append((index, value, (at, code[k][0])))
                j = k + 1
            if not plan:
                return
            direct.append((body, plan))
        if not direct:
            return
        remove = [set() for _ in direct]
        for row in zip(*(plan for _, plan in direct)):
            index, value = row[0][:2]
            if any(item[:2] != (index, value) for item in row):
                break
            out[index] = out[index].replace(';', ' = ' + value + ';', 1)
            for indices, (_, _, pair) in zip(remove, row):
                indices.update(pair)
        for (body, _), indices in zip(direct, remove):
            for i in sorted(indices, reverse=True):
                del body[i]

    def _inert_base(self, td):
        """Only a verified, empty parameterless parent can precede arbitrary field initializers."""
        from il2cpp.shared_action import _plain_return
        from il2cpp.x64 import direct_entry
        chain = self.il.base_chain_tds(td.index)
        target = None
        for index in chain[1:]:
            parent = self.meta.typedefs[index]
            if parent.is_valuetype or parent.has_cctor or parent.generic_container != -1:
                return False
            ctors = [self.meta.methods[k] for k in self.meta.type_methods(parent)
                     if self.meta.methods[k].name == '.ctor' and not self.meta.methods[k].param_count]
            if len(ctors) != 1:
                return False
            m = ctors[0]
            if (m.is_static or m.generic_container != -1 or not m.addr or
                    ('method', m.index) not in self.il.addr_candidates.get(m.addr, ()) or
                    target is not None and target != m.addr):
                return False
            if _plain_return(self.il, m.addr):
                return True
            if self.il.bin.read(m.addr, 2) not in (b'\x33\xd2', b'\x31\xd2'):
                return False
            target = direct_entry(self.il.bin, m.addr + 2)
            if not target:
                return False
        return False

    _CTOR_DECL = re.compile(r'(?!return\b|throw\b|goto\b|yield\b|ref\b)[\w.<>\[\], ]+ ([A-Za-z_]\w*);')

    _CLASS_TRIGGER = re.compile(
        r'System\.Runtime\.CompilerServices\.RuntimeHelpers\.RunClassConstructor\(typeof\(([\w.]+)\)\.TypeHandle\);')
    _SIMPLE_ARG = re.compile(r'(?:true|false|null|[+-]?(?:0x[\da-fA-F]+|\d+)[uUlL]*|"(?:\\.|[^"\\])*")')

    def _starts_with_trigger(self, method, index):
        """Prove a forwarding base constructor runs this initializer before user code."""
        from il2cpp.initguard import is_class_initializer, runtime_guards
        if not method.addr or not self.lifter or self.il.eh_regions(method.addr):
            return False
        lo, hi = self.il.function_extent(method.addr)
        if lo != method.addr or not 0 < hi - lo <= 512:
            return False
        seq = list(Decoder(64, self.il.bin.read(lo, hi-lo) or b'', ip=lo))
        skip = runtime_guards(self.lifter, seq)
        previous = None
        for i in seq:
            if i.ip in skip:
                continue
            if i.has_segment_prefix or i.has_lock_prefix or i.memory_index:
                return False
            if i.is_call_near:
                target = i.near_branch_target
                if (not previous or previous.mnemonic != Mnemonic.MOV or previous.op0_register != IReg.RCX or
                        previous.memory_base != IReg.RIP or not is_class_initializer(self.lifter, target)):
                    return False
                usage = self.il.decode_slot(previous.ip_rel_memory_address) or {}
                return (usage.get('kind') == 1 and usage.get('td') == index and
                        self.il._closed_type_key(usage.get('type')) == (18, index, 0))
            if not (i.mnemonic == Mnemonic.PUSH and i.op0_kind == OpKind.REGISTER or
                    i.mnemonic == Mnemonic.SUB and i.op0_register == IReg.RSP or
                    i.mnemonic == Mnemonic.MOV and (
                        i.op0_kind == i.op1_kind == OpKind.REGISTER or
                        i.op0_kind == OpKind.MEMORY and i.memory_base == IReg.RSP or
                        i.op0_register == IReg.RCX and i.memory_base == IReg.RIP)):
                return False
            previous = i
        return False

    def _static_entry_trigger(self, owner, method, name, line):
        """A call to this type's static method itself triggers its .cctor.
        Only an inert argument may move across the explicit check.
        """
        result = self._CTOR_ARG_DEF.fullmatch(line.strip())
        if not result or not method:
            return False
        call = re.fullmatch(re.escape(name) + r'\.(\w+)\(([\w.]+)\)', result[3])
        if not call:
            return False
        hits = [self.meta.methods[k] for k in self.meta.type_methods(owner)
                if self.meta.methods[k].name == call[1] and self.meta.methods[k].param_count == 1]
        if len(hits) != 1:
            return False
        m = hits[0]
        if (not m.is_static or not m.addr or m.declaring != owner.index or m.generic_container != -1 or
                self.il.type_name(self.il.types[m.return_type]) != result[1]):
            return False
        arg = call[2]
        ty = self.il.types[self.meta.method_params(m)[0].type]
        key = self.il._closed_type_key(ty)
        if not key or key[-1]:
            return False
        if '.' not in arg:
            return any(safe_ident(p.name) == arg and self.il._closed_type_key(self.il.types[p.type]) == key
                       for p in source_params(self.meta, method))
        enum, _, member = arg.rpartition('.')
        return (key[0] == 17 and enum == self.il.type_name(ty) and
                self.meta.typedefs[ty[0]].is_enum and member in (self.il.enum_members(ty[0]) or {}).values())

    def _initializer_input(self, method, args, name):
        """The actual constructor target, not a best match by printed arity."""
        targets = self._ctor_targets.get(method.index, ()) if method else ()
        if len(targets) != 1 or args.count(name) != 1:
            return None
        callee = self.meta.methods[targets[0]]
        params = self.meta.method_params(callee)
        if (callee.name != '.ctor' or callee.is_static or len(args) != len(params) or
                callee.declaring not in self.il.base_chain_tds(method.declaring)):
            return None
        return self.il.types[params[args.index(name)].type]

    def _default_getter(self, owner, method, args, line):
        """An explicit .cctor followed by a folded zero leaf can be expressed
        by the unique static property with that owner, code and consumed type.
        """
        d = self._CTOR_ARG_DEF.fullmatch(line.strip())
        if not d or not owner.is_valuetype or owner.is_enum or self.il.type_sizes[owner.index] not in (1, 2, 4, 8):
            return None
        ty = self._initializer_input(method, args, d[2])
        key = self.il._closed_type_key
        if key(ty) != (17, owner.index, 0) or d[1] != self.il.type_name(ty):
            return None
        leaf = re.fullmatch(r'\(' + re.escape(d[1]) + r'\)sub_([0-9a-f]+)/\*shared body, (\d+) candidates\*/\(0\)', d[3])
        if not leaf:
            return None
        addr = int(leaf[1], 16)
        rows = self.il.addr_candidates.get(addr, ())
        if (len(rows) < 2 or len(rows) != int(leaf[2]) or not self.il.bin.is_exec_va(addr) or
                self.il.bin.read(addr, 3) not in (b'\x33\xc0\xc3', b'\x31\xc0\xc3') or self.il.eh_regions(addr)):
            return None
        getters = []
        for kind, mi in rows:
            if kind != 'method' or not 0 <= mi < len(self.meta.methods):
                return None
            m = self.meta.methods[mi]
            if not 0 <= m.return_type < len(self.il.types):
                return None
            if key(self.il.types[m.return_type]) == key(ty):
                getters.append(m)
        if len(getters) != 1:
            return None
        m = getters[0]
        prop = self.lifter._accessor_prop(m.index)
        if (m.addr != addr or m.declaring != owner.index or not m.is_static or m.param_count or
                m.generic_container != -1 or m.flags & 7 != 6 or not prop or prop[0] != 'get' or prop[2]):
            return None
        return f'{d[1]} {d[2]} = {d[1]}.{prop[1]};'

    def _fenced_getter(self, method, args, before):
        """Restore an inlined getter only if its complete body samples the
        same two fields, with the same barrier and default on the null path.
        """
        barrier = 'System.Threading.Thread.MemoryBarrier();'
        i = next((j for j, line in enumerate(before) if line.strip() == barrier), -1)
        if not method or not 0 < i < len(before)-1:
            return before
        read = self._CTOR_ARG_DEF.fullmatch(before[i-1].strip())
        if not read or not re.fullmatch(r'\w+\.\w+', read[3]):
            return before
        source, field = read[3].split('.')
        pick = re.fullmatch(r'(\w+) = (\w+) != null \? \2\.(\w+) : default;', before[i+1].strip())
        if not pick or pick[2] != read[2]:
            return before
        ty = self._initializer_input(method, args, pick[1])
        if not ty or ty[1] & (1 << 29):
            return before
        value = next((self.il.types[p.type] for p in source_params(self.meta, method)
                      if safe_ident(p.name) == source), None)
        if not value or value[1] & (1 << 29) or self.il._type_enum(value) != 18:
            return before
        owner = self.meta.typedefs[value[0]]
        if owner.generic_container != -1 or owner.is_valuetype:
            return before
        key = self.il._closed_type_key
        hits = []
        for mi in self.meta.type_methods(owner):
            g = self.meta.methods[mi]
            if (not g.addr or g.is_static or g.param_count or g.generic_container != -1 or
                    g.flags & 0x40 or not g.name.startswith('get_') or
                    not (g.flags & 7 == 6 or g.flags & 7 in (3, 5) and method.image == g.image) or
                    not key(ty) or key(self.il.types[g.return_type]) != key(ty) or self.il.eh_regions(g.addr)):
                continue
            prop = self.lifter._accessor_prop(mi)
            if not prop or prop[0] != 'get' or prop[2]:
                continue
            try:
                body = self.decompiler.lift_method(g, owner)
            except IncompleteLift:
                continue
            code = [s.strip() for s in body[self._first_code(body):]]
            local = self._CTOR_ARG_DEF.fullmatch(code[0]) if len(code) == 7 else None
            if (local and local[1] == read[1] and local[3] == 'this.' + field and
                    code[1:] == [barrier, f'if ({local[2]} != null)', '{',
                                 f'return {local[2]}.{pick[3]};', '}', 'return default;']):
                hits.append(prop[1])
        if len(hits) == 1:
            return before[:i-1] + [f'{pick[1]} = {source}.{hits[0]};'] + before[i+2:]
        return before

    def _implicit_trigger(self, td, method, kind, before, args):
        """C# runs an explicit static constructor on entry to the instance
        constructor. Its arguments are evaluated first, so only move a trigger
        past inert copies of parameters. Keep all ambiguous cases explicit.
        """
        if td is None or not any('RunClassConstructor(' in s for s in before):
            return before
        chain = self.il.base_chain_tds(td.index)
        triggers = [(i, m[1]) for i, s in enumerate(before) if (m := self._CLASS_TRIGGER.fullmatch(s.strip()))]
        if len(triggers) != 1:
            return before
        pos, name = triggers[0]
        owner = self.decompiler._eq_typedef_map().get(name) if self.decompiler else None
        if owner is None or self.il.type_name((owner, 0x12 << 16)) != name:
            return before
        t = self.meta.typedefs[owner]
        if (not t.has_cctor or t.generic_container != -1 or
                not any(m.name == '.cctor' and m.is_static and not m.param_count and m.addr
                        for m in (self.meta.methods[k] for k in self.meta.type_methods(t)))):
            return before
        if pos + 1 < len(before) and t.is_valuetype:
            member = self._default_getter(t, method, args, before[pos+1])
            if member:
                return before[:pos] + [member] + before[pos+2:]
        if owner not in chain:
            return before
        if pos + 1 < len(before) and self._static_entry_trigger(t, method, name, before[pos+1]):
            return before[:pos] + before[pos+1:]
        if owner != td.index:
            if kind != 'base' or len(chain) < 2:
                return before
            if owner != chain[1]:
                parent = self.meta.typedefs[chain[1]]
                if parent.has_cctor or parent.generic_container != -1 or self.il._inst_field_ks(parent):
                    return before
                ctors = [m for m in (self.meta.methods[k] for k in self.meta.type_methods(parent))
                         if m.name == '.ctor' and m.param_count == len(args)]
                if not ctors or not all(self._starts_with_trigger(m, owner) for m in ctors):
                    return before
            types = self._parameter_types(method)
            names = set(types)
            for i, line in enumerate(before):
                s = line.strip()
                if i == pos or not s or s.startswith('//'):
                    continue
                decl = self._CTOR_ARG_DEF.fullmatch(s)
                if i > pos and (not decl or types.get(decl[3]) != decl[1]):
                    return before
                if decl:
                    names.add(decl[2])
            if any(arg not in names and not self._SIMPLE_ARG.fullmatch(arg) for arg in args):
                return before
        return before[:pos] + before[pos+1:]

    @staticmethod
    def _converted(definition):
        ty, _, value = definition.groups()
        return value if ty == 'var' else '(%s)(%s)' % (ty, value)

    @classmethod
    def _initializer_choice(cls, before):
        """Fold a complete branch tree assigning one local. Each arm retains
        its own bindings so untaken operations never run in the initializer.
        """
        lines = [s.strip() for s in before]
        start = next((i for i, s in enumerate(lines) if s.startswith('if (')), -1)
        if start < 1 or len(lines) - start > 96:
            return before
        decl = cls._CTOR_DECL.fullmatch(lines[start-1])
        if not decl:
            return before
        ty, name = decl[0].rsplit(' ', 1)[0], decl[1]
        assigned = name + ' = '
        locals_ = set()

        def value(i, depth):
            if i >= len(lines) or depth > 16:
                return None, i
            line = lines[i]
            if line.startswith(assigned) and line.endswith(';'):
                rhs = line[len(assigned):-1]
                return ('(%s)(%s)' % (ty, rhs) if rhs else None), i+1
            if binding := cls._CTOR_ARG_DEF.fullmatch(line):
                if binding[2] == name or binding[2] in locals_:
                    return None, i
                locals_.add(binding[2])
                tail, end = value(i+1, depth+1)
                if not tail:
                    return None, i
                expr = cls._converted(binding)
                if lines[i+1] == assigned + binding[2] + ';':
                    return '(%s)(%s)' % (ty, expr), end
                return '((%s) is var %s ? %s : default)' % (expr, binding[2], tail), end
            guard = re.fullmatch(r'(?:else )?if \((.+)\)', line)
            if not guard or lines[i+1:i+2] != ['{']:
                return None, i
            yes, end = value(i+2, depth+1)
            if not yes or lines[end:end+1] != ['}']:
                return None, i
            if lines[end+1:end+3] == ['else', '{']:
                no, end = value(end+3, depth+1)
                if lines[end:end+1] != ['}']:
                    return None, i
                end += 1
            elif end+1 < len(lines) and lines[end+1].startswith('else if ('):
                no, end = value(end+1, depth+1)
            else:
                return None, i
            return ('((%s) ? %s : %s)' % (guard[1], yes, no) if no else None), end

        result, end = value(start, 0)
        if not result:
            return before
        code = mask_literals(result, False)[0]
        if (re.search(r'[;{}]|\b(?:ref|out|this|base|goto|return)\b', code) or
                re.search(r'(?<![\w.])' + re.escape(name) + r'\b', code)):
            return before
        return before[:start-1] + [ty + ' ' + assigned + result + ';'] + before[end:]

    _MUTATION = re.compile(r'\b(?:ref|out|in)\b|\+\+|--|(?<![=!<>])=(?!=)|(?<!&)&(?!&)')

    def _initializer_args(self, call, before, after, td=None, method=None):
        """Preserve conversions and evaluation order before a constructor call."""
        text = '(' + call[2].strip() + ')'
        args, end = ([], 2) if text == '()' else _split_args(text, 0)
        if end != len(text) or args is None or any(not arg for arg in args):
            raise IncompleteLift('malformed constructor initializer')
        if call[0].endswith('return;') and any(
                line.strip() not in ('', '}') and not line.lstrip().startswith('//') for line in after):
            raise IncompleteLift('unproved continuation after constructor initializer')
        argument_code = mask_literals(call[2], False)[0]
        if re.search(r'\b(?:this|base)\b', argument_code):
            raise IncompleteLift('instance access in constructor initializer')
        if any('if (' in s for s in before):
            start = self._first_code(before)
            prefix = [s.strip() for s in before[start:]]
            if (method and len(prefix) == 5 and len(args) == 1 and prefix[1] == '{' and prefix[4] == '}' and
                    (guard := re.fullmatch(r'if \((\w+) == null\)', prefix[0])) and
                    (ex := self._CTOR_ARG_DEF.fullmatch(prefix[2])) and prefix[3] == 'throw ' + ex[2] + ';' and
                    ex[1] == 'System.ArgumentNullException' and
                    re.fullmatch(r'new System\.ArgumentNullException\("(?:\\.|[^"\\])*"\)', ex[3]) and
                    self._parameter_types(method).get(guard[1], '').endswith('[]')):
                # The explicit null guard owns the exception, including its
                # parameter name. It precedes the span's implicit length check.
                fault = 'throw new System.NullReferenceException()'
                if args[0].startswith('new ') and args[0].endswith('(' + guard[1] + ' ?? ' + fault + ')'):
                    args[0] = args[0][:-len(fault)-1] + 'throw ' + ex[3] + ')'
                    return args, before[:start]
            if any('MemoryBarrier()' in s for s in before):
                before = self._fenced_getter(method, args, before)
            before = self._initializer_choice(before)
        before = self._implicit_trigger(td, method, call[1], before, args)
        code = [s.strip() for s in before if s.strip() and not s.lstrip().startswith('//')]
        if code[:2] == ['unsafe', '{']:
            code = code[2:]
        if not code:
            return args, before
        if (not args and call[1] == 'base' and td is not None and code[-1].endswith((';', '}')) and
                code.count('{') == code.count('}') and self._inert_base(td)):
            return args, before
        declarations = {m[1] for line in code if (m := self._CTOR_DECL.fullmatch(line))}
        defs = [self._CTOR_ARG_DEF.fullmatch(s) for s in code if not self._CTOR_DECL.fullmatch(s)]
        if not all(defs):
            raise IncompleteLift('unproved effects before constructor initializer')
        if defs and method is not None and td is not None:
            copies = self._parameter_types(method)
            if not td.is_valuetype:
                copies['this'] = self.il.type_name((td.index, 0x12 << 16))
            # A by-value input (or the receiver itself) does not change
            # across a parameterless base call. A field read can change.
            if all(copies.get(d[3]) == d[1] for d in defs):
                if not args:
                    return args, before
                uses = set(re.findall(r'(?<![\w.])\w+', mask_literals('\n'.join(args + after), False)[0]))
                if not uses.intersection(d[2] for d in defs):
                    return args, [s for s in before if not self._CTOR_ARG_DEF.fullmatch(s.strip())]
        if defs and not args:
            raise IncompleteLift('unproved effects before constructor initializer')
        names = [m[2] for m in defs]
        rhs = [m[3] for m in defs]
        inputs = mask_literals('\n'.join(rhs + args), False)[0]
        if (len(set(names)) != len(names) or re.search(r'\b(?:this|base)\b', inputs) or
                declarations.intersection(re.findall(r'(?<![\w.])\w+', inputs))):
            raise IncompleteLift('unproved constructor initializer input')
        if not defs:
            return args, before
        uses = argument_code + '\n' + mask_literals('\n'.join(after), False)[0]
        if (args[0].startswith(('ref ', 'out ', 'in ')) or
                not set(names).intersection(re.findall(r'(?<![\w.])\w+', uses))):
            raise IncompleteLift('unproved constructor initializer binding')
        kept = [s for s in before if not self._CTOR_ARG_DEF.fullmatch(s.strip())]
        converted = [self._converted(m) for m in defs]
        # Inline a single use when earlier arguments are just caller values
        # or literals. Anything effectful must retain the original order.
        direct = dict(zip(names, converted))
        order = [arg for arg in args if arg in direct]
        if order == names:
            others = [arg for arg in args if arg not in direct]
            uses = re.findall(r'(?<![\w.])\w+', mask_literals('\n'.join(converted + others + after), False)[0])
            prior = args[:args.index(names[-1])]
            definitions = mask_literals('\n'.join(rhs), False)[0]
            params = set() if self._MUTATION.search(definitions) else set(self._parameter_types(method))
            params.difference_update(re.findall(r'(?<![\w.])\w+', definitions))
            if (not direct.keys() & set(uses) and
                    all(a in direct or a in params or self._SIMPLE_ARG.fullmatch(a) for a in prior)):
                return [direct.get(a, a) for a in args], kept
        # An `is var` pattern always succeeds, including on null. Its local
        # is in scope for later arguments and the body (C# 7.3 and newer).
        bindings = ['(%s) is var %s' % (expr, name) for expr, name in zip(converted, names)]
        args[0] = '(%s ? %s : default)' % (' && '.join(bindings), args[0])
        return args, kept

    def _ctor_body(self, lines: List[str], td=None, method=None):
        """Promote one initializer. A duplicated null arm can select its first argument."""
        calls = [(i, match) for i, s in enumerate(lines) if '..ctor' in s and
                 (match := self._CTORCALL_RX.fullmatch(s.strip()))]
        if not calls:
            return None, self._trim_return(lines[:])
        pos, call = calls[-1]
        tail = lines[pos + 1:]
        if len(calls) == 1:
            args, before = self._initializer_args(call, lines[:pos], tail, td, method)
        else:
            first_pos, first = calls[0]
            lead = lines[:max(first_pos-2, 0)]
            if any(s.strip() and not s.lstrip().startswith('//') for s in lead):
                raise IncompleteLift('unproved effects before constructor initializer')
            pos -= len(lead)
            lines = lines[len(lead):]
            guard = re.fullmatch(r'if \(([A-Za-z_]\w*) == null\)', lines[0].strip())
            end = _match_brace(lines, 1) if guard and lines[1].strip() == '{' else -1
            if method:
                targets = self._ctor_targets.get(method.index, ())
                if (not guard or guard[1] not in self._parameter_types(method) or
                        len(targets) != 2 or targets[0] != targets[1]):
                    raise IncompleteLift('unproved constructor initializer branch or overload')
            if (guard and td is not None and len(calls) == 2 and first[1] == call[1] == 'base' and
                    len(lines) >= 8 and end == 3 and pos == len(lines)-2 and lines[4].strip() == 'else' and
                    lines[5].strip() == '{' and lines[-1].strip() == '}' and
                    all(lines[k].strip().endswith('return;') for k in (2, pos))):
                left, _ = self._initializer_args(first, [], [])
                right, kept = self._initializer_args(call, lines[6:pos], [])
                owner = self.il.td_of_ty(self.il.types[td.parent]) if 0 <= td.parent < len(self.il.types) else None
                ctors = ([m for m in (self.meta.methods[k] for k in self.meta.type_methods(self.meta.typedefs[owner]))
                          if m.name == '.ctor' and m.param_count == len(left)] if owner is not None else [])
                if (not kept and len(left) == len(right) and len(ctors) == 1 and
                        (method is None or targets[0] == ctors[0].index) and
                        not any(' is var ' in a or self._MUTATION.search(mask_literals(a, False)[0])
                                for a in left+right)):
                    params = [self.il.types[p.type] for p in self.meta.method_params(ctors[0])]
                    if len(params) == len(left) and all(p and not parameter_modifier(p) for p in params):
                        args = [b if a == b or (a == 'null' and b == guard[1] and self.lifter._is_ref_elem(p))
                                else f'({guard[1]} is null ? {a} : {b})' for a, b, p in zip(left, right, params)]
                        return 'base(%s)' % ', '.join(args), lead
            if (len(calls) != 2 or first[1] != call[1] or first_pos < 2 or not 3 < end < pos or
                    not lines[end-1].strip().startswith(('return;', 'throw '))):
                raise IncompleteLift('ambiguous constructor initializer paths')
            left, _ = self._initializer_args(first, [], [])
            args, prefix = self._initializer_args(call, lines[end+1:pos], tail)
            if (prefix or not left or not args or left[1:] != args[1:] or
                    any(' is var ' in a or self._MUTATION.search(mask_literals(a, False)[0])
                        for a in left + args)):
                raise IncompleteLift('incompatible constructor initializer arguments')
            if method:
                target = self.meta.methods[targets[0]]
                params = self.meta.method_params(target)
                if (len(params) != len(args) or target.generic_container != -1 or
                        any(parameter_modifier(self.il.types[p.type]) for p in params)):
                    raise IncompleteLift('unproved constructor initializer signature')
                formal = self.il.types[params[0].type]
                if not self.il._closed_type_key(formal):
                    raise IncompleteLift('open constructor initializer signature')
                tn = self.il.type_name(formal)
                left[0], args[0] = f'({tn})({left[0]})', f'({tn})({args[0]})'
            args[0] = '(%s is null ? %s : %s)' % (guard[1], left[0], args[0])
            before = [*lead, lines[0].replace(' == null', ' is null'), lines[1], *lines[3:end+1]]
        return '%s(%s)' % (call[1], ', '.join(args)), self._trim_return(before + tail)
