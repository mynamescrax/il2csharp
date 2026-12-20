from il2cpp.prelude import *  # noqa: F401,F403
from il2cpp.binary import body_backend_error
from il2cpp.common import csharp_type_name
from il2cpp.constructors import _ConstructorMixin
from il2cpp.csharp import FA_INITONLY, FA_LITERAL, FA_STATIC, FIELD_VIS, METH_VIS, TYPE_VIS, UsingTracker, field_attrs, nameof_sugar, strip_namespaces, collision_heads, real_sub_names, source_field_name
from il2cpp.lifter import Lifter
from il2cpp.metadata import ImageDef, MethodDef, TypeDef, parameter_modifier, source_params
from il2cpp.names import reserve_name, safe_ident, sanitize, sanitize_qualifier, source_path
from il2cpp.runtime.core import Il2Cpp
from il2cpp.runtime.types import nested_chain
from il2cpp.runtime.meta import scalar_literal
from il2cpp.codegen_ident import render_codegen_idents
from il2cpp.text import MANGLED_IDENT_RX, mask_literals, reindent, rename_tokens, sub_code
from il2cpp import rawaddr
from il2cpp.pinvoke import dllimport_attribute, stub_arguments
from il2cpp.shared_field import generic_member_body

def _comment_text(value):
    """Keep metadata and diagnostic text inside a single C# comment."""
    return ' '.join(str(value).splitlines()).replace('*/', '* /')


