from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from job_monitor import pipeline
from job_monitor.config import Settings, load_companies, load_preferences, load_profiles
from job_monitor.models import CompanyConfig, RawJob
from job_monitor.sources import (
    CityOfHopeSource,
    InventoryStatus,
    SourceRunner,
    WorkdayRequestController,
    WorkdaySource,
)
from job_monitor.storage import Storage, jobs


def workday_company():
    return CompanyConfig(
        slug="test-workday",
        name="Workday employer",
        careers_url="https://workday.example/jobs",
        ats_type="workday",
        industry="clinical",
        profiles=["clinical-discovery"],
        source_verified=True,
        ats_config={
            "endpoint": "https://workday.example/jobs",
            "site": "workday.example",
            "limit": 2,
            "detail_base_url": "https://workday.example",
            "detail_api_base": "https://workday.example",
        },
    )


def posting(number, title="Clinical Project Manager"):
    return {
        "title": title,
        "externalPath": f"/job/{number}",
        "locationsText": "Remote, United States",
        "postedDate": "2026-12-01",
    }


@pytest.mark.parametrize(
    ("pages", "status", "ids"),
    [
        ([(0, [])], InventoryStatus.EMPTY, []),
        ([(2, [1, 2])], InventoryStatus.COMPLETE, [1, 2]),
        ([(3, [1, 2]), (3, [3])], InventoryStatus.COMPLETE, [1, 2, 3]),
        ([(3, [1])], InventoryStatus.PARTIAL, [1]),
        ([(3, [1, 2]), (3, [])], InventoryStatus.PARTIAL, [1, 2]),
        ([(3, [1, 2]), (0, [3])], InventoryStatus.PARTIAL, [1, 2, 3]),
        ([(3, [1, 2]), (4, [3])], InventoryStatus.PARTIAL, [1, 2, 3]),
        ([(3, [1, 2]), (3, [1, 2])], InventoryStatus.PARTIAL, [1, 2]),
        ([(2, [1, 1])], InventoryStatus.PARTIAL, [1]),
        ([(3, [1, 2]), None], InventoryStatus.PARTIAL, [1, 2]),
        ([None], InventoryStatus.FAILED, []),
    ],
)
async def test_workday_inventory_preserves_unique_ids_and_requires_evidence(pages, status, ids):
    responses = iter(pages)

    def respond(request):
        assert request.method == "POST"
        page = next(responses)
        if page is None:
            return httpx.Response(429)
        total, ids = page
        return httpx.Response(200, json={"total": total, "jobPostings": [posting(i) for i in ids]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        runner = SourceRunner(client)
        runner.workday_controller = WorkdayRequestController(0)
        result = await runner.fetch_inventory(workday_company())
    assert result.status is status
    assert [job.stable_external_id for job in result.jobs] == [f"/job/{i}" for i in ids]
    assert result.complete == (status in {InventoryStatus.EMPTY, InventoryStatus.COMPLETE})


async def test_workday_scoped_queries_allow_overlap():
    company = workday_company()
    company.ats_config["search_texts"] = ["clinical", "research"]
    pages = iter([[1, 2], [2, 3]])

    def respond(request):
        return httpx.Response(
            200, json={"total": 2, "jobPostings": [posting(i) for i in next(pages)]}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        runner = SourceRunner(client)
        runner.workday_controller = WorkdayRequestController(0)
        result = await runner.fetch_inventory(company)
    assert result.status is InventoryStatus.COMPLETE
    assert [job.stable_external_id for job in result.jobs] == ["/job/1", "/job/2", "/job/3"]


@pytest.mark.parametrize("slug", ["vertex-pharmaceuticals", "thermo-fisher-ppd"])
async def test_known_workday_continuation_zero_reconciles_to_initial_total(slug):
    company = workday_company()
    company.slug = slug
    if slug == "thermo-fisher-ppd":
        company.ats_config["strict_pagination"] = True
    pages = iter([(3, [1, 2]), (0, [3])])

    def respond(request):
        total, ids = next(pages)
        return httpx.Response(200, json={"total": total, "jobPostings": [posting(i) for i in ids]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        runner = SourceRunner(client)
        runner.workday_controller = WorkdayRequestController(0)
        result = await runner.fetch_inventory(company)
    assert result.status is InventoryStatus.COMPLETE
    assert len(result.jobs) == 3


async def test_workday_pagination_cap_keeps_recovered_rows(monkeypatch):
    monkeypatch.setattr(WorkdaySource, "max_pages_per_query", 1)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, json={"total": 3, "jobPostings": [posting(1), posting(2)]}
            )
        )
    ) as client:
        result = await SourceRunner(client).fetch_inventory(workday_company())
    assert result.status is InventoryStatus.PARTIAL
    assert "cap" in result.reason
    assert len(result.jobs) == 2


def city_page(total, postings, *, next_page=None):
    heading = (
        "" if total is None else f'<div class="job-page-headers"><h2>Found {total} jobs</h2></div>'
    )
    pagination = (
        f'<ul class="pagination"><li><a class="next" href="?page_jobs={next_page}">next</a></li></ul>'
        if next_page
        else ""
    )
    listings = "".join(
        f'<div><a href="/job/{public_id}/clinical-project-manager/">Clinical Project Manager</a>'
        f"<p>Job Ref: {ref} Location: Remote</p></div>"
        for ref, public_id in postings
    )
    return f'{heading}<div class="search-results">{listings}</div>{pagination}'


@pytest.mark.parametrize(
    ("pages", "status", "ids"),
    [
        ([city_page(0, [])], InventoryStatus.EMPTY, []),
        (
            [city_page(2, [(101, 501)], next_page=2), city_page(2, [(102, 502)])],
            InventoryStatus.COMPLETE,
            ["101", "102"],
        ),
        ([city_page(2, [(101, 501)])], InventoryStatus.PARTIAL, ["101"]),
        ([city_page(None, [(101, 501)])], InventoryStatus.INDETERMINATE, ["101"]),
        ([city_page(2, [(101, 501)], next_page=5)], InventoryStatus.PARTIAL, ["101"]),
        ([city_page(2, [(101, 501), (101, 502)])], InventoryStatus.PARTIAL, ["101"]),
        (
            [city_page(2, [(101, 501)], next_page=2), city_page(2, [(101, 501)])],
            InventoryStatus.PARTIAL,
            ["101"],
        ),
        (
            [city_page(2, [(101, 501)], next_page=2), city_page(3, [(102, 502)])],
            InventoryStatus.PARTIAL,
            ["101", "102"],
        ),
    ],
)
async def test_city_uses_published_count_and_pagination(pages, status, ids):
    company = next(
        c for c in load_companies(Path("config/companies.yml")) if c.slug == "city-of-hope"
    )
    html = iter(pages)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text=next(html)))
    ) as client:
        result = await SourceRunner(client).fetch_inventory(company)
    assert result.status is status
    assert [job.stable_external_id for job in result.jobs] == ids
    for job, id_ in zip(result.jobs, ids, strict=True):
        assert job.metadata["city_of_hope"]["posting_id"] == str(int(id_) + 400)


