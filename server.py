#!/usr/bin/env python3
from __future__ import annotations

import argparse
import io
import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from PIL import Image


STATIC_ROOT = Path(__file__).resolve().parent / "web"
DEFAULT_PANEL_TYPES = [
    "single_panel",
    "continuous_long_panel",
    "composite_panel",
    "separator_or_text",
    "non_story",
]
STATUSES = {"pending", "approved", "rejected"}


class StateConflict(Exception):
    """Raised when a stale browser attempts to overwrite newer review state."""


def integer_field(value: Any, name: str) -> int:
    # Keep legacy decimal strings, but never silently truncate a coordinate.
    if type(value) is int:
        return value
    if isinstance(value, str):
        digits = value.strip()
        if digits.startswith(("+", "-")):
            digits = digits[1:]
        if digits.isdecimal():
            return int(value)
    raise ValueError(f"{name} must be an integer")


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def paths_alias(left: Path, right: Path) -> bool:
    """Compare resolved destinations, including existing hard links."""
    return left == right or (left.exists() and right.exists() and left.samefile(right))


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def append_json_line(path: Path, payload: dict[str, Any]) -> None:
    """Append one durable JSONL record without serializing review content."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


class Dataset:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir.resolve()
        self._save_lock = threading.RLock()
        project_path = self._resolve_local("project.json")
        project = load_json(project_path)
        if not isinstance(project, dict):
            raise ValueError("project.json must contain an object")

        self.title = str(project.get("title", "Panel coordinate review")).strip()
        self.image_path = self._resolve_local(str(project.get("stream_image", "stream.png")))
        self.candidates_path = self._resolve_local(str(project.get("candidates_file", "candidates.json")))
        self.state_path = self._resolve_local(str(project.get("state_file", "review-state.json")))
        self.events_path = self._resolve_local(str(project.get("events_file", "review-events.jsonl")))
        self.context_margin = max(0, int(project.get("context_margin", 600)))
        locked_ids = project.get("locked_panel_ids", [])
        if (not isinstance(locked_ids, list)
                or any(not isinstance(value, str) or not value.strip() for value in locked_ids)
                or len(set(locked_ids)) != len(locked_ids)):
            raise ValueError("locked_panel_ids must contain unique non-empty strings")
        self.locked_panel_ids = list(locked_ids)
        self._locked_items: dict[str, dict[str, Any]] = {}
        input_paths = (project_path, self.image_path, self.candidates_path)
        if any(paths_alias(self.state_path, path) for path in input_paths):
            raise ValueError("state_file must not overwrite an input file")
        if any(paths_alias(self.events_path, path) for path in (*input_paths, self.state_path)):
            raise ValueError("events_file must not overwrite an input or state file")

        raw_types = project.get("panel_types", DEFAULT_PANEL_TYPES)
        if not isinstance(raw_types, list) or not raw_types:
            raise ValueError("panel_types must be a non-empty list")
        self.panel_types = [str(item).strip() for item in raw_types]
        if any(not item for item in self.panel_types) or len(set(self.panel_types)) != len(self.panel_types):
            raise ValueError("panel_types must contain unique non-empty strings")

        raw_sources = project.get("sources", [])
        if not isinstance(raw_sources, list):
            raise ValueError("sources must be a list")
        self.sources = [self._normalize_source(item) for item in raw_sources]
        self.sources.sort(key=lambda item: (item["global_y0"], item["global_y1"], item["name"]))
        self.boundaries = self._build_boundaries(self.sources)

        with Image.open(self.image_path) as image:
            self.stream_width, self.stream_height = image.size
        if self.stream_width <= 0 or self.stream_height <= 0:
            raise ValueError("stream image has invalid dimensions")
        self._validate_sources()

        if self.state_path.exists():
            initial = load_json(self.state_path)
        else:
            initial = load_json(self.candidates_path)
        self.state = self.normalize_state(initial)
        items_by_id = {item["provisional_id"]: item for item in self.state["items"]}
        if set(self.locked_panel_ids) - items_by_id.keys():
            raise ValueError("locked_panel_ids contains an unknown candidate ID")
        self._locked_items = {
            item_id: self._lock_signature(items_by_id[item_id])
            for item_id in self.locked_panel_ids
        }
        self._validate_locked_state(self.state)
        if not self.state_path.exists():
            atomic_write_json(self.state_path, self.state)

    def _resolve_local(self, relative_name: str) -> Path:
        candidate = (self.data_dir / relative_name).resolve()
        if not candidate.is_relative_to(self.data_dir):
            raise ValueError(f"path escapes data directory: {relative_name}")
        return candidate

    @staticmethod
    def _normalize_source(raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise ValueError("each source must be an object")
        name = str(raw.get("name", "")).strip()
        y0 = integer_field(raw.get("global_y0"), "global_y0")
        y1 = integer_field(raw.get("global_y1"), "global_y1")
        if not name or y0 < 0 or y0 >= y1:
            raise ValueError("invalid source range")
        return {"name": name, "global_y0": y0, "global_y1": y1}

    @staticmethod
    def _build_boundaries(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
        boundaries: list[dict[str, Any]] = []
        for previous, current in zip(sources, sources[1:]):
            if previous["global_y1"] == current["global_y0"]:
                boundaries.append({
                    "global_y": current["global_y0"],
                    "before": previous["name"],
                    "after": current["name"],
                })
        return boundaries

    def _validate_sources(self) -> None:
        for source in self.sources:
            if source["global_y1"] > self.stream_height:
                raise ValueError(f"source exceeds stream height: {source['name']}")

    def source_names(self, y0: int, y1: int) -> list[str]:
        return [
            source["name"]
            for source in self.sources
            if max(y0, source["global_y0"]) < min(y1, source["global_y1"])
        ]

    def normalize_state(self, payload: Any) -> dict[str, Any]:
        if isinstance(payload, list):
            items = payload
            current_index = 0
            revision = 0
        elif isinstance(payload, dict):
            items = payload.get("items")
            current_index = integer_field(payload.get("current_index", 0), "current_index")
            revision = payload.get("revision", 0)
        else:
            raise ValueError("state must be an object or a list")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            raise ValueError("revision must be a non-negative integer")
        if not isinstance(items, list) or not items:
            raise ValueError("items must be a non-empty list")

        normalized: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, raw in enumerate(items, start=1):
            if not isinstance(raw, dict):
                raise ValueError("each item must be an object")
            item = dict(raw)
            provisional_id = str(item.get("provisional_id", item.get("id", ""))).strip()
            if not provisional_id:
                provisional_id = f"panel_{index:04d}"
            if provisional_id in seen:
                raise ValueError(f"duplicate provisional_id: {provisional_id}")
            seen.add(provisional_id)

            x0 = integer_field(item.get("x0"), "x0")
            x1 = integer_field(item.get("x1"), "x1")
            y0 = integer_field(item.get("global_y0"), "global_y0")
            y1 = integer_field(item.get("global_y1"), "global_y1")
            if not (0 <= x0 < x1 <= self.stream_width and 0 <= y0 < y1 <= self.stream_height):
                raise ValueError(f"invalid bounds for {provisional_id}")
            panel_type = str(item.get("panel_type", self.panel_types[0]))
            status = str(item.get("review_status", "pending"))
            if panel_type not in self.panel_types:
                raise ValueError(f"invalid panel type for {provisional_id}")
            if status not in STATUSES:
                raise ValueError(f"invalid review status for {provisional_id}")

            names = self.source_names(y0, y1)
            normalized.append({
                "provisional_id": provisional_id,
                "order": index,
                "x0": x0,
                "x1": x1,
                "global_y0": y0,
                "global_y1": y1,
                "width": x1 - x0,
                "height": y1 - y0,
                "panel_type": panel_type,
                "cross_source": len(names) > 1,
                "source_files": names,
                "review_status": status,
                "reviewer_note": str(item.get("reviewer_note", "")),
            })

        current_index = max(0, min(current_index, len(normalized) - 1))
        selected = normalized[current_index]
        normalized.sort(key=lambda item: (item["global_y0"], item["global_y1"], item["x0"], item["x1"]))
        for index, item in enumerate(normalized, start=1):
            item["order"] = index
            if item is selected:
                current_index = index - 1
        return {
            "schema_version": 1,
            "revision": revision,
            "dataset_title": self.title,
            "coordinate_convention": "zero-based half-open",
            "stream_width": self.stream_width,
            "stream_height": self.stream_height,
            "panel_types": self.panel_types,
            "locked_panel_ids": list(self.locked_panel_ids),
            "source_boundaries": self.boundaries,
            "current_index": current_index,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "items": normalized,
        }

    @staticmethod
    def _lock_signature(item: dict[str, Any]) -> dict[str, Any]:
        # Inserting a neighboring candidate may change list order, not its content.
        return {key: value for key, value in item.items() if key != "order"}

    def _validate_locked_state(self, state: dict[str, Any]) -> None:
        items = {item["provisional_id"]: item for item in state["items"]}
        for item_id, expected in self._locked_items.items():
            if item_id not in items or self._lock_signature(items[item_id]) != expected:
                raise ValueError(f"locked candidate cannot be modified or removed: {item_id}")
        for item in state["items"]:
            if item["provisional_id"] in self._locked_items:
                continue
            for locked in self._locked_items.values():
                if (max(item["x0"], locked["x0"]) < min(item["x1"], locked["x1"])
                        and max(item["global_y0"], locked["global_y0"])
                        < min(item["global_y1"], locked["global_y1"])):
                    raise ValueError("candidate overlaps a locked region")

    def save_state(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("saved state must be an object")
        with self._save_lock:
            submitted_revision = payload.get("revision")
            current_revision = self.state["revision"]
            if type(submitted_revision) is not int or submitted_revision < 0:
                raise ValueError("revision must be a non-negative integer")
            if submitted_revision != current_revision:
                raise StateConflict(
                    f"stale review revision: expected {current_revision}, got {submitted_revision}"
                )
            candidate = dict(payload)
            candidate["revision"] = current_revision + 1
            normalized = self.normalize_state(candidate)
            self._validate_locked_state(normalized)
            event = self._summarize_change(self.state, normalized)
            atomic_write_json(self.state_path, normalized)
            self.state = normalized
            try:
                append_json_line(self.events_path, event)
            except OSError as exc:
                # The state file is authoritative. Do not make the browser retry a
                # successful save with a now-stale revision when only audit logging fails.
                print(f"Warning: review state saved, but audit event was not appended: {exc}")
            return normalized

    @staticmethod
    def _summarize_change(
        previous: dict[str, Any], current: dict[str, Any]
    ) -> dict[str, Any]:
        tracked_fields = (
            "x0",
            "x1",
            "global_y0",
            "global_y1",
            "panel_type",
            "review_status",
            "reviewer_note",
        )
        before = {item["provisional_id"]: item for item in previous["items"]}
        after = {item["provisional_id"]: item for item in current["items"]}
        added = sorted(after.keys() - before.keys())
        removed = sorted(before.keys() - after.keys())
        changed = {
            item_id: [
                field
                for field in tracked_fields
                if before[item_id].get(field) != after[item_id].get(field)
            ]
            for item_id in sorted(before.keys() & after.keys())
        }
        changed = {item_id: fields for item_id, fields in changed.items() if fields}
        return {
            "schema_version": 1,
            "revision": current["revision"],
            "updated_at": current["updated_at"],
            "added_item_ids": added,
            "removed_item_ids": removed,
            "changed_fields_by_item": changed,
            "current_index_changed": previous["current_index"] != current["current_index"],
            "item_count": len(current["items"]),
        }

    def context_bounds(self, y0: int, y1: int) -> tuple[int, int]:
        if not (0 <= y0 < y1 <= self.stream_height):
            raise ValueError("invalid context bounds")
        return max(0, y0 - self.context_margin), min(self.stream_height, y1 + self.context_margin)

    def context_png(self, y0: int, y1: int) -> tuple[bytes, int, int]:
        context_y0, context_y1 = self.context_bounds(y0, y1)
        with Image.open(self.image_path) as source:
            crop = source.crop((0, context_y0, self.stream_width, context_y1)).convert("RGB")
            output = io.BytesIO()
            crop.save(output, "PNG", optimize=True)
        return output.getvalue(), context_y0, context_y1


class ReviewHandler(SimpleHTTPRequestHandler):
    dataset: Dataset

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, directory=str(STATIC_ROOT), **kwargs)

    def allow_local_request(self) -> bool:
        """Reject foreign browser origins and DNS-rebinding hostnames."""
        port = self.server.server_port
        allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            allowed_hosts.update({"127.0.0.1", "localhost"})
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0].lower() not in allowed_hosts:
            self.send_error(HTTPStatus.FORBIDDEN, "Local host required")
            return False
        origins = self.headers.get_all("Origin", [])
        if origins and (len(origins) != 1 or origins[0] != f"http://{hosts[0].lower()}"):
            self.send_error(HTTPStatus.FORBIDDEN, "Same origin required")
            return False
        return True

    def send_json(self, payload: Any, status: int = 200) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if not self.allow_local_request():
            return
        parsed = urlparse(self.path)
        if parsed.path == "/api/state":
            self.send_json(self.dataset.state)
            return
        if parsed.path in {"/api/context", "/api/context-image"}:
            try:
                query = parse_qs(parsed.query)
                y0 = int(query["y0"][0])
                y1 = int(query["y1"][0])
                if parsed.path == "/api/context":
                    context_y0, context_y1 = self.dataset.context_bounds(y0, y1)
                    image_query = urlencode({"y0": y0, "y1": y1})
                    self.send_json({
                        "url": f"/api/context-image?{image_query}",
                        "global_y0": context_y0,
                        "global_y1": context_y1,
                        "width": self.dataset.stream_width,
                        "height": context_y1 - context_y0,
                    })
                else:
                    data, _, _ = self.dataset.context_png(y0, y1)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(data)
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        super().do_GET()

    def do_HEAD(self) -> None:
        if self.allow_local_request():
            super().do_HEAD()

    def do_POST(self) -> None:
        if not self.allow_local_request():
            return
        if urlparse(self.path).path != "/api/state":
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 5_000_000:
                raise ValueError("invalid request length")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            self.send_json(self.dataset.save_state(payload))
        except StateConflict as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"[{self.log_date_time_string()}] {fmt % args}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Local panel coordinate review server")
    parser.add_argument("--data-dir", type=Path, default=Path(__file__).resolve().parent / "example")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    dataset = Dataset(args.data_dir)
    ReviewHandler.dataset = dataset
    server = ThreadingHTTPServer(("127.0.0.1", args.port), ReviewHandler)
    print(f"Panel reviewer: http://127.0.0.1:{args.port}/")
    print(f"Dataset: {dataset.title} ({dataset.stream_width}x{dataset.stream_height})")
    server.serve_forever()


if __name__ == "__main__":
    main()