class Emitter(_ConstructorMixin):
    def __init__(self, il2: Il2Cpp, out_dir: str, asm_comments=False,
                 with_bodies=True, max_methods=None, verbose=False, type_filter=None,
                 publicize=False, raw_addr=False, collect_bodies=False):
        self.il = il2
        self.publicize = publicize
        self.raw_addr = raw_addr
        self.meta = il2.meta
        self.out_dir = out_dir
        self.asm_comments = asm_comments
        self.with_bodies = with_bodies
        self.max_methods = max_methods
        self.verbose = verbose
        self.type_filter = type_filter.casefold() if type_filter else None
        self.decompiler_error = body_backend_error(il2.bin) if with_bodies else None
        self.lifter = Lifter(il2, asm_comments=asm_comments) if with_bodies and not self.decompiler_error else None
        self.decompiler = None
        if self.lifter:
            try:
                from il2cpp.dec import Decompiler
                self.decompiler = Decompiler(self.lifter)
            except Exception as ex:
                self.decompiler_error = str(ex)
                self.decompiler = None
        self.lifted = 0
        self.failed = 0
        self.fallbacks = 0
        self.emit_failed = 0
        self.bodies = {} if collect_bodies else None
        self.body_conflicts = set()
        self._ctor_targets = {}

    # -- type header ------------------------------------------------------
    def _type_gparam_rows(self, td: TypeDef):
        """Generic parameter rows owned by `td` itself (excluding mirrored outer ones)."""
        if td.generic_container == -1 or td.is_enum:
            return []
        gc = self.meta.generic_containers[td.generic_container]
        rows = [self.meta.generic_parameters[gc[3] + k]
                for k in range(gc[1]) if gc[3] + k < len(self.meta.generic_parameters)]
        try:
            if self.il._nested_owner(td.index) is not None:
                own = self.il._nested_own_params(td)
                if own is not None:
                    return rows[len(rows) - len(own):] if own else []
        except Exception:
            pass
        return rows

    def _method_gparam_rows(self, m: MethodDef):
        if m.generic_container == -1:
            return []
        gc = self.meta.generic_containers[m.generic_container]
        return [self.meta.generic_parameters[gc[3] + k]
                for k in range(gc[1]) if gc[3] + k < len(self.meta.generic_parameters)]

    @staticmethod
    def _format_gparams(rows, *, variance=False) -> str:
        if not rows:
            return ''
        parts = []
        for gp in rows:
            name = safe_ident(gp[1])
            prefix = ''
            if variance and len(gp) > 5:
                v = gp[5] & 3
                if v == 1:
                    prefix = 'out '
                elif v == 2:
                    prefix = 'in '
            parts.append(prefix + name)
        return '<%s>' % ', '.join(parts)

    def _where_clauses(self, rows) -> str:
        """Render C# `where T : ...` clauses from metadata flags and constraints."""
        if not rows:
            return ''
        cs_table = getattr(self.meta, 'generic_parameter_constraints', ())
        clauses = []
        for gp in rows:
            if len(gp) < 6:
                continue
            _, raw_name, cstart, ccount, _, flags = gp
            name = safe_ident(raw_name)
            is_struct = bool(flags & 0x08)
            is_class = bool(flags & 0x04) and not is_struct
            has_new = bool(flags & 0x10) and not is_struct
            base_cs, other_cs = [], []
            if ccount > 0 and 0 <= cstart <= len(cs_table) - ccount:
                for ti in cs_table[cstart:cstart + ccount]:
                    ct = self.il.types[ti] if 0 <= ti < len(self.il.types) else None
                    if ct is None:
                        continue
                    te = self.il._type_enum(ct)
                    if te == 0x1c:  # System.Object
                        continue
                    tn = self.il.type_name(ct)
                    if is_struct and tn == 'System.ValueType':
                        continue
                    ctd = self.il.td_of_ty(ct) if te in (0x12, 0x15) else None
                    if (ctd is not None and 0 <= ctd < len(self.meta.typedefs) and
                            not (self.meta.typedefs[ctd].flags & 0x20)):
                        base_cs.append(tn)
                    else:
                        other_cs.append(tn)
            items = []
            if is_struct:
                items.append('struct')
            elif base_cs:
                items.extend(base_cs)
            elif is_class:
                items.append('class')
            items.extend(other_cs)
            if has_new:
                items.append('new()')
            if items:
                clauses.append('where %s : %s' % (name, ', '.join(items)))
        return ' ' + ' '.join(clauses) if clauses else ''

    _arity_qualifier_cache = None

    def _arity_qualifier(self, dotted, td=None):
        """Append the metadata arity suffix to an explicit-interface qualifier
        (`NS.IFoo<T>` -> `NS.IFoo_1<T>`) so it spells the same identifier the
        interface declaration does. Qualifiers come from metadata name strings
        that never record arity, so arity is proved by matching (namespace,
        dotted path, top-level argument count) against exactly one typedef
        row; anything else declines unchanged."""
        if '<' not in dotted or '>' not in dotted:
            return dotted
        try:
            exact = self._iface_qualifier(dotted, td)
            if exact is not None:
                return exact
            cache = self._arity_qualifier_cache
            if cache is None:
                cache = {}
                for td in self.meta.typedefs:
                    try:
                        nm = td.name or ''
                    except Exception:
                        continue
                    if '`' not in nm:
                        continue
                    m = re.match(r'^(.*)`(\d+)$', nm)
                    if not m:
                        continue
                    short, arity = m.group(1), int(m.group(2))
                    parts = [short]
                    ns = getattr(td, 'namespace', '')
                    for ti in nested_chain(self.il, td.index)[1:]:
                        outer = self.meta.typedefs[ti]
                        parts.append(outer.name.split('`')[0])
                        ns = outer.namespace or ns
                    path = '.'.join(reversed(parts))
                    cache.setdefault((ns, path), []).append(arity)
                self._arity_qualifier_cache = cache
            head, rest = dotted.split('<', 1)
            args = '<' + rest
            depth = commas = 0
            has_arg = False
            for ch in args[1:]:
                if ch == '<':
                    depth += 1
                elif ch == '>':
                    if depth == 0:
                        break
                    depth -= 1
                elif ch == ',' and depth == 0:
                    commas += 1
                elif ch not in ', ':
                    has_arg = True
            if not has_arg:
                return dotted
            argc = commas + 1
            # a nested qualifier (`N.Outer.Inner<X>`) may split namespace
            # from path at any dot; accept only a globally unique proof.
            segs = head.split('.')
            proofs = []
            for k in range(len(segs)):
                ns = '.'.join(segs[:k])
                path = '.'.join(segs[k:])
                cands = [a for a in cache.get((ns, path), []) if a == argc]
                if len(cands) == 1:
                    proofs.append('%s%s_%d%s' % (ns + '.' if ns else '', path, argc, args))
            if len(proofs) != 1:
                return dotted
            return proofs[0]
        except Exception:
            return dotted

    def _iface_qualifier(self, dotted, td=None):
        """Render an explicit-interface qualifier from the declaring type's
        own interface list (binary truth) instead of the arity-less metadata
        name string. Matches (namespace, short name, top-level argument
        count) against each implemented interface tuple and, on exactly one
        match, returns that tuple's rendered spelling — identical to the
        base-list spelling, nested arguments included. Returns None to let
        the typedef-name proof below decide, or to decline unchanged."""
        if td is None:
            return None
        try:
            head, rest = dotted.split('<', 1)
            args = '<' + rest
            if '.' in head:
                qns, _, qpath = head.rpartition('.')
            else:
                qns, qpath = '', head
            depth = commas = 0
            has_arg = False
            for ch in args[1:]:
                if ch == '<':
                    depth += 1
                elif ch == '>':
                    if depth == 0:
                        break
                    depth -= 1
                elif ch == ',' and depth == 0:
                    commas += 1
                elif ch not in ', ':
                    has_arg = True
            if not has_arg:
                return None
            qargc = commas + 1
            hits = []
            for k in range(getattr(td, 'interfaces_count', 0)):
                ii = self.meta.interfaces[td.interfaces_start + k]
                tup = self.il.types[ii] if 0 <= ii < len(self.il.types) else None
                if tup is None:
                    continue
                rendered = self.il.type_name(tup)
                if '<' not in rendered or '>' not in rendered:
                    continue
                rhead, rrest = rendered.split('<', 1)
                if '.' in rhead:
                    rns, _, rpath = rhead.rpartition('.')
                else:
                    rns, rpath = '', rhead
                rpath = re.sub(r'_\d+$', '', rpath)
                rdepth = rcommas = 0
                rhas = False
                for ch in ('<' + rrest)[1:]:
                    if ch == '<':
                        rdepth += 1
                    elif ch == '>':
                        if rdepth == 0:
                            break
                        rdepth -= 1
                    elif ch == ',' and rdepth == 0:
                        rcommas += 1
                    elif ch not in ', ':
                        rhas = True
                if not rhas:
                    continue
                if rpath == qpath and (not qns or rns == qns) and rcommas + 1 == qargc:
                    hits.append(rendered)
            if len(hits) != 1:
                return None
            return hits[0]
        except Exception:
            return None

    def _is_blob_container(self, td) -> bool:
        """True for compiler-generated static-data blob containers.

        Roslyn `__StaticArrayInitTypeSize=N` and Mono `$ArrayType=N`
        nested structs are always empty (no fields, no methods, hence
        no properties or events either) and carry no source contract.
        A private one exposed by an assembly-visible field fails
        CS0052, while internal always compiles (over-visible never
        errors), so the pattern renders internal. Anything with
        members, another visibility, or another name keeps truth."""
        try:
            nm = td.name or ''
            if not re.match(r'^(?:__StaticArrayInitTypeSize=\d+|\$ArrayType=\d+)$', nm):
                return False
            if not td.is_valuetype or td.method_count or td.field_count:
                return False
            if (td.flags & 7) != 3:
                return False
            return self.il._nested_owner(td.index) is not None
        except Exception:
            return False

    def _pub(self, vis):
        """Fix 127, opt-in `--publicize`: every declared accessibility
        renders `public` (types, nested types, fields, methods, ctors,
        properties, events, delegates), the way a publicized reference
        assembly does. Native code reads private backing fields and
        internal members across images because IL2CPP inlines accessors
        and ignores accessibility, so a faithful body cannot compile
        against the faithful declarations (CS0122). Off by default: the
        default tree keeps the metadata's accessibility. An empty
        modifier (explicit interface implementation, interface member,
        static ctor) stays empty."""
        if vis and getattr(self, 'publicize', False):
            return 'public '
        return vis

    def type_decl_line(self, td: TypeDef) -> List[str]:
        f = td.flags
        vis = TYPE_VIS.get((f >> 0) & 7, '')
        ebase = ''  # `: uint` suffix for non-int enums (set below)
        if td.declaring < 0 and (f & 7) > 1:
            vis = 'internal '  # a nested form on a top-level row: unreadable
        if self._is_blob_container(td):
            vis = 'internal '
        vis = self._pub(vis)
        lines = []
        if f & 0x20:
            # interfaces are implicitly abstract: 0x80 is always set
            # alongside 0x20, so excluding abstract here misread nearly
            # every interface as a class (fix 113).
            kw = vis + 'partial interface'
        elif td.is_enum:
            kw = vis + 'enum'
            # a non-int underlying must spell (`enum E : uint`): int is
            # the default and large members/defaults fail without it
            # (DesiredAccess 2148532224, CS0221). ponytail: keyword table
            # only; unprovable keeps bare `enum`.
            try:
                _et = self.il.types[td.element] \
                    if 0 <= td.element < len(self.il.types) else None
                _ukw = {0x04: 'sbyte', 0x05: 'byte', 0x06: 'short',
                        0x07: 'ushort', 0x09: 'uint', 0x0a: 'long',
                        0x0b: 'ulong'}.get(self.il._type_enum(_et) if _et is not None else 0x08)
                if _ukw:
                    ebase = ' : ' + _ukw
            except Exception:
                pass
        elif td.is_valuetype:
            kw = vis + 'partial struct'
        elif (f & 0x80) and (f & 0x100):
            # abstract + sealed with no instance content anywhere
            # (census over the fixture) is a static utility class.
            kw = vis + 'static partial class'
        else:
            kw = vis + 'partial class'
            if f & 0x80:
                kw = vis + 'abstract ' + kw[len(vis):]
            if f & 0x100:
                kw = vis + 'sealed ' + kw[len(vis):]
        name = td.name
        grows = self._type_gparam_rows(td)
        gparams = self._format_gparams(grows, variance=bool(td.flags & 0x20))
        base = []
        if td.parent >= 0 and not td.is_enum and not td.is_valuetype \
                and not (td.flags & 0x20):
            # interfaces inherit interfaces only (via interfaces[]
            # below); a class-typed parent slot on one is malformed.
            pt = self.il.types[td.parent] if td.parent < len(self.il.types) else None
            pn = self.il.type_name(pt) if pt else None
            if pn and pn != 'object':
                # A nested declaration can hide its own, distinct top-level
                # base. Dropping the namespace would make `Outer.T : T` a
                # cycle. Qualify the metadata target before using-shortening.
                if (getattr(td, 'declaring', -1) >= 0 and
                        pn.partition('<')[0].rsplit('.', 1)[-1] == safe_ident(sanitize(name))):
                    bi = self.il.td_of_ty(pt)
                    if (bi is not None and bi != td.index and
                            0 <= bi < len(self.meta.typedefs) and self.meta.typedefs[bi].declaring < 0):
                        pn = 'global::' + pn
                base.append(pn)
        if td.interfaces_count:
            for k in range(td.interfaces_count):
                ii = self.meta.interfaces[td.interfaces_start + k]
                t = self.il.types[ii] if 0 <= ii < len(self.il.types) else None
                if t:
                    base.append(self.il.type_name(t))
        hdr = '%s %s%s%s' % (kw, safe_ident(sanitize(name)), gparams, ebase if td.is_enum else '')
        if base:
            hdr += ' : ' + ', '.join(base)
        hdr += self._where_clauses(grows)
        lines.append(hdr)
        return lines

    def enum_body(self, td: TypeDef) -> List[str]:
        out = []
        for fi in self.meta.type_fields(td):
            f = self.meta.fields[fi]
            if f.name == 'value__':
                continue
            v = self.default_value_of(fi)
            out.append('        %s = %s,' % (source_field_name(self.il, fi), v if v is not None else '?'))
        return out

    def default_value_of(self, field_row, decl_ty=None) -> Optional[str]:
        dv = self.meta.field_default_values.get(field_row)
        if not dv:
            return None
        ti, di = dv
        return self.parse_default(ti, di, decl_ty=decl_ty)

    _UNDER_RANGE = {0x04: (-0x80, 0x7f), 0x05: (0, 0xff),
                    0x06: (-0x8000, 0x7fff), 0x07: (0, 0xffff),
                    0x08: (-0x80000000, 0x7fffffff), 0x09: (0, 0xffffffff),
                    0x0a: (-0x8000000000000000, 0x7fffffffffffffff),
                    0x0b: (0, 0xffffffffffffffff),
                    0x18: (-0x80000000, 0x7fffffff), 0x19: (-0x80000000, 0x7fffffff)}

    def _enum_default_cast(self, ty, value):
        if (not ty or self.il._type_enum(ty) not in (0x55, 0x11, 0x12)
                or not 0 <= ty[0] < len(self.meta.typedefs) or self.il.enum_members(ty[0]) is None):
            return str(value)
        td = self.meta.typedefs[ty[0]]
        te = self.il._type_enum(self.il.types[td.element])
        inner = '(%d)' % value if value < 0 else str(value)
        cast = '(%s)%s' % (self.il.type_name(ty), inner)
        low, high = self._UNDER_RANGE[te]
        return cast if low <= value <= high else 'unchecked(%s)' % cast

    @staticmethod
    def _strip_mid_defaults(ps, info):
        """Only a trailing sequence of parameters may have defaults (CS1737)."""
        required = False
        for i in reversed(range(len(info))):
            if not info[i]:
                required = True
            elif required:
                ps[i] = ps[i].partition(' = ')[0]
        return ps

    def _render_param_list(self, m, params):
        ps, info = [], []
        for k, p in enumerate(params):
            pt = self.il.types[p.type] if 0 <= p.type < len(self.il.types) else None
            tn = self.il.type_name(pt) if pt else 'object'
            modifier = parameter_modifier(pt)
            row = self.meta.param_default_values.get(m.parameter_start + k)
            default = None
            if row and not modifier:
                # Null defaults also cover zero-initialized value types.
                default = 'default' if row[1] == -1 else self.parse_default(*row, decl_ty=pt)
            suffix = ' = ' + default if default else ''
            ps.append('%s%s %s%s' % (modifier, tn, safe_ident(p.name), suffix))
            info.append(bool(default))
        return self._strip_mid_defaults(ps, info)

    def parse_default(self, type_idx, data_idx, param=False, decl_ty=None) -> Optional[str]:
        if data_idx is None or not 0 <= type_idx < len(self.il.types):
            return None
        ty = self.il.types[type_idx]
        te = self.il._type_enum(ty)
        if te in (0x55, 0x11):
            if not 0 <= ty[0] < len(self.meta.typedefs):
                return None
            td = self.meta.typedefs[ty[0]]
            if not td.is_enum or not 0 <= td.element < len(self.il.types):
                return None
            te = self.il._type_enum(self.il.types[td.element])
            decl_ty = ty
        try:
            value = self.meta.default_value(te, data_idx)
        except (IndexError, ValueError, struct.error):
            return None
        if te in (2, 3, 12, 13, 14):
            return scalar_literal(te, value)
        return self._enum_default_cast(decl_ty, value)

    def _explicit_impl_qualifier(self, m, td):
        """Interface head for an undotted explicit implementation, else None.

        A private+final+virtual method (`0x61` bits) with a plain name is
        the explicit-implementation shape (compiler-generated async and
        iterator `MoveNext`/`SetStateMachine` ship exactly so, with the
        dotted name missing from metadata). It implements the unique
        directly-listed interface method with the same name and the same
        rendered return/parameter types; anything else (no match, several
        matches, static, dotted already) declines and keeps today's
        spelling."""
        try:
            f = m.flags
            if m.is_static or (f & 7) != 1 or (f & 0x60) != 0x60:
                return None
            if not m.name or '.' in m.name or m.name.startswith('.'):
                return None
            ps = self.meta.method_params(m)
            pt = self.il.types[m.return_type] \
                if 0 <= m.return_type < len(self.il.types) else None
            want = (m.name, self.il.type_name(pt) if pt else None,
                    tuple(self.il.type_name(self.il.types[p.type]
                                        if 0 <= p.type < len(self.il.types)
                                        else None) for p in ps))
            hits = []
            for k in range(getattr(td, 'interfaces_count', 0)):
                ii = self.meta.interfaces[td.interfaces_start + k]
                tup = self.il.types[ii] if 0 <= ii < len(self.il.types) else None
                if tup is None:
                    continue
                idx = None
                if self.il._type_enum(tup) in (0x11, 0x12):
                    idx = tup[0]
                if idx is None or not 0 <= idx < len(self.meta.typedefs):
                    continue
                itd = self.meta.typedefs[idx]
                for mj in range(itd.method_start, itd.method_start + itd.method_count):
                    m2 = self.meta.methods[mj]
                    ps2 = self.meta.method_params(m2)
                    pt2 = self.il.types[m2.return_type] \
                        if 0 <= m2.return_type < len(self.il.types) else None
                    got = (m2.name, self.il.type_name(pt2) if pt2 else None,
                           tuple(self.il.type_name(self.il.types[p.type]
                                               if 0 <= p.type < len(self.il.types)
                                               else None) for p in ps2))
                    if got == want:
                        hits.append(self.il.type_name(tup))
                        break
            if len(hits) != 1:
                return None
            return hits[0]
        except Exception:
            return None

    # -- members ------------------------------------------------------------
    def method_sig(self, m: MethodDef, td: TypeDef, extern_=False) -> str:
        # CLI finalizers cannot spell `override void Finalize()`
        # (CS0249 x61); C# wants a destructor. Guarded to the exact
        # finalizer shape (instance, non-generic, parameterless, void)
        # so FinalizeXxx lookalikes and overloads keep today's spelling.
        # ponytail: reuses ctor_sig's class spelling (keeps _N arity,
        # drops <T>; nested td yields the innermost name); bodies and
        # RVA comments pass through untouched.
        if m.name == 'Finalize' and not m.is_static and m.generic_container == -1:
            if not self.meta.method_params(m):
                rt = self.il.types[m.return_type] if 0 <= m.return_type < len(self.il.types) else None
                if rt is not None and self.il.type_name(rt) == 'void':
                    return '~%s()' % safe_ident(sanitize(td.name))
        f = m.flags
        vis = self._pub(METH_VIS.get(f & 7, ''))
        # CLI MethodAttributes: Final=0x20, Virtual=0x40,
        # NewSlot=0x100, Abstract=0x400. TypeAttributes use different bits.
        explicit = '.' in m.name
        qual = None if explicit else self._explicit_impl_qualifier(m, td)
        if qual is not None:
            explicit = True
        mods = '' if explicit else vis
        if m.is_static:
            mods += 'static '
        if td.flags & 0x20:
            mods = 'static ' if m.is_static else ''
            if m.is_static and f & 0x400:
                mods += 'abstract '
        elif not explicit:
            if f & 0x400:
                mods += 'abstract '
                if f & 0x40 and not f & 0x100:
                    mods += 'override '
            elif f & 0x40 and not m.is_static:
                if not f & 0x100:
                    mods += 'sealed override ' if f & 0x20 else 'override '
                elif not f & 0x20:
                    mods += 'virtual '
                # Final+NewSlot implements an interface without exposing
                # an overridable C# member; it is not a sealed override.
        rt = self.il.types[m.return_type] if 0 <= m.return_type < len(self.il.types) else None
        rtname = self.il.type_name(rt) if rt else 'void'
        if rt and rt[1] & (1 << 29):
            rtname = 'ref ' + rtname
        # explicit-interface `IFoo.Bar`: escape the member component only.
        # The qualifier keeps its generic structure: a blanket sanitize()
        # here would eat the commas (`IDictionary<TKey, TValue>`), so split
        # first and sanitize each half through its own rule.
        raw = csharp_type_name(m.name)
        if '.' in raw:
            head, _, tail = raw.rpartition('.')
            name = sanitize_qualifier(self._arity_qualifier(head, td)) + '.' + safe_ident(tail)
        elif qual is not None:
            name = sanitize_qualifier(self._arity_qualifier(qual, td)) + '.' + safe_ident(raw)
        else:
            name = safe_ident(raw)
        grows = self._method_gparam_rows(m)
        gp = self._format_gparams(grows)
        params = source_params(self.meta, m)
        ps = self._render_param_list(m, params)
        if m.name in ('op_Explicit', 'op_Implicit') and m.is_static \
                and '.' not in m.name and m.generic_container == -1 and len(params) == 1 \
                and not any(' = ' in s for s in ps):
            # conversion-operator twins (Decimal.op_Explicit x4...): the
            # whole group renders `explicit/implicit operator`, since no
            # two same-signature members may coexist (CS0111 x10).
            # ponytail: group-scoped (singletons + non-colliding call
            # sites untouched); byref params render by value (operators
            # cannot take ref; the view read is pure); params with
            # defaults decline (operator-illegal).
            try:
                _pts = tuple(self.il.types[p.type] for p in params)
                _conv = self.il.op_collision_conv(m.declaring, m.name, _pts)
            except Exception:
                _conv = None
            if _conv is None and m.name=='op_Implicit':
                from il2cpp.truth_operator import truth_owner
                if truth_owner(self.il,m):_conv='implicit'
            if _conv is not None:
                _umods = mods
                _ops = [s[4:] if s.startswith(('ref ', 'out ')) else s for s in ps]
                if '*' in rtname or any('*' in s for s in _ops):
                    _umods += 'unsafe '
                return '%s%s operator %s(%s)' % (_umods, _conv, rtname, ', '.join(_ops))
        if '*' in rtname or any('*' in s for s in ps):
            mods += 'unsafe '
        if extern_:
            mods += 'extern '
        where = '' if explicit or 'override ' in mods else self._where_clauses(grows)
        return '%s%s %s%s(%s)%s' % (mods, rtname, name, gp, ', '.join(ps), where)

    def _unity_serialized(self, td: TypeDef, field_name: str) -> bool:
        """[SerializeField]: a MonoBehaviour / ScriptableObject descendant.
        The caller has already established that this is a non-public
        instance field (public fields serialize without the attribute);
        whether Unity really serializes this one is not knowable without
        the custom-attribute blob, so it stays a well-scoped guess."""
        if not field_name:
            return False
        cache = self.__dict__.setdefault('_us_cache', {})
        cached = cache.get(td.index)
        if cached is None:
            cached = False
            cur = td.index
            hops = 0
            while 0 <= cur < len(self.meta.typedefs) and hops < 12:
                t = self.meta.typedefs[cur]
                if t.parent < 0 or t.parent >= len(self.il.types):
                    break
                pt = self.il.types[t.parent]
                pn = self.il.type_name(pt).split('<')[0]
                if pn in ('UnityEngine.MonoBehaviour', 'UnityEngine.ScriptableObject'):
                    cached = True
                    break
                if self.il._type_enum(pt) not in (0x11, 0x12) \
                        or not (0 <= pt[0] < len(self.meta.typedefs)):
                    break
                if pt[0] == cur:
                    break
                cur = pt[0]
                hops += 1
            cache[td.index] = cached
        return cached

    def _is_delegate_td(self, td: TypeDef) -> bool:
        """True for user delegate types (MulticastDelegate subclasses).

        System.Delegate/MulticastDelegate themselves stay classes.
        Cached per emitter instance (td.index is binary-local).
        """
        try:
            hit = self.__dict__.setdefault('_delegate_cache', {}).get(td.index)
            if hit is not None:
                return hit
            res = False
            if (td.namespace, td.name) not in (
                    ('System', 'Delegate'),
                    ('System', 'MulticastDelegate')):
                try:
                    chain = self.il.base_chain_tds(td.index)
                except Exception:
                    chain = ()
                for ti in chain[1:]:
                    t2 = self.meta.typedefs[ti] \
                        if 0 <= ti < len(self.meta.typedefs) else None
                    if t2 is not None and t2.name in (
                            'MulticastDelegate', 'Delegate'):
                        res = True
                        break
            self.__dict__.setdefault('_delegate_cache', {})[td.index] = res
            return res
        except Exception:
            return False

    def _delegate_invoke(self, td: TypeDef):
        """The instance Invoke MethodDef of a delegate typedef, else None."""
        try:
            for mi in self.meta.type_methods(td):
                m = self.meta.methods[mi]
                if m.name == 'Invoke' and not m.is_static:
                    return m
            return None
        except Exception:
            return None

    def _delegate_viable(self, td: TypeDef) -> bool:
        """True when the typedef can render as a delegate declaration.

        Needs the instance Invoke (the signature source) and no
        fields, properties, events, or nested types (a `delegate`
        declaration cannot carry them). Cached per emitter instance.
        """
        try:
            hit = self.__dict__.setdefault(
                '_delegate_viable_cache', {}).get(td.index)
            if hit is not None:
                return hit
            res = self._delegate_invoke(td) is not None \
                and not list(self.meta.type_fields(td)) \
                and not td.property_count and not td.event_count \
                and not td.nested_count
            self.__dict__.setdefault(
                '_delegate_viable_cache', {})[td.index] = res
            return res
        except Exception:
            return False

    def emit_delegate(self, td: TypeDef, out: List[str], pre: str) -> bool:
        """`delegate R Name(params);` for a user delegate type.

        The runtime-provided .ctor/Invoke/BeginInvoke/EndInvoke
        members are covered by the declaration itself.
        """
        try:
            inv = self._delegate_invoke(td)
            vis = TYPE_VIS.get((td.flags >> 0) & 7, '')
            if td.declaring < 0 and (td.flags & 7) > 1:
                vis = 'internal '
            vis = self._pub(vis)
            rt = self.il.types[inv.return_type] \
                if 0 <= inv.return_type < len(self.il.types) else None
            rtname = self.il.type_name(rt) if rt else 'void'
            if rt and rt[1] & (1 << 29):
                rtname = 'ref ' + rtname
            ps = []
            for p in source_params(self.meta, inv):
                pt = self.il.types[p.type] \
                    if 0 <= p.type < len(self.il.types) else None
                tn = self.il.type_name(pt) if pt else 'object'
                ps.append('%s%s %s' % (parameter_modifier(pt), tn, safe_ident(p.name)))
            grows = self._type_gparam_rows(td)
            nm = safe_ident(sanitize(td.name)) + self._format_gparams(grows, variance=True)
            where = self._where_clauses(grows)
            unsafe = 'unsafe ' if '*' in rtname or any(
                '*' in p for p in ps) else ''
            out.append('')
            if (td.flags & 0x2000) and not td.is_enum \
                    and not td.is_valuetype:
                # qualified so the using tracker imports System; the file
                # boundary strips it back when unambiguous.
                out.append(pre + '[System.Serializable]')
            out.append('%s%s%sdelegate %s %s(%s)%s;' % (
                pre, vis, unsafe, rtname, nm, ', '.join(ps), where))
            return True
        except Exception:
            return False

    _STATE_MACHINE_RX = re.compile(r'^<([^>]+)>d__(\d+)$')

    def _state_machine_note(self, td: TypeDef) -> Optional[str]:
        """`// iterator state machine for Foo (...)` above a compiler-generated
        `<Foo>d__N` type, else None.

        The name only nominates the type: the typedef must own a MoveNext
        (the method is the proof; 543 of 543 nominated types on the fixture
        have one, but a name is not evidence) and the interface list picks
        the label -- IAsyncStateMachine is async, IEnumerator is iterator.
        A type that lists both or neither gets no note rather than a guess.
        """
        m = self._STATE_MACHINE_RX.match(td.name or '')
        if m is None:
            return None
        try:
            if not any(self.meta.methods[mi].name == 'MoveNext'
                       or (self.meta.methods[mi].name or '').endswith('.MoveNext')
                       for mi in self.meta.type_methods(td)):
                return None
            kinds = set()
            for k in range(td.interfaces_count):
                ii = self.meta.interfaces[td.interfaces_start + k]
                tup = self.il.types[ii] if 0 <= ii < len(self.il.types) else None
                if tup is None:
                    continue
                base = re.sub(r'_\d+$', '', self.il.type_name(tup).split('<')[0])
                if base == 'System.Runtime.CompilerServices.IAsyncStateMachine':
                    kinds.add('async')
                elif base in ('System.Collections.IEnumerator',
                              'System.Collections.Generic.IEnumerator'):
                    kinds.add('iterator')
        except Exception:
            return None
        if len(kinds) != 1:
            return None
        return ('// %s state machine for %s (compiler-generated; MoveNext '
                'drives the inlined original body)' % (kinds.pop(), m.group(1)))

    def _gate_header(self) -> Optional[str]:
        """First line of every type file in a compile-gate build, else None.

        `--publicize` and `--raw-addr` exist so the Roslyn gate measures
        lifting errors instead of accessibility noise; their output must
        never be mistaken for the faithful tree. Default output is
        unchanged."""
        parts = []
        if getattr(self, 'publicize', False):
            parts.append('every member is public and readonly is dropped (--publicize)')
        if getattr(self, 'raw_addr', False):
            parts.append('`(byte*)E` raw bases route through __addr(E) (--raw-addr)')
        if not parts:
            return None
        return ('// COMPILE-GATE OUTPUT -- NOT FAITHFUL SOURCE: %s. '
                'Built to measure compiler errors, not to read.' % '; '.join(parts))

    def _struct_layout(self, td):
        """Emit explicit field offsets only as a complete, bounded set."""
        kind = td.flags & 0x18
        if not td.is_valuetype or td.is_enum or td.generic_container != -1 or kind not in (8, 16):
            return None, {}
        size = self.il.value_type_size(td.index)
        if not size or not 0 < size < 1 << 31:
            return None, {}
        offsets = {}
        if kind == 16 and td.field_count:
            table = self.il.field_offsets
            row = table[td.index] if 0 <= td.index < len(table) else None
            if not row or len(row) != td.field_count:
                return None, {}
            for fi in self.meta.type_fields(td):
                field = self.meta.fields[fi]
                if field_attrs(self.il, field) & (FA_STATIC | FA_LITERAL):
                    continue
                width = self.il._sf_field_size(self.il._sf_ty_of(field.type), 0)
                offset = row[fi - td.field_start] - 16  # remove the boxed object header
                if not width or not 0 <= offset <= size - width:
                    return None, {}
                offsets[fi] = offset
        # GlobalMetadata::StructLayoutPack stores the specified pack as an
        # enum in bits 13..16. Zero is the runtime default.
        pack = (td.bitfield >> 12) & 15
        args = []
        if 1 <= pack <= 8:
            args.append('Pack = %d' % (1 << (pack - 1)))
        if kind == 16 or not td.bitfield & (1 << 11):
            args.append('Size = %d' % size)
        if not args:
            return None, {}
        layout = 'Explicit' if kind == 16 else 'Sequential'
        ns = 'global::System.Runtime.InteropServices.'
        return f'[{ns}StructLayout({ns}LayoutKind.{layout}, {", ".join(args)})]', offsets

    def emit_type(self, td: TypeDef, out: List[str], indent='    ') -> bool:
        pre = indent
        if self._is_delegate_td(td) and self._delegate_viable(td):
            self.emit_delegate(td, out, pre)
            return True
        hdr = self.type_decl_line(td)
        out.append('')
        note = self._state_machine_note(td)
        if note:
            out.append(pre + note)
        layout, offsets = self._struct_layout(td)
        if layout:
            out.append(pre + layout)
        if (td.flags & 0x2000) and not td.is_enum and not td.is_valuetype:
            out.append(pre + '[System.Serializable]')
        out.append(pre + hdr[0])
        out.append(pre + '{')
        if td.is_enum:
            out.extend(self.enum_body(td))
            out.append(pre + '}')
            return True
        # Preserve real storage; accessors must not recursively read themselves.
        field_lines = {}
        for fi in self.meta.type_fields(td):
            f = self.meta.fields[fi]
            ft = self.il.types[f.type] if 0 <= f.type < len(self.il.types) else None
            if ft is None:
                continue
            fn = source_field_name(self.il, fi)
            fa = field_attrs(self.il, f)
            ftname = self.il.type_name(ft)
            is_static_field = bool(fa & FA_STATIC)
            off_note = self.field_off_note(td, fi, is_static_field)
            vis = self._pub(FIELD_VIS.get(fa & 7, 'public '))
            # const is FieldAttributes.Literal, NOT `has a decodable
            # default value` -- RVA data blobs carry a dv row too, and 14
            # of them decoded to an int and printed as const.
            if fa & FA_LITERAL:
                dv = self.default_value_of(fi, ft)
                if dv is not None:
                    out.append(pre + '    %sconst %s %s = %s;' % (
                        vis, ftname, fn, dv))
                    continue
                # a literal we cannot decode: `const T X;` does not compile
                is_static_field = True
                fa |= FA_INITONLY
            mods = vis
            if is_static_field:
                mods += 'static '
            # fix 127: `--publicize` also drops `readonly` -- inlined
            # native ctors/initializers store to init-only fields from
            # other types (CS0191 once the CS0122 wall is gone)
            if fa & FA_INITONLY and not getattr(self, 'publicize', False):
                mods += 'readonly '
            if '*' in ftname:
                mods += 'unsafe '
            # [SerializeField] only means something on a field Unity would
            # not serialize by itself, i.e. a non-public instance field
            if fi in offsets:
                out.append(pre + '    [global::System.Runtime.InteropServices.FieldOffset(%d)]' % offsets[fi])
            attr = ''
            if not is_static_field and (fa & 7) != 6 \
                    and self._unity_serialized(td, f.name):
                attr = '[UnityEngine.SerializeField] '
            if not is_static_field:
                field_lines[fn] = len(out), ftname
            out.append(pre + '    %s%s%s %s;%s' % (
                attr, mods, ftname, fn, off_note))
        # properties: accessors render inside the property, not as methods
        accessor_idxs = set()
        for k in range(td.property_count):
            pr = self.meta.properties[td.property_start + k]
            for x in (pr[1], pr[2]):
                if x is not None and x >= 0 and 0 <= td.method_start + x < len(self.meta.methods):
                    accessor_idxs.add(td.method_start + x)
            self.emit_property(td, out, pre, pr)
        # C# has add/remove syntax but no raise accessor: keep raise as a
        # normal method instead of silently dropping its native body.
        for k in range(td.event_count):
            ev = self.meta.events[td.event_start + k]
            if self.emit_event(td, out, pre, ev):
                for x in ev[2:4]:
                    if self._rel_method(td, x) is not None:
                        accessor_idxs.add(td.method_start + x)
        # Lift in metadata order. A field initializer needs agreement across
        # all constructors that directly call the base class.
        ctors = []
        for mi in self.meta.type_methods(td):
            if mi in accessor_idxs:
                continue
            m = self.meta.methods[mi]
            if m.name == '.ctor' and field_lines and not td.is_valuetype:
                ctors.append((len(out), m, self._lift_body(m, td)))
            else:
                self.emit_method(m, td, out, pre + '    ')
        if ctors:
            self._sibling_initializers(ctors)
            self._field_initializers(ctors, field_lines, out)
            for pos, m, body in reversed(ctors):
                lines = []
                self.emit_method(m, td, lines, pre + '    ', constructor=body)
                out[pos:pos] = lines
        # nested types
        for k in range(td.nested_count):
            ni = self.meta.nested_types[td.nested_start + k]
            if 0 <= ni < len(self.meta.typedefs):
                self.emit_type(self.meta.typedefs[ni], out, pre + '    ')
        out.append(pre + '}')
        return True

    def field_off_note(self, td, fi, is_static):
        """Trailing `// 0x..` comment for a field declaration. Generic type
        definitions have no field-offset table (offsets live per
        instantiation), so every lookup there returns 0 -- print nothing
        rather than a fake `0x0`."""
        fo = self.il.field_offsets[td.index] \
            if td.index < len(self.il.field_offsets) else None
        if fo is None or td.generic_container != -1:
            return ''
        k = fi - td.field_start
        if not 0 <= k < len(fo):
            return ''
        off = fo[k]
        if off < 0 or not off and not is_static:
            return ''
        return ' // static @0x%x' % off if is_static else ' // 0x%x' % off

    def prop_type(self, getter):
        if getter is None:
            return 'object'
        t = self.il.types[getter.return_type] if 0 <= getter.return_type < len(self.il.types) else None
        if not t:
            return 'object'
        name = self.il.type_name(t)
        return 'ref ' + name if t[1] & (1 << 29) else name

    def render_params(self, m: MethodDef) -> str:
        params = source_params(self.meta, m)
        ps = self._render_param_list(m, params)
        return ', '.join(ps)

    def ctor_sig(self, m: MethodDef, td: TypeDef) -> str:
        """Instance/static constructor signature: public ClassName() /
        static ClassName() -- no return type, no .ctor name."""
        # Match the emitted type identifier, including its arity suffix.
        # C# constructors omit <T>, but must retain Box_1 in Box_1<T>.
        cname = safe_ident(sanitize(td.name))
        if m.name == '.cctor':
            return 'static %s()' % cname
        vis = self._pub(METH_VIS.get((m.flags >> 0) & 7, 'public '))
        params = self.render_params(m)
        if '*' in params:
            return '%sunsafe %s(%s)' % (vis, cname, params)
        return '%s%s(%s)' % (vis, cname, params)

    def ctor_base_initializer(self, td: TypeDef) -> Optional[str]:
        """: base() when the parent is a real class (not object/valuetype)."""
        if td.is_valuetype or td.is_enum or td.parent < 0:
            return None
        if td.parent >= len(self.il.types):
            return None
        pn = self.il.type_name(self.il.types[td.parent])
        if not pn or pn.split('<')[0] in ('object', 'System.Object',
                                          'System.ValueType', 'System.Enum'):
            return None
        return 'base()'

    def _void_tail_strip(self, body, m):
        rt = self.il.types[m.return_type] if 0 <= m.return_type < len(self.il.types) else None
        return self._trim_return(body) if rt is not None and ((rt[1] >> 16) & 0xFF) == 1 else body

    def _lift_body(self, m: MethodDef, td: TypeDef, abstract=False):
        """Lift a body or emit an explicit unavailable-body throw.

        Only abstract declarations return None; only actual lifts are counted.
        """
        if abstract:
            return None
        enabled = self.with_bodies and self.lifter and (self.max_methods is None or self.lifted < self.max_methods)
        if enabled and not m.addr and td.generic_container != -1:
            body = generic_member_body(self.lifter, m, td)
            if body is not None:
                self.lifted += 1
                return body
        if not enabled or not m.addr:
            return ['throw new global::System.NotImplementedException("Method body was not recovered.");']
        structured_error = None
        if self.decompiler is not None:
            try:
                body = self._void_tail_strip(self.decompiler.lift_method(m, td), m)
                if m.name == '.ctor' and getattr(self.lifter, '_current_method', None) is m:
                    targets = tuple(self.lifter._initializer_targets or ())
                    self._ctor_targets[m.index] = targets
                    if len(targets) == 1 and not td.is_valuetype:
                        body = self._inline_parent(m, td, body, targets[0])
                return self._lift_succeeded(m, body)
            except IncompleteLift as ex:
                return self._failed_body(m, ex)
            except Exception as ex:
                structured_error = ex
        self.fallbacks += 1
        if self.verbose:
            print('warning: structured lift fallback mi=%d VA=%#x %s.%s: %s' % (
                m.index, m.addr, td.name, m.name,
                structured_error or getattr(self, 'decompiler_error', None) or
                'structured backend unavailable'), file=sys.stderr)
        try:
            body = self.lifter.lift(m, td)
            # The linear fallback has no type analysis: object, not var.
            body = [re.sub(r'^(\s*)var (\w+)( = )', r'\1object \2\3', l)
                    for l in body]
            body = self._void_tail_strip(body, m)
            return self._lift_succeeded(m, body)
        except Exception as ex:
            return self._failed_body(m, ex)

    def _lift_succeeded(self, m, body):
        self.lifted += 1
        if getattr(self, 'bodies', None) is not None:
            if m.name in ('.ctor', '.cctor'):
                # Field promotion can edit the lines. Preserve the original
                # but publish only if this particular MethodDef succeeds.
                self.__dict__.setdefault('_pending_ctors', {})[m.index] = tuple(body)
            else:
                self._record_body(m, body)
        return body

    def _failed_body(self, m, ex):
        self.failed += 1
        message = _comment_text(ex)
        if self.verbose:
            print('error: lift failed mi=%d VA=%#x: %s' % (m.index, m.addr, message), file=sys.stderr)
        return ['/* lift failed: %s */' % message,
                'throw new global::System.NotImplementedException("Method body was not recovered.");']

    def _rel_method(self, td: TypeDef, rel: int) -> Optional[MethodDef]:
        """Property/event accessor rows store method indices RELATIVE to the
        type's method range (metadata v27+); -1 means the accessor is absent."""
        if rel is None or rel < 0:
            return None
        mi = td.method_start + rel
        return self.meta.methods[mi] if 0 <= mi < len(self.meta.methods) else None

    def _member_name(self, raw, td):
        raw = csharp_type_name(raw)
        if '.' in raw:
            head, _, tail = raw.rpartition('.')
            return sanitize_qualifier(self._arity_qualifier(head, td)) + '.' + safe_ident(tail)
        return safe_ident(sanitize(raw))

    def _accessor_modifiers(self, td, present, explicit=False):
        """Use the most accessible accessor, preserving method dispatch flags."""
        if not present:
            return '' if td.flags & 0x20 or explicit else 'public '
        # Accessibility is a lattice: protected + internal has their union.
        vis = {getattr(a, 'flags', 6) & 7 for a in present}
        access = 6 if 6 in vis else 5 if 5 in vis or {3, 4} <= vis else max(vis)
        chosen = next((a for a in present if getattr(a, 'flags', 6) & 7 == access), present[0])
        f = getattr(chosen, 'flags', 6)
        mods = '' if explicit or td.flags & 0x20 else self._pub(METH_VIS.get(access, ''))
        if all(a.is_static for a in present):
            mods += 'static '
        abstract = all(getattr(a, 'flags', 0) & 0x400 for a in present)
        if td.flags & 0x20:
            if all(a.is_static for a in present) and abstract:
                mods += 'abstract '
        elif not explicit:
            if abstract:
                mods += 'abstract '
                if f & 0x40 and not f & 0x100:
                    mods += 'override '
            elif f & 0x40 and not chosen.is_static:
                if not f & 0x100:
                    mods += 'sealed override ' if f & 0x20 else 'override '
                elif not f & 0x20:
                    mods += 'virtual '
        return mods

    def _accessor_lines(self, m, td, aliases=None):
        if getattr(m, 'flags', 0) & 0x400:
            return None
        body = self._lift_body(m, td)
        if body is None or not aliases:
            return body
        # Only parameter tokens, never member names or literal/comment text.
        mapping = {safe_ident(k): v for k, v in aliases.items() if safe_ident(k) != v}
        if not mapping:
            return body
        comment = False
        result = []
        for line in body:
            code, comment = mask_literals(line, comment)
            result.append(rename_tokens(line, code, mapping))
        return result

    def _emit_accessor(self, out, pre, kind, m, body, visibility='', include_slot=False):
        if getattr(m, 'addr', 0):
            base = getattr(self.il.bin, 'image_base', 0)
            slot = ' Slot: %d' % m.slot if include_slot and m.slot != 0xFFFF else ''
            out.append('%s// RVA: 0x%X VA: 0x%X%s' % (pre, m.addr - base, m.addr, slot))
        if body is None:
            out.append(pre + visibility + kind + ';')
            return
        out.append(pre + visibility + kind)
        out.append(pre + '{')
        out.extend(pre + '    ' + line.rstrip() if line.strip() else '' for line in body)
        out.append(pre + '}')

    def _indexer_name_attribute(self, td, raw):
        """Preserve the nondefault metadata name of a C# indexer family."""
        if raw == 'Item' or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', raw) or safe_ident(raw) != raw:
            return None
        # Explicit implementations cannot carry IndexerName. Other indexers
        # declared by the same type must agree on one name (CS0668).
        for k in range(td.property_count):
            row = self.meta.properties[td.property_start + k]
            other = self.meta.getstr(row[0])
            if other == raw or '.' in other:
                continue
            getter = self._rel_method(td, row[1])
            setter = self._rel_method(td, row[2])
            if (getter and self.meta.method_params(getter) or
                    setter and len(self.meta.method_params(setter)) > 1):
                return None
        return '[global::System.Runtime.CompilerServices.IndexerName("%s")]' % raw

    def emit_property(self, td: TypeDef, out: List[str], pre: str, pr,
                      bk_offs=None):
        getter = self._rel_method(td, pr[1])
        setter = self._rel_method(td, pr[2])
        present = [a for a in (getter, setter) if a is not None]
        raw = self.meta.getstr(pr[0])
        pname = self._member_name(raw, td)
        explicit = '.' in raw
        gparams = source_params(self.meta, getter) if getter else []
        sparams = source_params(self.meta, setter) if setter else []
        ptype = self.prop_type(getter)
        if not getter and sparams:
            pt = sparams[-1].type
            ptype = self.il.type_name(self.il.types[pt]) if 0 <= pt < len(self.il.types) else 'object'
        index_params = gparams if getter else sparams[:-1]
        if index_params:
            prefix = pname.rpartition('.')[0] + '.' if explicit else ''
            params = ', '.join('%s %s' % (self.il.type_name(self.il.types[p.type]), safe_ident(p.name)) for p in index_params)
            pname = prefix + 'this[' + params + ']'
            if not explicit:
                attr = self._indexer_name_attribute(td, raw)
                if attr:
                    out.append(pre + '    ' + attr)
        mods = self._accessor_modifiers(td, present, explicit)
        if '*' in ptype or any('*' in self.il.type_name(self.il.types[p.type]) for p in index_params):
            mods += 'unsafe '
        aliases = {p.name: safe_ident(q.name) for p, q in zip(sparams[:-1], index_params)}
        if sparams:
            aliases[sparams[-1].name] = 'value'
        gbody = self._accessor_lines(getter, td) if getter else None
        sbody = self._accessor_lines(setter, td, aliases) if setter else None
        off = (bk_offs or {}).get(raw, '')
        header = '%s    %s%s %s' % (pre, mods, ptype, pname)
        # Keep compact bodyless declarations (abstract/interface/signatures).
        vis = {getattr(a, 'flags', 6) & 7 for a in present}
        unequal = len(present) == 2 and len(vis) > 1 and not explicit and not td.flags & 0x20 \
            and not getattr(self, 'publicize', False)
        def access(a):
            if not unequal:
                return ''
            v = METH_VIS.get(getattr(a, 'flags', 6) & 7, '')
            return '' if mods.startswith(v) else v
        if gbody is None and sbody is None:
            out.append(header + ' { ' + (access(getter) + 'get; ' if getter else '') + (access(setter) + 'set; ' if setter else '') + '}' + off)
            return
        out.extend([header + off, pre + '    {'])
        for kind, m, body in (('get', getter, gbody), ('set', setter, sbody)):
            if m is not None:
                self._emit_accessor(out, pre + '        ', kind, m, body, access(m))
        out.append(pre + '    }')

    def emit_event(self, td, out, pre, ev):
        add = self._rel_method(td, ev[2])
        remove = self._rel_method(td, ev[3])
        if add is None or remove is None:
            # Malformed/unrepresentable event: retain its ordinary methods.
            out.append(pre + '    // Event has no complete add/remove pair: ' + safe_ident(sanitize(self.meta.getstr(ev[0]))))
            return False
        raw = self.meta.getstr(ev[0])
        name = self._member_name(raw, td)
        mods = self._accessor_modifiers(td, [add, remove], '.' in raw)
        ty = self.il.type_name(self.il.types[ev[1]]) if 0 <= ev[1] < len(self.il.types) else 'System.Action'
        header = pre + '    ' + mods + 'event ' + ty + ' ' + name
        bodies = []
        for m in (add, remove):
            params = source_params(self.meta, m)
            aliases = {params[-1].name: 'value'} if params else {}
            bodies.append(self._accessor_lines(m, td, aliases))
        if all(getattr(a, 'flags', 0) & 0x400 for a in (add, remove)):
            out.append(header + ';')
            return True
        out.extend([header, pre + '    {'])
        for kind, m, body in zip(('add', 'remove'), (add, remove), bodies):
            self._emit_accessor(out, pre + '        ', kind, m, body)
        out.append(pre + '    }')
        return True

    def _pinvoke_decl(self, m: MethodDef, td: TypeDef, pre: str):
        """`[DllImport(...)] static extern ...;` for a P/Invoke method.

        A `[DllImport]` method has no managed body: IL2CPP compiles it to a
        marshalling stub whose `PInvokeArguments` (module, entry point,
        calling convention, charset, exact-spelling) is still in the bytes.
        Reading it back is the original declaration, so the lifted
        marshalling plumbing is replaced by what the source actually said.
        Only a proven PInvokeImpl flag and a fully decoded struct qualify;
        everything else keeps its lifted body. -- fix 145
        """
        if body_backend_error(self.il.bin):
            return None
        cache = self.__dict__.setdefault('_pinvoke_cache', {})
        va = m.addr
        if va not in cache:
            try:
                cache[va] = stub_arguments(self.il.bin, va)
            except Exception:
                cache[va] = None
        args = cache[va]
        if not args:
            return None
        attr = dllimport_attribute(args, m.name)
        if attr is None:
            return None
        rva = m.addr - self.il.bin.image_base if hasattr(self.il.bin, 'image_base') else m.addr
        sig = self.method_sig(m, td, extern_=True)
        return ['%s%s' % (pre, attr),
                '%s%s; // RVA: 0x%X VA: 0x%X' % (pre, sig, rva, m.addr)]

    def _orphan_interface_getter(self, m, td):
        """The interface may retain a PropertyDef even when its implementor did not."""
        qualifier, sep, accessor = m.name.rpartition('.')
        if (not sep or not accessor.startswith('get_') or len(accessor) == 4 or
                m.is_static or m.param_count or m.generic_container != -1 or td.flags & 0x20 or
                (m.flags & 0x67) != 0x61 or m.flags & (0x400 | 0x2000) or
                not 0 <= m.return_type < len(self.il.types)):
            return None
        rt = self.il.types[m.return_type]
        if not rt or rt[1] & (1 << 29) or self.il._type_enum(rt) == 1:
            return None
        name = accessor[4:]
        raw = qualifier + '.' + name
        if any(self.meta.getstr(self.meta.properties[td.property_start + k][0]) == raw
               for k in range(td.property_count)):
            return None
        hits = 0
        for k in range(td.interfaces_count):
            ii = self.meta.interfaces[td.interfaces_start + k]
            it = self.il.types[ii] if 0 <= ii < len(self.il.types) else None
            if (not it or self.il._type_enum(it) != 0x12 or not 0 <= it[0] < len(self.meta.typedefs)
                    or self.il.type_name(it) != qualifier):
                continue
            iface = self.meta.typedefs[it[0]]
            if not iface.flags & 0x20 or iface.generic_container != -1:
                continue
            for j in range(iface.property_count):
                pr = self.meta.properties[iface.property_start + j]
                if self.meta.getstr(pr[0]) != name or pr[2] != -1 or not 0 <= pr[1] < iface.method_count:
                    continue
                getter = self._rel_method(iface, pr[1])
                if (getter is not None and getter.name == accessor and not getter.is_static and
                        getter.param_count == 0 and getter.generic_container == -1 and
                        getter.return_type == m.return_type):
                    hits += 1
        return self._member_name(raw, td) if hits == 1 else None

    def emit_method(self, m: MethodDef, td: TypeDef, out: List[str], pre: str, *, constructor=None):
        if '.get_' in m.name:
            prop = self._orphan_interface_getter(m, td)
            if prop is not None:
                rtname = self.prop_type(m)
                out.extend([pre + ('unsafe ' if '*' in rtname else '') + rtname + ' ' + prop, pre + '{'])
                self._emit_accessor(out, pre + '    ', 'get', m, self._accessor_lines(m, td), include_slot=True)
                out.append(pre + '}')
                return
        is_ctor = m.name in ('.ctor', '.cctor')
        if not is_ctor and m.addr and (m.flags & 0x2000):
            decl = self._pinvoke_decl(m, td, pre)
            if decl:
                out.extend(decl)
                return
        sig = self.ctor_sig(m, td) if is_ctor else self.method_sig(m, td)
        abstract = bool(m.flags & 0x400) and not is_ctor
        body = self._lift_body(m, td, abstract) if constructor is None else constructor
        ctor_init = None
        if is_ctor:
            pending = getattr(self, '_pending_ctors', None)
            original = pending.pop(m.index, None) if pending else None
            try:
                if body:
                    ctor_init, body = self._ctor_body(body, td, m)
            except IncompleteLift as ex:
                self.lifted -= 1
                body = self._failed_body(m, ex)
            else:
                if original is not None:
                    self._record_body(m, original)
            if m.name == '.ctor':
                if getattr(self, '_ctor_targets', None):
                    self._ctor_targets.pop(m.index, None)
                if not ctor_init:
                    ctor_init = self.ctor_base_initializer(td)
        if abstract:
            out.append('%s%s; // RVA: 0x%x VA: 0x%x' % (pre, sig, m.addr or 0, m.addr or 0)
                       if m.addr else '%s%s;' % (pre, sig))
            return
        if m.addr:
            slot_note = ' Slot: %d' % m.slot if m.slot != 0xFFFF else ''
            rva = m.addr - self.il.bin.image_base if hasattr(self.il.bin, 'image_base') else m.addr
            out.append('%s// RVA: 0x%X VA: 0x%X%s' % (pre, rva, m.addr, slot_note))
        out.append('%s%s%s' % (pre, sig, (' : ' + ctor_init) if ctor_init else ''))
        out.append('%s{' % pre)
        if body:
            for l in body:
                if not l.strip():
                    out.append('')
                else:
                    out.append(pre + l.rstrip())
        out.append('%s}' % pre)

    # -- assembly: one .cs file per top-level type --------------------------
    _DEVICE = re.compile(r'(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\.|$)', re.I)

    def file_name_for(self, td: TypeDef) -> str:
        return self.seg(re.sub(r'`\d+\Z', '', td.name), file=True)

    @classmethod
    def seg(cls, part: str, *, file=False) -> str:
        # Leave room for the extension and a collision suffix. Windows device
        # names remain reserved even with an extension, e.g. NUL.cs.
        stem = re.sub(r'[^A-Za-z0-9_.-]', '_', part)[:230].strip('._-' if file else '.')
        if not stem:
            return 'Type' if file else '_'
        return '_' + stem if cls._DEVICE.match(stem) else stem

    _SUB_REF_RX = re.compile(r'(?<![\w@.])sub_([0-9a-f]+)(?=[\s\x00]*\()')

    @classmethod
    def _stub_collect(cls, text):
        """Unqualified call sites only, including calls with a shared-body comment."""
        if not text or 'sub_' not in text:
            return set()
        masked = mask_literals(text, False)[0]
        result = set()
        for m in cls._SUB_REF_RX.finditer(masked):
            pos = m.start()
            while pos and masked[pos - 1] in ' \r\n\t\x00':
                pos -= 1
            if not masked.endswith(('.', '::', '->'), 0, pos):
                result.add(m[1])
        return result

    def _stub_owners(self, va):
        """Short honesty note per VA: owner count/names, or unregistered."""
        try:
            cands = self.il.addr_candidates.get(int(va, 16)) or []
            if not cands:
                return 'unregistered native target'
            names = []
            for c in cands[:4]:
                try:
                    if c[0] == 'method':
                        m = self.meta.methods[c[1]]
                        td = self.meta.typedefs[m.declaring]
                        names.append('%s.%s' % (td.name, m.name))
                    elif c[0] == 'generic':
                        names.append(str(self.il.generic_method_name(c[1]))[:70])
                    else:
                        names.append(str(c[0]))
                except Exception:
                    names.append('?')
            more = '' if len(cands) <= 4 else ' +%d more' % (len(cands) - 4)
            return '%d owners: %s%s' % (len(cands), ', '.join(names), more)
        except Exception:
            return 'unresolved target'

    _STUB_ASM_MAX_INSN = 16
    _STUB_ASM_MAX_BYTES = 64

    def _stub_asm_lines(self, va):
        """First native instructions at one stub VA as `//` comment lines.

        Honest SOME-code for unresolved shared/unregistered targets: the
        bytes are real, no managed owner is selected, and every failure
        declines to no lines (the throwing stub below stays the body)."""
        try:
            addr = int(va, 16)
        except Exception:
            return []
        try:
            if body_backend_error(self.il.bin):
                return []
            b = self.il.bin
            if not b.is_exec_va(addr):
                return []
            code = b.read(addr, self._STUB_ASM_MAX_BYTES)
            if not code:
                return []
            dec = Decoder(64, code, DecoderOptions.NONE)
            dec.ip = addr
            fmt = Formatter(FormatterSyntax.NASM)
            fmt.digit_separator = ''
            out = []
            for ins in dec:
                out.append('    // 0x%x: %s' % (ins.ip, fmt.format(ins)))
                if ins.mnemonic in (Mnemonic.RET, Mnemonic.INT3, Mnemonic.UD2):
                    break
                if len(out) >= self._STUB_ASM_MAX_INSN:
                    break
            return out
        except Exception:
            return []

    def _stub_file_text(self, vas):
        """One global stub class for an assembly's referenced VAs."""
        head = [
            '// <auto-generated>',
            '// Unresolved shared/unregistered native call targets referenced',
            '// by the recovered bodies of this assembly. Each `sub_VA` names',
            '// one native address: either compiled bodies shared by the',
            '// listed metadata owners, or an unregistered native helper.',
            '// Signatures are unknown, so every stub takes any arguments',
            '// and returns object, throwing on invocation; call sites carry',
            '// caller-proven `(T)` casts where the need is proven.',
            '// Where the address decodes, its first native instructions are',
            '// listed as comments; the managed owner stays unresolved.',
            '// Generated by il2csharp; never hand-edit.',
            'internal static class __SharedBodyStubs',
            '{',
        ]
        tail = ['}']
        body = []
        for va in sorted(vas):
            body.append('    // 0x%s: %s' % (va, _comment_text(self._stub_owners(va))))
            asm = self._stub_asm_lines(va)
            if asm:
                body.append('    // native code at this address (no managed owner selected):')
                body.extend(asm)
            body.append('    internal static object sub_%s(params object[] args)' % va)
            body.append('    {')
            body.append('        throw new System.NotImplementedException('
                        '"unresolved shared native body 0x%s");' % va)
            body.append('    }')
        return '\n'.join(head + body + tail) + '\n'

    def _matches_type_filter(self, td):
        """A nested match retains its entire top-level owner file."""
        if not self.type_filter:
            return True
        pending = [(td.index, td.namespace)]
        visited = set()
        while pending:
            ti, prefix = pending.pop()
            if ti in visited or not 0 <= ti < len(self.meta.typedefs):
                continue
            visited.add(ti)
            child = self.meta.typedefs[ti]
            full = (prefix + '.' if prefix else '') + child.name
            if self.type_filter in full.casefold():
                return True
            for k in range(child.nested_start, child.nested_start + child.nested_count):
                if 0 <= k < len(self.meta.nested_types):
                    pending.append((self.meta.nested_types[k], full))
        return False

    def _asm_paths(self, img: ImageDef):
        if not hasattr(self, '_assembly_names'):
            used = dict.fromkeys(('script.json', 'stringliteral.json', 'il2cpp.h', 'bodies.json'), 1)
            names = {}
            for item in getattr(self.meta, 'images', (img,)):
                if item.name in names:
                    raise ValueError('duplicate assembly name: %s' % item.name)
                stem = item.name[:-4] if item.name.lower().endswith('.dll') else item.name
                names[item.name] = reserve_name(used, self.seg(stem))
            self._assembly_names = names
        name = self._assembly_names[img.name]
        return name, os.path.join(self.out_dir, name)

    def _plan_top_files(self, img: ImageDef):
        """`[(typedef, final_base_name)]` for every top-level file of an image.

        Metadata order, `<Module>` and type-filter misses skipped, colliding
        base names de-duplicated (`Name`, `Name_2`, ...) -- decided once and
        up front, so no two workers can ever pick the same file name. Pure
        function of the metadata: every process computes the same plan.
        """
        _asm_name, asm_dir = self._asm_paths(img)
        plan = []
        used = {}
        for ti in range(img.type_start, min(img.type_start + img.type_count, len(self.meta.typedefs))):
            td = self.meta.typedefs[ti]
            if td.declaring >= 0:
                continue
            if td.name == '<Module>' or not self._matches_type_filter(td):
                continue
            ns = td.namespace
            rel = [self.seg(x) for x in ns.split('.')] if ns else []
            dirp = os.path.join(asm_dir, *rel)
            base = reserve_name(used.setdefault(dirp.casefold(), {}), self.file_name_for(td))
            plan.append((td, base))
        return plan

    def _top_weight(self, td: TypeDef) -> int:
        """Cost proxy of one top-level file: its native method bodies plus
        those of every nested type it carries (nested types share the file),
        plus one for the file itself."""
        total = 1
        stack = [td]
        seen = set()
        while stack:
            cur = stack.pop()
            if cur.index in seen:
                continue
            seen.add(cur.index)
            for mi in self.meta.type_methods(cur):
                if self.meta.methods[mi].addr:
                    total += 1
            for k in range(cur.nested_start, cur.nested_start + cur.nested_count):
                if 0 <= k < len(self.meta.nested_types):
                    ni = self.meta.nested_types[k]
                    if 0 <= ni < len(self.meta.typedefs):
                        stack.append(self.meta.typedefs[ni])
        return total

    def _emit_one_top(self, td: TypeDef, img: ImageDef, base: str):
        """Emit and write one top-level file; returns `(stub VAs, raw_used)`.

        Everything a file needs lives here and nothing crosses types: the
        `sub_<va>` stub union, the `--raw-addr` helper flag and the project
        file are per-image products that `write_assembly_tail` builds from
        what each call returns.
        """
        _asm_name, asm_dir = self._asm_paths(img)
        ns = td.namespace
        rel = [self.seg(x) for x in ns.split('.')] if ns else []
        dirp = os.path.join(asm_dir, *rel)
        buf = []
        try:
            indent = '    ' if ns else ''
            self.emit_type(td, buf, indent)
        except Exception as ex:
            self.emit_failed += 1
            if self.verbose:
                print('warning: type emission failed %s: %s' % (td.name, ex), file=sys.stderr)
            buf = ['// emit failed for %s: %s' % (_comment_text(td.name), _comment_text(ex))]
        buf = render_codegen_idents(self.il, ns, buf)
        ns = source_path(ns)
        subs = self._stub_collect('\n'.join(buf))
        if subs:
            subs.difference_update(real_sub_names(self.meta))
        tr = UsingTracker(self.il)
        for l in buf:
            tr.add_text(l)
        uses_set = set(tr.used)   # own ns too: in scope inside its block
        if uses_set:
            dup = collision_heads("\n".join(buf), ns, uses_set, self._short_ns_index())
            buf = strip_namespaces(buf, uses_set, ns, dup)
        members = self._nameof_members(uses_set)
        if members:
            # the enum must be referenced elsewhere in the file too:
            # nameof's argument does not survive compilation, so a file
            # that never names the enum almost surely had a plain string
            toks = set(re.findall(r'[A-Za-z_]\w*', '\n'.join(buf)))
            members = {mn: en for mn, en in members.items() if en in toks}
            if members:
                buf = nameof_sugar(buf, members)
        # Fix 128, opt-in `--raw-addr`: `(byte*)E` -> `(byte*)__addr(E)`
        raw = False
        if getattr(self, 'raw_addr', False):
            buf, raw = rawaddr.rewrite_lines(buf)
        hdr = ['// Decompiled by il2csharp | %s | TypeDefIndex: %d' % (_comment_text(img.name), td.index)]
        _gate = self._gate_header()
        if _gate:
            hdr.insert(0, _gate)
        uses = tr.render(skip=[ns] if ns else [])
        if uses:
            hdr.append('')
            hdr.extend(uses)
        if subs:
            hdr.append('')
            hdr.append('using static __SharedBodyStubs;')
        if raw:
            hdr.append('')
            hdr.append('using static %s;' % rawaddr.CLASS)
        if ns:
            hdr.append('')
            hdr.append('namespace %s' % ns)
            hdr.append('{')
            content = '\n'.join(hdr) + '\n' + '\n'.join(buf) + '\n}\n'
        else:
            content = '\n'.join(hdr) + '\n' + '\n'.join(buf) + '\n'
        # lay every line at its real brace depth (see `reindent`): the
        # threaded-`indent` emitters drift a level and bodies read as
        # sitting outside their own braces. No-op on correct files.
        if os.environ.get('IL2CSHARP_NO_REINDENT') != '1':
            content = reindent(content)
        # a label in front of `}`/EOF needs a statement after it
        # (C# rule; tree-sitter MISSING). The structured path
        # fixes this in `_final_text`; the legacy flat lift never
        # runs it, so do it at the file boundary.
        _fl = content.split('\n')
        for _li in range(len(_fl)):
            if not re.match(r'^\s*L_[0-9a-fA-F]+:$', _fl[_li]):
                continue
            _lj = _li + 1
            while _lj < len(_fl) and not _fl[_lj].strip():
                _lj += 1
            if _lj >= len(_fl) or _fl[_lj].lstrip().startswith('}'):
                _fl[_li] = _fl[_li] + ' ;'
        # Mangle IL identifiers in code only. Carry multi-line comment state
        # even across lines that don't themselves contain a generated name.
        in_comment = False
        for i, line in enumerate(_fl):
            if not in_comment and '<' not in line and '/*' not in line:
                continue
            masked, in_comment = mask_literals(line, in_comment)
            if '<' in masked:
                _fl[i] = sub_code(MANGLED_IDENT_RX, lambda m: re.sub(r'[<>.|]', '_', m[0]), line, masked)
        content = '\n'.join(_fl)
        os.makedirs(dirp, exist_ok=True)
        with open(os.path.join(dirp, base + '.cs'), 'x', encoding='utf-8') as fh:
            fh.write(content)
        return subs, raw

    def write_assembly_tail(self, img: ImageDef, all_sub, any_raw) -> int:
        """The per-image files no single type owns: the `sub_<va>` stub class,
        the `--raw-addr` helper and the .csproj. Returns files written
        (the project file is not counted, as before)."""
        asm_name, asm_dir = self._asm_paths(img)
        os.makedirs(asm_dir, exist_ok=True)
        written = 0
        if all_sub:
            with open(os.path.join(asm_dir, '__SharedBodyStubs.cs'), 'x', encoding='utf-8') as fh:
                fh.write(self._stub_file_text(all_sub))
            written += 1
        if any_raw:
            with open(os.path.join(asm_dir, rawaddr.CLASS + '.cs'), 'x', encoding='utf-8') as fh:
                fh.write(rawaddr.helper_file_text())
            written += 1
        with open(os.path.join(asm_dir, asm_name + '.csproj'), 'x', encoding='utf-8') as fh:
            fh.write('<Project Sdk="Microsoft.NET.Sdk">\n'
                     '  <PropertyGroup>\n'
                     '    <TargetFramework>netstandard2.1</TargetFramework>\n'
                     '    <AssemblyName>%s</AssemblyName>\n'
                     '    <EnableDefaultCompileItems>true</EnableDefaultCompileItems>\n'
                     '    <AllowUnsafeBlocks>true</AllowUnsafeBlocks>\n'
                     '    <LangVersion>latest</LangVersion>\n'
                     '    <NoWarn>CS0169;CS0649;CS0108;CS0114;CS8019</NoWarn>\n'
                     '  </PropertyGroup>\n'
                     '</Project>\n' % asm_name)
        return written

    def write_assembly_split(self, img: ImageDef) -> int:
        """One image, serially: plan, emit every file, write the tail. The
        process pool runs the same two calls over chunks of the same plan."""
        written = 0
        all_sub = set()
        any_raw = False
        for td, base in self._plan_top_files(img):
            subs, raw = self._emit_one_top(td, img, base)
            all_sub |= subs
            any_raw = any_raw or raw
            written += 1
        return written + self.write_assembly_tail(img, all_sub, any_raw)

    def _short_ns_index(self):
        """Emitted short typedef name -> namespaces. Built once per
        emitter; metadata does not change during a build."""
        idx = getattr(self, "_short_ns_idx", None)
        if idx is None:
            idx = {}
            for td in self.meta.typedefs:
                if td.name:
                    idx.setdefault(safe_ident(td.name), set()).add(source_path(td.namespace))
            self._short_ns_idx = idx
        return idx

    def _nameof_members(self, ns_set) -> dict:
        """member name -> enum short name for top-level enums in the given
        namespaces. A short name shared by two enums in scope is dropped
        (the qualified member would not resolve)."""
        if getattr(self, '_enum_ns_idx', None) is None:
            idx = {}
            for td in self.meta.typedefs:
                if td.is_enum and td.declaring < 0:
                    idx.setdefault(source_path(td.namespace), []).append(td)
            self._enum_ns_idx = idx
        short_count = {}
        for ns in ns_set:
            for td in self._enum_ns_idx.get(ns, ()):
                short_count[td.name] = short_count.get(td.name, 0) + 1
        members = {}
        for ns in ns_set:
            for td in self._enum_ns_idx.get(ns, ()):
                if short_count[td.name] > 1:
                    continue
                for fi in self.meta.type_fields(td)[1:]:
                    name = source_field_name(self.il, fi)
                    if name not in members:
                        members[name] = td.name
        return members

    def write_script_json(self, path):
        import json
        methods = []
        for m in self.meta.methods:
            if not m.addr or m.image < 0:
                continue
            td = self.meta.typedefs[m.declaring] if 0 <= m.declaring < len(self.meta.typedefs) else None
            if td is None:
                continue
            params = ', '.join(
                self.il.type_name(self.il.types[p.type]) if 0 <= p.type < len(self.il.types) else 'object'
                for p in self.meta.method_params(m))
            methods.append({'Name': '%s.%s(%s)' % (self.il.typedef_full(m.declaring), m.name, params),
                            'Address': m.addr})
        strings = [{'Address': sva, 'Value': lit} for sva, lit in self.il.string_slots()]
        with open(path, 'x', encoding='utf-8') as fh:
            json.dump({'ScriptMethod': methods, 'ScriptString': strings}, fh, indent=1)

    def write_string_literals(self, path):
        import json
        lits = [{'index': i, 'value': self.meta.string_literal(i)}
                for i in range(len(self.meta.string_literals))]
        with open(path, 'x', encoding='utf-8') as fh:
            json.dump(lits, fh, indent=1, ensure_ascii=False)

    def _record_body(self, m, body):
        if getattr(self, 'bodies', None) is None or not m.addr or body is None:
            return
        if m.addr in getattr(self, 'body_conflicts', ()):
            return
        text = '\n'.join(l.rstrip() for l in body)
        if self.bodies.setdefault(m.addr, text) != text:
            del self.bodies[m.addr]
            self.body_conflicts.add(m.addr)

    def write_bodies(self, path):
        import json
        if getattr(self, 'body_conflicts', None):
            print('warning: --bodies omitted %d conflicting shared addresses (first: %#x)' %
                  (len(self.body_conflicts), min(self.body_conflicts)), file=sys.stderr)
        payload = {'0x%x' % addr: text for addr, text in sorted(self.bodies.items())}
        with open(path, 'x', encoding='utf-8') as fh:
            json.dump(payload, fh, indent=1, ensure_ascii=False)

