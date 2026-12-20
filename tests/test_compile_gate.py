"""Compiler failures and syntax diagnostics, with an optional real SDK check."""
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from compile_gate import iter_sources, run_gate


@pytest.mark.skipif(not shutil.which('dotnet'), reason='Roslyn required')
def test_syntax_is_determined_by_parser_phase(tmp_path):
    (tmp_path / 'A.cs').write_text('class A { Unknown x; int[] y = new int[1,]; }')
    (tmp_path / 'B.cs').write_text('class B {} int n = 1;')
    (tmp_path / 'C.cs').write_text('class C { int i }')
    report = run_gate(tmp_path)
    assert not report['tool_error'], report
    assert report['syntax'] >= 3 and report['binding'] > 0
    assert {'CS0443', 'CS8803', 'CS1002', 'CS0246'} <= dict(report['top']).keys()
    for p in tmp_path.glob('*.cs'):
        p.write_text(f'class {p.stem} {{ Missing x; }}')
    report = run_gate(tmp_path)
    assert not report['tool_error'] and not report['syntax'] and report['binding'] > 0


def test_iter_sources_sorted(tmp_path):
    (tmp_path / "b.cs").write_text("class B{}", encoding="utf-8")
    (tmp_path / "a.cs").write_text("class A{}", encoding="utf-8")
    (tmp_path / "x.txt").write_text("nope", encoding="utf-8")
    got = iter_sources(str(tmp_path))
    assert [Path(p).name for p in got] == ["a.cs", "b.cs"]


def test_run_gate_no_sources(tmp_path):
    rep = run_gate(str(tmp_path))
    assert rep["tool_error"] == "no .cs files"


def test_run_gate_no_compiler(tmp_path, monkeypatch):
    (tmp_path / "A.cs").write_text("class A{}", encoding="utf-8")
    import compile_gate
    monkeypatch.setattr(compile_gate, "find_csc", lambda explicit=None: None)
    rep = run_gate(str(tmp_path))
    assert rep["tool_error"] == "no compiler found"


def test_failed_compiler_cannot_be_a_clean_gate(tmp_path, monkeypatch):
    import compile_gate
    (tmp_path / 'A.cs').write_text('class A {')
    assert run_gate(tmp_path, sys.executable)['tool_error']
    compiler = tmp_path / 'csc.dll'
    for path in [compiler, tmp_path / 'Microsoft.CodeAnalysis.dll', tmp_path / 'Microsoft.CodeAnalysis.CSharp.dll']:
        path.touch()
    monkeypatch.setattr(compile_gate, 'roslyn_toolchain', lambda: ('dotnet', compiler, tmp_path))
    def fail(*a, **kw):
        assert kw['env']['DOTNET_ADD_GLOBAL_TOOLS_TO_PATH'] == 'false'
        return compile_gate.subprocess.CompletedProcess([], 1, 'failed', '')
    monkeypatch.setattr(compile_gate.subprocess, 'run', fail)
    assert 'exited 1' in run_gate(tmp_path)['tool_error']
