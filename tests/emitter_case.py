"""Small, independent metadata tables for C# declaration tests."""
from types import SimpleNamespace as NS

from il2cpp.emitter import Emitter


_TYPE_NAMES = {
    (0, 0x01 << 16): 'void',
    (0, 0x02 << 16): 'bool',
    (5, 0x0e << 16): 'string',
    (0, 0x08 << 16): 'int',
    (9, 0x0f << 16): 'byte*',
    (90, (0x0f << 16) | 0x21): 'void*',  # private readonly
    (91, (0x0f << 16) | 0x06): 'byte*',  # public
    (92, (0x0f << 16) | 0x11): 'int*',   # private static
    (93, (0x08 << 16) | 0x06): 'int',    # public
}
I_VOID, I_BOOL, I_STR, I_INT, I_PTR, I_PF_RO, I_PF_PUB, I_PF_ST, I_PLAIN = range(len(_TYPE_NAMES))


def P(ti, name='p'):
    return NS(type=ti, name=name)


def method(flags, name='Run', addr=0):
    return NS(name=name, flags=flags, is_static=bool(flags & 0x10),
              return_type=I_VOID, generic_container=-1,
              parameter_start=0, ps=[], addr=addr, slot=0xffff)


def td_base(index=10, name='Foo', flags=0, parent=-1, ifaces=(),
            methods=(), fields=(), generic_container=-1):
    return NS(index=index, name=name, namespace='', flags=flags,
              parent=parent, declaring=-1, is_enum=False,
              is_valuetype=False, generic_container=generic_container,
              field_start=0, field_count=0, method_start=0,
              method_count=len(methods), property_count=0, event_count=0,
              nested_count=0, interfaces_count=len(ifaces),
              interfaces_start=0, mis=list(methods), fis=list(fields))


def make_emitter(methods=(), fields=(), typedefs=(), ifaces=()):
    e = Emitter.__new__(Emitter)
    e.meta = NS(methods=list(methods), fields=list(fields),
                typedefs=list(typedefs), interfaces=list(ifaces),
                generic_containers=[], generic_parameters=[],
                param_default_values={}, getstr=lambda i: 'P',
                method_params=lambda m: getattr(m, 'ps', []),
                type_methods=lambda td: getattr(td, 'mis', []),
                type_fields=lambda td: getattr(td, 'fis', []))
    e.il = NS(meta=e.meta, addr_candidates={}, types=list(_TYPE_NAMES),
              type_name=lambda ty: _TYPE_NAMES.get(ty, 'object'),
              base_chain_tds=lambda td: (td,))
    return e
