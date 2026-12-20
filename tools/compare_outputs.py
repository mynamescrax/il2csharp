"""Compare two output trees by relative path and exact file content."""
import argparse
from filecmp import clear_cache, cmp
from pathlib import Path


def compare(before, after):
    def files(root):
        if not root.is_dir():
            raise NotADirectoryError(root)
        return {p.relative_to(root) for p in root.rglob('*') if p.is_file()}

    # Repeated comparisons may follow rewrites preserving size and timestamp.
    clear_cache()
    old, new = files(before), files(after)
    changed = [p for p in sorted(old & new) if not cmp(before / p, after / p, shallow=False)]
    return {'removed': sorted(old - new), 'added': sorted(new - old), 'changed': changed}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path)
    parser.add_argument('after', type=Path)
    args = parser.parse_args()
    try:
        differences = compare(args.before, args.after)
    except OSError as ex:
        parser.error(str(ex))
    for kind, paths in differences.items():
        print(f'{kind}: {len(paths)}')
        for path in paths[:20]:
            print(' ', path)
    raise SystemExit(int(any(differences.values())))
