from il2cpp.prelude import *  # noqa: F401,F403
import json
from pathlib import Path
from il2cpp.binary import body_backend_error, load_binary
from il2cpp.emitter import Emitter
from il2cpp.headers import HeaderEmitter
from il2cpp.metadata import Metadata
from il2cpp.runtime.core import Il2Cpp

def find_game_files(path=None, *, metadata=None, binary=None):
    """Discover one unambiguous pair; explicit files always take priority.

    Directory targets are a boundary: never pair them with a parent game's
    binary. Direct metadata files may use the standard Unity ancestor layout.
    Discovery reads directories only and never executes the native binary.
    """
    def explicit(value, label):
        if value is None:
            return None
        value = os.path.abspath(os.fspath(value))
        if not os.path.isfile(value):
            raise ValueError('%s file does not exist: %s' % (label, value))
        return value

    def pick(paths, label, flag):
        paths = sorted(set(paths))
        if len(paths) > 1:
            raise ValueError('multiple %s files found; select one with %s: %s' % (
                label, flag, ', '.join(paths)))
        return paths[0] if paths else None

    gmd, bp = explicit(metadata, 'metadata'), explicit(binary, 'binary')
    root = None
    if path is not None:
        target = os.path.abspath(os.fspath(path))
        if os.path.isdir(target):
            root = target
        elif os.path.isfile(target):
            if os.path.basename(target).casefold() == 'global-metadata.dat' or target == gmd:
                gmd = gmd or target
            else:
                bp = bp or target
        elif not (gmd or bp):
            return None, None
    if gmd and bp:
        return gmd, bp
    if root is None:
        root = os.path.dirname(bp or gmd) if bp or gmd else None
        if root and gmd and not bp:
            # .../<Game>_Data/il2cpp_data/Metadata/global-metadata.dat
            parent = os.path.dirname(root)
            data_dir = os.path.dirname(parent)
            if os.path.basename(root).casefold() == 'metadata' and \
                    os.path.basename(parent).casefold() == 'il2cpp_data' and \
                    os.path.basename(data_dir).casefold().endswith('_data'):
                root = os.path.dirname(data_dir)
    if root is None:
        return gmd, bp
    metadata_files, binaries = [], []
    for directory, _, files in os.walk(root):
        for name in files:
            lower = name.casefold()
            if not gmd and lower == 'global-metadata.dat':
                metadata_files.append(os.path.join(directory, name))
            elif not bp and lower in ('gameassembly.dll', 'libil2cpp.so'):
                binaries.append(os.path.join(directory, name))
    return (gmd or pick(metadata_files, 'metadata', '--metadata'),
            bp or pick(binaries, 'binary', '--binary'))


# -- assembly emission ---------------------------------------------------

_W = {}


def _load_runtime(gmd, bp, verbose):
    """Load the same runtime for workers and offline validation."""
    meta = Metadata(gmd)
    bin_ = load_binary(bp)
    if bin_ is None:
        raise ValueError('unsupported binary format')
    return meta, _resolve_runtime(meta, bin_, verbose)


def _resolve_runtime(meta, bin_, verbose):
    il = Il2Cpp(meta, bin_)
    il.verbose = verbose
    il.assign_images()
    il.find_registrations()
    il.resolve_method_addrs()
    getattr(il, '_mod_ptr_cache', {}).clear()
    return il


def _worker_init(gmd, bp, out_dir, asm_comments, with_bodies, max_methods,
                 verbose, type_filter, publicize=False, raw_addr=False):
    """One runtime and one Emitter per worker process, reused for every
    image that process is handed (the load costs ~4 s, an image ~12 s)."""
    meta, il = _load_runtime(gmd, bp, verbose)
    _W.clear()
    _W['meta'] = meta
    _W['em'] = Emitter(il, out_dir, asm_comments=asm_comments,
                       with_bodies=with_bodies, max_methods=max_methods,
                       verbose=verbose, type_filter=type_filter,
                       publicize=publicize, raw_addr=raw_addr)


