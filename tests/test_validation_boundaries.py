import gzip
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace as NS

import pytest

from il2cpp import Lifter, demo
from il2cpp.cli import find_game_files
from tools import dump_decls, inspect_methods
from tools.compare_outputs import compare
from tools.corpus_common import load, replacement_text
from tools.make_goldens import main as freeze, require_coverage, snapshot_path
from tools.validate_corpus import compare as compare_reports, sweep
from tools.verify_release import verify

ROOT = Path(__file__).resolve().parents[1]


def test_corpus_loader_cannot_label_one_runtime_as_another_revision(tmp_path):
    demo.write_demo(tmp_path)
    md, bp = find_game_files(tmp_path)
    before = list(sys.path)
    assert load(ROOT, md, bp).meta.methods
    assert sys.path == before
    other = tmp_path / 'checkout'
    (other / 'il2cpp').mkdir(parents=True)
    (other / 'il2cpp/__init__.py').touch()
    (other / 'il2cpp/cli.py').touch()
    with pytest.raises(SystemExit, match='source'):
        load(other, md, bp)
    assert sys.path == before


def test_stale_scan_never_compares_different_methods_or_literal_text(tmp_path):
    from tools.scan_stale import scan
    source = tmp_path / 'Sample.cs'
    source.write_text('''class Sample {
        void M() {
            this.count = this.count + 1;
            Log("this.count + 1");
            // Again(this.count + 1);
            /* this.count + 1; */
        }
        int N() {
            return this.count + 1;
        }
    }''')
    assert scan(source) == 0
    source.write_text('''class Sample {
        int M() {
            this.count = this.count + 1;
            return this.count + 1;
        }
    }''')
    assert scan(source) == 1


def test_interrupted_checkpoint_keeps_the_last_good_file_and_unrelated_drafts(tmp_path):
    target = tmp_path / 'summary.json'
    draft = target.with_suffix('.tmp')
    target.write_bytes(b'complete')
    draft.write_bytes(b'other draft')
    with pytest.raises(OSError, match='interrupted'):
        with replacement_text(target) as stream:
            stream.write('partial')
            raise OSError('interrupted')
    assert target.read_bytes() == b'complete'
    with replacement_text(target) as stream:
        stream.write('finished')
    assert target.read_bytes() == b'finished' and draft.read_bytes() == b'other draft'
    assert set(tmp_path.iterdir()) == {target, draft}


def test_replaceable_checkpoints_reject_hardlinked_logs(tmp_path):
    original = tmp_path / 'source'
    original.write_bytes(b'keep')
    log = tmp_path / 'run.log'
    os.link(original, log)
    with pytest.raises(SystemExit, match='conflicting'):
        with replacement_text(log) as stream:
            stream.write('bad')
    assert original.read_bytes() == log.read_bytes() == b'keep'


def test_corpus_tail_tracing_and_scope(tmp_path, monkeypatch):
    monkeypatch.setenv('PYTHONHASHSEED', '0')
    image, name, field, methods = demo.TYPES[0]
    # A direct tail jump from offset 0x50 back to StartingScore.
    jump = ('Forward', demo.INT, (), True, 'e9 abffffff')
    monkeypatch.setattr(demo, 'TYPES', ((image, name, field, methods + (jump,)), *demo.TYPES[1:]))
    demo.write_demo(tmp_path)
    md, bp = find_game_files(tmp_path)
    report = tmp_path / 'sweep.json'
    args = NS(source=ROOT, metadata=md, binary=bp, report=report, only='Missing')
    original = Lifter._tail_method_args
    with pytest.raises(SystemExit, match='no assembly'):
        sweep(args)
    assert not report.exists()
    args.only = ' Assembly-CSharp, Demo.Clock '
    assert sweep(args) == 0
    assert Lifter._tail_method_args is original
    result = json.loads(report.read_text())
    assert result['methods'] == 10 and result['crashes'] == 0
    require_coverage(report, result, [0, 5, 9])
    args.only = ' Demo.Clock '
    with pytest.raises(SystemExit, match='conflicting'):
        sweep(args)
    assert json.loads(report.read_text()) == result
    args.report = report = tmp_path / 'clock.json'
    assert sweep(args) == 0
    result = json.loads(report.read_text())
    assert result['methods'] == 2
    with pytest.raises(SystemExit, match='cover'):
        require_coverage(report, result, [0])
    with gzip.open(tmp_path / result['method_manifest'], 'rt') as stream:
        assert [json.loads(line)['mi'] for line in stream] == [8, 9]


