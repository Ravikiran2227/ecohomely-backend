"""Phase 2.5E: the evidence operations CLI (`python -m app.evidence.ops`),
without Azure: the lifecycle policy it prints and checks, the storage smoke
check against the in-memory SDK fake, and the cleanup confirmation gate."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from app.evidence import ops
from app.evidence.azure_blob import AzureBlobEvidenceStorage
from tests.azure_fakes import ACCOUNT_URL, FakeAzure, FakeBlobServiceClient, SignedRequestRefused
from tests.conftest import make_settings

AZURE = {"evidence_storage_provider": "azure_blob", "evidence_azure_account_url": ACCOUNT_URL}


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> Any:
    def use(**values: Any) -> Any:
        s = make_settings(**values)
        monkeypatch.setattr(ops, "get_settings", lambda: s)
        return s
    return use


def test_lifecycle_policy_prints_the_backstop_rule(settings: Any, capsys: pytest.CaptureFixture[str]) -> None:
    settings(**AZURE)
    assert ops.main(["lifecycle-policy"]) == 0
    policy = json.loads(capsys.readouterr().out)
    rule = policy["rules"][0]["definition"]
    assert rule["filters"]["prefixMatch"] == ["evidence/incoming/"]
    assert rule["actions"]["baseBlob"]["delete"] == {"daysAfterCreationGreaterThan": 7}


def test_check_policy_accepts_the_generated_rule_and_refuses_a_dangerous_one(
        settings: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    settings(**AZURE)
    ops.main(["lifecycle-policy"])
    generated = json.loads(capsys.readouterr().out)
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"policy": generated}), encoding="utf-8")  # as `az … management-policy show` wraps it
    assert ops.main(["check-policy", str(good)]) == 0
    generated["rules"][0]["definition"]["filters"]["prefixMatch"] = ["evidence/"]
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(generated), encoding="utf-8")
    assert ops.main(["check-policy", str(bad)]) == 1
    assert "REFUSED" in capsys.readouterr().out


def test_one_account_policy_covers_the_evidence_and_test_containers(
        settings: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    settings(**AZURE)
    assert ops.main(["lifecycle-policy", "--container", "evidence", "--container", "evidence-it"]) == 0
    policy = json.loads(capsys.readouterr().out)
    assert [r["name"] for r in policy["rules"]] == ["evidence-raw-uploads-backstop", "evidence-it-raw-uploads-backstop"]
    path = tmp_path / "both.json"
    path.write_text(json.dumps(policy), encoding="utf-8")
    assert ops.main(["check-policy", str(path), "--container", "evidence", "--container", "evidence-it"]) == 0
    assert ops.main(["check-policy", str(path)]) == 1  # evidence-it is not allowed unless named


def test_cleanup_requires_explicit_confirmation(settings: Any, monkeypatch: pytest.MonkeyPatch,
                                                capsys: pytest.CaptureFixture[str]) -> None:
    settings(**AZURE)
    monkeypatch.setattr("app.evidence.azure_blob.build_azure_blob_storage",
                        lambda s: AzureBlobEvidenceStorage(FakeBlobServiceClient(FakeAzure()), "evidence"))
    assert ops.main(["cleanup-raw"]) == 2
    assert "--confirm" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [
    ["integrity-check", "--limit", "0"],
    ["integrity-check", "--limit", "-5"],
    ["integrity-check", "--limit", str(ops.MAX_INTEGRITY_LIMIT + 1)],
    ["cleanup-raw", "--confirm", "--batch", "0"],
    ["cleanup-raw", "--confirm", "--batch", str(ops.MAX_CLEANUP_BATCH + 1)],
    ["cleanup-raw", "--confirm", "--batch", "lots"],
])
def test_work_per_run_is_bounded(argv: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    # Refused while parsing: no settings are read, no storage or database is touched.
    monkeypatch.setattr(ops, "get_settings", lambda: pytest.fail("settings read for refused arguments"))
    with pytest.raises(SystemExit) as refused:
        ops.main(argv)
    assert refused.value.code == 2


def test_commands_needing_storage_refuse_without_a_provider(settings: Any) -> None:
    settings()
    assert ops.main(["integrity-check"]) == 1
    assert ops.azure_smoke(make_settings())["ok"] is False


def _fake_http(azure: FakeAzure) -> Any:
    def http(method: str, url: str, data: bytes | None = None, headers: dict[str, str] | None = None) -> int:
        now = datetime.now(UTC)
        if "?" not in url:
            return 404  # anonymous access to a private container
        permission = parse_qs(urlsplit(url).query).get("sp", [""])[0]
        try:
            if method == "PUT":
                azure.client_put(url, data or b"", now=now)
                return 201
            if permission != "r":
                return 403
            azure.client_get(url, now=now)
            return 200
        except SignedRequestRefused as refused:
            return 409 if "overwrite" in str(refused) else 403
    return http


def test_azure_smoke_reports_every_check(monkeypatch: pytest.MonkeyPatch) -> None:
    azure = FakeAzure()
    monkeypatch.setattr("app.evidence.azure_blob.build_azure_blob_storage",
                        lambda s: AzureBlobEvidenceStorage(FakeBlobServiceClient(azure), "evidence"))
    monkeypatch.setattr(ops, "_http", _fake_http(azure))
    report = ops.azure_smoke(make_settings(**AZURE))
    assert report == {
        "credential": "managed_identity", "container": "evidence", "delegation_key_and_upload_link": True,
        "put_with_link_status": 201, "overwrite_with_create_only_link_status": 409, "read_back_matches": True,
        "read_with_upload_link_status": 403, "anonymous_read_status": 404, "read_link_status": 200,
        "deleted": True, "ok": True,
    }
    assert azure.blobs == {}  # the smoke object is gone
    assert "sig=" not in json.dumps(report)


def test_azure_smoke_fails_closed_when_storage_is_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    azure = FakeAzure()
    azure.available = False
    monkeypatch.setattr("app.evidence.azure_blob.build_azure_blob_storage",
                        lambda s: AzureBlobEvidenceStorage(FakeBlobServiceClient(azure), "evidence"))
    report = ops.azure_smoke(make_settings(**AZURE))
    assert report["ok"] is False and report["storage_unavailable_during"] == "get_user_delegation_key"
