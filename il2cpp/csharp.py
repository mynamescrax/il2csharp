from il2cpp.prelude import *  # noqa: F401,F403
from il2cpp.names import reserve_name, safe_ident
from il2cpp.text import mask_literals, sub_code

MEMBER_VIS = {0: '', 1: 'private ', 2: 'private protected ', 3: 'internal ',
              4: 'protected ', 5: 'protected internal ', 6: 'public ',
              7: 'public '}
METH_VIS = MEMBER_VIS
FIELD_VIS = MEMBER_VIS
# TypeAttributes visibility is a DIFFERENT table (ECMA-335 II.23.1.15):
# 0 NotPublic, 1 Public, then the six nested forms.
TYPE_VIS = {0: 'internal ', 1: 'public ', 2: 'public ', 3: 'private ',
            4: 'protected ', 5: 'internal ', 6: 'private protected ',
            7: 'protected internal '}
# CLI FieldAttributes (ECMA-335 II.23.1.5), as IL2CPP stores them
FA_STATIC = 0x0010
FA_INITONLY = 0x0020
FA_LITERAL = 0x0040
FA_HASRVA = 0x0100


def real_sub_names(meta):
    """Native-looking method names declared by this input need neither casts nor stubs."""
    names = getattr(meta, '_real_sub_names', None)
    if names is None:
        names = frozenset(m.name[4:] for m in getattr(meta, 'methods', ())
                          if (m.name or '').startswith('sub_') and re.fullmatch(r'sub_[0-9a-f]+', m.name))
        if meta is not None:
            meta._real_sub_names = names
    return names


def field_attrs(il, f) -> int:
    """FieldAttributes of a field row. IL2CPP does not carry field flags
    in the field table -- they live in the low 16 bits of the field's
    Il2CppType (`attrs:16`, below the type enum at bits 16-23 and the
    byref bit at 29). static/readonly/const/visibility all come from
    here; the offset-threshold and has-a-default-value heuristics this
    replaced misread 7,085 fields on the reference corpus."""
    t = il.types[f.type] if 0 <= f.type < len(il.types) else None
    return (t[1] & 0xFFFF) if t else 0


def source_field_name(il, fi):
    """Keep storage distinct from properties/events, by FieldDef identity.

    Do not rewrite metadata: reflection strings and native symbol maps retain
    their original spelling. The same per-binary map serves declarations and
    every offset/usage-slot path in the lifter.
    """
    names = getattr(il, '_source_field_names', None)
    if names is None:
        names = {}
        meta = il.meta
        for td in meta.typedefs:
            if not getattr(td, 'field_count', 0):
                continue
            fields = meta.type_fields(td)
            members = {meta.getstr(meta.properties[td.property_start + k][0])
                       for k in range(getattr(td, 'property_count', 0))}
            members.update(meta.getstr(meta.events[td.event_start + k][0])
                           for k in range(getattr(td, 'event_count', 0)))
            used = {safe_ident(n): 1 for n in members}
            if getattr(td, 'name', None):
                used[safe_ident(td.name)] = 1
            if getattr(td, 'method_count', 0):
                used.update((safe_ident(meta.methods[i].name), 1) for i in meta.type_methods(td))
            for k in range(getattr(td, 'nested_count', 0)):
                ni = meta.nested_types[td.nested_start + k]
                if 0 <= ni < len(meta.typedefs):
                    used[safe_ident(meta.typedefs[ni].name)] = 1
            # Preserve legal originals before reserving aliases such as a-b -> a_b.
            pending = []
            for i in fields:
                raw = meta.fields[i].name
                backing = re.fullmatch(r'<(.+)>k__BackingField', raw)
                member = backing[1] if backing else raw
                stem = safe_ident(raw.replace('.', '_'))
                if member in members:
                    stem = '__field_' + safe_ident(member.replace('.', '_'))
                if stem == raw and stem not in used:
                    used[stem] = 1
                else:
                    pending.append((i, stem))
            for i, stem in pending:
                names[i] = reserve_name(used, stem, key=str)
        il._source_field_names = names
    return names.get(fi) or safe_ident(il.meta.fields[fi].name.replace('.', '_'))


def declared_member_names(il, td):
    """Local names which can hide an inherited C# member."""
    meta = il.meta
    names = {source_field_name(il, i) for i in meta.type_fields(td)}
    if getattr(td, 'method_count', 0):
        names.update(safe_ident(meta.methods[i].name) for i in meta.type_methods(td))
    for kind in ('property', 'event'):
        count = getattr(td, kind + '_count', 0)
        if count:
            table = meta.properties if kind == 'property' else meta.events
            start = getattr(td, kind + '_start')
            names.update(safe_ident(meta.getstr(table[start+i][0])) for i in range(count))
    for i in range(getattr(td, 'nested_count', 0)):
        names.add(safe_ident(meta.typedefs[meta.nested_types[td.nested_start + i]].name))
    return names


def declares_member_name(il, td, name):
    return name in declared_member_names(il, td)


