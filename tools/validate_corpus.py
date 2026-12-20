"""Reproducible, offline validation; never executes the native game binary.

The sweep directly invokes Decompiler.lift_method, so exceptions cannot be
hidden by Emitter's linear fallback. Parse is a syntax gate, NOT a C# compiler
or a claim of semantic equivalence. Structural audits are intentionally small
and have their own unit tests; their counts need not match missing legacy
work/ scripts with different definitions.
"""
import argparse
from bisect import bisect_right
from collections import Counter
import gzip
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import time

if __package__:
    from .corpus_common import STRUCTURAL_METRICS, check_destinations, load, select_images, sha256, source_fingerprints
else:
    from corpus_common import STRUCTURAL_METRICS, check_destinations, load, select_images, sha256, source_fingerprints


_NEWLINE = re.compile(r'[\r\n\x85\u2028\u2029]')


def mask_literals(text, keep_literal_token=False):
    """Mask comments and ordinary/verbatim/interpolated string/char text.

    Preserve offsets/newlines. Interpolated strings are opaque here: their
    internal expression braces are not statement scopes.
    """
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        start = i
        literal = False
        if text.startswith("//", i):
            end = _NEWLINE.search(text, i + 2)
            i = end.start() if end else n
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
        elif text[i] in "\"'":
            literal = True
            quote = text[i]
            verbatim = quote == '"' and (
                (i > 0 and text[i - 1] == "@")
                or (i > 1 and text[i - 2:i] == "@$")
            )
            i += 1
            while i < n:
                if not verbatim and text[i] == "\\":
                    i = min(i + 2, n)
                    continue
                if text[i] == quote:
                    if verbatim and i + 1 < n and text[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
        else:
            i += 1
            continue
        for j in range(start, i):
            if out[j] not in "\r\n\x85\u2028\u2029":
                out[j] = " "
        if literal and keep_literal_token:
            out[start] = "0"
    return "".join(out)


TOKEN = re.compile(r"[{}]|\bgoto\s+(?P<goto>L_[0-9a-fA-F]+)\s*;|(?P<label>\bL_[0-9a-fA-F]+)\s*:")
EMPTY = re.compile(r"\(\s*,|,\s*,|,\s*\)")


def audit_body(body):
    # A literal is an operand, not an empty argument. Preserve one opaque
    # token while masking its internal braces/commas/labels.
    text = mask_literals("\n".join(body), keep_literal_token=True)
    labels, jumps = {}, []
    scope = []
    serial = underflows = duplicates = 0
    for match in TOKEN.finditer(text):
        token = match.group()
        if token == "{":
            serial += 1
            scope.append(serial)
        elif token == "}":
            if scope:
                scope.pop()
            else:
                underflows += 1
        elif match.group("goto"):
            jumps.append((match.group("goto"), tuple(scope)))
        else:
            # A named argument or ternary arm can look like an IL label.
            pos = match.start()
            while pos and text[pos-1].isspace():
                pos -= 1
            if pos and text[pos-1] not in '{};:':
                continue
            sites = labels.setdefault(match.group("label"), [])
            current = tuple(scope)
            if any(current[:len(old)] == old or old[:len(current)] == current for old in sites):
                duplicates += 1
            sites.append(current)
    dangling = into_block = 0
    for label, origin in jumps:
        if label not in labels:
            dangling += 1
        elif not any(origin[:len(dest)] == dest for dest in labels[label]):
            into_block += 1
    # Multidimensional array ranks and unbound generic arity are legal
    # comma-only groups, not missing call arguments.
    argument_text = re.sub(r"\[(?:\s*,)+\s*\]|<(?:\s*,)+\s*>", "0", text)
    return {
        "brace_unclosed": len(scope),
        "brace_underflow": underflows,
        "dangling_gotos": dangling,
        "duplicate_labels": duplicates,
        "into_block_gotos": into_block,
        "empty_args": len(EMPTY.findall(argument_text)),
    }


def write_report(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8') as stream:
        json.dump(data, stream, indent=2, ensure_ascii=False)
        stream.write('\n')


def parse_tree(args):
    import tree_sitter_c_sharp
    from tree_sitter import Language, Parser

    parser = Parser(Language(tree_sitter_c_sharp.language()))
    started = time.monotonic()
    files = sorted(p for p in Path(args.tree).rglob("*.cs") if p.is_file())
    check_destinations(files, [args.report])
    bad = {}
    errors = missing = recoveries = 0
    for p in files:
        data = p.read_bytes()
        # Keep the Tree alive throughout traversal (also for older bindings).
        tree = parser.parse(data)
        root = tree.root_node
        if not root.has_error:
            continue
        # tree-sitter 0.26.0 on Windows can crash Python when reading
        # Point objects. Byte offsets also preserve its UTF-8 column units.
        starts = [0, *(m.end() for m in re.finditer(b'\n', data))]
        stack = [root]
        nodes = []
        while stack:
            node = stack.pop()
            children = [c for c in node.children if c.has_error or c.is_missing or c.type == "ERROR"]
            stack.extend(reversed(children))
            if node.type == "ERROR" or node.is_missing:
                kind = "MISSING" if node.is_missing else "ERROR"
                errors += kind == "ERROR"
                missing += kind == "MISSING"
            elif node.has_error and not children:
                kind = "RECOVERY"
                recoveries += 1
            else:
                continue
            start, end = node.start_byte, node.end_byte
            row = bisect_right(starts, start)
            item = {"kind": kind, "row": row, "column": start - starts[row - 1] + 1,
                    "text": data[start:end].decode("utf-8", "replace")[:180]}
            if kind == "RECOVERY":
                item.update(node_type=node.type, zero_width=start == end)
            nodes.append(item)
        bad[str(p.relative_to(args.tree))] = nodes
    report = {
        "kind": "tree-sitter C# syntax gate",
        "tree": str(Path(args.tree).resolve()),
        "files": len(files), "bad_files": len(bad),
        "errors": errors, "missing": missing, "recovery_nodes": recoveries, "details": bad,
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }
    write_report(args.report, report)
    print(json.dumps({k: v for k, v in report.items() if k != "details"}, indent=2))
    return 1 if bad or not files else 0


def sweep(args):
    if os.environ.get("PYTHONHASHSEED") != "0":
        raise SystemExit("Run with PYTHONHASHSEED=0 for reproducible body comparisons.")
    target = Path(args.report)
    manifest = target.with_suffix(".methods.jsonl.gz")
    tail_manifest = target.with_suffix(".tail-args.jsonl.gz")
    check_destinations([args.metadata, args.binary], [target, manifest, tail_manifest])
    started = time.monotonic()
    fingerprints = {
        "metadata_sha256": sha256(args.metadata),
        "binary_sha256": sha256(args.binary),
        "source_sha256": source_fingerprints(args.source),
    }
    il = load(args.source, args.metadata, args.binary)
    from il2cpp import Lifter
    from il2cpp import Decompiler

    try:
        images = select_images(il.meta.images, args.only)
    except ValueError as ex:
        raise SystemExit(str(ex)) from ex
    names = {img.name for img in images}
    methods = [m for m in il.meta.methods if m.addr and 0 <= m.image < len(il.meta.images)
               and il.meta.images[m.image].name in names]
    if not methods:
        raise SystemExit('No native methods selected for sweep.')
    lifter = Lifter(il)
    dec = Decompiler(lifter)
    totals, affected = Counter(), Counter()
    crashes = []
    # Observe the real pass input/output, rather than guessing causes from
    # finished C# text. This wrapper never reads the counting register file.
    tail_changes = []
    # Instrument only this instance; an exception cannot leave the class patched.
    tail_helper = getattr(lifter, "_tail_method_args", None)
    if tail_helper is not None:
        def trace_tail(mi, args_before, arg_exprs, *args, **kwargs):
            method = lifter.meta.methods[mi]
            want = method.param_count + (0 if method.is_static else 1)
            legacy = list(args_before[:want])
            while legacy and legacy[-1] == "_":
                legacy.pop()
            result = tail_helper(mi, args_before, arg_exprs, *args, **kwargs)
            if not getattr(lifter, "dry", True) and result != legacy:
                tail_changes.append({
                    "caller_mi": m.index, "callee_mi": mi,
                    "ip": hex(getattr(lifter, "_cur_ip", 0)),
                    "before": legacy, "after": list(result),
                })
            return result
        lifter._tail_method_args = trace_tail
    manifest.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(manifest, "xt", encoding="utf-8", compresslevel=1) as output:
        for count, m in enumerate(methods, 1):
            td = il.meta.typedefs[m.declaring]
            row = {"mi": m.index, "va": hex(m.addr), "type": td.name, "name": m.name}
            try:
                body = dec.lift_method(m, td)
                metrics = audit_body(body)
                row.update(metrics)
                row["lines"] = len(body)
                row["sha256"] = hashlib.sha256("\n".join(body).encode("utf-8")).hexdigest()
                totals.update(metrics)
                totals["lines"] += len(body)
                affected.update({k: 1 for k, v in metrics.items() if v})
            except Exception as ex:
                row["exception"] = f"{type(ex).__name__}: {ex}"
                crashes.append(row)
            output.write(json.dumps(row, ensure_ascii=False) + "\n")
            if count % 10000 == 0:
                print(f"{count}/{len(methods)} methods; crashes={len(crashes)}", flush=True)
    with gzip.open(tail_manifest, "xt", encoding="utf-8", compresslevel=1) as output:
        for row in tail_changes:
            output.write(json.dumps(row, ensure_ascii=False) + "\n")
    report = {
        "kind": "direct structured-lift sweep",
        **fingerprints, "methods": len(methods), "crashes": len(crashes),
        "totals": dict(totals), "affected_methods": dict(affected),
        "crash_details": crashes, "method_manifest": manifest.name,
        "tail_argument_changes": len(tail_changes),
        "tail_argument_methods": len({r["caller_mi"] for r in tail_changes}),
        "tail_argument_manifest": tail_manifest.name,
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }
    write_report(target, report)
    print(json.dumps({k: v for k, v in report.items() if k not in ("crash_details",)}, indent=2))
    return int(bool(crashes) or any(totals[k] for k in STRUCTURAL_METRICS))


def compare(args):
    inputs = [args.before, args.after]
    a = json.loads(Path(args.before).read_text(encoding="utf-8"))
    b = json.loads(Path(args.after).read_text(encoding="utf-8"))
    if ('method_manifest' in a) != ('method_manifest' in b):
        raise SystemExit('Cannot compare different report types.')
    if "method_manifest" in a:
        for key in ("metadata_sha256", "binary_sha256"):
            if a[key] != b[key]:
                raise SystemExit(f"Cannot compare different fixtures ({key}).")
        def rows(path, report_path):
            base = Path(report_path).resolve().parent
            raw = Path(path)
            # Moved historical reports contain both POSIX and Windows paths.
            first = raw if raw.anchor else base / raw
            path = first if first.is_file() else base / PureWindowsPath(path).name
            inputs.append(path)
            result = {}
            with gzip.open(path, "rt", encoding="utf-8") as f:
                for row in map(json.loads, f):
                    if not isinstance(row, dict) or type(row.get('mi')) is not int or row['mi'] < 0:
                        raise SystemExit(f'Invalid MethodDef row in {path}')
                    if row['mi'] in result:
                        raise SystemExit(f"Duplicate MethodDef in {path}: {row['mi']}")
                    result[row['mi']] = row
            return result
        old, new = rows(a["method_manifest"], args.before), rows(b["method_manifest"], args.after)
        if any(len(rows) != report.get('methods', len(rows)) for rows, report in ((old, a), (new, b))):
            raise SystemExit('Method count differs from the sweep report.')
        metrics = STRUCTURAL_METRICS
        changed, structural = [], []
        new_crashes = [new[mi] for mi in sorted(new)
                       if "exception" in new[mi] and "exception" not in old.get(mi, {})]
        common = sorted(old.keys() & new.keys())
        for mi in common:
            x, y = old[mi], new[mi]
            if x.get("sha256") != y.get("sha256"):
                changed.append({"mi": mi, "va": y["va"], "type": y["type"], "name": y["name"],
                                "line_delta": y.get("lines", 0) - x.get("lines", 0)})
            if any(x.get(k, 0) != y.get(k, 0) for k in metrics):
                structural.append({"mi": mi, "va": y["va"],
                                   "before": {k: x.get(k, 0) for k in metrics},
                                   "after": {k: y.get(k, 0) for k in metrics}})
        result = {
            "common_methods": len(common),
            "added_methods": sorted(new.keys() - old.keys()),
            "removed_methods": sorted(old.keys() - new.keys()),
            "changed_method_count": len(changed),
            "structural_change_count": len(structural),
            "new_crash_count": len(new_crashes),
            "changed_methods": changed, "structural_changes": structural, "new_crashes": new_crashes,
        }
    else:
        old, new = a["details"], b["details"]
        result = {
            "before": {k: a[k] for k in ("files", "bad_files", "errors", "missing")},
            "after": {k: b[k] for k in ("files", "bad_files", "errors", "missing")},
            "newly_bad": sorted(new.keys() - old.keys()),
            "cleared": sorted(old.keys() - new.keys()),
            "changed_bad_files": [k for k in sorted(old.keys() & new.keys()) if old[k] != new[k]],
        }
        result["before"]["recovery_nodes"] = a.get("recovery_nodes", 0)
        result["after"]["recovery_nodes"] = b.get("recovery_nodes", 0)
    check_destinations(inputs, [args.report])
    write_report(args.report, result)
    print(json.dumps({k: v for k, v in result.items()
                      if k not in ("changed_methods", "structural_changes", "new_crashes")}, indent=2))
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    commands = ap.add_subparsers(dest="command", required=True)
    p = commands.add_parser("parse", help="Parse every emitted .cs and save per-file errors.")
    p.add_argument("tree")
    p.add_argument("--report", required=True)
    p.set_defaults(run=parse_tree)
    p = commands.add_parser("sweep", help="Directly lift every native MethodDef; no silent fallback.")
    p.add_argument("--source", default=str(Path(__file__).resolve().parents[1]))
    p.add_argument("--metadata", required=True)
    p.add_argument("--binary", required=True)
    p.add_argument("--only")
    p.add_argument("--report", required=True)
    p.set_defaults(run=sweep)
    p = commands.add_parser("compare", help="Compare per-file gates or per-method sweep manifests.")
    p.add_argument("before")
    p.add_argument("after")
    p.add_argument("--report", required=True)
    p.set_defaults(run=compare)
    args = ap.parse_args()
    return args.run(args)


if __name__ == "__main__":
    raise SystemExit(main())