def test_freeze_rejects_empty_sweep_before_loading_any_fixture(tmp_path, monkeypatch):
    monkeypatch.setenv('PYTHONHASHSEED', '0')
    empty = tmp_path / 'empty.json'
    empty.write_text('{"methods": 0, "crashes": 0}')
    gate = tmp_path / 'gate.json'
    gate.write_text('{"bad_files": 0, "files": 1, "errors": 0, "missing": 0}')
    target = tmp_path / 'snap.json'
    monkeypatch.setattr(sys, 'argv', ['make_goldens', '--sweep-report', str(empty),
                                     '--parse-report', str(gate), '--metadata', 'unused',
                                     '--binary', 'unused2', '--output', str(target)])
    with pytest.raises(SystemExit, match='clean direct sweep'):
        freeze()
    assert not target.exists()


@pytest.mark.skipif(not shutil.which('git'), reason='Git required')
def test_full_snapshot_needs_explicit_untracked_ignored_destination(tmp_path):
    with pytest.raises(SystemExit, match='explicit'):
        snapshot_path(None, True)
    with pytest.raises(SystemExit):
        snapshot_path(ROOT / 'tests/goldens.json', True)
    with pytest.raises(SystemExit):
        snapshot_path(ROOT / 'pytest.ini', True)
    subprocess.run(['git', 'init', '-q'], cwd=tmp_path, check=True)
    saved = tmp_path / 'tracked.json'
    saved.write_text('pins')
    subprocess.run(['git', 'add', 'tracked.json'], cwd=tmp_path, check=True)
    (tmp_path / '.gitignore').write_text('*.json\n')
    with pytest.raises(SystemExit, match='untracked'):
        snapshot_path(saved, True)
    out = tmp_path / 'review' / 'full.json'
    assert snapshot_path(out, True) == out
    assert not out.exists() and saved.read_text() == 'pins'


def test_verify_requires_well_formed_nonempty_manifest(tmp_path):
    manifest = tmp_path / 'SHA256SUMS.txt'
    for bad in ('', '  \n', 'bad'):
        manifest.write_text(bad)
        assert verify(tmp_path)[1]


def test_release_paths_are_unique_relative_regular_files(tmp_path):
    import hashlib
    path = tmp_path / 'sample.txt'
    path.write_bytes(b'test')
    manifest = tmp_path / 'SHA256SUMS.txt'
    digest = hashlib.sha256(b'test').hexdigest()
    manifest.write_text(f'{digest}  sample.txt\n')
    assert verify(tmp_path) == (1, [])
    for name in ('./sample.txt', str(path), '../' + tmp_path.name + '/sample.txt'):
        manifest.write_text(f'{digest}  sample.txt\n{digest}  {name}\n')
        assert verify(tmp_path)[1]
    manifest.write_text(f'{digest}  {path}\n')
    assert verify(tmp_path)[1]


@pytest.mark.parametrize('problem', ['duplicate', 'malformed', 'failed', 'bad_type', 'nonrow'])
def test_coverage_rejects_invalid_rows_even_when_count_and_selected_ids_match(tmp_path, problem):
    manifest = tmp_path / 'sample.gz'
    row = dict(mi=7, sha256='0'*64)
    bad = {'duplicate': row, 'malformed': dict(mi=9, sha256='invalid'),
            'failed': dict(mi=9, exception='failed'), 'bad_type': dict(mi=9, sha256=1),
            'nonrow': None}[problem]
    with gzip.open(manifest, 'wt') as output:
        for item in (row, bad):
            output.write(json.dumps(item) + '\n')
    with pytest.raises(SystemExit):
        require_coverage(tmp_path/'report.json', {'methods': 2, 'method_manifest': manifest.name}, [7])


def test_comparing_reports_cannot_replace_their_method_manifest(tmp_path):
    report = tmp_path / 'sample.json'
    manifest = tmp_path / 'sample.methods.jsonl.gz'
    report.write_text(json.dumps({'method_manifest': manifest.name, 'metadata_sha256': 'md',
                                  'binary_sha256': 'bin', 'methods': 1}))
    with gzip.open(manifest, 'wt') as output:
        output.write(json.dumps(dict(mi=1, sha256='a'*64)) + '\n')
    before = manifest.read_bytes()
    with pytest.raises(SystemExit):
        compare_reports(NS(before=report, after=report, report=manifest))
    assert manifest.read_bytes() == before


