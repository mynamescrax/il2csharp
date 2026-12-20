"""Nothing may be overwritten before the complete output plan is checked."""
import json
import os
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from il2cpp import demo
from il2cpp.cli import _load_runtime, find_game_files, main
from il2cpp.emitter import Emitter
from il2cpp.headers import HeaderEmitter


def test_json_has_one_stdout_record_in_emission_and_probe_modes(tmp_path, capsys):
    out = tmp_path / 'out'
    assert main(['cli', '--demo', '--probe', '--json']) == 0
    probe = json.loads(capsys.readouterr().out)
    assert probe['metadata_version'] == 31 and probe['native_methods'] == 9
    assert probe['modules'] == {'Assembly-CSharp.dll': 7, 'Demo.Clock.dll': 2}
    report = tmp_path / 'status.json'
    assert main(['cli', '--demo', '-o', str(out), '--json', '--manifest', str(report)]) == 0
    text = capsys.readouterr().out
    assert len(text.splitlines()) == 1
    assert json.loads(text) == json.loads(report.read_bytes())
    assert main(['cli', '--demo', '-o', str(out), '--json']) == 1
    invalid = capsys.readouterr()
    assert 'empty output directory' in invalid.err and not invalid.out


def test_standalone_report_names_cannot_be_empty(tmp_path):
    for option in ('--bodies', '--manifest'):
        with pytest.raises(SystemExit) as caught:
            main(['cli', '--demo', '-o', str(tmp_path / 'out'), option, ''])
        assert caught.value.code == 2
    assert not (tmp_path / 'out').exists()


def test_nested_address_map_keeps_the_complete_owner(tmp_path):
    demo.write_demo(tmp_path)
    meta, il = _load_runtime(*find_game_files(tmp_path), False)
    inner = meta.typedefs[1]
    inner.declaring, inner.namespace = 0, ''
    meta.nested_owners[1] = 0
    output = tmp_path / 'map.json'
    Emitter(il, tmp_path, with_bodies=False).write_script_json(output)
    methods = json.loads(output.read_bytes())['ScriptMethod']
    assert any(row['Name'] == 'Demo.ScoreRules.ScoreBoard.ReadScore()' for row in methods)


def test_metadata_and_errors_cannot_close_a_generated_comment(tmp_path, monkeypatch):
    demo.write_demo(tmp_path)
    meta, il = _load_runtime(*find_game_files(tmp_path), False)
    img = meta.images[0]
    img.name = 'A.dll\u2028#error should stay commented'
    em = Emitter(il, str(tmp_path / 'tree'), with_bodies=False)
    def fail(*args):
        raise ValueError('bad name\r\n#error should stay commented')
    monkeypatch.setattr(em, 'emit_type', fail)
    em._emit_one_top(meta.typedefs[0], img, 'Foo')
    source = next((tmp_path / 'tree').rglob('Foo.cs')).read_text(encoding='utf8')
    assert em.emit_failed == 1 and source.count('should stay commented') == 2
    assert all(line.lstrip().startswith('//') for line in source.splitlines() if '#error' in line)


def test_demo_never_replaces_an_existing_binary(tmp_path):
    binary = tmp_path / 'GameAssembly.dll'
    binary.write_bytes(b'preserve')
    with pytest.raises(FileExistsError):
        demo.write_demo(tmp_path)
    assert binary.read_bytes() == b'preserve'
    assert list(tmp_path.iterdir()) == [binary]


@pytest.mark.parametrize('target', ['header', 'map', 'strings', 'source', 'project', 'stubs', 'raw'])
def test_each_writer_requires_a_fresh_file_even_after_preflight(tmp_path, target):
    demo.write_demo(tmp_path)
    meta, il = _load_runtime(*find_game_files(tmp_path), False)
    em = Emitter(il, str(tmp_path / 'out'), with_bodies=False)
    img = meta.images[0]
    name, root = em._asm_paths(img)
    paths = {
        'header': 'il2cpp.h', 'map': 'script.json', 'strings': 'stringliteral.json',
        'source': 'Demo/ScoreRules.cs', 'project': name + '.csproj',
        'stubs': '__SharedBodyStubs.cs', 'raw': '__RawAddr.cs',
    }
    dest = Path(root) / paths[target]
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b'keep')
    with pytest.raises(FileExistsError):
        if target == 'header':
            HeaderEmitter(il, dest).write()
        elif target == 'map':
            em.write_script_json(dest)
        elif target == 'strings':
            em.write_string_literals(dest)
        elif target == 'source':
            em._emit_one_top(meta.typedefs[0], img, 'ScoreRules')
        else:
            em.write_assembly_tail(img, {'ff'} if target == 'stubs' else set(), target == 'raw')
    assert dest.read_bytes() == b'keep'


