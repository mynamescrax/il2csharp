import re
from dataclasses import dataclass

from il2cpp.prelude import HAVE_ICED
from il2cpp.names import repr_f32, repr_f64


@dataclass
class CodeGenModule:
    name: str
    method_pointer_count: int
    method_pointers: int
    adjustor_thunk_count: int
    adjustor_thunks: int
    invoker_indices: int
    rgctx_ranges: int
    rgctxs: int
    rgctx_ranges_count: int = 0
    rgctx_count: int = 0


def meta_lit_repr(s: str) -> str:
    r = s.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t')
    r = re.sub(r'[\x00-\x1f\x7f\x85\u2028\u2029\ud800-\udfff]', lambda m: '\\u%04x' % ord(m[0]), r)
    return '"%s"' % r


def scalar_literal(te, value):
    if te == 2:
        return 'true' if value else 'false'
    if te == 3:
        return "'\\u%04x'" % value
    if te == 12:
        return repr_f32(value)
    if te == 13:
        return repr_f64(value)
    if te == 14:
        return 'null' if value is None else meta_lit_repr(value)
    return str(value)


if HAVE_ICED:
    from il2cpp.prelude import OpKind
    IMM_OPS = {OpKind.IMMEDIATE8, OpKind.IMMEDIATE16, OpKind.IMMEDIATE32, OpKind.IMMEDIATE64,
               OpKind.IMMEDIATE8TO16, OpKind.IMMEDIATE8TO32, OpKind.IMMEDIATE8TO64,
               OpKind.IMMEDIATE32TO64, OpKind.IMMEDIATE8_2ND}
else:
    IMM_OPS = set()