def test_existing_sidecars_are_checked_before_starting_a_sweep(tmp_path, monkeypatch):
    monkeypatch.setenv('PYTHONHASHSEED', '0')
    demo.write_demo(tmp_path)
    md, bp = find_game_files(tmp_path)
    report = tmp_path / 'sweep.json'
    sidecar = report.with_suffix('.tail-args.jsonl.gz')
    sidecar.write_bytes(b'saved')
    with pytest.raises(SystemExit, match='conflicting'):
        sweep(NS(source=ROOT, metadata=md, binary=bp, report=report, only=None))
    assert sidecar.read_bytes() == b'saved'
    assert not report.exists() and not report.with_suffix('.methods.jsonl.gz').exists()


def test_inspection_requires_every_selection_and_protects_the_fixture(tmp_path, monkeypatch):
    demo.write_demo(tmp_path)
    md, bp = find_game_files(tmp_path)
    saved = Path(md).read_bytes()
    cmd = ['inspect_methods', '--metadata', md, '--binary', bp]
    output = tmp_path / 'local.full.json'
    for mi, dst in [(['0'], md), (['0', '99999'], str(output))]:
        monkeypatch.setattr(sys, 'argv', cmd + ['--mi', *mi, '--save', dst])
        with pytest.raises(SystemExit):
            inspect_methods.main()
    assert Path(md).read_bytes() == saved and not output.exists()
    monkeypatch.setattr(sys, 'argv', cmd + ['--mi', '0', '--save', str(output)])
    inspect_methods.main()
    assert [r['mi'] for r in json.loads(output.read_text(encoding='utf-8'))] == [0]


def test_gated_snapshot_must_still_match_the_swept_method(tmp_path, monkeypatch):
    monkeypatch.setenv('PYTHONHASHSEED', '0')
    demo.write_demo(tmp_path)
    md, bp = find_game_files(tmp_path)
    report = tmp_path / 'sweep.json'
    assert sweep(NS(source=ROOT, metadata=md, binary=bp, report=report, only=None)) == 0
    gate = tmp_path / 'gate.json'
    gate.write_text('{"files": 1, "bad_files": 0, "errors": 0, "missing": 0}')
    output = tmp_path / 'frozen.json'
    monkeypatch.setattr(sys, 'argv', ['make_goldens', '--sweep-report', str(report),
                                     '--parse-report', str(gate), '--metadata', str(md),
                                     '--binary', str(bp), '--focus-indices', '0', '--count', '1',
                                     '--output', str(output)])
    manifest = report.with_suffix('.methods.jsonl.gz')
    with gzip.open(manifest, 'rt') as stream:
        rows = list(map(json.loads, stream))
    rows[0]['sha256'] = 'b' * 64
    with gzip.open(manifest, 'wt') as stream:
        for row in rows:
            stream.write(json.dumps(row) + '\n')
    with pytest.raises(SystemExit, match='changed'):
        freeze()
    assert not output.exists()


def test_output_comparison_uses_relative_paths_and_bytes(tmp_path):
    before, after = tmp_path / 'before', tmp_path / 'after'
    for tree in (before, after):
        tree.mkdir()
        (tree / 'Same.cs').write_bytes(b'same')
    (before / 'Other.cs').write_bytes(b'old')
    (after / 'Other.cs').write_bytes(b'new')
    (after / 'Added.cs').touch()
    assert compare(before, after) == {'removed': [], 'added': [Path('Added.cs')],
                                      'changed': [Path('Other.cs')]}
    saved = (after / 'Same.cs').stat()
    (after / 'Same.cs').write_bytes(b'diff')
    os.utime(after / 'Same.cs', ns=(saved.st_atime_ns, saved.st_mtime_ns))
    assert compare(before, after)['changed'] == [Path('Other.cs'), Path('Same.cs')]


