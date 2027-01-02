"""GET /api/designs, /api/design/<id> and the mesh route: read-only hand-out of baked design runs."""

from __future__ import annotations

import json

import pytest

from console import api, designfeed
from console.context import Context
from reviews.sources import Sources

RID = "a" * 16


@pytest.fixture()
def lab(tmp_path):
    src = Sources(sandbox_dir=tmp_path / "a", reviews_dir=tmp_path / "reviews")
    ctx = Context(repo=tmp_path, demo=True, src=src, intel_out=tmp_path / "i", soar_dirs=[], build_dir=tmp_path / "bd",
                  runbook_progress=tmp_path / "r.json", runbook_doc=tmp_path / "r.md", nightops=None)
    ctx.office_dirs = [tmp_path / "b"]
    d = tmp_path / "b" / "designs"
    (d / RID / "final").mkdir(parents=True)
    (d / RID / "final" / "lid.stl").write_bytes(b"solid")
    (tmp_path / "b" / "secret.stl").write_bytes(b"private")
    (d / "index.json").write_text(json.dumps({"tasks": [{"id": "t1", "title": "A box"}],
                                              "runs": [{"id": RID, "task": "t1", "label": "Model", "playable": True}, {"id": "../x"}]}), encoding="utf-8")
    (d / f"{RID}.json").write_text(json.dumps({"id": RID, "parts": [{"name": "lid"}]}), encoding="utf-8")
    (d / "picks.json").write_text(json.dumps({"picks": [RID, "junk"]}), encoding="utf-8")
    return ctx


def test_index_and_one(lab):
    out = designfeed.index(lab)
    assert out["tasks"] == [{"id": "t1", "title": "A box"}] and [r["id"] for r in out["runs"]] == [RID] and out["runs"][0]["pick"] == 1
    assert designfeed.one(lab, RID)["parts"] == [{"name": "lid"}]
    assert designfeed.one(lab, "b" * 16) is None and designfeed.one(lab, "../index") is None
    assert api.design_one(lab, api.Req(query={}, body={}, author="", match=(RID,)))["id"] == RID
    with pytest.raises(api.ApiError):
        api.design_one(lab, api.Req(query={}, body={}, author="", match=("c" * 16,)))


@pytest.mark.parametrize("path", [
    f"/api/design/{RID}/mesh/final/../../../secret.stl", f"/api/design/{RID}/mesh/final/lid.stl/..", f"/api/design/{RID}/mesh/other/lid.stl",
    f"/api/design/{RID}/mesh/final/%2e%2e.stl", "/api/design/../mesh/final/lid.stl", f"/api/design/{RID}/mesh/final/nope.stl",
    f"/api/design/{RID}/mesh/final/lid.json"])
def test_mesh_route_never_leaves_the_designs_folder(lab, path):
    assert designfeed.mesh(lab, path) is None


def test_mesh(lab):
    assert designfeed.mesh(lab, f"/api/design/{RID}/mesh/final/lid.stl") == b"solid"
