import json
import copy
import http.client
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from server import Dataset, ReviewHandler, StateConflict


class DatasetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        Image.new("RGB", (100, 300), "white").save(self.root / "stream.png")
        (self.root / "project.json").write_text(json.dumps({
            "title": "Test dataset",
            "stream_image": "stream.png",
            "candidates_file": "candidates.json",
            "state_file": "review-state.json",
            "context_margin": 20,
            "panel_types": ["single", "composite"],
            "sources": [
                {"name": "a", "global_y0": 0, "global_y1": 150},
                {"name": "b", "global_y0": 150, "global_y1": 300},
            ],
        }), encoding="utf-8")
        (self.root / "candidates.json").write_text(json.dumps({"items": [{
            "provisional_id": "one",
            "x0": 10,
            "x1": 90,
            "global_y0": 130,
            "global_y1": 170,
            "panel_type": "single",
        }]}), encoding="utf-8")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_initializes_state_and_cross_source_metadata(self) -> None:
        dataset = Dataset(self.root)
        self.assertTrue((self.root / "review-state.json").is_file())
        self.assertEqual(dataset.state["revision"], 0)
        item = dataset.state["items"][0]
        self.assertEqual(item["source_files"], ["a", "b"])
        self.assertTrue(item["cross_source"])
        self.assertEqual(dataset.state["source_boundaries"][0]["global_y"], 150)

    def test_context_crop_uses_margin(self) -> None:
        dataset = Dataset(self.root)
        png, y0, y1 = dataset.context_png(130, 170)
        self.assertEqual((y0, y1), (110, 190))
        self.assertTrue(png.startswith(b"\x89PNG"))

    def assert_collision_rejected_without_writes(self) -> None:
        before = {p.relative_to(self.root): p.read_bytes()
                  for p in self.root.rglob("*") if p.is_file()}
        with self.assertRaisesRegex(ValueError, "must not overwrite"):
            Dataset(self.root)
        after = {p.relative_to(self.root): p.read_bytes()
                 for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(after, before)

    def test_outputs_cannot_replace_or_append_to_inputs(self) -> None:
        path = self.root / "project.json"
        original = json.loads(path.read_text(encoding="utf-8"))
        for field in ("state_file", "events_file"):
            for target in ("project.json", "candidates.json", "stream.png"):
                with self.subTest(field=field, target=target):
                    path.write_text(json.dumps({**original, field: target}), encoding="utf-8")
                    self.assert_collision_rejected_without_writes()

    def test_normalized_output_aliases_are_rejected(self) -> None:
        path = self.root / "project.json"
        original = json.loads(path.read_text(encoding="utf-8"))
        (self.root / "nested").mkdir()
        for field, target in (("state_file", "nested/../candidates.json"),
                              ("events_file", "nested/../project.json")):
            with self.subTest(field=field):
                path.write_text(json.dumps({**original, field: target}), encoding="utf-8")
                self.assert_collision_rejected_without_writes()

    def test_hard_link_output_aliases_are_rejected(self) -> None:
        path = self.root / "project.json"
        original = json.loads(path.read_text(encoding="utf-8"))
        alias = self.root / "alias.json"
        for field, target in (("state_file", "candidates.json"),
                              ("events_file", "project.json"),
                              ("events_file", "review-state.json")):
            with self.subTest(field=field, target=target):
                if target == "review-state.json":
                    path.write_text(json.dumps(original), encoding="utf-8")
                    Dataset(self.root)
                path.write_text(json.dumps({**original, field: alias.name}), encoding="utf-8")
                try:
                    os.link(self.root / target, alias)
                except OSError as exc:
                    self.skipTest(f"hard links unavailable: {exc}")
                try:
                    self.assert_collision_rejected_without_writes()
                finally:
                    alias.unlink()

    def test_distinct_custom_outputs_preserve_inputs_across_save_and_restart(self) -> None:
        path = self.root / "project.json"
        project = json.loads(path.read_text(encoding="utf-8"))
        project.update(state_file="output/state.json", events_file="output/events.jsonl")
        path.write_text(json.dumps(project), encoding="utf-8")
        before = {name: (self.root / name).read_bytes()
                  for name in ("project.json", "candidates.json", "stream.png")}
        dataset = Dataset(self.root)
        payload = copy.deepcopy(dataset.state)
        payload["items"][0]["review_status"] = "approved"
        dataset.save_state(payload)
        restarted = Dataset(self.root)
        self.assertEqual(restarted.state["revision"], 1)
        self.assertEqual(restarted.state["items"][0]["review_status"], "approved")
        self.assertEqual(len(dataset.events_path.read_text(encoding="utf-8").splitlines()), 1)
        for name, data in before.items():
            self.assertEqual((self.root / name).read_bytes(), data)

    def locked_dataset(self) -> Dataset:
        project_path = self.root / "project.json"
        project = json.loads(project_path.read_text(encoding="utf-8"))
        project["locked_panel_ids"] = ["one"]
        project_path.write_text(json.dumps(project), encoding="utf-8")
        return Dataset(self.root)

    def test_lock_configuration_rejects_invalid_ids_without_creating_state(self) -> None:
        path = self.root / "project.json"
        project = json.loads(path.read_text(encoding="utf-8"))
        for ids in ["one", ["one", "one"], [""], [1], ["missing"]]:
            project["locked_panel_ids"] = ids
            path.write_text(json.dumps(project), encoding="utf-8")
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                Dataset(self.root)
            self.assertFalse((self.root / "review-state.json").exists())

    def test_locked_content_cannot_be_edited_or_unlocked_by_payload(self) -> None:
        dataset = self.locked_dataset()
        original = dataset.state_path.read_bytes()
        for field, value in [("x0", 11), ("global_y1", 180), ("panel_type", "composite"),
                             ("review_status", "approved"), ("reviewer_note", "edit"),
                             ("provisional_id", "renamed")]:
            payload = copy.deepcopy(dataset.state)
            payload["locked_panel_ids"] = []
            payload["items"][0][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "locked candidate"):
                dataset.save_state(payload)
            self.assertEqual(dataset.state_path.read_bytes(), original)
            self.assertEqual(dataset.state["revision"], 0)
            self.assertFalse(dataset.events_path.exists())

    def test_locked_deletion_split_and_merge_are_rejected(self) -> None:
        dataset = self.locked_dataset()
        one = dataset.state["items"][0]
        variations = [
            [dict(one, provisional_id="other", global_y0=200, global_y1=220)],
            [dict(one, provisional_id="one_a", global_y1=150), dict(one, provisional_id="one_b", global_y0=150)],
            [dict(one, provisional_id="one_plus_other", global_y1=220)],
        ]
        for items in variations:
            payload = copy.deepcopy(dataset.state)
            payload["items"] = items
            with self.subTest(items=items), self.assertRaisesRegex(ValueError, "locked candidate"):
                dataset.save_state(payload)

    def test_locked_regions_reject_overlap_but_allow_touching_edges_and_order_changes(self) -> None:
        dataset = self.locked_dataset()
        one = dataset.state["items"][0]
        for bounds in [dict(x0=20, x1=80, global_y0=140, global_y1=160),
                       dict(x0=0, x1=100, global_y0=100, global_y1=200)]:
            payload = copy.deepcopy(dataset.state)
            payload["items"].append(dict(one, provisional_id="new", **bounds))
            with self.assertRaisesRegex(ValueError, "overlaps a locked region"):
                dataset.save_state(payload)
        payload = copy.deepcopy(dataset.state)
        payload["items"].append(dict(one, provisional_id="before", global_y0=110, global_y1=130))
        payload["locked_panel_ids"] = []
        saved = dataset.save_state(payload)
        self.assertEqual(saved["items"][1]["provisional_id"], "one")
        self.assertEqual(saved["locked_panel_ids"], ["one"])
        self.assertEqual(saved["items"][1]["order"], 2)

    def test_lock_uses_existing_state_snapshot_across_restart(self) -> None:
        dataset = Dataset(self.root)
        payload = copy.deepcopy(dataset.state)
        payload["items"][0]["review_status"] = "approved"
        dataset.save_state(payload)
        locked = self.locked_dataset()
        self.assertEqual(locked.state["items"][0]["review_status"], "approved")
        locked.save_state(copy.deepcopy(locked.state))
        restarted = Dataset(self.root)
        payload = copy.deepcopy(restarted.state)
        payload["items"][0]["review_status"] = "pending"
        with self.assertRaisesRegex(ValueError, "locked candidate"):
            restarted.save_state(payload)

    def test_initial_overlap_fails_without_persisting_state(self) -> None:
        candidates_path = self.root / "candidates.json"
        payload = json.loads(candidates_path.read_text(encoding="utf-8"))
        payload["items"].append(dict(payload["items"][0], provisional_id="overlap"))
        candidates_path.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "overlaps a locked region"):
            self.locked_dataset()
        self.assertFalse((self.root / "review-state.json").exists())

    def test_http_rejects_locked_edit_without_changing_files(self) -> None:
        dataset = self.locked_dataset()
        ReviewHandler.dataset = dataset
        server = ThreadingHTTPServer(("127.0.0.1", 0), ReviewHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        before = dataset.state_path.read_bytes()
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            payload = copy.deepcopy(dataset.state)
            payload["locked_panel_ids"] = []
            payload["items"][0]["x0"] = 11
            connection.request("POST", "/api/state", body=json.dumps(payload), headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            error = json.loads(response.read())
            self.assertEqual(response.status, 400)
            self.assertIn("locked candidate", error["error"])
            self.assertEqual(dataset.state_path.read_bytes(), before)
            self.assertFalse(dataset.events_path.exists())
        finally:
            connection.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_inexact_bounds_and_invalid_revision_never_mutate_state(self) -> None:
        dataset = Dataset(self.root)
        before = copy.deepcopy(dataset.state)
        on_disk = dataset.state_path.read_bytes()
        for key, value in (("x0", -0.1), ("x1", 100.2), ("global_y0", 1.5),
                           ("global_y1", None), ("x0", True), ("x0", float("inf")),
                           ("revision", False), ("revision", 0.0), ("current_index", None)):
            with self.subTest(key=key, value=value):
                payload = copy.deepcopy(before)
                target = payload if key in ("current_index", "revision") else payload["items"][0]
                target[key] = value
                with self.assertRaises(ValueError):
                    dataset.save_state(payload)
                self.assertEqual(dataset.state, before)
                self.assertEqual(dataset.state_path.read_bytes(), on_disk)
                self.assertFalse(dataset.events_path.exists())
        payload = copy.deepcopy(before)
        del payload["items"][0]["x1"]
        with self.assertRaises(ValueError):
            dataset.save_state(payload)

    def test_sort_keeps_selected_panel_across_save_and_restart(self) -> None:
        dataset = Dataset(self.root)
        payload = copy.deepcopy(dataset.state)
        earlier = dict(payload["items"][0], provisional_id="two", global_y0="10", global_y1=50)
        payload["items"].append(earlier)
        payload["current_index"] = 0
        dataset.save_state(payload)
        for state in (dataset.state, Dataset(self.root).state):
            self.assertEqual(state["items"][0]["global_y0"], 10)
            self.assertEqual(state["items"][state["current_index"]]["provisional_id"], "one")

    def test_rejects_out_of_bounds_state(self) -> None:
        dataset = Dataset(self.root)
        payload = {"items": [{
            "provisional_id": "bad",
            "x0": 0,
            "x1": 101,
            "global_y0": 0,
            "global_y1": 10,
            "panel_type": "single",
        }]}
        with self.assertRaisesRegex(ValueError, "invalid bounds"):
            dataset.normalize_state(payload)

    def test_rejects_path_escape(self) -> None:
        project = json.loads((self.root / "project.json").read_text(encoding="utf-8"))
        project["stream_image"] = "../outside.png"
        (self.root / "project.json").write_text(json.dumps(project), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "escapes data directory"):
            Dataset(self.root)

    def test_rejects_stale_full_state_save(self) -> None:
        dataset = Dataset(self.root)
        first_tab = json.loads(json.dumps(dataset.state))
        second_tab = json.loads(json.dumps(dataset.state))

        saved = dataset.save_state(first_tab)
        self.assertEqual(saved["revision"], 1)
        with self.assertRaisesRegex(StateConflict, "stale review revision"):
            dataset.save_state(second_tab)

    def test_writes_content_minimized_audit_event(self) -> None:
        dataset = Dataset(self.root)
        payload = json.loads(json.dumps(dataset.state))
        payload["items"][0]["review_status"] = "approved"
        payload["items"][0]["reviewer_note"] = "private review detail"

        dataset.save_state(payload)

        events_path = self.root / "review-events.jsonl"
        events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["revision"], 1)
        self.assertEqual(
            events[0]["changed_fields_by_item"],
            {"one": ["review_status", "reviewer_note"]},
        )
        self.assertNotIn("private review detail", events_path.read_text(encoding="utf-8"))

    def test_rejects_event_log_path_collision(self) -> None:
        project = json.loads((self.root / "project.json").read_text(encoding="utf-8"))
        project["events_file"] = "review-state.json"
        (self.root / "project.json").write_text(json.dumps(project), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "must not overwrite"):
            Dataset(self.root)

    def test_audit_failure_does_not_turn_saved_state_into_failed_request(self) -> None:
        dataset = Dataset(self.root)
        payload = json.loads(json.dumps(dataset.state))
        payload["items"][0]["review_status"] = "approved"

        with patch("server.append_json_line", side_effect=OSError("test failure")):
            saved = dataset.save_state(payload)

        self.assertEqual(saved["revision"], 1)
        persisted = json.loads((self.root / "review-state.json").read_text(encoding="utf-8"))
        self.assertEqual(persisted["revision"], 1)

    def test_http_state_and_context_image(self) -> None:
        dataset = Dataset(self.root)
        ReviewHandler.dataset = dataset
        server = ThreadingHTTPServer(("127.0.0.1", 0), ReviewHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            connection.request("GET", "/api/state")
            response = connection.getresponse()
            state = json.loads(response.read().decode("utf-8"))
            self.assertEqual(response.status, 200)
            self.assertEqual(state["dataset_title"], "Test dataset")

            connection.request(
                "POST",
                "/api/state",
                body=json.dumps(state),
                headers={"Content-Type": "application/json"},
            )
            saved_response = connection.getresponse()
            saved = json.loads(saved_response.read().decode("utf-8"))
            self.assertEqual(saved_response.status, 200)
            self.assertEqual(saved["revision"], 1)

            connection.request(
                "POST",
                "/api/state",
                body=json.dumps(state),
                headers={"Content-Type": "application/json"},
            )
            conflict_response = connection.getresponse()
            conflict = json.loads(conflict_response.read().decode("utf-8"))
            self.assertEqual(conflict_response.status, 409)
            self.assertIn("stale review revision", conflict["error"])

            connection.request("GET", "/api/context-image?y0=130&y1=170")
            image_response = connection.getresponse()
            image_data = image_response.read()
            self.assertEqual(image_response.status, 200)
            self.assertEqual(image_response.getheader("Content-Type"), "image/png")
            self.assertTrue(image_data.startswith(b"\x89PNG"))
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