async def test_city_pagination_cap_keeps_recovered_rows(monkeypatch):
    monkeypatch.setattr(CityOfHopeSource, "max_pages", 1)
    company = next(
        c for c in load_companies(Path("config/companies.yml")) if c.slug == "city-of-hope"
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, text=city_page(2, [(101, 501)], next_page=2))
        )
    ) as client:
        result = await SourceRunner(client).fetch_inventory(company)
    assert result.status is InventoryStatus.PARTIAL
    assert "cap" in result.reason
    assert len(result.jobs) == 1


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        ({}, InventoryStatus.FAILED),
        ({"jobs": None, "meta": {"total": 0}}, InventoryStatus.FAILED),
        ({"jobs": [], "meta": {"total": 0}}, InventoryStatus.EMPTY),
        ({"jobs": []}, InventoryStatus.INDETERMINATE),
        ({"jobs": [], "meta": {"total": 1}}, InventoryStatus.FAILED),
    ],
)
async def test_greenhouse_requires_empty_board_evidence(payload, status):
    company = next(
        c for c in load_companies(Path("config/companies.yml")) if c.slug == "beacon-biosignals"
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    ) as client:
        result = await SourceRunner(client).fetch_inventory(company)
    assert result.status is status


@pytest.mark.parametrize(("detail_status", "malformed"), [(200, False), (200, True), (429, False)])
async def test_workday_detail_preserves_listing_and_counts_actual_requests(
    tmp_path, monkeypatch, detail_status, malformed
):
    company = workday_company()
    db = Storage(f"sqlite:///{tmp_path / 'jobs.db'}", create_schema=True)
    calls = []
    client_factory = httpx.AsyncClient

    def respond(request):
        calls.append((request.method, request.url.path))
        if request.method == "GET":
            if detail_status == 429:
                return httpx.Response(429)
            return httpx.Response(
                200,
                json={
                    "jobPostingInfo": {
                        "jobDescription": "Coordinate clinical trials and track study milestones.",
                        "location": "Remote, United States",
                        "country": "malformed" if malformed else {"descriptor": "United States"},
                    }
                },
            )
        return httpx.Response(
            200, json={"total": 2, "jobPostings": [posting(1), posting(2, "Warehouse Picker")]}
        )

    monkeypatch.setattr(
        pipeline.httpx,
        "AsyncClient",
        lambda **kwargs: client_factory(transport=httpx.MockTransport(respond), **kwargs),
    )
    monkeypatch.setattr(pipeline, "Storage", lambda *args, **kwargs: db)
    monkeypatch.setattr(
        pipeline,
        "WorkdayRequestController",
        lambda interval, **kwargs: WorkdayRequestController(0, **kwargs),
    )

    async def run(key):
        return await pipeline.run_pipeline(
            Settings(_env_file=None, database_url="sqlite:///unused"),
            [company],
            load_profiles(Path("config/profiles.yml")),
            load_preferences(Path("config/preferences.yml")),
            suppress_notifications=True,
            run_key=key,
        )

    report = await run("listing-detail-test")
    assert calls == [("POST", "/jobs"), ("GET", "/job/1")]
    assert report.sources_complete == 1
    assert report.listing_ids_recovered == report.jobs_new == 2
    assert report.detail_requests_attempted == 1
    detail_ok = detail_status == 200 and not malformed
    assert report.detail_requests_failed == int(not detail_ok)
    assert report.detail_requests_succeeded == int(detail_ok)
    assert report.workday_request_attempts[f"detail:http_{detail_status}"] == 1
    assert report.workday_request_attempts.get("detail:retried", 0) == 0
    assert report.notifications == report.jobs_closed == 0
    with db.engine.connect() as conn:
        assert {row.external_job_id for row in conn.execute(select(jobs))} == {"/job/1", "/job/2"}
    repeat = await run("repeat-listing-test")
    if malformed:
        assert repeat.detail_requests_attempted == repeat.detail_requests_failed == 1
        exhausted = await run("retry-budget-test")
        assert exhausted.detail_requests_attempted == 0
    elif detail_ok:
        assert repeat.detail_requests_attempted == 0
        assert calls[-1] == ("POST", "/jobs")
        assert repeat.jobs_changed == 0
    else:
        assert repeat.detail_requests_attempted == 0
        assert repeat.sources_deferred == 1
        assert len(calls) == 2


