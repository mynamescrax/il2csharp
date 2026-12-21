"""Scan forward to the first return or trap in a candidate exception helper.

A return disqualifies the helper. INT3 and UD2 stop the linear scan. An invalid instruction, an
unreadable address or a scan limit leaves the outcome unknown. Jumps do not terminate this scan.
"""
from il2cpp.prelude import HAVE_ICED

if HAVE_ICED:
    from il2cpp.prelude import Decoder, DecoderOptions, Mnemonic

MAX_INSNS = 512
MAX_BYTES = 8192

RET = 'ret'
TRAP = 'trap'
INVALID = 'invalid'
CAP = 'cap'
UNREADABLE = 'unreadable'


def first_terminator(binary, va, max_insns=MAX_INSNS, max_bytes=MAX_BYTES):
    """Verdict for the routine at `va`; see the module docstring."""
    if not HAVE_ICED or binary is None:
        return UNREADABLE
    try:
        if not binary.is_exec_va(va):
            return UNREADABLE
        code = binary.read(va, max_bytes)
        if not code:
            return UNREADABLE
        dec = Decoder(64, code, DecoderOptions.NONE)
        dec.ip = va
        seen = 0
        for ins in dec:
            if ins.is_invalid:
                return INVALID
            mn = ins.mnemonic
            if mn == Mnemonic.INT3 or mn == Mnemonic.UD2:
                return TRAP
            if mn == Mnemonic.RET:
                return RET
            seen += 1
            if seen >= max_insns:
                return CAP
        return CAP
    except Exception:
        return UNREADABLE
