"""Compile a recovered tree as one diagnostic unit; never execute its output.

This deliberately bypasses per-assembly reference wiring. Duplicate generated
shared stubs are merged in a temporary file; recovered source is never edited.
A clean result would prove compilation only, not recovered behavior.
"""
import argparse
from collections import Counter
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

if __package__:
    from .corpus_common import check_destinations
else:
    from corpus_common import check_destinations


def dotnet_env():
    """Keep SDK first-run setup from changing the user's permanent PATH."""
    return dict(os.environ, DOTNET_ADD_GLOBAL_TOOLS_TO_PATH='false',
                DOTNET_CLI_TELEMETRY_OPTOUT='1', DOTNET_NOLOGO='1',
                DOTNET_SKIP_FIRST_TIME_EXPERIENCE='1')


def version_key(path):
    return tuple(int(n) for n in re.findall(r"\d+", str(path)))


def stub_members(path):
    """Read whole methods, including the body, from an emitted stub class."""
    source = [line for line in path.read_text(encoding='utf-8-sig').splitlines()
              if line.strip() and not line.lstrip().startswith('//')]
    if (source[:2] != ['internal static class __SharedBodyStubs', '{'] or
            source[-1] != '}'):
        raise ValueError(f'{path}: unrecognized stub class')
    lines = iter(source[2:-1])
    for line in lines:
        m = re.match(r'^(\s*)internal static object (sub_[0-9a-f]+)\(', line)
        if not m:
            raise ValueError(f'{path}: unrecognized stub member')
        member = [line]
        # Older emitters used expression bodies on the signature line.
        if not line.rstrip().endswith(';'):
            for body_line in lines:
                member.append(body_line)
                if body_line.rstrip() == m[1] + '}':
                    break
            else:
                raise ValueError(f'{path}: unterminated stub {m[2]}')
        yield m[2], '\n'.join(member)


def merged_sources(files, scratch):
    """Keep one copy of identical helpers. Never synthesize a missing class."""
    sources, members = [], {}
    raw = stubs = None
    for path in files:
        if path.name == '__SharedBodyStubs.cs':
            stubs = scratch / path.name
            for name, member in stub_members(path):
                if members.setdefault(name, member) != member:
                    raise ValueError(f'{path}: conflicting shared stub {name}')
        elif path.name == '__RawAddr.cs':
            text = path.read_text(encoding='utf-8-sig')
            if raw is None:
                raw = text
                sources.append(path)
            elif raw != text or 'internal static unsafe class __RawAddr' not in text:
                raise ValueError(f'{path}: incompatible raw-address helper')
        else:
            sources.append(path)
    if stubs:
        stubs.write_text('internal static class __SharedBodyStubs\n{\n' +
                         '\n'.join(members[k] for k in sorted(members)) + '\n}\n', encoding='utf-8')
        sources.append(stubs)
    return sources, len(members)


def run_compiler(dotnet, compiler, references, sources, output, *, refonly=False):
    """Use a response file so a large input set never hits the command-line limit."""
    if any('"' in str(p) or '\n' in str(p) or '\r' in str(p) for p in [*references, *sources, output]):
        raise ValueError('unsupported character in compiler path')
    options = ['/nologo', '/target:library', '/unsafe+', '/langversion:latest', '/utf8output',
               '/preferreduilang:en-US', '/parallel-', f'/out:"{output}"']
    if refonly:
        options.append('/refonly')
    options.extend(f'/reference:"{p}"' for p in references)
    options.extend(f'"{p}"' for p in sources)
    response = output.with_suffix('.rsp')
    response.write_text('\n'.join(options), encoding='utf-8')
    result = subprocess.run([dotnet, str(compiler), '@' + str(response)], capture_output=True,
                            encoding='utf-8', timeout=180 if refonly else 600, env=dotnet_env())
    return result.returncode, result.stdout + result.stderr


def roslyn_toolchain():
    dotnet = shutil.which("dotnet")
    if not dotnet:
        raise RuntimeError("A .NET SDK is required")
    root = Path(dotnet).resolve().parent
    compilers = sorted((root / "sdk").glob("*/Roslyn/bincore/csc.dll"), key=version_key)
    refs = sorted((root / "packs/Microsoft.NETCore.App.Ref").glob("*/ref/net*"), key=version_key)
    if not compilers or not refs:
        raise RuntimeError("Roslyn and .NET reference assemblies are required")
    return dotnet, compilers[-1], refs[-1]


def compile_tree(tree, report, support_sources=()):
    tree, report = Path(tree).resolve(), Path(report)
    log_path = report.with_suffix(".log.gz")
    files = sorted(p for p in tree.rglob("*.cs") if p.is_file())
    if not files:
        raise ValueError("No C# source files found")
    support = [Path(p).resolve(strict=True) for p in support_sources]
    if any(p.suffix.lower() != '.cs' or p.is_relative_to(tree) or not p.is_file() for p in support) or len(set(support)) != len(support):
        raise ValueError('compiler support inputs must be distinct .cs files outside the recovered tree')
    check_destinations(files + support, [report, log_path])
    inventory = hashlib.sha256()
    for path in files:
        inventory.update(path.relative_to(tree).as_posix().encode())
        inventory.update(hashlib.sha256(path.read_bytes()).digest())
    with tempfile.TemporaryDirectory(prefix="il2csharp_compile_") as temporary:
        temp = Path(temporary)
        sources, stub_count = merged_sources(files, temp)
        dotnet, compiler, references = roslyn_toolchain()
        code, log = run_compiler(dotnet, compiler, sorted(references.glob('*.dll')),
                                 sources + support, temp / 'Recovered.dll')
    report.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(log_path, "xt", encoding="utf-8") as stream:
        stream.write(log)
    error_files = set(re.findall(r"^(.+?)\(\d+,\d+\): error CS\d+:", log, re.MULTILINE))
    errors = Counter(re.findall(r"\berror (CS\d+):", log))
    summary = dict(tree=str(tree), source_files=len(files),
                   merged_stubs=stub_count, compiler=str(compiler),
                   inventory_sha256=inventory.hexdigest(), log=str(log_path),
                   references=str(references), exit_code=code,
                   files_with_errors=len(error_files),
                   errors=sum(errors.values()), errors_by_code=dict(errors.most_common()),
                   scope="Single diagnostic assembly; original project wiring is not tested")
    if support:
        summary['compiler_support_sources'] = {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                                               for p in support}
    with report.open('x', encoding='utf-8') as stream:
        stream.write(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    return code


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tree")
    parser.add_argument("--report", required=True)
    parser.add_argument('--support-source', action='append', default=[], metavar='FILE.cs',
                        help='additional compiler-only source, hashed separately in the report (repeatable)')
    args = parser.parse_args()
    raise SystemExit(compile_tree(args.tree, args.report, args.support_source))