@pytest.mark.parametrize('destination', ['input', 'link', 'same', 'map', 'source', 'header', 'parent'])
def test_conflicting_destinations_rejected_before_any_write(tmp_path, destination):
    game = tmp_path / 'game'
    demo.write_demo(game)
    meta, binary = map(Path, find_game_files(game))
    original = meta.read_bytes(), binary.read_bytes()
    out = tmp_path / 'out'
    alias = tmp_path / 'link'
    os.link(binary, alias)
    flags = {
        'input': ['--manifest', str(meta)],
        'link': ['--bodies', str(alias)],
        'same': ['--manifest', str(out / 'bodies.json'), '--bodies'],
        'map': ['--bodies', 'sub/../script.json'],
        'source': ['--manifest', str(out / 'Assembly-CSharp/Demo/ScoreRules.cs')],
        'header': ['--bodies', 'il2cpp.h'],
        'parent': ['--manifest', str(out / 'a'), '--bodies', 'a/b.json'],
    }[destination]
    assert main(['cli', str(game), '-o', str(out), '--emit-h', *flags]) == 1
    assert (meta.read_bytes(), binary.read_bytes()) == original
    assert not out.exists()


def test_reusing_output_cannot_mix_two_builds(tmp_path):
    out = tmp_path / 'out'
    args = ['cli', '--demo', '--strict', '-o', str(out)]
    assert main(args) == 0
    saved = {p: p.read_bytes() for p in out.rglob('*') if p.is_file()}
    assert main([*args, '--types', 'ScoreRules']) == 1
    assert {p: p.read_bytes() for p in out.rglob('*') if p.is_file()} == saved


@pytest.mark.parametrize('option', ['--bodies', '--manifest'])
def test_existing_external_report_is_preserved_before_emission(tmp_path, option):
    report = tmp_path / 'important.txt'
    report.write_bytes(b'saved')
    out = tmp_path / 'out'
    assert main(['cli', '--demo', '-o', str(out), option, str(report)]) == 1
    assert report.read_bytes() == b'saved' and not out.exists()


@pytest.mark.parametrize('option,value', [('--types', 'Missing'), ('--types', '  '),
                                          ('--only', ', ,'), ('--only', 'Demo,Missing')])
def test_unmatched_filters_create_no_files(tmp_path, option, value):
    out = tmp_path / 'out'
    assert main(['cli', '--demo', '-o', str(out), option, value]) == 1
    assert not out.exists()


def test_matched_filters_and_separate_sidecars(tmp_path):
    out = tmp_path / 'out'
    manifest = tmp_path / 'reports' / 'summary.json'
    assert main(['cli', '--demo', '-o', str(out), '--only', ' Assembly-CSharp,',
                 '--types', ' scorerules ', '--bodies', 'data/b.json', '--manifest', str(manifest)]) == 0
    report = json.loads(manifest.read_text())
    assert (report['lifted'], report['files']) == (5, 1)
    assert len(json.loads((out / 'data/b.json').read_text())) == 5
    assert not (out / 'Demo.Clock').exists()


def test_all_final_names_are_reserved(tmp_path, monkeypatch):
    images = ('Demo.App A.dll', 'Demo.App_A.dll')
    types = tuple((images[0], name, field, methods) for name, (_, _, field, methods) in
                  zip(('Foo', '_Foo', 'Foo_2'), demo.TYPES))
    monkeypatch.setattr(demo, 'TYPES', types)
    monkeypatch.setattr(demo, 'IMAGES', images[:1])
    out = tmp_path / 'tree'
    assert main(['cli', '--demo', '-o', str(out), '--decls-only']) == 0
    assert len(list(out.rglob('*.cs'))) == 3
    monkeypatch.setattr(demo, 'TYPES', tuple((images[int(i == 2)], *row[1:]) for i, row in enumerate(types)))
    monkeypatch.setattr(demo, 'IMAGES', images)
    out = tmp_path / 'images'
    assert main(['cli', '--demo', '-o', str(out), '--decls-only']) == 0
    assert len({p.parent for p in out.rglob('*.csproj')}) == 2


def test_file_segments_never_resolve_to_windows_devices_or_exceed_a_component(tmp_path):
    demo.write_demo(tmp_path)
    meta, il = _load_runtime(*find_game_files(tmp_path), False)
    root = tmp_path / 'out'
    image = meta.images[0]
    image.name = 'CoN.demo.dll'
    one, two = meta.typedefs[:2]
    one.namespace = two.namespace = 'COM1.lpt9'
    one.name, two.name = 'nul', 'prn.info`2'
    em = Emitter(il, str(root), with_bodies=False)
    assert em._asm_paths(image)[0].lower() == '_con.demo'
    assert [name.lower() for _, name in em._plan_top_files(image)] == ['_nul', '_prn.info']
    assert em.seg('Com1') == '_Com1' and em.seg('COM10') == 'COM10'
    assert em.seg('..') == '_' and em.seg('aux') == '_aux'
    one.name, two.name = 'a' * 340 + 'x', 'a' * 340 + 'y'
    bases = [name for _, name in em._plan_top_files(image)]
    assert len(set(bases)) == 2 and max(map(len, bases)) <= 252


