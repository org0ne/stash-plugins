"""Tests for the Scene.Update.Post hook's cheap no-op path (no Stash needed):
from this folder, python3 -m unittest discover -s tests"""
import importlib.util
import os
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("jasna_batch_plugin", os.path.join(HERE, "jasna-batch.py"))
jb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(jb)

PRESETS = "LTX = --restoration-model-name ltx"


class FakeStash:
    def __init__(self, scene_tags):
        self.scene = {"id": "7", "title": "x", "tags": [{"id": str(i), "name": n} for i, n in enumerate(scene_tags)],
                      "files": [{"id": "f", "path": "/lib/a.mp4", "height": 480}], "custom_fields": {}}
        self.find_tags_calls = 0
        self.find_scene_calls = 0

    def find_scene(self, sid, fragment=None):
        self.find_scene_calls += 1
        return self.scene

    def find_tags(self, fragment=None):
        self.find_tags_calls += 1
        return [{"id": "1", "name": "Jasna-Batch Queue: LTX", "parents": []}]


def run_for(scene_tags, fields=("ids", "tag_ids")):
    stash = FakeStash(scene_tags)
    run = jb.Run(stash, jb.Config({"presets": PRESETS, "targetRoot": "/out"}, {}))
    with unittest.mock.patch.object(run, "submit_scene") as submit, \
            unittest.mock.patch.object(run, "ensure_tag_tree") as tree:
        ctx = {"id": 7, "type": "Scene.Update.Post"}
        if fields is not None:
            ctx["inputFields"] = list(fields)
        run.hook(ctx)
    return stash, submit, tree


class Hook(unittest.TestCase):
    def test_unrelated_tag_edit_loads_nothing(self):
        stash, submit, tree = run_for(["Watermark: pirate"])
        self.assertEqual(stash.find_tags_calls, 0)
        tree.assert_not_called()
        submit.assert_not_called()

    def test_edit_without_tags_skips_scene_lookup(self):
        stash, submit, _ = run_for(["Jasna-Batch Queue: LTX"], fields=("ids", "rating100"))
        self.assertEqual(stash.find_scene_calls, 0)
        submit.assert_not_called()

    def test_missing_input_fields_still_checks(self):
        stash, submit, _ = run_for(["Jasna-Batch Queue: LTX"], fields=None)
        submit.assert_called_once()

    def test_trigger_tag_submits(self):
        stash, submit, tree = run_for(["Jasna-Batch Queue: LTX"])
        tree.assert_called_once()
        submit.assert_called_once()
        self.assertEqual(submit.call_args.args[1].name, "LTX")

    def test_legacy_trigger_name_still_submits(self):
        _, submit, tree = run_for(["Jasna: LTX"])
        tree.assert_called_once()   # renames the legacy tag in place
        submit.assert_called_once()

    def test_tags_load_on_first_use(self):
        stash = FakeStash([])
        tags = jb.Tags(stash, dry_run=True)
        self.assertEqual(stash.find_tags_calls, 0)
        self.assertEqual(tags.get("jasna-batch queue: ltx"), "1")
        tags.get("other")
        self.assertEqual(stash.find_tags_calls, 1)


if __name__ == "__main__":
    unittest.main()
