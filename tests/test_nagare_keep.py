"""Run with python3 tests/test_nagare_keep.py, no Stash instance required."""
import importlib.util
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import xml.etree.ElementTree as ET

root = Path(__file__).resolve().parents[1] / "plugins" / "jav-nfo-refresh"
sys.path.insert(0, str(root))
import nagare_keep

spec = importlib.util.spec_from_file_location("refresh", root / "jav-nfo-refresh.py")
plugin = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {k: MagicMock() for k in ("stashapi", "stashapi.log", "stashapi.stashapp")}):
    spec.loader.exec_module(plugin)


def test_sync():
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "TEST-001_ltx.mp4"
        path.touch()
        scene = dict(id="100", code="TEST-001", title="Title", details="Plot", files=[dict(path=str(path))],
                     tags=[dict(name="Watch: trial", id="2"), dict(name="Genre", id="3")],
                     performers=[dict(name="Actor")], custom_fields={"Original Title":"題",
                        "Original Description":"説明", "Series":"Set"})
        stash = SimpleNamespace(find_scene=lambda *a, **k: scene.copy(), get_stashbox_connections=lambda: [])
        cfg = plugin.Config({}, {})
        args = dict(path=str(path), code=scene["code"], scene_id="100",
                    track=dict(partial=True, text="1\n00:00:05,000 --> 00:00:06,000\nLine\n"))
        nfo = path.with_suffix(".nfo")
        def sync():
            return nagare_keep.sync(plugin, stash, cfg, args)
        assert sync()["synced"]
        assert sync()["captions"]
        vtt = path.with_suffix(".en.vtt").read_text()
        assert "NOTE Nagare partial" in vtt and "00:00:05.000 --> 00:00:06.000" in vtt
        tree = ET.parse(nfo)
        assert tree.findtext("originaltitle") == "題" and tree.findtext("original_plot") == "説明"
        assert tree.findtext("set/name") == "Set" and tree.findtext("actor/name") == "Actor"
        assert "Watch: trial" not in nfo.read_text()
        scene["title"] = "Edited"
        assert sync()["synced"]
        assert ET.parse(nfo.with_suffix(".nfo.bak")).findtext("title") == "Title"
        args["track"]["partial"] = False
        assert sync()["captions"]
        assert path.with_suffix(".en.vtt").read_text() == vtt
        assert path.with_suffix(".nagare.en.srt").read_text() == args["track"]["text"]
        scene["files"].append(dict(path="/other"))
        try:
            sync()
        except ValueError:
            pass
        else:
            raise AssertionError("mixed path accepted")


if __name__ == "__main__":
    test_sync()
