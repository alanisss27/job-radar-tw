import asyncio
import json
import logging
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy import select, update

from job_monitor import pipeline
from job_monitor.config import SearchPreferences, Settings, load_profiles
from job_monitor.models import AtsType, CompanyConfig, RawJob
from job_monitor.notifier import render_run_summary
from job_monitor.sources import (
    SourceError,
    SourceRunner,
    WorkdayChallengeError,
    WorkdayDeferredError,
    WorkdayRequestController,
    WorkdayRequestError,
)
from job_monitor.storage import Storage, companies, jobs, source_runs


@pytest.mark.parametrize("count", [0, 1, 8, 25])
def test_summary_error_total_and_displayed_count(count):
    summary = render_run_summary(
        run_key="test",
        stats={},
        errors=[{"company": f"source-{i}", "error": "<HTTP 429>"} for i in range(count)],
        matched_jobs=[],
        zero_job_sources=[],
    )
    if count:
        assert f"共 {count} 筆，目前列出 {min(count, 8)} 筆" in summary
        assert summary.count("&lt;HTTP 429&gt;") == min(count, 8)
        assert "source-8:" not in summary
    else:
        assert "來源錯誤" not in summary


@pytest.mark.parametrize(
    "value,expected",
    [
        ("2", 2),
        ("999", 999),
        ("-1", None),
        ("invalid", None),
        ("nan", None),
        ("inf", None),
        (None, None),
    ],
)
def test_retry_after_parsing(value, expected):
    headers = {} if value is None else {"Retry-After": value}
    assert WorkdayRequestController._retry_after(httpx.Response(429, headers=headers)) == expected


@pytest.mark.parametrize("seconds", [-10, 20, 60])
def test_retry_after_http_date_is_not_capped(monkeypatch, seconds):
    monkeypatch.setattr("job_monitor.sources.time.time", lambda: 1000)
    date = format_datetime(datetime.fromtimestamp(1000 + seconds, UTC), usegmt=True)
    response = httpx.Response(429, headers={"Retry-After": date})
    assert WorkdayRequestController._retry_after(response) == max(0, seconds)


