"""Count possible stale-expression sites in emitted bodies: a store `Lv = RHS;`
whose RHS reads `Lv`, with the same RHS reused in its lexical block.
Reads as C#, the later reuse picks up the post-store value -- exactly what
kill-on-write is supposed to eliminate.

Only symbolic lvalues count (fields, array elements, derefs): their reads
re-render at each use, so a store between two uses changes what the text
means. A named local is a real variable with sequential semantics --
`num2 = num2 + 1; ... num2 + 1` reads the incremented value, which is
correct, not stale.

Usage: python tools/scan_stale.py <output_root>
"""
import argparse
from pathlib import Path
import re
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from il2cpp import _mentions
from il2cpp.text import mask_literals

STORE_RX = re.compile(r'^\s*([^=]+?) = (.+);\s*$')
# a renamed local or raw temp: variables, not symbolic locations
LOCAL_RX = re.compile(r'^(?:obj|num|flag|real|t|v)\d+$|^s_[0-9a-fA-F]+$')


def scan(path):
    pending = []
    count = depth = 0
    comment = False
    for line in Path(path).read_text(encoding='utf-8-sig').splitlines():
        code, comment = mask_literals(line, comment)
        depth -= code.count('}')
        remaining = []
        for level, own, rhs in pending:
            if level > depth:
                continue
            if code.strip() != own and rhs in code:
                count += 1
            else:
                remaining.append((level, own, rhs))
        pending = remaining
        depth += code.count('{')
        m = STORE_RX.match(code)
        if m:
            lv, rhs = m[1].strip(), m[2].strip()
            if ('\0' not in rhs and lv and rhs != lv and not LOCAL_RX.fullmatch(lv)
                    and _mentions(rhs, lv)):
                pending.append((depth, code.strip(), rhs))
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    args = parser.parse_args()
    files = [p for p in args.root.rglob('*.cs') if p.is_file()]
    if not files:
        parser.error('no .cs files found')
    print('stale-expression sites: %d across %d files' % (sum(map(scan, files)), len(files)))


if __name__ == '__main__':
    main()
