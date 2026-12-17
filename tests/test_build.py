"""Unit tests for the parts that do not need the network.

The extraction itself is exercised by `tests/test_integration.py`, which is skipped unless
DUCKOVERTURE_NETWORK_TESTS=1 — pulling from S3 in CI is slow and flaky.
"""
import json
import re

import pytest

from duckoverture import TYPES, THEMES, resolve
from duckoverture.build import _load_boundary, _connect


def test_catalogue_is_complete():
    assert len(TYPES) == 15
    assert THEMES == ["addresses", "base", "buildings", "divisions", "places", "transportation"]
    assert {t.type for t in TYPES} >= {"segment", "connector", "building", "place", "address"}


def test_table_and_url():
    seg = next(t for t in TYPES if t.type == "segment")
    assert seg.table == "transportation.segment"
    url = seg.url("2026-07-22.0")
    assert url.endswith("theme=transportation/type=segment/*")
    assert "2026-07-22.0" in url


def test_resolve_all_by_default():
    assert len(resolve(None)) == 15
    assert len(resolve([])) == 15


def test_resolve_by_type_and_theme():
    assert [t.table for t in resolve(["segment"])] == ["transportation.segment"]
    # a theme selects every type in it
    assert {t.table for t in resolve(["buildings"])} == {"buildings.building",
                                                        "buildings.building_part"}
    # mixing is fine, and no duplicates when both match
    assert len(resolve(["transportation", "segment"])) == 2


def test_resolve_rejects_unknown():
    with pytest.raises(ValueError, match="unknown type/theme"):
        resolve(["not_a_theme"])


@pytest.mark.parametrize("wrapper", ["geometry", "feature", "featurecollection"])
def test_boundary_accepts_every_geojson_shape(tmp_path, wrapper):
    poly = {"type": "Polygon", "coordinates": [[[0, 0], [0, 2], [3, 2], [3, 0], [0, 0]]]}
    doc = {
        "geometry": poly,
        "feature": {"type": "Feature", "properties": {}, "geometry": poly},
        "featurecollection": {"type": "FeatureCollection",
                              "features": [{"type": "Feature", "properties": {},
                                            "geometry": poly}]},
    }[wrapper]
    p = tmp_path / "b.geojson"
    p.write_text(json.dumps(doc))
    con = _connect(tmp_path / "out.duckdb")
    assert _load_boundary(con, p) == (0.0, 0.0, 3.0, 2.0)
    con.close()


def test_boundary_unions_multiple_features(tmp_path):
    """Two disjoint squares -> one boundary whose bbox spans both."""
    def sq(x):
        return {"type": "Polygon",
                "coordinates": [[[x, 0], [x, 1], [x + 1, 1], [x + 1, 0], [x, 0]]]}
    p = tmp_path / "b.geojson"
    p.write_text(json.dumps({"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {}, "geometry": sq(0)},
        {"type": "Feature", "properties": {}, "geometry": sq(5)}]}))
    con = _connect(tmp_path / "out.duckdb")
    assert _load_boundary(con, p) == (0.0, 0.0, 6.0, 1.0)
    con.close()


def test_default_output_goes_to_viz_dir(tmp_path):
    """Maps are outputs, not data — they must not land in data/."""
    from duckoverture.viz import default_output
    # a db inside data/ -> sibling viz/
    assert default_output(tmp_path / "data" / "sodermalm.duckdb") == tmp_path / "viz" / "sodermalm.html"
    # a db anywhere else -> viz/ beside it
    assert default_output(tmp_path / "sodermalm.duckdb") == tmp_path / "viz" / "sodermalm.html"


# --- release check and failure handling (offline: S3 listing and downloads are faked) ---------

import duckdb
from click.testing import CliRunner

import importlib

# `duckoverture.build` the attribute is the build() function (re-exported in __init__),
# so `import duckoverture.build as b` gives the function, not the module.
b = importlib.import_module("duckoverture.build")
from duckoverture.cli import cli

