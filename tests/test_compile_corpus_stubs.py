import json
import shutil
from types import SimpleNamespace

import pytest

from il2cpp.emitter import Emitter
from tools.compile_corpus import compile_tree, dotnet_env


def test_compiler_output_cannot_replace_a_source_or_alias(tmp_path):
    import os
    source = tmp_path / 'Example.cs'
    source.write_text('class Example {}')
    alias = tmp_path / 'alias.json'
    os.link(source, alias)
    for target in (source, alias):
        with pytest.raises(SystemExit, match='conflicting'):
            compile_tree(tmp_path, target)
        assert source.read_text() == 'class Example {}'


def test_compiler_environment_disables_permanent_tool_path_changes(monkeypatch):
    import os
    monkeypatch.setenv('DOTNET_ADD_GLOBAL_TOOLS_TO_PATH', 'true')
    assert dotnet_env()['DOTNET_ADD_GLOBAL_TOOLS_TO_PATH'] == 'false'
    assert os.environ['DOTNET_ADD_GLOBAL_TOOLS_TO_PATH'] == 'true'


@pytest.mark.skipif(not shutil.which('dotnet'), reason='Roslyn required')
def test_compiler_accepts_merged_emitter_stubs(tmp_path):
    from il2cpp.rawaddr import helper_file_text
    emitter = Emitter.__new__(Emitter)
    emitter.il = SimpleNamespace(addr_candidates={})
    for image, targets in [('A', {'ab', 'cd'}), ('B', {'cd'})]:
        folder = tmp_path / image
        folder.mkdir()
        (folder / '__SharedBodyStubs.cs').write_text(emitter._stub_file_text(targets))
        (folder / '__RawAddr.cs').write_text(helper_file_text())
    (tmp_path / 'Caller.cs').write_text('using static __SharedBodyStubs;\n'
                                        'class Caller { object Run() => sub_ab(sub_cd()); }')
    report = tmp_path / 'report.json'
    assert compile_tree(tmp_path, report) == 0
    assert json.loads(report.read_text())['merged_stubs'] == 2


@pytest.mark.skipif(not shutil.which('dotnet'), reason='Roslyn required')
def test_compiler_does_not_supply_a_missing_stub_type(tmp_path):
    (tmp_path / 'Example.cs').write_text('using static __SharedBodyStubs; class Example {}')
    report = tmp_path / 'report.json'
    assert compile_tree(tmp_path, report) != 0
    assert json.loads(report.read_text())['errors_by_code']['CS0246'] == 1


def test_compiler_cannot_silently_discard_a_different_helper(tmp_path):
    from il2cpp.rawaddr import helper_file_text
    a, b = tmp_path / 'A', tmp_path / 'B'
    a.mkdir()
    b.mkdir()
    for name, text in [('__RawAddr.cs', helper_file_text()),
                       ('__SharedBodyStubs.cs', 'internal static class __SharedBodyStubs\n{\n}\n')]:
        (a / name).write_text(text)
        (b / name).write_text(text + 'class MoreSource {}\n')
        with pytest.raises(ValueError, match='helper|stub'):
            compile_tree(tmp_path, tmp_path / 'report.json')
        (a / name).unlink()
        (b / name).unlink()