def test_scope_reconciliation_closes_only_comparable_jobs_and_allows_reopen(tmp_path):
    db = Storage(f"sqlite:///{tmp_path / 'scope.db'}", create_schema=True)
    company_id = db.sync_company(workday_company())
    raws = {
        key: RawJob(
            source_company="test-workday",
            external_job_id=key,
            title="Same title",
            url=f"https://workday.example/job/{key}",
        )
        for key in ("a", "b", "legacy")
    }
    for key, scope in [("a", "one"), ("b", "two"), ("legacy", None)]:
        run = db.start_run(key)
        db.upsert_job(company_id, run, raws[key])
        db.finish_run(run, {"inventory_scopes": {company_id: scope}} if scope else {}, [])
    for n, expected in enumerate((0, 1)):
        run = db.start_run(f"empty-{n}")
        assert db.mark_missing(company_id, run, scope="one") == expected
        db.finish_run(run, {"inventory_scopes": {company_id: "one"}}, [])
    with db.engine.connect() as conn:
        states = {row.external_job_id: row.status for row in conn.execute(select(jobs))}
    assert states == {"a": "closed", "b": "active", "legacy": "active"}
    run = db.start_run("reopen")
    db.upsert_job(company_id, run, raws["a"])
    with db.engine.connect() as conn:
        assert conn.scalar(select(jobs.c.status).where(jobs.c.external_job_id == "a")) == "active"