LISTING = """<?xml version="1.0" encoding="UTF-8"?><ListBucketResult>
<CommonPrefixes><Prefix>release/2026-11-18.0/</Prefix></CommonPrefixes>
<CommonPrefixes><Prefix>release/2026-10-21.0/</Prefix></CommonPrefixes>
<Prefix>release/</Prefix></ListBucketResult>"""


@pytest.fixture
def boundary(tmp_path):
    p = tmp_path / "b.geojson"
    p.write_text(json.dumps({"type": "Polygon",
                             "coordinates": [[[0, 0], [0, 1], [1, 1], [1, 0], [0, 0]]]}))
    return p


def _fail(con, t, release, bbox, clip):
    raise OSError(f'No files found that match the pattern "s3://.../{release}/..."')


def _segment_only(con, t, release, bbox, clip):
    if t.type != "segment":
        _fail(con, t, release, bbox, clip)
    con.execute(f"CREATE SCHEMA IF NOT EXISTS {t.theme}")
    con.execute(f"CREATE OR REPLACE TABLE {t.table} AS SELECT 1 AS x")
    return 1, 0.0


def test_parse_releases_sorts_and_ignores_the_root_prefix():
    assert b._parse_releases(LISTING) == ["2026-10-21.0", "2026-11-18.0"]


def test_default_release_is_a_real_release_name():
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", b.DEFAULT_RELEASE)


def test_missing_release_stops_before_writing(tmp_path, boundary, monkeypatch):
    monkeypatch.setattr(b, "available_releases", lambda: b._parse_releases(LISTING))
    out = tmp_path / "out.duckdb"
    with pytest.raises(ValueError, match="2026-07-22.0 is not on S3.*2026-11-18.0"):
        b.build(boundary, out, release="2026-07-22.0", types=["segment"], log=lambda *_: None)
    assert not out.exists()


def test_all_types_failed_writes_no_file(tmp_path, boundary, monkeypatch):
    monkeypatch.setattr(b, "available_releases", lambda: None)   # listing unreadable
    monkeypatch.setattr(b, "build_type", _fail)
    out = tmp_path / "out.duckdb"
    with pytest.raises(RuntimeError, match="no file written"):
        b.build(boundary, out, types=["transportation"], log=lambda *_: None)
    assert not out.exists()


def test_all_types_failed_keeps_an_existing_file(tmp_path, boundary, monkeypatch):
    out = tmp_path / "out.duckdb"
    con = duckdb.connect(str(out))
    con.execute("CREATE TABLE _meta AS SELECT 'old' AS release")
    con.close()
    monkeypatch.setattr(b, "available_releases", lambda: None)
    monkeypatch.setattr(b, "build_type", _fail)
    with pytest.raises(RuntimeError, match="left unchanged"):
        b.build(boundary, out, types=["segment"], log=lambda *_: None)
    con = duckdb.connect(str(out), read_only=True)
    assert con.execute("SELECT release FROM _meta").fetchone() == ("old",)
    con.close()


def test_cli_exits_1_when_some_types_fail(tmp_path, boundary, monkeypatch):
    monkeypatch.setattr(b, "available_releases", lambda: None)
    monkeypatch.setattr(b, "build_type", _segment_only)
    out = tmp_path / "out.duckdb"
    res = CliRunner().invoke(cli, ["build", "-b", str(boundary), "-o", str(out),
                                   "-t", "transportation"])
    assert res.exit_code == 1
    assert "1 type(s) failed: transportation.connector" in res.output
    assert out.exists()                     # the type that worked is kept


def test_cli_exits_1_on_missing_release(tmp_path, boundary, monkeypatch):
    monkeypatch.setattr(b, "available_releases", lambda: b._parse_releases(LISTING))
    res = CliRunner().invoke(cli, ["build", "-b", str(boundary), "-o",
                                   str(tmp_path / "out.duckdb"), "-r", "2026-07-22.0"])
    assert res.exit_code == 1
    assert "Available: 2026-10-21.0, 2026-11-18.0" in res.output
