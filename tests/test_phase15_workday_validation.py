from __future__ import annotations

import time

import httpx
import pytest

from job_monitor.sources import (
    SourceError,
    SourceInventory,
    WorkdayDeferredError,
    WorkdayRequestController,
)


def _load_harness():
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "phase15_workday_validation.py"
    spec = spec_from_file_location("phase15_workday_validation", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load Workday validation harness from {path}")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


harness = _load_harness()
BudgetedClient = harness.BudgetedClient
CooldownEvidenceError = harness.CooldownEvidenceError
MAX_PHYSICAL_REQUESTS = harness.MAX_PHYSICAL_REQUESTS
SnapshotCooldownStore = harness.SnapshotCooldownStore
ValidationBudget = harness.ValidationBudget
ValidationBudgetExceeded = harness.ValidationBudgetExceeded
_load_cooldown_snapshot = harness._load_cooldown_snapshot


def test_budget_exhaustion_occurs_before_the_next_physical_request():
    budget = ValidationBudget()
    budget.current_company = "adventhealth"
    budget.current_phase = "listing"
    budget.physical_attempts = MAX_PHYSICAL_REQUESTS

    with pytest.raises(ValidationBudgetExceeded):
        budget.before_send()

    assert budget.physical_attempts == MAX_PHYSICAL_REQUESTS


def test_listing_request_cap_counts_retries_as_physical_requests():
    budget = ValidationBudget()
    budget.current_company = "vertex-pharmaceuticals"
    budget.current_phase = "listing"
    budget.listing_attempts[budget.current_company] = 3

    with pytest.raises(ValidationBudgetExceeded):
        budget.before_send()

    assert budget.physical_attempts == 0


def test_cooldown_snapshot_requires_fresh_explicit_host_coverage(tmp_path):
    path = tmp_path / "cooldowns.json"
    path.write_text(
        '{"captured_at":"2026-12-15T12:00:00Z","cooldowns":{"a.example":0}}',
        encoding="utf-8",
    )

    with pytest.raises(CooldownEvidenceError):
        _load_cooldown_snapshot(path, {"a.example", "b.example"})


@pytest.mark.asyncio
async def test_controller_blocks_a_host_in_snapshot_without_transmitting():
    sent = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        return httpx.Response(200, json={})

    host = "adventhealth.wd1.myworkdayjobs.com"
    store = SnapshotCooldownStore({host: time.time() + 600})
    controller = WorkdayRequestController(min_interval_seconds=0, storage=store)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as raw_client:
        client = BudgetedClient(raw_client, ValidationBudget())
        with pytest.raises(WorkdayDeferredError):
            await controller.request(client, "POST", f"https://{host}/wday/cxs/search")

    assert sent == 0
    assert client.budget.physical_attempts == 0


@pytest.mark.asyncio
async def test_retry_attempts_are_counted_and_reused_listing_response_is_observed():
    responses = iter(
        [
            httpx.Response(503, headers={"Retry-After": "0"}, json={"total": 1}),
            httpx.Response(200, json={"total": 1, "jobPostings": [{"externalPath": "/job/a"}]}),
        ]
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        response = next(responses)
        return httpx.Response(
            response.status_code,
            headers=response.headers,
            json=response.json(),
            request=request,
        )

    budget = ValidationBudget()
    budget.current_company = "premier-research"
    budget.current_phase = "listing"
    controller = WorkdayRequestController(min_interval_seconds=0)
    controller._backoff = lambda _attempt: 0
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as raw_client:
        client = BudgetedClient(raw_client, budget)
        response = await controller.request(
            client,
            "POST",
            "https://premierresearch.wd12.myworkdayjobs.com/wday/cxs/jobs",
            json={"offset": 0, "limit": 20},
            phase="listing",
        )

    assert response.status_code == 200
    assert budget.physical_attempts == 2
    assert budget.listing_attempts["premier-research"] == 2
    assert budget.http_outcomes["premier-research"] == [503, 200]
    assert budget.page_evidence["premier-research"][-1] == {
        "offset": 0,
        "reported_total": 1,
        "page_job_count": 1,
    }


def test_partial_inventory_retains_successfully_captured_jobs():
    marker = object()
    inventory = SourceInventory([marker])  # Job payload shape is immaterial to the contract.
    inventory.interrupt(SourceError("short page before reported total"))

    assert inventory.status.value == "partial"
    assert inventory.jobs == [marker]
    assert inventory.error is not None


async def test_redirect_and_wrong_host_cannot_escape_budget():
    seen = []

    def redirect(request):
        seen.append(request.url.host)
        return httpx.Response(302, headers={"Location": "https://other.invalid/"})

    budget = ValidationBudget()
    budget.current_company = "adventhealth"
    host = harness.HOSTS[budget.current_company]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redirect), follow_redirects=True
    ) as raw:
        client = BudgetedClient(raw, budget)
        await client.request("POST", f"https://{host}/", follow_redirects=True)
        with pytest.raises(SourceError):
            await client.request("GET", "https://other.invalid/")
    assert seen == [host]
    assert budget.physical_attempts == 1


async def test_cohort_stops_on_second_cooldown(monkeypatch):
    async def reject(*args, **kwargs):
        pytest.fail("unexpected transmission")

    monkeypatch.setattr(httpx.AsyncClient, "send", reject)
    result = await harness.validate(dict.fromkeys(harness.HOSTS.values(), time.time() + 600))
    assert result["physical_http_attempts_total"] == 0
    assert not result["live_requests_performed"]
    assert len(result["affected_hosts"]) == len(result["employers"]) == 2


