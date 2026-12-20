"""Compile gate for emitted trees (decl-gate v2, last item).

Runs Roslyn over one emitted image directory and reports error
counts split into syntax (gated: must be zero) versus binding
(report only: game images have no reference closure here, and
mscorlib self-hosts, so unresolved externals are expected noise).
Called after diff_decls passes; never merged into decl grammar.

Usage: python compile_gate.py --tree <imgdir> [--assembly NAME]
         [--csc-dll PATH] [--timeout SEC]
Exit: 0 iff zero syntax errors, 1 on syntax errors, 2 on usage errors.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

if __package__:
    from .compile_corpus import dotnet_env, roslyn_toolchain
else:
    from compile_corpus import dotnet_env, roslyn_toolchain


def find_csc(explicit=None):
    try:
        compiler = Path(explicit).resolve() if explicit else roslyn_toolchain()[1]
    except RuntimeError:
        return None
    if compiler.name.casefold() == "csc.dll" and compiler.is_file():
        return compiler
    return None


def iter_sources(root):
    return sorted(str(p) for p in Path(root).resolve().rglob('*.cs') if p.is_file())


def _diagnostics(compiler, sources, timeout):
    dotnet, _, refs = roslyn_toolchain()
    env = dotnet_env()
    roslyn = compiler.parent
    with tempfile.TemporaryDirectory(prefix='il2csharp_gate_') as directory:
        tmp = Path(directory)
        files, gate = tmp / 'files.txt', tmp / 'gate.dll'
        files.write_text(''.join(p + '\n' for p in sources), encoding='utf-8')
        libraries = sorted(refs.glob('*.dll'))
        for name in ('Microsoft.CodeAnalysis.dll', 'Microsoft.CodeAnalysis.CSharp.dll'):
            shutil.copyfile(roslyn / name, tmp / name)
            libraries.append(tmp / name)
        rsp = tmp / 'gate.rsp'
        rsp.write_text(''.join(f'/reference:"{p}"\n' for p in libraries), encoding='utf-8')
        commands = ([dotnet, compiler, '/nologo', '/target:exe', '/out:' + str(gate),
                     '@' + str(rsp), Path(__file__).with_name('roslyn_gate.cs')],
                    [dotnet, 'exec', '--runtimeconfig', compiler.with_suffix('.runtimeconfig.json'),
                     gate, files])
        for command in commands:
            result = subprocess.run(command, capture_output=True, text=True, env=env, timeout=timeout)
            if result.returncode:
                raise RuntimeError(f'Roslyn exited {result.returncode}: '
                                   + (result.stderr or result.stdout).strip()[:500])
        return json.loads(result.stdout)


def run_gate(tree, csc_dll=None, timeout=600):
    """Gate on parser errors, reporting binding errors separately."""
    rep = {"files": 0, "syntax": 0, "binding": 0, "top": [], "tool_error": None}
    try:
        sources = iter_sources(tree)
        rep["files"] = len(sources)
        if not sources:
            raise ValueError("no .cs files")
        compiler = find_csc(csc_dll)
        if compiler is None:
            raise ValueError("no compiler found")
        data = _diagnostics(compiler, sources, timeout)
        if data["files"] != len(sources) or sum(data["counts"].values()) != data["syntax"] + data["binding"]:
            raise ValueError('incomplete Roslyn diagnostics')
        rep.update(syntax=data["syntax"], binding=data["binding"], returncode=0,
                   top=sorted(data["counts"].items(), key=lambda kv: (-kv[1], kv[0]))[:10])
    except subprocess.TimeoutExpired:
        rep["tool_error"] = "compiler timeout"
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as ex:
        rep["tool_error"] = str(ex)
    return rep


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tree", required=True)
    ap.add_argument("--assembly", default="?")
    ap.add_argument("--csc-dll", default=None)
    ap.add_argument("--timeout", type=int, default=600)
    args = ap.parse_args()
    if not os.path.isdir(args.tree):
        print("no such tree: %s" % args.tree)
        return 2
    rep = run_gate(args.tree, args.csc_dll, args.timeout)
    if rep.get("tool_error"):
        print("tool error: %s" % rep["tool_error"])
        return 2
    print("%s: %d files, syntax=%d binding=%d" % (
        args.assembly, rep["files"], rep["syntax"], rep["binding"]))
    for code, n in rep["top"]:
        print("  %s x%d" % (code, n))
    return 0 if rep["syntax"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