@pytest.mark.parametrize("retry_after", [None, "invalid", "nan", "-1", "2", "31"])
async def test_429_diagnostics_are_safe_and_measure_actual_wait(monkeypatch, caplog, retry_after):
    clock = [100.0]
    sleeps = []
    calls = []

    async def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds + 0.125

    monkeypatch.setattr("job_monitor.sources.asyncio.sleep", sleep)
    monkeypatch.setattr("job_monitor.sources.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("job_monitor.sources.random.uniform", lambda *_: 0.1)

    def handler(request):
        calls.append(request)
        headers = {"x-request-id": "safe-id:123", "Set-Cookie": "secret-cookie"}
        if retry_after is not None:
            headers["Retry-After"] = retry_after
        return httpx.Response(429 if len(calls) == 1 else 200, headers=headers, text="secret-body")

    caplog.set_level(logging.WARNING, logger="job_monitor.sources")
    controller = WorkdayRequestController(min_interval_seconds=0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        if retry_after == "31":
            with pytest.raises(WorkdayRequestError, match="Retry-After 31s exceeds wait budget"):
                await controller.request(client, "GET", "https://example.test/private?token=secret")
            assert len(calls) == 1
            assert not sleeps
            assert "action=stop_retry_after_budget" in caplog.text
            assert "waited_seconds=0.000" in caplog.text
        elif retry_after == "2":
            await controller.request(client, "GET", "https://example.test/private?token=secret")
            assert len(calls) == 2
            assert sleeps == [2.0]
            assert "waited_seconds=2.125" in caplog.text
        else:
            with pytest.raises(WorkdayRequestError, match="HTTP 429"):
                await controller.request(client, "GET", "https://example.test/private?token=secret")
            assert len(calls) == 1
            assert not sleeps
            assert "action=stop_429_without_retry_after" in caplog.text
    assert "attempt=1/3" in caplog.text
    assert "request_id=x-request-id:safe-id:123" in caplog.text
    assert "retry_after_seconds=" in caplog.text
    assert "content_type=text/plain cf_mitigated=absent" in caplog.text
    assert "secret" not in caplog.text
    assert "/private" not in caplog.text


async def test_persistent_429_logs_final_attempt_and_rejects_unsafe_id(monkeypatch, caplog):
    async def sleep(_):
        pass

    monkeypatch.setattr("job_monitor.sources.asyncio.sleep", sleep)
    caplog.set_level(logging.WARNING, logger="job_monitor.sources")
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            429, headers={"Retry-After": "0", "x-request-id": "unsafe\nforged-log"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(WorkdayRequestError, match="HTTP 429"):
            await WorkdayRequestController(min_interval_seconds=0).request(
                client, "POST", "https://example.test/jobs"
            )
    assert len(calls) == 3
    assert "attempt=3/3" in caplog.text
    assert "action=stop_attempts" in caplog.text
    assert "request_id=unavailable" in caplog.text
    assert "forged-log" not in caplog.text


@pytest.mark.parametrize(
    "detail,validate,retry_after,challenge",
    [
        (False, False, "60", False),
        (False, False, None, False),
        (True, False, "60", False),
        (True, True, "60", False),
        (True, False, None, False),
        (True, True, "invalid", False),
        (True, False, "0", False),
        (True, True, "0", False),
        (False, False, "0", True),
        (True, False, "0", True),
        (True, True, "0", True),
    ],
)
@respx.mock
async def test_429_source_failure_preserves_inventory(
    tmp_path, monkeypatch, detail, validate, retry_after, challenge
):
    company = CompanyConfig(
        slug="acme",
        name="Acme",
        careers_url="https://example.test/jobs",
        ats_type="workday",
        industry="tech",
        profiles=["clinical-discovery"],
        source_verified=True,
        ats_config={
            "endpoint": "https://example.test/jobs",
            "site": "acme",
            "detail_base_url": "https://example.test/careers",
            "detail_api_base": "https://example.test/details",
            "validate_location_facets": validate,
            "facet_patterns": {"locations": "US"} if validate else {},
        },
    )
    db = Storage(f"sqlite:///{tmp_path / 'inventory.db'}", create_schema=True)
    company_id = db.sync_company(company)
    seed = db.start_run("seed")
    raw = RawJob(
        source_company="acme",
        external_job_id="old",
        title="Existing job",
        location_raw="US",
        description_raw="Existing",
        url="https://example.test/job/old",
    )
    db.upsert_job(company_id, seed, raw)
    db.finish_run(seed, {}, [])
    # One more missing scan would close this job if failure protection regressed.
    with db.engine.begin() as conn:
        conn.execute(update(jobs).values(missing_count=1))
    monkeypatch.setattr(pipeline, "Storage", lambda *a, **kw: db)
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    status = 429
    if challenge:
        headers["cf-mitigated"] = "challenge"
    listing = respx.post(company.ats_config["endpoint"])
    if detail:
        listing.respond(
            200,
            json={
                "total": 1,
                "facets": [
                    {"facetParameter": "locations", "values": [{"id": "us", "descriptor": "US"}]}
                ],
                "jobPostings": [
                    {
                        "externalPath": "/job/new",
                        "title": "Clinical Project Manager",
                        "locationsText": "US",
                    }
                ],
            },
        )
        failed = respx.get("https://example.test/details/job/new").respond(status, headers=headers)
    else:
        failed = listing.respond(status, headers=headers)

    settings = Settings(
        _env_file=None,
        database_url="sqlite:///unused",
        telegram_bot_token=None,
        telegram_chat_id=None,
        llm_enabled=False,
    )
    report = await pipeline.run_pipeline(
        settings,
        [company],
        load_profiles(Path("config/profiles.yml")),
        SearchPreferences(),
        run_key="429-test",
    )
    expected_requests = 3 if retry_after == "0" and not challenge else 1
    assert failed.call_count == expected_requests
    assert report.jobs_closed == 0
    if detail:
        assert report.sources_complete == report.jobs_fetched == report.detail_requests_failed == 1
        assert report.scan_outcome == "scan_completed"
    else:
        assert report.sources_failed == 1 and report.jobs_fetched == 0
        assert report.scan_outcome == "scan_failed"
        assert report.errors[0]["coverage"] == "unavailable"
        assert f"HTTP {status}" in report.errors[0]["error"]
        if challenge:
            assert "Cloudflare challenge" in report.errors[0]["error"]
    followup = await pipeline.run_pipeline(
        settings, [company], {}, SearchPreferences(), run_key="daily-429-followup", scheduled=True
    )
    assert followup.sources_succeeded == 0
    assert followup.sources_deferred == 1
    assert followup.scan_outcome == "scan_failed"
    assert followup.jobs_fetched == followup.jobs_closed == 0
    assert followup.zero_job_sources == []
    assert followup.errors[0]["kind"] == "workday_deferred"
    assert followup.errors[0]["coverage"] == "unavailable"
    assert "host cooldown" in followup.errors[0]["error"]
    assert failed.call_count == expected_requests
    with db.engine.connect() as conn:
        row = conn.execute(
            select(jobs.c.status, jobs.c.missing_count).where(jobs.c.external_job_id == "old")
        ).one()
        assert tuple(row) == ("active", 1)
        assert conn.execute(select(companies.c.consecutive_failures)).scalar_one() == int(
            not detail
        )
        run = (
            conn.execute(select(source_runs).where(source_runs.c.run_key == "429-test"))
            .mappings()
            .one()
        )
        assert run["status"] == ("success" if detail else "failed")
    db.engine.dispose()


def workday_company(tenant: str, host: str | None = None) -> CompanyConfig:
    domain = f"{host or tenant}.test"
    site = f"https://{domain}"
    return CompanyConfig(
        slug=tenant,
        name=tenant,
        careers_url=site + "/careers",
        ats_type="workday",
        industry="tech",
        profiles=["tech"],
        source_verified=True,
        ats_config={
            "endpoint": site + "/jobs",
            "site": domain,
            "detail_base_url": site + "/careers",
        },
    )


@pytest.mark.parametrize("status", [200, 403, 429, 503])
async def test_confirmed_cloudflare_challenge_stops_immediately(status, caplog):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            status,
            headers={"CF-Mitigated": "challenge", "Retry-After": "2"},
            text="challenge-body",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        controller = WorkdayRequestController(min_interval_seconds=0)
        with pytest.raises(WorkdayChallengeError, match="Cloudflare challenge"):
            await controller.request(client, "GET", "https://one.test/details")
        with pytest.raises(WorkdayDeferredError, match="host cooldown"):
            await controller.request(client, "POST", "https://one.test/listings")
    assert len(requests) == 1
    assert "stop_cloudflare_challenge" in caplog.text
    assert "classification=cloudflare_challenge" in caplog.text
    assert controller.rate_limited_hosts == set()
    assert "challenge-body" not in caplog.text


async def test_retry_after_wait_budget_is_cumulative(monkeypatch):
    waits = []

    async def sleep(delay):
        waits.append(delay)

    monkeypatch.setattr("job_monitor.sources.asyncio.sleep", sleep)
    transport = httpx.MockTransport(lambda _: httpx.Response(429, headers={"Retry-After": "20"}))
    async with httpx.AsyncClient(transport=transport) as client:
        controller = WorkdayRequestController(min_interval_seconds=0)
        with pytest.raises(WorkdayRequestError, match="exceeds wait budget"):
            await controller.request(client, "POST", "https://one.test/jobs")
    assert waits == [20]


async def test_retry_after_wait_budget_is_shared_across_hosts(monkeypatch):
    waits = []
    attempts = set()

    async def sleep(delay):
        waits.append(delay)

    def handler(request):
        if request.url.host in attempts:
            return httpx.Response(200)
        attempts.add(request.url.host)
        return httpx.Response(429, headers={"Retry-After": "25"})

    monkeypatch.setattr("job_monitor.sources.asyncio.sleep", sleep)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        controller = WorkdayRequestController(min_interval_seconds=0)
        await controller.request(client, "POST", "https://one.test/jobs")
        await controller.request(client, "POST", "https://two.test/jobs")
        with pytest.raises(WorkdayRequestError, match="exceeds wait budget"):
            await controller.request(client, "POST", "https://three.test/jobs")
    assert waits == [25, 25]
    assert controller.rate_limited_hosts == {"three.test"}


async def test_shared_pacing_across_tenants(monkeypatch):
    clock = [200.0]
    started = []

    async def sleep(delay):
        clock[0] += delay

    def handler(request):
        started.append((request.url.host, clock[0]))
        return httpx.Response(200, json={"total": 0, "jobPostings": []})

    monkeypatch.setattr("job_monitor.sources.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("job_monitor.sources.asyncio.sleep", sleep)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        runner = SourceRunner(client)
        runner.workday_controller = WorkdayRequestController(min_interval_seconds=1.5)
        await asyncio.gather(
            runner.fetch(workday_company("one")), runner.fetch(workday_company("two"))
        )
    assert started == [("one.test", 200.0), ("two.test", 201.5)]


async def test_waiting_workday_tenants_leave_global_worker_available():
    first_started = asyncio.Event()
    second_queued = asyncio.Event()
    release_first = asyncio.Event()

    async def handler(request):
        if request.url.host == "one.test":
            first_started.set()
            await release_first.wait()
        if request.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json={"jobs": []})
        return httpx.Response(200, json={"total": 0, "jobPostings": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        runner = SourceRunner(client, max_concurrency=2)
        runner.workday_controller = WorkdayRequestController(min_interval_seconds=0)
        greenhouse = workday_company("greenhouse").model_copy(
            update={
                "ats_type": AtsType.GREENHOUSE,
                "ats_config": {"board_token": "acme"},
            }
        )

        async def fetch_second():
            second_queued.set()
            return await runner.fetch(workday_company("two"))

        first = asyncio.create_task(runner.fetch(workday_company("one")))
        await first_started.wait()
        second = asyncio.create_task(fetch_second())
        await second_queued.wait()
        try:
            assert await asyncio.wait_for(runner.fetch(greenhouse), timeout=2) == []
        finally:
            release_first.set()
            await asyncio.gather(first, second)


@pytest.mark.parametrize("retry_after,label", [("31", "rate-limit"), (None, "unclassified")])
@pytest.mark.respx(assert_all_called=False)
async def test_breaker_counts_distinct_terminal_hosts_and_keeps_other_sources_running(
    tmp_path, monkeypatch, respx_mock, retry_after, label
):
    one = workday_company("one")
    same_host = workday_company("same-host", host="one")
    two = workday_company("two")
    deferred = workday_company("three")
    greenhouse = workday_company("greenhouse").model_copy(
        update={"ats_type": AtsType.GREENHOUSE, "ats_config": {"board_token": "acme"}}
    )
    database_url = f"sqlite:///{tmp_path / 'breaker.db'}"
    db = Storage(database_url, create_schema=True)
    company_id = db.sync_company(deferred)
    seed = db.start_run("seed")
    db.upsert_job(
        company_id,
        seed,
        RawJob(
            source_company=deferred.slug,
            external_job_id="existing",
            title="Existing job",
            location_raw="US",
            description_raw="Existing",
            url="https://three.test/careers/existing",
        ),
    )
    db.finish_run(seed, {}, [])
    with db.engine.begin() as conn:
        conn.execute(update(jobs).values(missing_count=1))
    db.engine.dispose()

    headers = {} if retry_after is None else {"Retry-After": retry_after}
    first = respx_mock.post("https://one.test/jobs").respond(429, headers=headers)
    second = respx_mock.post("https://two.test/jobs").respond(429, headers=headers)
    skipped = respx_mock.post("https://three.test/jobs").respond(200, json={"jobPostings": []})
    other = respx_mock.get(
        "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true"
    ).respond(200, json={"jobs": [], "meta": {"total": 0}})
    settings = Settings(_env_file=None, database_url=database_url, workday_breaker_threshold=2)

    async def sleep(_):
        pass

    monkeypatch.setattr("job_monitor.sources.asyncio.sleep", sleep)
    report = await pipeline.run_pipeline(
        settings, [one, same_host, two, deferred, greenhouse], {}, SearchPreferences()
    )
    assert first.call_count == second.call_count == other.call_count == 1
    assert skipped.call_count == 0
    assert report.sources_attempted == 5
    assert report.sources_succeeded == 1
    assert report.sources_deferred == 2
    assert report.scan_outcome == "scan_partial"
    assert report.zero_job_sources == ["greenhouse"]
    assert report.jobs_closed == 0
    errors = {row["company"]: row for row in report.errors}
    assert "host cooldown" in errors["same-host"]["error"]
    assert f"terminal {label} HTTP 429" in errors["three"]["error"]
    with db.engine.connect() as conn:
        assert tuple(conn.execute(select(jobs.c.status, jobs.c.missing_count)).one()) == (
            "active",
            1,
        )
        assert (
            conn.scalar(
                select(companies.c.consecutive_failures).where(companies.c.id == company_id)
            )
            == 0
        )
    db.engine.dispose()


async def test_persisted_retry_after_survives_new_storage_and_expires(tmp_path, monkeypatch):
    database_url = f"sqlite:///{tmp_path / 'cooldown.db'}"
    host = "one.test"
    url = f"https://{host}/jobs"
    epoch = [1000.0]
    replies = iter(
        [
            httpx.Response(429, headers={"Retry-After": "7200"}),
            httpx.Response(200),
        ]
    )
    monkeypatch.setattr("job_monitor.sources.time.time", lambda: epoch[0])
    storage = Storage(database_url, create_schema=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: next(replies))) as client:
        controller = WorkdayRequestController(min_interval_seconds=0, storage=storage)
        with pytest.raises(WorkdayRequestError, match="exceeds wait budget"):
            await controller.request(client, "POST", url)
        storage.engine.dispose()
        reopened = Storage(database_url)
        reopened.extend_workday_cooldown(host, 1600)
        controller = WorkdayRequestController(min_interval_seconds=0, storage=reopened)
        epoch[0] = 8199
        with pytest.raises(WorkdayDeferredError, match="host cooldown"):
            await controller.request(client, "GET", url)
        epoch[0] = 8200
        assert (await controller.request(client, "GET", url)).status_code == 200
        reopened.engine.dispose()


@pytest.mark.parametrize("status", [429, 503])
async def test_short_retry_after_retains_exponential_backoff(monkeypatch, caplog, status):
    waits = []
    attempts = iter([status, status, 200])

    async def sleep(delay):
        waits.append(delay)

    monkeypatch.setattr("job_monitor.sources.asyncio.sleep", sleep)
    monkeypatch.setattr("job_monitor.sources.random.uniform", lambda *_: 0.1)
    headers = {"Retry-After": "0", "Content-Type": "application/json; charset=UTF-8"}
    transport = httpx.MockTransport(lambda _: httpx.Response(next(attempts), headers=headers))
    async with httpx.AsyncClient(transport=transport) as client:
        controller = WorkdayRequestController(min_interval_seconds=0)
        response = await controller.request(client, "POST", "https://one.test/jobs")
        assert response.status_code == 200
    assert waits == [0.6, 1.1]
    classification = "rate_limit" if status == 429 else "transient_service_error"
    assert f"classification={classification} content_type=application/json" in caplog.text


@pytest.mark.parametrize("status", [403, 404])
async def test_workday_permanent_http_error_is_not_retried(caplog, status):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, headers={"Content-Type": "text/html"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        controller = WorkdayRequestController(min_interval_seconds=0)
        with pytest.raises(httpx.HTTPStatusError):
            await controller.request(client, "POST", "https://one.test/jobs")
    assert len(calls) == 1
    assert controller.rate_limited_hosts == set()
    assert f"status={status}" in caplog.text
    assert "content_type=text/html cf_mitigated=absent" in caplog.text


@pytest.mark.parametrize("failure", [200, 404, 429, "detail"])
async def test_incomplete_fetch_does_not_replace_or_close_stored_job(
    tmp_path, monkeypatch, respx_mock, failure
):
    company = workday_company("acme")
    company.profiles = ["clinical-discovery"]
    company.ats_config["limit"] = 1
    db = Storage(f"sqlite:///{tmp_path / 'later-page.db'}", create_schema=True)
    company_id = db.sync_company(company)
    seed = db.start_run("seed")
    db.upsert_job(
        company_id,
        seed,
        RawJob(
            source_company=company.slug,
            external_job_id="/job/existing",
            title="Existing job",
            location_raw="US",
            description_raw="Complete existing description",
            url="https://acme.test/careers/job/existing",
        ),
    )
    db.finish_run(seed, {}, [])
    with db.engine.begin() as conn:
        conn.execute(update(jobs).values(missing_count=1))
    monkeypatch.setattr(pipeline, "Storage", lambda *a, **kw: db)

    if failure == "detail":
        company.ats_config.update(
            detail_api_base="https://acme.test/details",
            validate_location_facets=True,
            facet_patterns={"locations": "US"},
        )
        respx_mock.get("https://acme.test/details/job/existing").respond(403)

    def listing(request):
        query = json.loads(request.content)
        if failure == "detail" and not query["appliedFacets"]:
            return httpx.Response(
                200,
                json={
                    "facets": [
                        {
                            "facetParameter": "locations",
                            "values": [{"id": "us", "descriptor": "US"}],
                        }
                    ]
                },
            )
        if query["offset"] == 0:
            return httpx.Response(
                200,
                json={
                    "total": 1 if failure == "detail" else 2,
                    "jobPostings": [
                        {
                            "title": "Clinical Project Manager",
                            "externalPath": "/job/existing",
                        }
                    ],
                },
            )
        return httpx.Response(failure, json={"total": 0, "jobPostings": []})

    route = respx_mock.post(company.ats_config["endpoint"]).mock(side_effect=listing)
    settings = Settings(_env_file=None, database_url="sqlite:///unused", llm_enabled=False)
    report = await pipeline.run_pipeline(
        settings,
        [company],
        load_profiles(Path("config/profiles.yml")),
        SearchPreferences(),
        run_key="later-page-test",
    )
    assert route.call_count == 2
    assert report.jobs_fetched == 1
    assert report.jobs_closed == report.notifications == 0
    if failure == "detail":
        assert report.sources_complete == report.detail_requests_failed == 1
        assert report.scan_outcome == "scan_completed"
    else:
        assert report.sources_partial == 1
        assert report.errors[0]["coverage"] == "partial"
        assert report.scan_outcome == "scan_partial"
    assert report.zero_job_sources == []
    with db.engine.connect() as conn:
        row = conn.execute(
            select(jobs.c.status, jobs.c.missing_count, jobs.c.description_raw)
        ).one()
        assert tuple(row) == ("active", 0, "Complete existing description")
    db.engine.dispose()


async def test_greenhouse_missing_board_is_unavailable(respx_mock):
    company = workday_company("greenhouse").model_copy(
        update={"ats_type": AtsType.GREENHOUSE, "ats_config": {"board_token": "acme"}}
    )
    respx_mock.get("https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true").respond(
        404, json={"error": "Not found"}
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(SourceError, match=r"Greenhouse board unavailable \(HTTP 404\)"):
            await SourceRunner(client).fetch(company)
