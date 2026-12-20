"""`tools/goldens_hash_only.py` keeps the pins and drops the game text."""
import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from goldens_hash_only import hash_only  # noqa: E402


def test_hash_only_replaces_bodies_and_keeps_pins():
    body = ["object obj1 = 1;", "return;"]
    data = {"description": "x", "metadata_sha256": "m", "binary_sha256": "b",
            "focus_indices": [1],
            "methods": [{"mi": 1, "va": "0x10", "type": "T", "name": "M",
                         "body": body}]}
    out = hash_only(data)
    snap = out["methods"][0]
    assert "body" not in snap
    assert snap["body_sha256"] == hashlib.sha256(
        "\n".join(body).encode("utf-8")).hexdigest()
    assert snap["body_lines"] == 2
    assert (snap["mi"], snap["va"], snap["type"], snap["name"]) == \
        (1, "0x10", "T", "M")
    assert out["focus_indices"] == [1]
    assert out["metadata_sha256"] == "m"
    assert out["binary_sha256"] == "b"
    assert "hash-only" in out["description"]
    # the input document is not mutated
    assert data["methods"][0]["body"] == body


def test_hash_only_does_not_copy_unrecognized_source_or_assembly_fields():
    source = {'description':'check', 'source_sha256':{'code.py':'f'*64}, 'full':'private',
              'methods':[{'mi':3, 'name':'Run', 'type':'T', 'va':'0x145',
                          'body':['return 42;'], 'asm':['private'], 'notes':{'full':'private'}}]}
    public = hash_only(source)
    assert 'private' not in repr(public)
    assert public['source_sha256'] == source['source_sha256']
    assert hash_only(public) == public


def test_hash_only_rejects_ambiguous_or_malformed_body_data():
    import pytest
    good = dict(mi=3, name='M', type='T', va='0x140', body=['return 1;'])
    for rows in ([good,good], [dict(good,body='private')], [dict(good,body=[{}])],
                 [dict(mi=3,body_sha256='raw source')],[dict(good,name=['private'])],
                 [dict(good,mi=True)], [dict(mi=4,body_sha256='a'*64,body_lines=['private'])]):
        with pytest.raises(ValueError):
            hash_only({'methods':rows})
    for extra in ({'focus_indices': [{'body':[]}]}, {'metadata_sha256': ['private']},
                  {'source_sha256': {'A.py': ['private']}}):
        with pytest.raises(ValueError):
            hash_only(dict(methods=[good], **extra))