def test_apogee_retirement_preserves_catalog_identity():
    companies = load_companies(Path("config/companies.yml"))
    apogee = next(c for c in companies if c.slug == "apogee-therapeutics")
    assert not apogee.enabled
    assert apogee.ats_config["board_token"] == "apogeetherapeutics"
    assert sum(company.enabled for company in companies) == 91


@pytest.mark.parametrize(
    ("initial", "first", "later", "second", "status", "count"),
    [
        (3, [1, 2], 0, [3], InventoryStatus.COMPLETE, 3),
        (3, [1, 2], 3, [3], InventoryStatus.COMPLETE, 3),
        (3, [1, 2], None, [3], InventoryStatus.COMPLETE, 3),
        (3, [1, 2], "missing", [3], InventoryStatus.COMPLETE, 3),
        (3, [1, 2], 4, [3], InventoryStatus.PARTIAL, 3),
        (3, [1, 2], "0", [3], InventoryStatus.PARTIAL, 3),
        (3, [1, 2], False, [3], InventoryStatus.PARTIAL, 3),
        (3, [1, 2], -1, [3], InventoryStatus.PARTIAL, 3),
        (4, [1, 2], 0, [3], InventoryStatus.PARTIAL, 3),
        (4, [1, 2], 0, [], InventoryStatus.PARTIAL, 2),
        (4, [1, 2], 0, [3, 3], InventoryStatus.PARTIAL, 3),
        (4, [1, 2], 0, [2, 3], InventoryStatus.PARTIAL, 3),
        (4, [1, 2], 0, [1, 2], InventoryStatus.PARTIAL, 2),
        (3, [1, 2], 0, [3, 4], InventoryStatus.PARTIAL, 4),
        (0, [1], None, None, InventoryStatus.PARTIAL, 1),
        (0, [], None, None, InventoryStatus.EMPTY, 0),
        ("missing", [], None, None, InventoryStatus.FAILED, 0),
        (None, [], None, None, InventoryStatus.FAILED, 0),
        (False, [], None, None, InventoryStatus.FAILED, 0),
        (-1, [], None, None, InventoryStatus.FAILED, 0),
        ("0", [], None, None, InventoryStatus.FAILED, 0),
    ],
)
@pytest.mark.parametrize("slug", ["adventhealth", "premier-research"])
async def test_continuation_zero_contract(slug, initial, first, later, second, status, count):
    company = workday_company()
    company.slug = slug
    pages = [(initial, first)]
    if second is not None:
        pages.append((later, second))

    def respond(request):
        total, ids = pages.pop(0)
        payload = {"jobPostings": [posting(i) for i in ids]}
        if total != "missing":
            payload["total"] = total
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        runner = SourceRunner(client)
        runner.workday_controller = WorkdayRequestController(0)
        result = await runner.fetch_inventory(company)
    assert not pages
    assert result.status is status
    assert len({job.stable_external_id for job in result.jobs}) == len(result.jobs) == count