def test_validation_tools_work_with_a_checkout_before_cli_image_filters(tmp_path, monkeypatch):
    import il2cpp.cli as cli
    monkeypatch.setenv('PYTHONHASHSEED', '0')
    monkeypatch.delattr(cli, 'select_images', raising=False)
    demo.write_demo(tmp_path)
    md, bp = find_game_files(tmp_path)
    report, decls = tmp_path / 'sweep.json', tmp_path / 'decls.txt'
    args = NS(source=ROOT, metadata=md, binary=bp, report=report, only=' Demo.Clock ')
    assert sweep(args) == 0 and json.loads(report.read_bytes())['methods'] == 2
    monkeypatch.setattr(sys, 'argv', ['dump_decls', '--source', str(ROOT), '--metadata', str(md),
                                      '--binary', str(bp), '--out', str(decls), '--only', args.only])
    dump_decls.main()
    text = decls.read_text(encoding='utf8')
    assert 'RoundTimer' in text and 'ScoreBoard' not in text


def test_declaration_dump_keeps_the_full_owner_chain_on_old_and_new_checkouts():
    from tools.dump_decls import nest_parent, owner_path
    rows = [NS(name=f'T{i}', namespace='' if i else 'Demo', nested_start=i, nested_count=int(i<15))
            for i in range(16)]
    meta = NS(typedefs=rows, nested_types=list(range(1,16)))
    for _ in range(2):
        tree = nest_parent(meta)
        assert owner_path(meta, tree, rows[-1], 15) == 'Demo.' + '+'.join(t.name for t in rows)
        meta.nested_owners = tree
    tree[0] = 15
    with pytest.raises(ValueError, match='nested'):
        owner_path(meta, tree, rows[-1], 15)


