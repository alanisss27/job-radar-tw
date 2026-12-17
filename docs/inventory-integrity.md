# Inventory integrity and source reliability

The normal monitor records complete, verified empty, partial, indeterminate, and
failed inventories separately. Only a verified complete or empty listing
inventory can advance the two-miss closure rule. The prior observation must
have a recorded matching scope. Older rows without that evidence adopt the
scope when observed again. Failed and partial scans neither advance missing
counts nor close absent jobs. A sighting refreshes or reopens the requisition.

The monitor records the scope in run statistics using existing storage.
Workday scopes include the configured query and resolved facet IDs. Scope
changes can delay legitimate closures until the jobs are observed in that
scope. For Workday sources that already require per-post detail to validate
geographic scope, listing counts cannot authorize closure. City of Hope uses
its published result count and next-page links.
Greenhouse, Dynamics ATS and Oracle use provider count checks. Other adapter
results without proven completeness retain usable rows and withhold closure.
The legacy operational success count can include usable indeterminate
inventories. The scheduler still uses operational scan outcomes. Use the
completeness counters to compare verified coverage.

The scheduled Workday path finishes listing retrieval independently of detail
enrichment. The existing candidate gate is applied to listing data. A company
gets at most 30 candidate detail operations per scan, with 60 across the scan
and at most two per listing version across scans. The controller can
make bounded HTTP retries within one operation. A deferred request uses no
listing attempt. Comparable unchanged enriched listings reuse the stored JD.
Unresolved required geography and failed candidate enrichment withhold matching
and alerts while the listing stays in inventory. An enrichment failure does
not determine whether the listing inventory is complete.

Source diagnostics count candidate hydration operations separately from Workday
physical HTTP attempts. Some legacy adapters fetch details internally and do
not expose their individual requests. Workday HTTP counters distinguish
listing, detail and active-status verification, and the request log records
status, offset and sanitized retry/challenge evidence.

## Apogee

The Apogee Greenhouse endpoint returned HTTP 404 in all nine audited December
scans and on a direct read-only check. The former Apogee careers URL now
redirects to AbbVie, which completed the acquisition on September 3, 2026.
The catalog retains the Apogee entry and disables it, reducing the enabled
count from 92 to 91. This catalog change does not close historical Apogee jobs.
AbbVie would need its own validated inventory and identity mapping.

[AbbVie acquisition announcement](https://news.abbvie.com/2026-09-03-AbbVie-Completes-Acquisition-of-Apogee-Therapeutics)

## Bounded Workday validation after approval

- Use AdventHealth, Premier Research and Vertex Pharmaceuticals. The first
  two intermittently completed December inventories, while Vertex had both
  listing and detail failures. Use the same runner environment, scope and
  client configuration for both arms.
- Capture at most three listing requests per employer, including any facet
  discovery call. Compare listing-only decisions with candidate-detail
  decisions using the identical captured pages. Allow at most two justified
  detail operations per employer, with **15 physical HTTP requests total**
  across the cohort, including retries. Treat capped pages as observations of
  the sampled window.
- Record stable IDs, count/offset evidence, usable-detail yield, country and
  workplace evidence, HTTP attempts and request phase. Every captured listing
  ID must survive the detail arm. Compare matched candidates offline.
- Stop that host on a terminal 429, provider challenge, scope inconsistency or
  exhausted budget. Honor the persisted host cooldown and halt the cohort at a
  second affected host. A retry consumes the same physical request budget.
- Use an isolated store or an in-memory capture for both arms. Disable all
  notifications and use no production inventory writes, closure checks or
  schedule changes.

Production deploy review must verify that the existing Workday cooldown table
is present and accessible to the scheduler role. Its schema is in the initial
migration, which does not upgrade an already provisioned database by itself.