class UsingTracker:
    """Namespace references used by one emitted file, rendered as sorted,
    de-duplicated using statements. Sources are the file's rendered text --
    field types, parameter and return types, base and interface types, and
    dotted call targets inside bodies. Only namespaces that actually exist
    in the game metadata are emitted, so string literals and member paths
    can't smuggle in fake ones."""
    _DOTID_RX = re.compile(r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+')

    def __init__(self, il2: 'Il2Cpp' = None):
        self._valid = il2.all_namespaces if il2 is not None else None
        self.used: set = set()
        self._in_comment = False

    def add_name(self, dotted: str):
        """Collect the namespace prefix of one dotted identifier: the longest
        prefix that is a real namespace (System.Collections.Generic for
        System.Collections.Generic.List`1, never the type itself)."""
        name = dotted.strip()
        if '.' not in name:
            return
        for chunk in re.split(r'[<>\[\],*]', name):
            chunk = chunk.strip()
            if '.' not in chunk:
                continue
            parts = chunk.split('.')
            for k in range(len(parts) - 1, 0, -1):
                cand = '.'.join(parts[:k])
                if self._valid is None or cand in self._valid:
                    self.used.add(cand)
                    break

    def add_text(self, text: str):
        """Collect dotted names in code, carrying block comments across lines."""
        code, self._in_comment = mask_literals(text, self._in_comment)
        for m in self._DOTID_RX.finditer(code):
            self.add_name(m.group(0))

    def render(self, skip=()) -> List[str]:
        skip = set(skip or ())
        return ['using %s;' % n for n in sorted(self.used - skip)]


_NS_CHAIN_RX = re.compile(r'(?<![\w.:])([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)')


def _visible_ns(ns, file_ns, uses):
    if not ns:
        return True
    if ns in uses or ns == file_ns:
        return True
    return bool(file_ns) and file_ns.startswith(ns + ".")


def _ambiguous_head(head, file_ns, uses, short_to_ns, ns_finals):
    for key in (head, re.sub(r"_\d+$", "", head)):
        nss = set(short_to_ns.get(key, ()))
        # Global-namespace typedefs never win against using-imported names
        # (the probe's ambiguity census never shows them); counting them
        # would keep every common short name qualified.
        if sum(1 for ns in nss if ns and _visible_ns(ns, file_ns, uses)) >= 2:
            return True
    return head in ns_finals


def collision_heads(buf_text, file_ns, uses, short_to_ns):
    """Short heads that shortening must never produce, mirroring rep():
    for every dotted chain and every using-prefix strip rep() would apply,
    the remaining head must resolve unambiguously (one visible typedef and
    no visible namespace final-segment match). Computed on masked text so
    strings/comments can only over-keep."""
    masked = mask_literals(buf_text, False)[0]
    vis_ns = set(uses or ())
    if file_ns:
        parts = file_ns.split(".")
        for k in range(1, len(parts) + 1):
            vis_ns.add(".".join(parts[:k]))
    ns_finals = set(ns.split(".")[-1] for ns in vis_ns if ns)
    order = sorted(uses or (), key=lambda u: (-len(u), u))
    dup = set()
    for m in UsingTracker._DOTID_RX.finditer(masked):
        chain = m.group(0)
        for u in order:
            if chain.startswith(u + "."):
                rest = chain[len(u) + 1:]
                head = rest.split(".")[0]
                if _ambiguous_head(head, file_ns, uses, short_to_ns, ns_finals):
                    dup.add(head)
    return dup


def strip_namespaces(lines: List[str], uses: set, file_ns="", dup=()) -> List[str]:
    """Drop the namespace prefix of every dotted reference the file's own
    using set imports (longest imported prefix wins), so a body carrying
    `UnityEngine.Transform` under `using UnityEngine;` reads `Transform`.
    String literals and // comments are left untouched."""
    order = sorted(uses, key=lambda u: (-len(u), u))

    def rep(match):
        chain = match[0]
        for ns in order:
            if chain.startswith(ns + '.'):
                rest = chain[len(ns) + 1:]
                head = rest.partition('.')[0]
                # A same-named namespace or another visible type hides the shortened head.
                return chain if head == ns.rpartition('.')[2] or head in dup else rest
        return chain

    result, comment = [], False
    for line in lines:
        masked, comment = mask_literals(line, comment)
        result.append(sub_code(_NS_CHAIN_RX, rep, line, masked))
    return result


_NAMEOF_DENY = {
    'None', 'All', 'Default', 'Name', 'Value', 'True', 'False', 'Auto',
    'Other', 'Unknown', 'Normal', 'Custom', 'Left', 'Right', 'Center',
    'Top', 'Bottom', 'Start', 'End', 'None1', 'First', 'Last', 'Empty',
}
_NAMEOF_LIT_RX = re.compile(r'"([A-Za-z_]\w{2,})"')


def nameof_sugar(lines: List[str], members) -> List[str]:
    """Rewrite string literals that name an enum member (of an enum the
    file imports) into nameof(Enum.Member). `nameof` always evaluates to
    the identifier text, so the runtime value is unchanged; the denylist
    keeps common-word members out. Only whole arguments convert (the
    literal is preceded by '(' or ',' and followed by ')' or ',')."""
    out, comment = [], False
    for line in lines:
        masked, comment = mask_literals(line, comment)

        def replace(m):
            name = m[1]
            if (not m.start() or m.end() == len(line) or masked[m.start()-1] not in '(,' or
                    masked[m.end()] not in '),' or name not in members or name in _NAMEOF_DENY or
                    safe_ident(name) != name):
                return m[0]
            return 'nameof(%s.%s)' % (members[name], name)

        out.append(_NAMEOF_LIT_RX.sub(replace, line) if '"' in line else line)
    return out
