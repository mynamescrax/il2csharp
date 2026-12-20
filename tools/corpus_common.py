"""Shared static-only loading for the optional real-binary validation tools."""
import hashlib
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path


STRUCTURAL_METRICS = ('brace_unclosed', 'brace_underflow', 'dangling_gotos',
                      'into_block_gotos', 'duplicate_labels', 'empty_args')


def load(source, metadata, binary):
    root = Path(source).resolve()
    package = root / 'il2cpp' / '__init__.py'
    if not package.is_file() or not package.with_name('cli.py').is_file():
        raise SystemExit(f'Invalid source checkout: {root}')
    # sys.modules wins over sys.path. Never fingerprint one checkout while
    # silently lifting with another already loaded in this process.
    active = sys.modules.get('il2cpp')
    if active and Path(active.__file__).resolve() != package.resolve():
        raise SystemExit('Different il2cpp source already loaded; run the comparison in a fresh process.')
    sys.path.insert(0, str(root))
    try:
        from il2cpp.cli import _load_runtime
    finally:
        sys.path.pop(0)
    return _load_runtime(str(metadata), str(binary), False)[1]


def select_images(images, only):
    """Apply the same comparison scope even to checkouts without CLI filters."""
    if only is None:
        return images
    terms = {s.strip().casefold() for s in only.split(',') if s.strip()}
    names = [img.name.casefold() for img in images]
    missing = sorted(t for t in terms if not any(t in name for name in names))
    if missing or not terms:
        raise ValueError('--only matched no assembly: ' + (', '.join(missing) or only))
    return [img for img, name in zip(images, names) if any(t in name for t in terms)]


def check_destinations(inputs, outputs, *, replace=False):
    seen = {Path(p).resolve() for p in inputs}
    reserved = set()
    for output in outputs:
        requested = Path(output)
        path = requested.resolve()
        if (path in seen or path in reserved or requested.is_symlink()
                or path.exists() and (not replace or not path.is_file() or path.stat().st_nlink != 1)
                or any(parent in seen or parent.is_file() for parent in path.parents)):
            raise SystemExit(f"Refusing conflicting output path: {output}")
        seen.add(path)
        reserved.update(path.parents)


@contextmanager
def replacement_text(path):
    """Commit a replaceable report only after its complete contents have closed."""
    path = Path(path)
    check_destinations((), [path], replace=True)
    temporary = tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent,
                                            suffix=''.join(path.suffixes), delete=False)
    draft = Path(temporary.name)
    try:
        with temporary as stream:
            yield stream
        draft.replace(path)
    finally:
        draft.unlink(missing_ok=True)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def source_fingerprints(source):
    """Digest of every core source file: the launcher plus the il2cpp package.

    Replaces the old two-entry {il2csharp.py, decompiler.py} map, so a sweep
    report still pins the exact code that produced it.
    """
    root = Path(source)
    out = {}
    launcher = root / "il2csharp.py"
    if launcher.exists():
        out["il2csharp.py"] = sha256(launcher)
    for path in sorted((root / "il2cpp").rglob("*.py")):
        out[path.relative_to(root).as_posix()] = sha256(path)
    return out
