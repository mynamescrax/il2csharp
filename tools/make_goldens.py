"""Freeze MethodDef-keyed snapshots ONLY after clean build/parse/sweep gates.

Review every changed snapshot before using --replace. The tracked file must
stay hash-only. Full bodies require an explicit, ignored local destination.
"""
import argparse
import gzip
import json
import os
import re
import subprocess
from pathlib import Path, PureWindowsPath

if __package__:
    from .corpus_common import STRUCTURAL_METRICS, check_destinations, load, replacement_text, sha256, source_fingerprints
    from .goldens_hash_only import body_digest, hash_only
else:
    from corpus_common import STRUCTURAL_METRICS, check_destinations, load, replacement_text, sha256, source_fingerprints
    from goldens_hash_only import body_digest, hash_only


DEFAULT_OUTPUT = Path(__file__).resolve().parents[1] / 'tests/goldens_review84.json'


def snapshot_path(output, full):
    requested = Path(output or DEFAULT_OUTPUT)
    if requested.is_symlink():
        raise SystemExit('Refusing to write a snapshot through a symlink.')
    target = requested.resolve()
    if full:
        if not output or target == DEFAULT_OUTPUT:
            raise SystemExit('--full needs an explicit ignored --output (e.g. work/review.full.json).')
        parent = next(p for p in target.parents if p.is_dir())
        try:
            ignored = subprocess.run(['git', 'check-ignore', '-q', '--', str(target)], cwd=parent,
                                     capture_output=True).returncode == 0
        except OSError:
            ignored = False
        if not ignored or (target.exists() and target.stat().st_nlink != 1):
            raise SystemExit('--full output must be Git-ignored, untracked and unlinked.')
    return target


def existing_snapshot(target):
    """--replace is for existing snapshots, never an arbitrary document."""
    try:
        data = json.loads(target.read_text(encoding='utf-8'))
    except (ValueError, OSError) as exc:
        raise SystemExit(f'Cannot read existing snapshot: {target}') from exc
    if (not isinstance(data, dict) or not isinstance(data.get('methods'), list) or not data['methods'] or
            not all(isinstance(data.get(k), str) and re.fullmatch('[0-9a-f]{64}', data[k])
                    for k in ('metadata_sha256', 'binary_sha256')) or
            not all(isinstance(row, dict) and type(row.get('mi')) is int and row['mi'] >= 0 and
                    (isinstance(row.get('body'), list) or isinstance(row.get('body_sha256'), str) and
                     re.fullmatch('[0-9a-f]{64}', row['body_sha256'])) for row in data['methods'])):
        raise SystemExit(f'Refusing to replace a file that is not a snapshot: {target}')
    return data


def require_coverage(report, sweep, indices):
    manifest = Path(report).resolve().parent / PureWindowsPath(sweep['method_manifest']).name
    wanted, selected = set(indices), {}
    seen = set()
    with gzip.open(manifest, 'rt', encoding='utf-8') as rows:
        for row in map(json.loads, rows):
            mi = row.get('mi') if isinstance(row, dict) else None
            if (type(mi) is not int or mi < 0 or mi in seen or 'exception' in row
                    or not isinstance(row.get('sha256'), str) or not re.fullmatch('[0-9a-f]{64}', row['sha256'])):
                raise SystemExit('Invalid, failed or duplicate MethodDef in sweep manifest.')
            if any(row.get(k, 0) for k in STRUCTURAL_METRICS):
                raise SystemExit(f'Invalid method structure at MethodDef {mi}.')
            seen.add(mi)
            if mi in wanted:
                selected[mi] = row['sha256']
    if selected.keys() != wanted or len(seen) != sweep['methods']:
        raise SystemExit('The clean sweep must cover every selected MethodDef.')
    return manifest, selected