@pytest.mark.parametrize('tool', ['validate_corpus', 'make_goldens', 'inspect_methods', 'scout_mask_branches', 'dump_decls'])
def test_tools_load_directly_as_modules_without_pythonpath(tool):
    env = dict(os.environ, PYTHONHASHSEED='0')
    env.pop('PYTHONPATH', None)
    result = subprocess.run([sys.executable, '-B', '-S', '-m', 'tools.'+tool, '--help'],
                            env=env, cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0 and 'usage:' in result.stdout, result.stderr


def test_mask_scout_observes_and_restores_the_analyzer_binding(tmp_path, monkeypatch, capsys):
    from il2cpp import low_byte_test
    from il2cpp.dec import analyze
    from synth_x64 import Asm
    from tools import scout_mask_branches

    # The second demo method calls the first, then tests bit 2 of the result.
    owner, *others = demo.TYPES
    methods = list(owner[-1])
    code = Asm(16).sub_rsp(40).raw('31c9').call(0).raw('a804').je('end').raw('ffc0')
    methods[1] = (*methods[1][:-1], code.label('end').raw('4883c428').ret().assemble().hex())
    monkeypatch.setattr(demo, 'TYPES', ((*owner[:-1], methods), *others))
    demo.write_demo(tmp_path)
    md, bp = find_game_files(tmp_path)

    def accepted(lift, test, plan, samples):
        jump, producer, kind, mask = plan
        assert (kind, mask) == (8, 4)
        return jump, f'({samples[producer].text} & {mask})', '0'

    monkeypatch.setattr(low_byte_test, 'predicate', accepted)
    monkeypatch.setattr(analyze, 'predicate', accepted)
    monkeypatch.setattr(sys, 'argv', ['scout_mask_branches', '--metadata', md, '--binary', bp,
                                     '--first', '1', '--stop', '2'])
    scout_mask_branches.main()
    counts = json.loads(capsys.readouterr().out)
    assert counts['candidate_rows'] == counts['applied_rows'] == counts['int'] == 1
    assert analyze.predicate is low_byte_test.predicate is accepted


@pytest.mark.parametrize('content', ['saved', '[]', '{}', '{"methods":[]}', '{"methods":[{"mi":0}]}'])
def test_replace_snapshots_never_replaces_an_unrelated_document(tmp_path, monkeypatch, content):
    monkeypatch.setenv('PYTHONHASHSEED','0')
    demo.write_demo(tmp_path)
    md,bp = find_game_files(tmp_path)
    report, gate, out = [tmp_path/s for s in ('sweep.json','gate.json','saved.json')]
    assert sweep(NS(source=ROOT, metadata=md, binary=bp, report=report, only=None)) == 0
    gate.write_text('{"files": 1, "bad_files": 0, "errors": 0, "missing": 0}')
    out.write_text(content)
    monkeypatch.setattr(sys, 'argv', ['make_goldens', '--sweep-report', str(report), '--parse-report', str(gate),
                                     '--metadata', md, '--binary', bp, '--focus-indices', '0', '--count', '1',
                                     '--output', str(out), '--replace'])
    with pytest.raises(SystemExit, match='snapshot'):
        freeze()
    assert out.read_text() == content


def test_replacement_keeps_verified_snapshot_identity(tmp_path, monkeypatch):
    monkeypatch.setenv('PYTHONHASHSEED','0')
    demo.write_demo(tmp_path)
    md,bp = find_game_files(tmp_path)
    report, gate, out = [tmp_path/s for s in ('sweep.json','gate.json','saved.json')]
    assert sweep(NS(source=ROOT, metadata=md, binary=bp, report=report, only=None)) == 0
    gate.write_text('{"files": 1, "bad_files": 0, "errors": 0, "missing": 0}')
    argv = ['make_goldens', '--sweep-report', str(report), '--parse-report', str(gate),
            '--metadata', md, '--binary', bp, '--count', '2', '--output', str(out)]
    monkeypatch.setattr(sys, 'argv', argv)
    freeze()
    spread = json.loads(out.read_bytes())
    assert spread['focus_indices'] == []
    assert [m['mi'] for m in spread['methods']] == [0, 8]
    monkeypatch.setattr(sys, 'argv', argv+['--replace','--focus-indices','3'])
    freeze()
    data = json.loads(out.read_bytes())
    monkeypatch.setattr(sys, 'argv', argv+['--replace','--description','replacement'])
    freeze()
    result = json.loads(out.read_bytes())
    assert data['methods'] == result['methods'] and result['focus_indices'] == [3]
    assert result['description'].startswith('replacement')


@pytest.mark.parametrize('body,metric', [
    (['{'],'brace_unclosed'), (['}'],'brace_underflow'), (['F(, x);'],'empty_args'),
    (['goto L_a;'],'dangling_gotos'), (['goto L_c;','{ L_c: ; }'],'into_block_gotos'),
    (['L_ae: ;', 'L_ae: ;'],'duplicate_labels'),
])
def test_structural_failures_are_recorded_but_cannot_gate_a_snapshot(tmp_path, monkeypatch, body, metric):
    from il2cpp import Decompiler
    monkeypatch.setenv('PYTHONHASHSEED','0')
    demo.write_demo(tmp_path)
    md,bp = find_game_files(tmp_path)
    report=tmp_path/'report.json'
    original=Decompiler.lift_method
    monkeypatch.setattr(Decompiler,'lift_method',lambda self,m,td: body if m.index==1 else original(self,m,td))
    assert sweep(NS(source=ROOT, metadata=md, binary=bp, report=report, only=None))==1
    data=json.loads(report.read_bytes())
    assert data['crashes']==0 and data['totals'][metric]==1
    with pytest.raises(SystemExit,match='invalid|Invalid|structural'):
        require_coverage(report, data, [0])


def test_snapshot_changed_during_lifting_is_preserved(tmp_path, monkeypatch):
    from il2cpp import Decompiler
    monkeypatch.setenv('PYTHONHASHSEED','0')
    demo.write_demo(tmp_path)
    md,bp = find_game_files(tmp_path)
    report,gate,out=[tmp_path/s for s in ('sweep.json','gate.json','saved.json')]
    assert sweep(NS(source=ROOT, metadata=md, binary=bp, report=report, only=None))==0
    gate.write_text('{"files":1,"bad_files":0,"errors":0,"missing":0}')
    argv=['make_goldens','--sweep-report',str(report),'--parse-report',str(gate),'--metadata',md,
          '--binary',bp,'--count','1','--focus-indices','0','--output',str(out)]
    monkeypatch.setattr(sys,'argv',argv)
    freeze()
    revised=json.loads(out.read_bytes())
    revised['description']='A concurrent edit'
    lift=Decompiler.lift_method
    def change(self,m,td):
        out.write_text(json.dumps(revised),encoding='utf8')
        return lift(self,m,td)
    monkeypatch.setattr(Decompiler,'lift_method',change)
    monkeypatch.setattr(sys,'argv',argv+['--replace'])
    with pytest.raises(SystemExit,match='changed'):
        freeze()
    assert json.loads(out.read_bytes())==revised
