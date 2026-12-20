"""Emit a hash-only variant of a golden snapshot file.

Local full snapshots contain game-derived code. This
transform keeps every pin (mi, va, type, name, focus, fixture hashes) and
replaces each `body` list with its sha256 over "\\n".join(body) plus a line
count, so `tests/test_game_goldens.py` can still verify a body it can lift
when the full file is absent.

Usage:
    python tools/goldens_hash_only.py work/review.full.json \
        --output path/to/goldens_review84.json

Refuses to overwrite its input.
"""
import argparse
import hashlib
import json
import re
from pathlib import Path


def body_digest(body):
    return hashlib.sha256("\n".join(body).encode("utf-8")).hexdigest()


def hash_only(data):
    """Return a copy of a goldens document with bodies replaced by hashes."""
    if not isinstance(data, dict) or not isinstance(data.get('description', ''), str):
        raise ValueError('Expected a snapshot document.')
    sources, focus = data.get('source_sha256', {}), data.get('focus_indices', [])
    if (not isinstance(sources, dict) or
            any(not isinstance(v, str) or not re.fullmatch('[0-9a-f]{64}', v) for v in sources.values()) or
            not isinstance(focus, list) or any(type(mi) is not int or mi < 0 for mi in focus) or
            any(not isinstance(data.get(k, ''), str) for k in ('metadata_sha256', 'binary_sha256'))):
        raise ValueError('Invalid snapshot provenance.')
    # Full local reviews can carry auxiliary disassembly or source fields.
    out = {k: data[k] for k in ("metadata_sha256", "binary_sha256", "source_sha256", "focus_indices")
           if k in data}
    suffix = "[hash-only public variant]"
    description = data.get("description", "").removesuffix(suffix).rstrip()
    out["description"] = (description + " " + suffix).strip()
    methods, seen = [], set()
    if not isinstance(data.get('methods'), list) or not data['methods']:
        raise ValueError('Expected a nonempty snapshot list.')
    for snap in data['methods']:
        if (not isinstance(snap, dict) or type(snap.get('mi')) is not int or snap['mi'] < 0 or
                snap['mi'] in seen or any(not isinstance(snap[k], str) for k in ('type', 'name', 'va') if k in snap)):
            raise ValueError('Invalid or duplicate MethodDef in snapshots.')
        seen.add(snap['mi'])
        row = {k: snap[k] for k in ('mi', 'va', 'type', 'name') if k in snap}
        if 'body' in snap:
            body = snap['body']
            if not isinstance(body, list) or not all(isinstance(line, str) for line in body):
                raise ValueError('Malformed method body.')
            row['body_sha256'] = body_digest(body)
            row['body_lines'] = len(body)
        else:
            digest = snap.get('body_sha256')
            length = snap.get('body_lines', 0)
            if (not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest) or
                    type(length) is not int or length < 0):
                raise ValueError('Invalid method hash or line count.')
            row['body_sha256'] = digest
            if 'body_lines' in snap:
                row['body_lines'] = length
        methods.append(row)
    out["methods"] = methods
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("source")
    ap.add_argument("--output", required=True)
    args = ap.parse_args()
    src = Path(args.source)
    dst = Path(args.output)
    if src.resolve() == dst.resolve() or (dst.exists() and src.samefile(dst)):
        raise SystemExit("refusing to overwrite the input file")
    data = json.loads(src.read_text(encoding="utf-8"))
    try:
        result = hash_only(data)
    except ValueError as exc:
        ap.error(str(exc))
    dst.parent.mkdir(parents=True, exist_ok=True)
    with dst.open('x', encoding='utf-8') as stream:
        stream.write(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    print("wrote %d hash-only snapshots -> %s" % (len(result["methods"]), dst))


if __name__ == "__main__":
    main()
