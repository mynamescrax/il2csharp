"""Shared standard library and optional x64 disassembler imports."""
import math
import os
import re
import struct
import sys
from collections import Counter
from dataclasses import dataclass, field as dcfield
from typing import Dict, List, Optional, Set, Tuple

try:
    from iced_x86 import (Decoder, Formatter, FormatterSyntax, Mnemonic, OpKind,
                          Register as IReg, FlowControl, DecoderOptions, MemorySizeExt)
    HAVE_ICED = True
except ImportError:
    HAVE_ICED = False


class IncompleteLift(RuntimeError):
    """A reachable path is missing; linear fallback would hide data loss."""