async def test_mock_cohort_preserves_listing_on_detail_failure(monkeypatch):
    real = httpx.AsyncClient

    def respond(request):
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "total": 1,
                    "jobPostings": [
                        {
                            "title": "Clinical Research Associate",
                            "externalPath": "/job/US/R-1",
                            "locationsText": "Boston, MA",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real(transport=httpx.MockTransport(respond), **kwargs),
    )
    monkeypatch.setattr(harness, "_candidate_gate", lambda *args: True)
    snapshot = dict.fromkeys(harness.HOSTS.values(), time.time() + 600)
    snapshot[harness.HOSTS["adventhealth"]] = 0
    result = await harness.validate(snapshot)
    first = result["employers"][0]
    assert first["listing_ids"] == first["retained_listing_ids"]
    assert len(first["listing_ids"]) == first["detail_failures"] == 1
    assert first["http_outcomes"] == [200, 404]
    assert result["physical_http_attempts_total"] == 2


def test_workflow_is_manual_and_isolated():
    import re
    from pathlib import Path

    import yaml

    path = Path(".github/workflows/phase15-workday-validation.yml")
    source = path.read_text(encoding="utf-8")
    workflow = yaml.load(source, Loader=yaml.BaseLoader)
    assert set(workflow["on"]) == {"workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    assert list(workflow["jobs"]) == ["validate"]
    job = workflow["jobs"]["validate"]
    assert "github.sha == inputs.reviewed_sha" in job["if"]
    assert "refs/heads/phase1a-integrate-main-d364c36" in job["if"]
    assert re.findall(r"secrets\S*", source) == ["secrets.PREFERENCES_YAML"]
    assert not any(
        name in source.lower()
        for name in ("database_url", "telegram", "monitor run", "postgres", "supabase")
    )
    assert "env -i " in source and "persist-credentials: false" in source
    for step in job["steps"]:
        if "uses" in step:
            assert re.fullmatch(r".+@[a-f0-9]{40}", step["uses"])


def test_synthetic_snapshot_contract(tmp_path):
    import json
    from datetime import UTC, datetime, timedelta

    path = tmp_path / "snapshot.json"
    hosts = set(harness.HOSTS.values())
    now = datetime.now(UTC)
    values = dict.fromkeys(hosts, 0)

    def write(at, data):
        path.write_text(
            json.dumps({"captured_at": at.isoformat(), "cooldowns": data}), encoding="utf-8"
        )

    write(now, values)
    assert _load_cooldown_snapshot(path, hosts) == values
    for at, data in [
        (now - timedelta(seconds=901), values),
        (now + timedelta(minutes=1), values),
        (now, {}),
        (now, dict.fromkeys(hosts, False)),
        (now, dict.fromkeys(hosts, float("inf"))),
    ]:
        write(at, data)
        with pytest.raises(CooldownEvidenceError):
            _load_cooldown_snapshot(path, hosts)


@pytest.mark.parametrize("name", ["DATABASE_URL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"])
async def test_validation_rejects_credentials(monkeypatch, name):
    monkeypatch.setenv(name, "synthetic")
    with pytest.raises(ValueError, match="isolated settings"):
        await harness.validate({})


@pytest.fixture
def validation_job():
    from pathlib import Path

    import yaml

    path = Path(__file__).parents[1] / ".github/workflows/phase15-workday-validation.yml"
    workflow = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert workflow["concurrency"] == {
        "group": "phase15-workday-validation",
        "cancel-in-progress": "false",
    }
    return workflow["jobs"]["validate"]


def test_exact_ref_guard_precedes_checkout_and_preferences(validation_job):
    assert validation_job["if"] == (
        "github.ref == 'refs/heads/phase1a-integrate-main-d364c36' && "
        "github.sha == inputs.reviewed_sha && github.run_attempt == '1'"
    )
    assert "continue-on-error" not in validation_job
    guard, checkout, *rest = validation_job["steps"]
    assert set(guard) == {"name", "shell", "run"}
    assert guard["shell"] == "bash"
    assert "${{" not in guard["run"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"] == {"ref": "${{ github.sha }}", "persist-credentials": "false"}
    preferences = next(step for step in rest if step.get("id") == "preferences")
    assert preferences["env"] == {"PREFERENCES_YAML": "${{ secrets.PREFERENCES_YAML }}"}
    assert all("if" not in step for step in validation_job["steps"][:-1])
    upload = rest[-1]
    assert upload["uses"].startswith("actions/upload-artifact@")
    assert upload["if"] == "always() && steps.validate.outcome == 'success'"
    assert upload["with"]["path"] == "${{ runner.temp }}/phase15-workday-report.json"
    assert upload["with"]["if-no-files-found"] == "error"
    assert upload["with"]["retention-days"] == "7"


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("refs/heads/phase1a-integrate-main-d364c36", 0),
        ("refs/heads/Phase1a-integrate-main-d364c36", 1),
        ("refs/heads/phase1a-integrate-main-D364C36", 1),
        ("refs/heads/PHASE1A-INTEGRATE-MAIN-D364C36", 1),
        ("refs/heads/main", 1),
        ("refs/heads/chore/b3-workflow-registration-d364c36", 1),
        ("refs/heads/phase1a-integrate-main-d364c36-extra", 1),
        ("refs/tags/phase1a-integrate-main-d364c36", 1),
        (None, 1),
    ],
)
def test_execution_ref_in_bash(validation_job, ref, expected):
    import os
    import subprocess

    env = {"PATH": os.environ["PATH"]}
    if ref is not None:
        env["GITHUB_REF"] = ref
    script = validation_job["steps"][0]["run"]
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == expected, result.stderr
    assert result.stdout == ("::error::Unexpected execution ref\n" if expected else "")
