#!/usr/bin/env python3
"""Unit tests for Apify PPE publisher bundle validation, SOURCE_FILES collection, and smoke-run gate."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.publish_apify_ppe import (  # noqa: E402
    build_actor_payloads,
    build_ppe_pricing_info,
    collect_actor_source_files,
    main as publish_main,
    publish_actor,
    validate_publish_bundle,
)


class _FakeDatasetClient:
    def __init__(self, items: list[dict[str, object]]) -> None:
        self._items = items

    def list_items(self, limit: int = 10) -> object:
        return type("ItemsPage", (), {"items": self._items[:limit]})()


class _FakeActorClient:
    def __init__(self, state: dict[str, object]) -> None:
        self.state = state

    def get(self) -> dict[str, object] | None:
        return self.state.get("existing")  # type: ignore[return-value]

    def update(self, **kwargs: object) -> dict[str, object]:
        self.state["updates"].append(kwargs)  # type: ignore[attr-defined]
        if "is_public" in kwargs:
            self.state["is_public"] = kwargs["is_public"]
        if kwargs.get("pricing_infos"):
            self.state["pricing_infos"] = kwargs["pricing_infos"]
        return {"id": "act-123", "isPublic": self.state["is_public"]}

    def build(self, **kwargs: object) -> dict[str, object]:
        self.state["builds"].append(kwargs)  # type: ignore[attr-defined]
        return {"id": "bld-123", "status": self.state["build_status"]}

    def call(self, **kwargs: object) -> dict[str, object]:
        self.state["runs"].append(kwargs)  # type: ignore[attr-defined]
        return {
            "id": "run-123",
            "status": self.state["run_status"],
            "defaultDatasetId": "ds-123",
        }


class _FakeActorsCollection:
    def __init__(self, state: dict[str, object]) -> None:
        self.state = state

    def create(self, **kwargs: object) -> dict[str, object]:
        self.state["created"] = kwargs
        self.state["is_public"] = kwargs.get("is_public", False)
        return {"id": "act-123", "isPublic": self.state["is_public"]}


class _FakeApifyClient:
    def __init__(
        self,
        *,
        existing: dict[str, object] | None = None,
        build_status: str = "SUCCEEDED",
        run_status: str = "SUCCEEDED",
        dataset_items: list[dict[str, object]] | None = None,
    ) -> None:
        self.state: dict[str, object] = {
            "existing": existing,
            "build_status": build_status,
            "run_status": run_status,
            "is_public": False,
            "updates": [],
            "builds": [],
            "runs": [],
            "created": None,
            "pricing_infos": None,
        }
        self._items = dataset_items if dataset_items is not None else [{"record_type": "job", "id": "1"}]

    def actor(self, _slug_or_id: str) -> _FakeActorClient:
        return _FakeActorClient(self.state)

    def actors(self) -> _FakeActorsCollection:
        return _FakeActorsCollection(self.state)

    def dataset(self, _dataset_id: str) -> _FakeDatasetClient:
        return _FakeDatasetClient(self._items)


class PublishApifyPpeTests(unittest.TestCase):
    def test_real_workspace_passes_bundle_validation_and_dry_run_cli(self) -> None:
        self.assertEqual(validate_publish_bundle(ROOT), [])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = publish_main(["--dry-run", "--make-public"])
        self.assertEqual(rc, 0)
        summary = json.loads(buf.getvalue())
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["mode"], "dry_run")
        self.assertLessEqual(summary["title_length"], 63)
        self.assertEqual(summary["memory_mbytes"], 512)
        events = summary["pricing_info"]["pricingPerEvent"]["actorChargeEvents"]
        self.assertEqual(events["apify-actor-start"]["eventPriceUsd"], 0.00005)
        self.assertTrue(events["apify-actor-start"]["isOneTimeEvent"])
        self.assertEqual(events["job_extracted"]["eventPriceUsd"], 0.002)
        self.assertTrue(events["job_extracted"]["isPrimaryEvent"])
        self.assertEqual(events["company_signal_synthesized"]["eventPriceUsd"], 0.01)

    def test_collect_source_files_excludes_ignored_and_secret_paths(self) -> None:
        files = collect_actor_source_files(ROOT)
        names = {f["name"] for f in files}
        self.assertIn(".actor/actor.json", names)
        self.assertIn(".actor/pay_per_event.json", names)
        self.assertIn(".actor/smoke_input.json", names)
        self.assertIn(".actor/standby_policy.json", names)
        self.assertIn("LICENSE", names)
        self.assertIn("src/main.py", names)
        self.assertIn("server.json", names)
        self.assertIn("templates/github-workflows/publish-mcp.yml", names)
        self.assertNotIn(".github/workflows/publish-mcp.yml", names)
        for forbidden_prefix in (".venv/", ".git/", "evidence/", "storage/", "__pycache__/"):
            self.assertFalse(any(n.startswith(forbidden_prefix) for n in names), forbidden_prefix)
        self.assertNotIn("WAR_ROOM_SPEC.md", names)
        self.assertFalse(any(n.startswith("WAR_ROOM_SPEC") for n in names))
        self.assertNotIn("COMMERCIAL_VIABILITY_AUDIT.json", names)

    def test_validate_bundle_catches_bad_title_or_manual_start_charge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy_root = Path(tmp) / "repo"
            for rel in (".actor", "assets", "templates", "src"):
                shutil.copytree(ROOT / rel, copy_root / rel)
            for fname in ("README.md", "requirements.txt", "server.json", "pyproject.toml", "LICENSE"):
                shutil.copy2(ROOT / fname, copy_root / fname)

            self.assertEqual(validate_publish_bundle(copy_root), [])

            # Mutate title > 63 chars & inject manual apify-actor-start charge
            actor_path = copy_root / ".actor" / "actor.json"
            actor_data = json.loads(actor_path.read_text(encoding="utf-8"))
            actor_data["title"] = "X" * 64
            actor_path.write_text(json.dumps(actor_data), encoding="utf-8")

            bad_src = copy_root / "src" / "bad_charge.py"
            bad_src.write_text("async def f(a):\n    await a.charge('apify-actor-start')\n", encoding="utf-8")

            errs = validate_publish_bundle(copy_root)
            self.assertTrue(any("1..63 chars" in e for e in errs))
            self.assertTrue(any("apify-actor-start" in e for e in errs))

    def test_publish_actor_smoke_gate_enforces_succeeded_and_nonempty_dataset_before_public(self) -> None:
        # 1. Happy path: create -> build -> PPE -> smoke SUCCEEDED & >0 items -> isPublic=True
        client_ok = _FakeApifyClient(existing=None, build_status="SUCCEEDED", run_status="SUCCEEDED", dataset_items=[{"id": "j1"}])
        res = publish_actor(ROOT, client=client_ok, make_public=True)
        self.assertEqual(res["build_status"], "SUCCEEDED")
        self.assertEqual(res["run_status"], "SUCCEEDED")
        self.assertEqual(res["dataset_items_checked"], 1)
        self.assertTrue(res["is_public"])
        # Created privately first, and only updated to is_public=True at the very end!
        self.assertFalse(client_ok.state["created"]["is_public"])  # type: ignore[index]
        self.assertTrue(client_ok.state["updates"][-1]["is_public"])  # type: ignore[index]

        # 2. Failed run blocks isPublic
        client_fail = _FakeApifyClient(existing={"id": "act-123", "isPublic": False}, run_status="FAILED")
        with self.assertRaises(RuntimeError):
            publish_actor(ROOT, client=client_fail, make_public=True)
        self.assertFalse(any(u.get("is_public") is True for u in client_fail.state["updates"]))  # type: ignore[attr-defined]

        # 3. Empty dataset blocks isPublic even if run SUCCEEDED
        client_empty = _FakeApifyClient(existing={"id": "act-123", "isPublic": False}, run_status="SUCCEEDED", dataset_items=[])
        with self.assertRaises(RuntimeError):
            publish_actor(ROOT, client=client_empty, make_public=True)
        self.assertFalse(any(u.get("is_public") is True for u in client_empty.state["updates"]))  # type: ignore[attr-defined]

    def test_ppe_pricing_builder_matches_apify_update_schema(self) -> None:
        payloads = build_actor_payloads(ROOT)
        info = build_ppe_pricing_info(payloads["ppe_manifest"])
        self.assertEqual(info["pricingModel"], "PAY_PER_EVENT")
        events = info["pricingPerEvent"]["actorChargeEvents"]
        self.assertEqual(set(events.keys()), {"apify-actor-start", "job_extracted", "company_signal_synthesized"})
        self.assertTrue(events["job_extracted"]["isPrimaryEvent"])

    def test_existing_actor_update_never_resends_pricing_infos(self) -> None:
        client_existing = _FakeApifyClient(
            existing={"id": "act-live-123", "isPublic": True},
            build_status="SUCCEEDED",
            run_status="SUCCEEDED",
            dataset_items=[{"id": "j1"}],
        )
        res = publish_actor(ROOT, client=client_existing, make_public=True)
        self.assertEqual(res["build_status"], "SUCCEEDED")
        self.assertEqual(res["run_status"], "SUCCEEDED")
        self.assertTrue(res["is_public"])
        self.assertIsNone(client_existing.state["pricing_infos"])
        self.assertFalse(any("pricing_infos" in u for u in client_existing.state["updates"]))  # type: ignore[attr-defined]
        self.assertTrue(any("pricingInfos" in w for w in res["warnings"]))


if __name__ == "__main__":
    unittest.main()