def _auto_workers():
    """Default width for `--workers 0`: half the cores, never more than 8.

    Both reasons are real. Memory: a worker holding a live runtime sits at
    423 MB resident after the load and 581 MB after the four heaviest
    assemblies, peaking at 672-783 MB, so twelve workers is ~8 GB of peak
    working set -- enough to die beside anything else running, which is
    what a 12-worker run did here. Politeness: a promotion build is not
    the only thing on the machine, and taking every core starves whatever
    else is running. An explicit `--workers N` still overrides this.
    """
    return max(1, min(8, (os.cpu_count() or 2) // 2))


def _worker_count(args):
    """Resolve --workers, declining the combinations that cannot hold."""
    if args.workers < 0:
        return 0, '--workers must be >= 0'
    workers = args.workers if args.workers else _auto_workers()
    if workers < 2:
        return 1, None
    # A single-image filter used to force a serial build; the chunked
    # pool slices one image's plan, which is exactly the 100k-body case.
    if args.max_methods is not None:
        # the cap is a whole-build brake; a per-worker cap would lift up
        # to N times the bodies that were asked for
        return 1, '--max-methods is a per-build cap; running --workers 1'
    if getattr(args, 'bodies', None):
        # --bodies is written by the parent's own Emitter; worker bodies
        # live in another process, so a pool would write the empty dict.
        return 1, '--bodies is collected parent-side; running --workers 1'
    return workers, None


# Chunked pool: a worker is handed a contiguous slice of one image's file
# plan, so one huge image no longer sets the wall. ~16 slices per worker over
# the whole build keeps the tail near one slice, and the floor keeps tiny
# builds from becoming one job per type.
_CHUNKS_PER_WORKER = 16
_MIN_CHUNK_WEIGHT = 25


def _chunk_ranges(weights, target):
    """Contiguous `(lo, hi)` ranges over `weights`, in order, covering every
    index once. A range closes as soon as its weight reaches `target`, so a
    single heavy item is its own range and never splits; the last range is
    whatever is left."""
    out = []
    lo = 0
    acc = 0
    for i, w in enumerate(weights):
        acc += w
        if acc >= target:
            out.append((lo, i + 1))
            lo = i + 1
            acc = 0
    if lo < len(weights):
        out.append((lo, len(weights)))
    return out


def _worker_emit_chunk(image_name, lo, hi, expect):
    """Emit files `lo..hi` of one image's plan; report deltas and products.

    The plan is recomputed here (it is a pure function of the metadata) and
    must match the parent's length, or the slice would name different files.
    Returns the per-image products the parent needs for the tail: the
    `sub_<va>` VAs this slice referenced and whether `--raw-addr` fired.
    """
    em, meta = _W['em'], _W['meta']
    res = {'files': 0, 'lifted': 0, 'failed': 0, 'fallbacks': 0,
           'emit_failed': 0, 'subs': [], 'raw': False,
           'lifter': em.lifter is not None, 'error': None}
    img = next((i for i in meta.images if i.name == image_name), None)
    if img is None:
        res['error'] = 'image not found in metadata'
        return res
    plans = _W.setdefault('plans', {})
    plan = plans.get(image_name)
    if plan is None:
        plan = plans[image_name] = em._plan_top_files(img)
    if len(plan) != expect or not 0 <= lo < hi <= expect:
        res['error'] = 'file plan mismatch: worker %d files, parent %d, range [%d, %d)' % (
            len(plan), expect, lo, hi)
        return res
    before = (em.lifted, em.failed, em.fallbacks, em.emit_failed)
    subs = set()
    raw_any = False
    try:
        for td, base in plan[lo:hi]:
            s, raw = em._emit_one_top(td, img, base)
            subs |= s
            raw_any = raw_any or raw
            res['files'] += 1
    except Exception as ex:
        res['error'] = '%s: %s' % (type(ex).__name__, ex)
    after = (em.lifted, em.failed, em.fallbacks, em.emit_failed)
    res['lifted'] = after[0] - before[0]
    res['failed'] = after[1] - before[1]
    res['fallbacks'] = after[2] - before[2]
    res['emit_failed'] = after[3] - before[3]
    res['subs'] = sorted(subs)
    res['raw'] = raw_any
    return res


def _emit_pool_by_chunk(images, em, args, gmd, bp, workers, quiet, t0):
    """Slices of every image across worker processes.

    Per-file emission reads nothing another file wrote; the three products
    that live outside a type file (the `sub_<va>` stub class, the
    `--raw-addr` helper, the .csproj) are written once per image here, in
    the parent, from the union of what the slices return. Counters are
    summed per image in metadata order, so the log matches the serial one.
    """
    from concurrent.futures import ProcessPoolExecutor
    initargs = (gmd, bp, args.out, args.asm, not args.decls_only,
                args.max_methods, args.verbose, args.types,
                getattr(args, 'publicize', False),
                getattr(args, 'raw_addr', False))
    weights = {img.name: [em._top_weight(td) for td, _ in em._plan_top_files(img)] for img in images}
    total_w = sum(map(sum, weights.values()))
    target = max(_MIN_CHUNK_WEIGHT, total_w // (workers * _CHUNKS_PER_WORKER))
    jobs = []
    ranges = {}
    for idx, img in enumerate(images):
        ws = weights.pop(img.name)
        ranges[img.name] = _chunk_ranges(ws, target)
        for k, (lo, hi) in enumerate(ranges[img.name]):
            jobs.append((-sum(ws[lo:hi]), idx, k, img.name, lo, hi, len(ws)))
    jobs.sort()         # heaviest slice first; ties keep image/slice order
    if not quiet:
        print('workers: %d processes | %d images | %d slices' % (
            workers, len(images), len(jobs)), flush=True)
    total = {'files': 0, 'lifted': 0, 'failed': 0, 'fallbacks': 0,
             'emit_failed': 0, 'lifter': True, 'errors': []}
    with ProcessPoolExecutor(max_workers=workers, initializer=_worker_init,
                             initargs=initargs) as pool:
        futures = {(name, k): pool.submit(_worker_emit_chunk, name, lo, hi, n)
                   for (_w, _idx, k, name, lo, hi, n) in jobs}
        for img in images:          # report in metadata order, like serial
            files = lifted = failed = fallbacks = emit_failed = 0
            subs = set()
            raw_any = False
            error = None
            for k in range(len(ranges[img.name])):
                try:
                    r = futures.pop((img.name, k)).result()
                except Exception as ex:
                    error = error or '%s: %s' % (type(ex).__name__, ex)
                    continue
                error = error or r['error']
                files += r['files']
                lifted += r['lifted']
                failed += r['failed']
                fallbacks += r['fallbacks']
                emit_failed += r['emit_failed']
                subs.update(r['subs'])
                raw_any = raw_any or r['raw']
                total['lifter'] = total['lifter'] and r['lifter']
            if error is None:
                try:
                    files += em.write_assembly_tail(img, subs, raw_any)
                except Exception as ex:
                    error = '%s: %s' % (type(ex).__name__, ex)
            if error:
                total['errors'].append('%s: %s' % (img.name, error))
            total['files'] += files
            total['lifted'] += lifted
            total['failed'] += failed
            total['fallbacks'] += fallbacks
            total['emit_failed'] += emit_failed
            if not quiet:
                print('  %-52s %5d types  (%d bodies, %d failed)' % (
                    img.name, files, total['lifted'], total['failed']),
                    flush=True)
    if not quiet:
        print('workers: %d processes | wall %d ms' % (workers, time_ms() - t0),
              flush=True)
    return total


def _emit_assemblies(images, em, args, gmd, bp, *, schedule=None):
    """Emit every image, serially or across worker processes.

    An image owns its output directory, its `__SharedBodyStubs.cs` and its
    `.csproj`, and reads nothing another image wrote, so the tree does not
    depend on the schedule. Returns the serial counters either way.
    """
    quiet = getattr(args, 'quiet', False)
    workers, note = schedule or _worker_count(args)
    if note and not quiet:
        print('note: ' + note)
    t0 = time_ms()
    if workers < 1:
        workers = 1
    if workers == 1:
        total_files = 0
        for img in images:
            n = em.write_assembly_split(img)
            total_files += n
            if not quiet:
                print('  %-52s %5d types  (%d bodies, %d failed)' % (
                    img.name, n, em.lifted, em.failed), flush=True)
        return {'files': total_files, 'lifted': em.lifted,
                'failed': em.failed, 'fallbacks': em.fallbacks,
                'emit_failed': em.emit_failed, 'lifter': em.lifter is not None,
                'errors': []}
    return _emit_pool_by_chunk(images, em, args, gmd, bp, workers, quiet, t0)


def select_images(images, only):
    if only is None:
        return images
    terms = {s.strip().casefold() for s in only.split(',') if s.strip()}
    selected, matched = [], set()
    for img in images:
        hits = {t for t in terms if t in img.name.casefold()}
        if hits:
            selected.append(img)
            matched.update(hits)
    if not selected or terms - matched:
        raise ValueError('--only matched no assembly: ' + (', '.join(sorted(terms - matched)) or only))
    return selected


def _check_outputs(args, em, images, gmd, bp):
    """Reserve each assembly subtree and check standalone files before any write."""
    out = Path(args.out).resolve()
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError('choose a new or empty output directory: %s' % out)
    directories = {out / em._asm_paths(img)[0] for img in images}
    if len(directories) != len(images):
        raise ValueError('duplicate assembly output directory')
    paths = [out / 'script.json', out / 'stringliteral.json']
    if args.emit_h:
        paths.append(out / 'il2cpp.h')
    bodies = None
    if args.bodies:
        requested = Path(args.bodies)
        bodies = (out / requested).resolve()
        if not requested.is_absolute() and (requested.anchor or not bodies.is_relative_to(out)):
            raise ValueError('relative --bodies path must stay under the output directory')
        paths.append(out / requested)
    if args.manifest:
        paths.append(Path(args.manifest))
    seen = [Path(gmd).resolve(), Path(bp).resolve()]
    for requested in paths:
        if requested.is_symlink() or requested.exists():
            raise ValueError('output file already exists: %s' % requested)
        path = requested.resolve()
        if (path == out or path in out.parents or path in directories or
                directories.intersection(path.parents) or
                any(parent.is_file() for parent in path.parents)):
            raise ValueError('invalid or reserved output path: %s' % path)
        for other in seen:
            if path == other or path in other.parents or other in path.parents:
                raise ValueError('output path conflicts with %s: %s' % (other, path))
        seen.append(path)
    if args.types is not None and (not args.types or not any(em._plan_top_files(img) for img in images)):
        raise ValueError('--types matched no type: %s' % args.types)
    return str(bodies) if bodies else None


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(
        prog='il2csharp',
        description='IL2CPP -> C# recovery with real (lifted) method bodies.')
    ap.add_argument('target', nargs='?', help='game dir, metadata file, or binary file')
    ap.add_argument('--demo', action='store_true',
                    help='decompile a built-in synthetic x64 sample (no game needed)')
    ap.add_argument('--metadata', help='explicit global-metadata.dat path (renamed files supported)')
    ap.add_argument('--binary', help='explicit GameAssembly.dll / libil2cpp.so path')
    ap.add_argument('-o', '--out', help='new or empty output directory (default: il2csharp_out, '
                    'or il2csharp_out_demo for --demo)')
    ap.add_argument('--only', default=None, help='comma-separated assembly name filters (substring match)')
    ap.add_argument('--types', default=None, help='case-insensitive full type-name substring; nested matches retain the owner file')
    ap.add_argument('--strict', action='store_true', help='return nonzero on body-lifting fallback or missing backend')
    ap.add_argument('--decls-only', action='store_true', help='skip method body lifting')
    ap.add_argument('--asm', action='store_true', help='include native asm comments in bodies')
    ap.add_argument('--publicize', action='store_true',
                    help='emit every declaration public (recompilation aid: bodies read '
                         'private/internal members the way native code does)')
    ap.add_argument('--raw-addr', action='store_true',
                    help='route every `(byte*)E` raw-access base through a declared '
                         '`__addr(E)` helper (recompilation aid: managed bases throw '
                         'instead of failing CS0030)')
    ap.add_argument('--max-methods', type=int, default=None, help='cap lifted bodies (debug)')
    ap.add_argument('--workers', type=int, default=1,
                    help='emit assemblies in N worker processes (0 = auto: half the cores, '
                         'max 8). The tree is byte-identical to --workers 1; only the schedule '
                         'changes')
    ap.add_argument('--probe', action='store_true', help='diagnostics only')
    ap.add_argument('--emit-h', action='store_true',
                    help='also emit an il2cpp.h-style C header (Il2CppDumper format)')
    ap.add_argument('-v', '--verbose', action='store_true')
    ap.add_argument('-q', '--quiet', action='store_true',
                    help='suppress progress; still prints errors and --json')
    ap.add_argument('--json', action='store_true',
                    help='print a one-line JSON summary on stdout')
    ap.add_argument('--manifest', metavar='FILE',
                    help='write the same JSON summary to a new file')
    ap.add_argument('--bodies', nargs='?', const='bodies.json', metavar='FILE',
                    help='write address-keyed C# bodies to a new file for Sunshine --rival '
                         '(default: <out>/bodies.json)')
    args = ap.parse_args(argv[1:])
    args.quiet = args.quiet or args.json
    if args.bodies == '' or args.manifest == '':
        ap.error('--bodies and --manifest require nonempty filenames')

    if args.max_methods is not None and args.max_methods < 0:
        ap.error('--max-methods must be nonnegative')
    if args.workers < 0:
        ap.error('--workers must be >= 0 (0 picks half the cores, max 8)')
    if args.probe and (args.asm or args.bodies or args.emit_h):
        ap.error('--probe cannot emit --asm, --bodies or --emit-h')
    if args.decls_only and (args.asm or args.bodies):
        ap.error('--asm and --bodies require body lifting')
    if args.types is not None:
        args.types = args.types.strip()
    if args.out is None:
        args.out = 'il2csharp_out_demo' if args.demo else 'il2csharp_out'
    if args.demo:
        if args.target or args.metadata or args.binary:
            ap.error('--demo cannot be combined with a target, --metadata or --binary')
        from tempfile import TemporaryDirectory
        from il2cpp.demo import write_demo
        with TemporaryDirectory(prefix='il2csharp-demo-') as root:
            write_demo(root)
            args.target = root
            if not args.quiet:
                print('demo: synthetic Win64 score board and round timer')
            return _run(args)
    if not args.target and not (args.metadata and args.binary):
        ap.error('provide a target or both --metadata and --binary, or try --demo')
    return _run(args)


def _run(args):
    def error(*parts):
        print('error:', *parts, file=sys.stderr if args.json else sys.stdout)
        return 1

    try:
        gmd, bp = find_game_files(args.target, metadata=args.metadata, binary=args.binary)
    except (OSError, ValueError) as ex:
        return error(ex)
    if not gmd:
        return error('could not locate global-metadata.dat under', args.target)
    def say(*parts):
        if not args.quiet:
            print(*parts)
    say('metadata:', gmd)
    say('binary  :', bp)
    try:
        meta = Metadata(gmd)
    except (OSError, ValueError, struct.error) as ex:
        return error('could not read metadata:', ex)
    say('metadata v%d | %d types | %d methods | %d images | %d string literals' % (
        meta.version, len(meta.typedefs), len(meta.methods), len(meta.images),
        len(meta.string_literals)))
    if not bp:
        return error('no binary found (need GameAssembly.dll / libil2cpp.so)')
    try:
        bin_ = load_binary(bp)
    except (OSError, ValueError, struct.error) as ex:
        return error('could not read binary:', ex)
    if bin_ is None:
        return error('unsupported binary format')
    if not (args.probe or args.decls_only):
        reason = body_backend_error(bin_)
        if reason:
            return error('%s; use --decls-only or --probe' % reason)
    say('binary loaded: %d sections, %d exports%s' % (len(bin_.sections), len(bin_.exports), (' | relocs: %d' % bin_.reloc_applied) if getattr(bin_, 'reloc_applied', 0) else ''))
    t0 = time_ms()
    try:
        il = _resolve_runtime(meta, bin_, args.verbose)
    except (OSError, ValueError, IndexError, KeyError, struct.error,
            RuntimeError) as ex:
        return error('could not read code/metadata registrations:', ex)
    n_addr = sum(1 for m in meta.methods if m.addr)
    say('registrations ok | %d/%d methods have native code | %d ms' % (
        n_addr, len(meta.methods), time_ms() - t0))

    try:
        if args.probe:
            modules = {name: mod.method_pointer_count for name, mod in sorted(il.modules.items())}
            summary = dict(metadata_version=meta.version, types=len(meta.typedefs),
                           methods=len(meta.methods), native_methods=n_addr, modules=modules)
            _write_summary(args, summary, say)
            if not args.json:
                for name, count in modules.items():
                    print('  %-50s methods=%d' % (name, count))
            return 0
        return _write_outputs(args, il, gmd, bp, say)
    except (OSError, ValueError) as ex:
        return error(ex)


def _write_summary(args, summary, say):
    if args.manifest:
        os.makedirs(os.path.dirname(os.path.abspath(args.manifest)) or '.', exist_ok=True)
        with open(args.manifest, 'x', encoding='utf-8') as fh:
            json.dump(summary, fh, indent=1)
        say('manifest:', os.path.abspath(args.manifest))
    if args.json:
        print(json.dumps(summary, separators=(',', ':')))


def _write_outputs(args, il, gmd, bp, say):
    images = select_images(il.meta.images, args.only)
    schedule = _worker_count(args)
    # the parent keeps an Emitter for the two whole-tree files; with a pool
    # running it needs no Lifter of its own
    em = Emitter(il, args.out, asm_comments=args.asm,
                 with_bodies=not args.decls_only and schedule[0] == 1,
                 max_methods=args.max_methods, verbose=args.verbose,
                 type_filter=args.types, publicize=args.publicize,
                 raw_addr=args.raw_addr, collect_bodies=bool(args.bodies))
    bodies_path = _check_outputs(args, em, images, gmd, bp)
    os.makedirs(args.out, exist_ok=True)
    if args.emit_h:
        t0 = time_ms()
        hpath = os.path.join(args.out, 'il2cpp.h')
        n_types = HeaderEmitter(il, hpath).write()
        say('il2cpp.h: %d types in %d ms -> %s' % (n_types, time_ms() - t0, hpath))
    t0 = time_ms()
    stats = _emit_assemblies(images, em, args, gmd, bp, schedule=schedule)
    em.write_script_json(os.path.join(args.out, 'script.json'))
    em.write_string_literals(os.path.join(args.out, 'stringliteral.json'))
    for err in stats['errors']:
        print('error:', err, file=sys.stderr if args.json else sys.stdout)
    if bodies_path:
        os.makedirs(os.path.dirname(bodies_path), exist_ok=True)
        em.write_bodies(bodies_path)
        say('bodies: %d -> %s' % (len(em.bodies), bodies_path))
    elapsed = time_ms() - t0
    summary = {
        'out': os.path.abspath(args.out),
        'files': stats['files'],
        'lifted': stats['lifted'],
        'failed': stats['failed'],
        'fallbacks': stats['fallbacks'],
        'emit_failed': stats['emit_failed'],
        'ms': elapsed,
        'bodies': os.path.abspath(bodies_path) if bodies_path else None,
    }
    if getattr(em, 'body_conflicts', None):
        summary['ambiguous_bodies'] = len(em.body_conflicts)
    if stats['errors']:
        summary['errors'] = stats['errors']
    say('done: %d type files in %d ms | bodies lifted: %d, failed: %d | '
        'structured fallbacks: %d, type emit failures: %d' % (
        stats['files'], elapsed, stats['lifted'], stats['failed'],
        stats['fallbacks'], stats['emit_failed']))
    _write_summary(args, summary, say)
    failed = bool(stats['failed'] or stats['emit_failed'] or stats['errors'])
    if args.strict and not args.decls_only:
        failed = failed or bool(stats['fallbacks']) or not stats['lifter']
    return 1 if failed else 0


def time_ms():
    import time
    return time.monotonic_ns() // 1_000_000

if __name__ == '__main__':
    sys.exit(main(sys.argv))
