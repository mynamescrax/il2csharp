"""Optional x64 decoder symbols and the shared lift failure type."""
try:
    from iced_x86 import (Decoder, Formatter, FormatterSyntax, Mnemonic, OpKind,
                          Register as IReg, FlowControl, DecoderOptions, MemorySizeExt)
    HAVE_ICED = True
except ImportError:
    HAVE_ICED = False


class IncompleteLift(RuntimeError):
    """A reachable path is missing; linear fallback would hide data loss."""