@pytest.mark.parametrize(
    ("slug", "discovery", "bounded", "status", "count", "offsets"),
    [
        ("adventhealth", None, True, InventoryStatus.PARTIAL, 60, [0, 20, 40]),
        ("adventhealth", None, False, InventoryStatus.COMPLETE, 103, [0, 20, 40, 60, 80, 100]),
        ("premier-research", 82, True, InventoryStatus.COMPLETE, 36, [0, 0, 20]),
        ("premier-research", 97, True, InventoryStatus.COMPLETE, 36, [0, 0, 20]),
        ("premier-research", None, True, InventoryStatus.FAILED, 0, [0]),
    ],
)
async def test_continuation_zero_registry_replay(
    monkeypatch, tmp_path, slug, discovery, bounded, status, count, offsets
):
    import json
    import runpy

    company = next(c for c in load_companies(Path("config/companies.yml")) if c.slug == slug)
    premier = slug == "premier-research"
    total = 36 if premier else 103
    requests = []

    def respond(request):
        assert request.method == "POST"
        body = json.loads(request.content)
        requests.append(body)
        offset = body["offset"]
        if premier and len(requests) == 1:
            assert body == {"offset": 0, "searchText": "", "limit": 1, "appliedFacets": {}}
            facet = {
                "facetParameter": "locations",
                "values": [{"descriptor": "United States of America", "id": "us"}],
            }
            return httpx.Response(
                200,
                json={
                    "total": discovery or 82,
                    "jobPostings": [posting(999)],
                    "facets": [facet] if discovery else [],
                },
            )
        expected = {"locations": ["us"]} if premier else company.ats_config["applied_facets"]
        assert body["appliedFacets"] == expected
        assert body["limit"] == 20 and body["searchText"] == ""
        return httpx.Response(
            200,
            json={
                "total": total if offset == 0 else 0,
                "jobPostings": [
                    posting(i, "Warehouse Picker") for i in range(offset, min(offset + 20, total))
                ],
            },
        )

    harness = runpy.run_path("scripts/phase15_workday_validation.py")
    budget = harness["ValidationBudget"]()
    budget.current_company = slug
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        runner = SourceRunner(harness["BudgetedClient"](client, budget) if bounded else client)
        runner.workday_controller = WorkdayRequestController(0)
        inventory = await runner.fetch_inventory(company)
    assert [body["offset"] for body in requests] == offsets
    assert inventory.status is status
    assert [job.stable_external_id for job in inventory.jobs] == [f"/job/{i}" for i in range(count)]
    if bounded:
        assert budget.physical_attempts == budget.listing_attempts[slug] == len(offsets)
    if status is InventoryStatus.FAILED:
        assert "resolved no IDs" in inventory.reason
        return
    if not bounded:
        return
    if not premier:
        assert isinstance(inventory.error, harness["ValidationBudgetExceeded"])

    async def fetch(self, requested):
        assert requested.slug == slug
        return inventory

    db = Storage(f"sqlite:///{tmp_path / 'closure.db'}", create_schema=True)
    monkeypatch.setattr(db, "mark_missing", lambda *a, **kw: pytest.fail("unexpected closure"))
    monkeypatch.setattr(pipeline, "Storage", lambda *a, **kw: db)
    monkeypatch.setattr(SourceRunner, "fetch_inventory", fetch)
    monkeypatch.setattr(httpx.AsyncClient, "send", lambda *a, **kw: pytest.fail("unexpected HTTP"))
    report = await pipeline.run_pipeline(
        Settings(_env_file=None, database_url="sqlite:///unused"),
        [company],
        load_profiles(Path("config/profiles.yml")),
        load_preferences(Path("config/preferences.yml")),
        suppress_notifications=True,
        run_key="continuation-test",
    )
    evidence = report.source_inventory[slug]
    assert evidence["closure"] == "withheld"
    assert evidence["status"] is status
    assert report.listing_ids_recovered == count
    assert report.jobs_closed == 0
    if premier:
        assert "detail-dependent" in evidence["closure_reason"]
    else:
        assert report.sources_partial == 1