def select_indices(methods, count, focus):
    native = [m.index for m in methods if m.addr]
    available = set(native)
    if not set(focus) <= available:
        raise ValueError("a requested focus MethodDef has no native code")
    selected = set(focus)
    if count <= 0 or count < len(selected) or count > len(native):
        raise ValueError("invalid sample count")
    remaining = count - len(selected)
    if remaining:
        for i in range(remaining):
            selected.add(native[i * (len(native) - 1) // max(remaining - 1, 1)])
    # Fill any overlap between the evenly-spaced sample and focus rows.
    for mi in native:
        if len(selected) == count:
            break
        selected.add(mi)
    return sorted(selected)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source", default=str(Path(__file__).resolve().parents[1]))
    ap.add_argument("--metadata", required=True)
    ap.add_argument("--binary", required=True)
    ap.add_argument("--sweep-report", required=True)
    ap.add_argument("--parse-report", required=True)
    ap.add_argument("--focus-indices", default=None,
                    help="comma-separated MethodDef rows; preserves existing focus rows when replacing")
    ap.add_argument("--count", type=int, default=64)
    ap.add_argument("--output", help=f"hash-only default: {DEFAULT_OUTPUT}")
    ap.add_argument("--description", default="Focused native regressions plus a deterministic corpus spread; not a semantic oracle.")
    ap.add_argument("--replace", action="store_true")
    ap.add_argument("--full", action="store_true",
                    help="write full bodies (local review only); the default "
                         "is hash-only, the public-safe form")
    args = ap.parse_args()
    if os.environ.get("PYTHONHASHSEED") != "0":
        raise SystemExit("Run with PYTHONHASHSEED=0.")
    target = snapshot_path(args.output, args.full)
    inputs = [args.metadata, args.binary, args.sweep_report, args.parse_report]
    if target.exists() and not args.replace:
        raise SystemExit("Refusing to overwrite snapshots without --replace.")
    check_destinations(inputs, [target], replace=args.replace)
    previous = existing_snapshot(target) if target.exists() else None
    sweep = json.loads(Path(args.sweep_report).read_text(encoding='utf-8'))
    gate = json.loads(Path(args.parse_report).read_text(encoding='utf-8'))
    if (sweep["crashes"] or sweep.get("methods", 0) <= 0 or not sweep.get("method_manifest") or
            any(sweep.get("totals", {}).get(k, 0) for k in STRUCTURAL_METRICS) or
            gate["bad_files"] or gate["errors"] or gate["missing"] or gate.get("recovery_nodes") or gate["files"] <= 0):
        raise SystemExit("A clean direct sweep and nonempty clean built-tree parse gate are required.")
    current = source_fingerprints(args.source)
    recorded = sweep["source_sha256"]
    for name in sorted(set(current) | set(recorded)):
        if current.get(name) != recorded.get(name):
            raise SystemExit(f"Source changed after the gated sweep: {name}")
    for kind in ("metadata", "binary"):
        if sha256(getattr(args, kind)) != sweep[kind + "_sha256"]:
            raise SystemExit(f"Fixture changed after the sweep: {kind}")
    il = load(args.source, args.metadata, args.binary)
    from il2cpp import Lifter
    from il2cpp import Decompiler

    if args.focus_indices is not None:
        focus = [int(x) for x in args.focus_indices.split(",") if x.strip()]
    elif previous:
        if any(previous.get(k) != sweep[k] for k in ("metadata_sha256", "binary_sha256")):
            raise SystemExit("Different fixture: provide --focus-indices explicitly (empty string for spread only).")
        focus = previous.get("focus_indices", [])
    else:
        focus = [1354, 2157, 2158]  # the supplied Windows fixture's native float-tail checks
    indices = select_indices(il.meta.methods, args.count, focus)
    manifest, hashes = require_coverage(args.sweep_report, sweep, indices)
    check_destinations([manifest], [target], replace=args.replace)
    dec = Decompiler(Lifter(il))
    snapshots = []
    for mi in indices:
        m = il.meta.methods[mi]
        td = il.meta.typedefs[m.declaring]
        body = dec.lift_method(m, td)
        if body_digest(body) != hashes[mi]:
            raise SystemExit(f"MethodDef {mi} changed since the gated sweep.")
        snapshots.append({
            "mi": mi, "va": hex(m.addr),
            "type": ((td.namespace + ".") if td.namespace else "") + td.name,
            "name": m.name,
            "body": body,
        })
    result = {
        "description": args.description,
        "metadata_sha256": sweep["metadata_sha256"],
        "binary_sha256": sweep["binary_sha256"],
        "source_sha256": sweep["source_sha256"],
        "focus_indices": focus,
        "methods": snapshots,
    }
    if not args.full:
        # Public-safe default: pins stay (mi/va/type/name + body sha256),
        # the game-derived text does not. `--full` writes it for local review.
        result = hash_only(result)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
    with replacement_text(target) if previous else target.open('x', encoding='utf-8') as stream:
        stream.write(text)
        if previous and existing_snapshot(target) != previous:
            raise SystemExit('Snapshot changed during verification; keeping the newer file.')
    print(f"Wrote {len(snapshots)} {'full-body' if args.full else 'hash-only'} "
          f"snapshots, keyed by MethodDef row, to {target}")


if __name__ == "__main__":
    main()
