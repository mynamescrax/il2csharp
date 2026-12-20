"""A shared owner and value do not prove two native stores are one operation."""
import pytest

from il2cpp import Decompiler, Lifter, demo
from il2cpp.cli import _load_runtime, find_game_files


@pytest.mark.parametrize('raw', [
    'typeof(V3).__static_fields + 0x10', '*(typeof(V3).__static_fields + 0x10)',
    '((byte*)typeof(V3).__static_fields + 0x10)[0]', 'typeof(V3).__static_fields',
])
@pytest.mark.parametrize('value', ['Next()', 'v'])
def test_independent_static_stores_survive_structuring(raw, value, tmp_path):
    demo.write_demo(tmp_path)
    meta, il = _load_runtime(*find_game_files(tmp_path), False)
    dec = Decompiler(Lifter(il))
    before = dec._structure

    def inject(blocks, bmap, method):
        blocks[0].stmts[:] = [f'typeof(V3).zeroVector = {value};', 'Observe();', f'{raw} = {value};']
        return before(blocks, bmap, method)

    dec._structure = inject
    text = '\n'.join(dec.lift_method(meta.methods[1], meta.typedefs[0]))
    store = f' = {value};'
    assert text.count(store) == 2 and text.index(store) < text.index('Observe()') < text.rindex(store)
