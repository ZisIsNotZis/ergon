import tempfile
import unittest
from pathlib import Path
from shutil import which

from ergon import bundles
from ergon.apps import Workspaces
from ergon.skills import Skills


SOURCE = """from pathlib import Path
from helpers import display_count

def seed():
    return {"count": 100}

def count(state, args):
    label = Path("/app/label.txt").read_text()
    return {"result": {"value": display_count(label, state["count"])}}

TOOLS = {name: {
    "description": "Read a value",
    "input_schema": {"type": "object"},
    "effect": "read",
    "handler": count,
} for name in ("get_count", "uncopied_operation")}
"""

TARGET = """def seed():
    return {"count": 7}

def count(state, args):
    return {"result": {"value": f'local {state["count"]}'}}

TOOLS = {name: {
    "description": "Read a value",
    "input_schema": {"type": "object"},
    "effect": "read",
    "handler": count,
} for name in ("get_count", "local_operation")}
"""


@unittest.skipUnless(which("git") and which("bwrap"), "Git and the Linux sandbox are required")
class PackageTest(unittest.TestCase):
    def test_selected_operation_merges_and_reexports_without_replacing_the_application(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Workspaces(Path(folder) / "workspaces")
            source = store.create("Source")
            source.stage({"app.py": SOURCE.encode(), "site/index.html": b"<h1>Source</h1>",
                          "helpers.py": b'def display_count(label, count): return f"{label} {count}"\n',
                          "label.txt": b"imported"}, "Build source")
            source.release(source.info()["draft"])
            selection = ["operation:get_count"]
            manifest, payload = bundles.export(source, selection, [])
            self.assertEqual(manifest["included"], [])
            self.assertEqual(manifest["items"][0]["files"], ["app.py", "helpers.py", "label.txt"])

            target = store.create("Target")
            target.stage({"app.py": TARGET.encode(), "site/index.html": b"<h1>Target</h1>"}, "Build target")
            version = target.release(target.info()["draft"])["active"]
            result = bundles.install(store, payload, selection, target=target.root.name)
            self.assertEqual(result, {"conflicts": selection})
            kept = bundles.install(store, payload, selection, target=target.root.name,
                                   resolution={"operation:get_count": "existing"})
            self.assertEqual(kept["draft"], version)

            imported = bundles.install(store, payload, selection, target=target.root.name,
                                       resolution={"operation:get_count": "incoming"})
            self.assertEqual(imported["active"], version)
            preview = target.preview()["preview_id"]
            self.assertEqual(target.call("get_count", {}, preview=preview)["result"]["value"], "imported 7")
            active = target.release(imported["draft"])["active"]
            self.assertEqual(target.get(active, "app.py"), TARGET)
            self.assertEqual(set(target.operations(active)), {"get_count", "local_operation"})
            self.assertEqual(target.call("get_count", {})["result"]["value"], "imported 7")
            self.assertEqual(target.call("local_operation", {})["result"]["value"], "local 7")
            self.assertEqual(target.data()["state"], {"count": 7})

            _, repeated = bundles.export(target, selection, [])
            another = bundles.install(store, repeated, selection)
            copied = store.get(another["id"])
            self.assertEqual(copied.files(another["draft"]), [
                "tools/get_count/app.py", "tools/get_count/helpers.py", "tools/get_count/label.txt",
            ])
            self.assertEqual(copied.inventory(), {})
            self.assertEqual(copied.data()["state"], None)
            target.rollback(active)
            self.assertEqual(target.call("get_count", {})["result"]["value"], "local 7")

    def test_skill_only_and_complete_workspace_exports_preserve_their_scope(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Workspaces(Path(folder) / "workspaces")
            source = store.create("Source")
            source.stage({"app.py": TARGET.encode(), "site/index.html": b"<h1>Source</h1>",
                          "skills/review/SKILL.md": (
                              b"---\nname: review\ndescription: Review stored work.\n---\n"
                              b"Read [the guide](references/guide.md).\n"),
                          "skills/review/references/guide.md": b"Check the current record."}, "Build source")
            ident = "opening"
            source.session.record("start", ident, prompt="Build the source.")
            version = source.release(source.info()["draft"], round_id=ident)["active"]
            source.session.record("complete", ident)

            _, partial = bundles.export(source, ["skill:review"], [])
            selected = bundles.install(store, partial, ["skill:review"])
            receiver = store.get(selected["id"])
            self.assertEqual(receiver.files(selected["draft"]), [
                "skills/review/SKILL.md", "skills/review/references/guide.md",
            ])
            skill = Skills(receiver, selected["draft"]).read("review", "references/guide.md")
            self.assertEqual(skill["content"], "Check the current record.")
            self.assertFalse(receiver.session.history())

            _, full = bundles.export(source, ["workspace"], ["data", "history"])
            restored = bundles.install(store, full, ["workspace"])
            replica = store.get(restored["id"])
            active = replica.release(restored["draft"])["active"]
            self.assertNotEqual(replica.root, source.root)
            self.assertEqual(active, replica.info()["active"])
            self.assertEqual(replica.call("get_count", {})["result"]["value"], "local 7")
            versions = {item["version"]: item for item in replica.versions()["versions"]}
            self.assertTrue(versions[version]["archived"])
            self.assertFalse(versions[active]["archived"])
            self.assertEqual(versions[version]["requests"][0]["text"], "Build the source.")