def test_real_sub_names_do_not_add_a_using_without_a_helper(tmp_path):
    demo.write_demo(tmp_path)
    meta, il = _load_runtime(*find_game_files(tmp_path), False)
    meta.methods[0].name = 'sub_aa12'
    out = tmp_path / 'out'
    Emitter(il, str(out), with_bodies=False).write_assembly_split(meta.images[0])
    assert not list(out.rglob('__SharedBodyStubs.cs'))
    assert all('using static __SharedBodyStubs;' not in f.read_text(encoding='utf8')
               for f in out.rglob('*.cs'))


def test_body_capture_is_opt_in_and_never_guesses_an_owner(tmp_path, capsys):
    demo.write_demo(tmp_path)
    _, il = _load_runtime(*find_game_files(tmp_path), False)
    em = Emitter(il, str(tmp_path / 'out'))
    em.write_assembly_split(il.meta.images[0])
    assert not em.bodies
    em = Emitter(il, str(tmp_path), collect_bodies=True)
    for text in ['return 1;', 'return 2;', 'return 1;']:
        em._record_body(NS(addr=0x123), [text])
    em._record_body(NS(addr=0x456), ['return 3;'])
    em.write_bodies(tmp_path / 'b.json')
    assert json.loads((tmp_path / 'b.json').read_text()) == {'0x456': 'return 3;'}
    assert '0x123' in capsys.readouterr().err


@pytest.mark.parametrize('reverse', [False, True])
def test_failed_initializer_does_not_discard_a_successful_shared_body(tmp_path, reverse):
    demo.write_demo(tmp_path)
    meta, il = _load_runtime(*find_game_files(tmp_path), False)
    e = Emitter(il, str(tmp_path/'out'), collect_bodies=True)
    valid, invalid = meta.methods[5:7]
    invalid.addr, invalid.return_type, invalid.name = valid.addr, demo.VOID, '.ctor'
    e.decompiler.lift_method = lambda m, td: (['this.score = points;'] if m is valid else
                                              ['Before();', 'base..ctor(3);'])
    for m in ([invalid, valid] if reverse else [valid, invalid]):
        e.emit_method(m, meta.typedefs[1], [], '')
    assert e.lifted == e.failed == 1
    assert e.bodies == {valid.addr: 'this.score = points;'} and not e.body_conflicts


def test_probe_manifest_matches_stdout_and_never_overwrites(tmp_path, capsys):
    report, out = tmp_path / 'nested/probe.json', tmp_path / 'unused'
    cmd = ['cli', '--demo', '--probe', '--json', '--manifest', str(report), '-o', str(out)]
    assert main(cmd) == 0
    text = capsys.readouterr().out
    assert len(text.splitlines()) == 1
    assert json.loads(text) == json.loads(report.read_bytes())
    assert not out.exists()
    report.write_bytes(b'preserve')
    assert main(cmd) == 1
    captured = capsys.readouterr()
    assert captured.err and not captured.out
    assert report.read_bytes() == b'preserve'


@pytest.mark.parametrize('option', ['--bodies', '--emit-h', '--asm'])
def test_probe_does_not_claim_success_for_an_ignored_artifact(tmp_path, option):
    with pytest.raises(SystemExit) as caught:
        main(['cli', '--demo', '--probe', '-o', str(tmp_path), option])
    assert caught.value.code == 2 and not list(tmp_path.iterdir())


def test_relative_body_paths_stay_under_the_requested_tree(tmp_path):
    out, archive = tmp_path / 'tree', tmp_path / 'archive.json'
    args = ['cli', '--demo', '-o', str(out), '--bodies']
    assert main([*args, '../archive.json']) == 1
    assert not archive.exists() and not out.exists()
    assert main([*args, str(archive)]) == 0
    assert len(json.loads(archive.read_bytes())) == 9


def test_body_writer_uses_the_path_that_passed_preflight(tmp_path):
    out = tmp_path / 'tree'
    assert main(['cli', '--demo', '-o', str(out), '--bodies', 'unused/../archive.json']) == 0
    assert (out/'archive.json').is_file() and not (out/'unused').exists()


def test_auto_worker_decision_is_shared_by_lifting_and_writing(tmp_path, monkeypatch, capsys):
    import il2cpp.cli as cli
    calls=[]
    def auto():
        calls.append(True)
        return 1
    monkeypatch.setattr(cli, '_auto_workers', auto)
    assert main(['cli','--demo','--strict','-o',str(tmp_path/'out'),'--workers','0','--json'])==0
    assert json.loads(capsys.readouterr().out)['lifted']==9
    assert len(calls)==1
