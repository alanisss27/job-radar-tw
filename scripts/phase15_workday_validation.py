"""Bounded, isolated Workday listing/detail validation. Never uses production DB or alerts."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from job_monitor.cli import _load
from job_monitor.pipeline import (
    _potential_city_of_hope_candidate,
    _preliminary_discovery,
)
from job_monitor.resume import load_resume
from job_monitor.sources import (
    SourceError,
    SourceRunner,
    WorkdayChallengeError,
    WorkdayDeferredError,
    WorkdayRequestController,
    WorkdayRequestError,
)

COHORT = ("adventhealth", "premier-research", "vertex-pharmaceuticals")
HOSTS = {
    "adventhealth": "adventhealth.wd12.myworkdayjobs.com",
    "premier-research": "premierresearch.wd12.myworkdayjobs.com",
    "vertex-pharmaceuticals": "vrtx.wd501.myworkdayjobs.com",
}
MAX_LISTING_REQUESTS_PER_EMPLOYER = 3
MAX_DETAIL_OPERATIONS_PER_EMPLOYER = 2
MAX_PHYSICAL_REQUESTS = 15
SNAPSHOT_MAX_AGE_SECONDS = 15 * 60


class ValidationBudgetExceeded(SourceError):
    pass


class CooldownEvidenceError(ValueError):
    pass


class ValidationBudget:
    """Counts each outgoing HTTP attempt and rejects it before transmission."""

    def __init__(self) -> None:
        self.physical_attempts = 0
        self.listing_attempts: Counter[str] = Counter()
        self.detail_attempts: Counter[str] = Counter()
        self.current_company = ""
        self.current_phase = "listing"
        self.page_evidence: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.http_outcomes: dict[str, list[int]] = defaultdict(list)

    def before_send(self) -> None:
        if self.physical_attempts >= MAX_PHYSICAL_REQUESTS:
            raise ValidationBudgetExceeded("cohort physical-request budget exhausted")
        if (
            self.current_phase == "listing"
            and self.listing_attempts[self.current_company] >= MAX_LISTING_REQUESTS_PER_EMPLOYER
        ):
            raise ValidationBudgetExceeded(
                f"{self.current_company} listing-request budget exhausted"
            )
        self.physical_attempts += 1
        if self.current_phase == "listing":
            self.listing_attempts[self.current_company] += 1
        elif self.current_phase == "detail":
            self.detail_attempts[self.current_company] += 1

    def observe(self, response: httpx.Response, request: httpx.Request) -> None:
        self.http_outcomes[self.current_company].append(response.status_code)
        if self.current_phase != "listing":
            return
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError):
            payload = None
        if not isinstance(payload, dict):
            return
        postings = payload.get("jobPostings")
        try:
            request_body = json.loads(request.content) if request.content else {}
        except (ValueError, json.JSONDecodeError):
            request_body = {}
        self.page_evidence[self.current_company].append(
            {
                "offset": request_body.get("offset") if isinstance(request_body, dict) else None,
                "reported_total": payload.get("total")
                if type(payload.get("total")) is int
                else None,
                "page_job_count": len(postings) if isinstance(postings, list) else None,
            }
        )


class BudgetedClient:
    def __init__(self, client: httpx.AsyncClient, budget: ValidationBudget) -> None:
        self._client = client
        self.budget = budget

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        target = httpx.URL(url)
        if (
            target.scheme != "https"
            or target.port not in (None, 443)
            or target.userinfo
            or target.host != HOSTS[self.budget.current_company]
        ):
            raise SourceError("outside approved Workday host")
        kwargs["follow_redirects"] = False
        self.budget.before_send()
        response = await self._client.request(method, url, **kwargs)
        self.budget.observe(response, response.request)
        return response


class SnapshotCooldownStore:
    """In-memory snapshot plus run-local cooldowns; never connects to production."""

    def __init__(self, values: dict[str, float]) -> None:
        self.values = dict(values)

    def workday_cooldown_until(self, host: str) -> float:
        return self.values[host]

    def extend_workday_cooldown(self, host: str, until: float) -> None:
        self.values[host] = max(self.values[host], until)


def _load_cooldown_snapshot(path: Path, required_hosts: set[str]) -> dict[str, float]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("captured_at"), str):
        raise CooldownEvidenceError("snapshot must include captured_at and cooldowns")
    captured = datetime.fromisoformat(data["captured_at"].replace("Z", "+00:00"))
    if captured.tzinfo is None:
        raise CooldownEvidenceError("captured_at must include a timezone")
    age = (datetime.now(UTC) - captured.astimezone(UTC)).total_seconds()
    if age < 0 or age > SNAPSHOT_MAX_AGE_SECONDS:
        raise CooldownEvidenceError("cooldown snapshot is from the future or older than 15 minutes")
    values = data.get("cooldowns")
    if not isinstance(values, dict) or set(values) != required_hosts:
        raise CooldownEvidenceError("snapshot must explicitly cover all three configured hosts")
    output: dict[str, float] = {}
    for host, until in values.items():
        if (
            isinstance(until, bool)
            or not isinstance(until, (int, float))
            or until < 0
            or not math.isfinite(until)
        ):
            raise CooldownEvidenceError(f"invalid cooldown value for {host}")
        output[host] = float(until)
    return output


def _candidate_gate(raw, company, profiles, preferences, resume, settings, candidate) -> bool:
    preliminary = _preliminary_discovery(
        raw, company, profiles, preferences, resume, settings, candidate
    )
    return _potential_city_of_hope_candidate(
        preliminary,
        raw=raw,
        profile=profiles.get("clinical-discovery")
        if "clinical-discovery" in company.profiles
        else None,
    )


def _hashed_ids(jobs) -> list[str]:
    return sorted(
        hashlib.sha256(job.stable_external_id.encode("utf-8")).hexdigest()[:16] for job in jobs
    )


async def validate(snapshot: dict[str, float]) -> dict[str, Any]:
    settings, all_companies, profiles, preferences, candidate = _load()
    by_slug = {company.slug: company for company in all_companies}
    companies = [by_slug[slug] for slug in COHORT]
    hosts = {httpx.URL(company.ats_config["endpoint"]).host for company in companies}
    if settings.database_url or settings.telegram_bot_token or settings.telegram_chat_id:
        raise ValueError("validation requires isolated settings")
    if any(
        c.ats_type.value != "workday" or httpx.URL(c.ats_config["endpoint"]).host != HOSTS[c.slug]
        for c in companies
    ):
        raise ValueError("unexpected cohort configuration")
    if set(snapshot) != hosts:
        raise CooldownEvidenceError("snapshot host set no longer matches the configured cohort")

    budget = ValidationBudget()
    cooldown_store = SnapshotCooldownStore(snapshot)
    controller = WorkdayRequestController(
        settings.workday_min_interval_seconds,
        cooldown_seconds=settings.workday_cooldown_seconds,
        breaker_threshold=settings.workday_breaker_threshold,
        storage=cooldown_store,
    )
    affected_hosts: set[str] = set()
    results: list[dict[str, Any]] = []
    resume = load_resume(settings.resume_path)

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(settings.request_timeout_seconds),
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": "JobRadarTW/0.1"},
    ) as underlying:
        client = BudgetedClient(underlying, budget)
        runner = SourceRunner(client, max_concurrency=1)
        runner.workday_controller = controller

        for company in companies:
            host = httpx.URL(company.ats_config["endpoint"]).host
            entry: dict[str, Any] = {
                "employer": company.slug,
                "host": host,
                "physical_http_attempts": 0,
                "listing_requests": 0,
                "detail_requests": 0,
                "detail_operations": 0,
                "http_outcomes": [],
                "pagination_evidence": [],
                "listing_ids": [],
                "retained_listing_ids": [],
                "detail_failures": 0,
                "stopped_reason": None,
            }
            before_physical = budget.physical_attempts
            before_listing = budget.listing_attempts[company.slug]
            before_detail = budget.detail_attempts[company.slug]
            before_pages = len(budget.page_evidence[company.slug])
            before_http = len(budget.http_outcomes[company.slug])
            before_controller = Counter(controller.attempt_counts)

            try:
                controller.check_available(str(company.ats_config["endpoint"]))
                budget.current_company = company.slug
                budget.current_phase = "listing"
                inventory = await runner.fetch_inventory(company)
                originals = list(inventory.jobs)
                retained = list(originals)
                entry["inventory_status"] = inventory.status.value
                entry["inventory_error"] = (
                    type(inventory.error).__name__ if inventory.error else None
                )
                entry["closure_would_be_authorized"] = False
                entry["listing_ids"] = _hashed_ids(originals)
                entry["retained_listing_ids"] = _hashed_ids(retained)
                entry["usable_jd_evidence"] = sum(
                    bool(job.description_raw.strip()) for job in originals
                )
                entry["usable_geographic_evidence"] = sum(
                    bool(job.location_raw.strip() or job.metadata.get("eligibility"))
                    for job in originals
                )
                entry["pagination_evidence"] = list(
                    budget.page_evidence[company.slug][before_pages:]
                )

                def evidence(jobs):
                    matched = []
                    for job in jobs:
                        decisions = _preliminary_discovery(
                            job, company, profiles, preferences, resume, settings, candidate
                        )
                        if any(result.eligible for result in decisions):
                            matched.append(job)
                    return {
                        "eligible_ids": _hashed_ids(matched),
                        "usable_details": sum(
                            bool(j.metadata.get("workday_detail_usable")) for j in jobs
                        ),
                        "country_evidence": sum(
                            bool(j.metadata.get("workday_locations", {}).get("primary_country"))
                            for j in jobs
                        ),
                        "workplace_evidence": sum(
                            bool(j.metadata.get("eligibility", {}).get("work_arrangement"))
                            for j in jobs
                        ),
                    }

                entry["listing_arm"] = evidence(originals)
                if inventory.error is not None:
                    entry["stopped_reason"] = type(inventory.error).__name__
                    affected_hosts.add(host)
                else:
                    detail_operations = 0
                    for index, raw in enumerate(originals):
                        if detail_operations >= MAX_DETAIL_OPERATIONS_PER_EMPLOYER:
                            break
                        if not _candidate_gate(
                            raw, company, profiles, preferences, resume, settings, candidate
                        ):
                            continue
                        detail_operations += 1
                        budget.current_phase = "detail"
                        try:
                            hydrated = await runner.hydrate_candidate(company, raw)
                            if hydrated.stable_external_id != raw.stable_external_id:
                                raise SourceError("detail changed the stable listing identifier")
                            retained[index] = hydrated
                        except (
                            WorkdayDeferredError,
                            WorkdayChallengeError,
                            WorkdayRequestError,
                            httpx.HTTPError,
                            SourceError,
                            ValueError,
                            TypeError,
                            KeyError,
                        ) as exc:
                            entry["detail_failures"] += 1
                            entry["stopped_reason"] = type(exc).__name__
                            affected_hosts.add(host)
                            break
                    entry["detail_operations"] = detail_operations
                    entry["retained_listing_ids"] = _hashed_ids(retained)
                entry["detail_arm"] = evidence(retained)
                if entry["listing_ids"] != entry["retained_listing_ids"]:
                    raise ValueError("retention failed")
            except (
                WorkdayDeferredError,
                WorkdayChallengeError,
                WorkdayRequestError,
                ValidationBudgetExceeded,
                SourceError,
            ) as exc:
                entry["stopped_reason"] = type(exc).__name__
                entry["error_class"] = type(exc).__name__
                affected_hosts.add(host)

            entry["physical_http_attempts"] = budget.physical_attempts - before_physical
            entry["listing_requests"] = budget.listing_attempts[company.slug] - before_listing
            entry["detail_requests"] = budget.detail_attempts[company.slug] - before_detail
            entry["http_outcomes"] = budget.http_outcomes[company.slug][before_http:]
            entry["request_classifications"] = {
                key: value - before_controller[key]
                for key, value in controller.attempt_counts.items()
                if value - before_controller[key]
            }
            entry["cooldown_until_epoch"] = cooldown_store.workday_cooldown_until(host)
            results.append(entry)

            if budget.physical_attempts >= MAX_PHYSICAL_REQUESTS:
                break
            if len(affected_hosts) >= 2:
                break

    return {
        "validation": "bounded_workday_listing_detail",
        "live_requests_performed": bool(budget.physical_attempts),
        "notifications_enabled": False,
        "production_database_used": False,
        "production_inventory_writes": 0,
        "closure_operations": 0,
        "limits": {
            "listing_requests_per_employer": MAX_LISTING_REQUESTS_PER_EMPLOYER,
            "detail_operations_per_employer": MAX_DETAIL_OPERATIONS_PER_EMPLOYER,
            "physical_http_requests_cohort": MAX_PHYSICAL_REQUESTS,
        },
        "physical_http_attempts_total": budget.physical_attempts,
        "affected_hosts": sorted(affected_hosts),
        "employers": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cooldown-snapshot-file", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        settings, companies, *_ = _load()
        del settings
        by_slug = {company.slug: company for company in companies}
        required_hosts = {httpx.URL(by_slug[slug].ats_config["endpoint"]).host for slug in COHORT}
        snapshot = _load_cooldown_snapshot(args.cooldown_snapshot_file, required_hosts)
        report = asyncio.run(validate(snapshot))
    except (CooldownEvidenceError, KeyError, OSError, ValueError) as exc:
        print(json.dumps({"status": "not_run", "reason": type(exc).__name__}))
        return 2
    args.output.write_text(json.dumps(report, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
