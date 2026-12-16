import json
import random
import re
import time
from collections import Counter
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import NotRequired, TypedDict, cast
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, Tag

BASE_URL = "https://docs.cloud.google.com"
MAIN_URL = "https://docs.cloud.google.com/resource-manager/docs/organization-policy/custom-constraint-supported-services"

OVERWRITE_URL = {
    "https://docs.cloud.google.com/resource-manager/docs/organization-policy/certificate-authority-service/docs/custom-constraints": "https://docs.cloud.google.com/certificate-authority-service/docs/custom-constraints",
    "https://docs.cloud.google.com/organization-policy/reference/certificate-authority-service/docs/custom-constraints": "https://docs.cloud.google.com/certificate-authority-service/docs/custom-constraints",
    "https://docs.cloud.google.com/vertex-ai/docs/prediction/custom-constraints": "https://docs.cloud.google.com/vertex-ai/docs/predictions/custom-constraints",
    "https://docs.cloud.google.com/backup-disaster-recovery/docs/custom-constraints": "https://docs.cloud.google.com/backup-disaster-recovery/docs/customconstraints",
    "https://docs.cloud.google.com/resource-manager/docs/organization-policy/artifact-analysis/docs/custom-constraints": "https://docs.cloud.google.com/artifact-analysis/docs/custom-constraints",
    "https://docs.cloud.google.com/dataproc-serverless/docs/guides/dataproc-serverless-custom-constraints": "https://docs.cloud.google.com/managed-spark/docs/guides/custom-constraints-serverless",
    "https://docs.cloud.google.com/organization-policy/reference/artifact-analysis/docs/custom-constraints": "https://docs.cloud.google.com/artifact-analysis/docs/custom-constraints",
    "https://docs.cloud.google.com/service-mesh/docs/custom-constraints": "https://docs.cloud.google.com/service-mesh/docs/service-routing/custom-constraints",
    "https://docs.cloud.google.com/connectors/docs/custom-constraints": "https://docs.cloud.google.com/integration-connectors/docs/custom-constraints",
}
# Ignore a missing page only until its deadline, then surface the 404 again.
URLS_WITH_TEMPORARY_ISSUES = {
    "https://docs.cloud.google.com/storage/docs/batch-operations/custom-constraints": datetime(
        2027, 1, 12, tzinfo=UTC
    )
}

MAX_HTTP_RETRIES = 5
MAX_BACKOFF_SECONDS = 300  # 5 minutes
REQUEST_TIMEOUT_SECONDS = 30


class Constraint(TypedDict):
    """A supported resource with fields populated after fetching its documentation."""

    service: str | None
    namespace: str
    resource_type: str
    launch_status: str
    doc_url: str | None
    fields: NotRequired[list[str]]


def _http_get_with_retry(
    url: str, *, timeout_seconds: int = REQUEST_TIMEOUT_SECONDS
) -> requests.Response:
    start_time = time.monotonic()
    last_exc: Exception | None = None

    for attempt in range(MAX_HTTP_RETRIES):
        try:
            resp = requests.get(url, timeout=timeout_seconds)
            resp.raise_for_status()
            return resp
        except (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
        ) as exc:
            last_exc = exc
        except requests.exceptions.HTTPError as exc:
            last_exc = exc
            if exc.response is None or exc.response.status_code not in (
                429,
                500,
                502,
                503,
                504,
            ):
                raise

        remaining_window = MAX_BACKOFF_SECONDS - (time.monotonic() - start_time)
        if attempt == MAX_HTTP_RETRIES - 1 or remaining_window <= 0:
            break

        backoff = min(2**attempt, MAX_BACKOFF_SECONDS)
        jitter_factor = random.uniform(0.5, 1.5)
        sleep_seconds = backoff * jitter_factor

        sleep_seconds = min(sleep_seconds, remaining_window)
        time.sleep(sleep_seconds)

    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"HTTP GET failed without exception for url={url!r}")


def fetch_main_table() -> Tag:
    """Return the supported service resources table from the documentation.

    Raises:
        requests.RequestException: The services page could not be fetched.
        ValueError: The supported resources table is missing.
    """
    resp = _http_get_with_retry(MAIN_URL)
    soup = BeautifulSoup(resp.text, "html.parser")
    heading = soup.find(id="supported_service_resources")
    table = cast(Tag | None, heading.find_next("table")) if heading else None
    if table is None:
        raise ValueError("Could not find supported service resources table")
    return table


def parse_table(table: Tag) -> list[Constraint]:
    """Return resource metadata and resolved documentation URLs from the services table.

    Args:
        table: The supported service resources table.
    """
    constraints: list[Constraint] = []
    current_service = None
    for row in table.find_all("tr"):
        cols = row.find_all(["td", "th"])
        if len(cols) == 3:
            # Service name is only in the first col of a new group
            service = cols[0].get_text(strip=True) or current_service
            index_shift = 0
            if service:
                current_service = service
        elif len(cols) == 2:
            service = current_service
            index_shift = 1
        else:
            continue
        resource_type_html = cols[1 - index_shift]
        launch_status = cols[2 - index_shift].get_text(strip=True)
        # Find resource type and doc link
        code = resource_type_html.find("code")
        if not code:
            continue
        resource_type = code.get_text(strip=True)
        link = resource_type_html.find("a", href=True)
        href = link.get("href") if isinstance(link, Tag) else None
        doc_url = urljoin(BASE_URL, href) if isinstance(href, str) and href else None
        constraints.append(
            {
                "service": current_service,
                "namespace": resource_type.split(".")[0],
                "resource_type": resource_type,
                "launch_status": launch_status,
                "doc_url": doc_url,
            }
        )
    return constraints


OPERATIONS_TO_REMOVE = [".matches(", ".startsWith(", ".endsWith(", ".contains("]


def _extract_resource_field(txt):
    txt = txt.strip('"')
    for operation in OPERATIONS_TO_REMOVE:
        txt = txt.replace(operation, " ")
    if not txt.startswith("resource."):
        return None
    # Fallback to previous split_ops logic for other operators (do this before regex, as it is faster)
    split_ops = ["=", "!", ">", "<", ">", "<", " "]
    for op in split_ops:
        if op in txt:
            txt = txt.split(op)[0]
    field = txt.strip()
    if "(" in field:
        return None
    if field.startswith("resource."):
        return field
    return None


_MANAGED_SPARK_HEADING_TO_RESOURCE = {
    "supported-resources-batch": "dataproc.googleapis.com/Batch",
    "supported-resources-session": "dataproc.googleapis.com/Session",
    "supported-resources-session-template": "dataproc.googleapis.com/SessionTemplate",
}


def _scrape_managed_spark_serverless(soup) -> dict[str, list[str]]:
    """Scrape fields from the managed-spark serverless custom-constraints doc.

    The page lists three resource types (Batch, Session, SessionTemplate)
    each under its own <h3> section ("Supported batch/session/session template
    constraints"). Fields are rendered as <code>resource.X</code> inside
    <ul><li> blocks rather than a Resource/Field table, and the section
    contains no explicit ``dataproc.googleapis.com/<Kind>`` token — the
    resource type only appears in the earlier "Create a custom constraint"
    sections. We therefore map by the stable heading ``id`` attribute.

    Args:
        soup: Parsed BeautifulSoup tree of the page.

    Returns:
        Mapping of ``resource_type`` (e.g. ``dataproc.googleapis.com/Batch``)
        to a sorted list of ``resource.*`` field paths. Empty mapping if the
        page layout has changed and no expected headings were found.
    """
    resource_fields: dict[str, list[str]] = {}
    for heading_id, resource_type in _MANAGED_SPARK_HEADING_TO_RESOURCE.items():
        heading = soup.find("h3", id=heading_id)
        if heading is None:
            continue
        fields: set[str] = set()
        for sib in heading.find_all_next():
            if sib.name in ("h2", "h3"):
                break
            if sib.name != "code":
                continue
            field = _extract_resource_field(sib.get_text(strip=True))
            if field:
                fields.add(field)
        if fields:
            resource_fields[resource_type] = sorted(fields)
    return resource_fields


CUSTOM_SCRAPERS = {
    "https://docs.cloud.google.com/managed-spark/docs/guides/custom-constraints-serverless": _scrape_managed_spark_serverless,
}

MAX_REST_REFERENCE_DEPTH = 10
# Field names never usable in a custom constraint condition (concurrency token, secrets)
REST_REFERENCE_EXCLUDED_FIELDS = {"etag", "password"}
# Output-only fields that custom constraints can still evaluate
REST_REFERENCE_OUTPUT_ONLY_KEPT = {"resource.name"}


@lru_cache(maxsize=300)
def _fetch_soup(url: str) -> BeautifulSoup:
    time.sleep(0.5)  # Be polite to GCP docs
    resp = _http_get_with_retry(url)
    return BeautifulSoup(resp.text, "html.parser")


def _scrape_rest_reference_fields(
    url: str, prefix: str = "resource", stack: tuple = ()
) -> set[str]:
    """Recursively collect field paths from a REST API reference page.

    REST reference pages render each message as a table with id
    ``<Type>.FIELDS-table`` (or ``FIELDS-table`` on a standalone type page).
    Each row holds the JSON field name in the first cell and the type in a
    ``<code class="apitype">`` in the second cell. Nested messages are linked
    from the type (``object (<a href=...#Type>)``), either on the same page or
    on a sub-page, and are followed recursively. Output-only fields are skipped
    as they cannot be set on CREATE/UPDATE, except those in
    ``REST_REFERENCE_OUTPUT_ONLY_KEPT``. Fields in
    ``REST_REFERENCE_EXCLUDED_FIELDS`` are skipped at any depth.

    Args:
        url: Absolute URL of the reference page, with an optional ``#Type``
            fragment selecting the message.
        prefix: Path prefix for the fields of this message.
        stack: ``(page, Type)`` pairs already being walked (cycle guard).

    Returns:
        Set of leaf field paths such as ``resource.encryptionConfig.kmsKeyName``.
    """
    page, _, type_name = url.partition("#")
    table_id = f"{type_name}.FIELDS-table" if type_name else "FIELDS-table"
    table = cast(Tag | None, _fetch_soup(page).find("table", id=table_id))
    if table is None:
        raise ValueError(f"Could not find {table_id} in {page}")
    stack = stack + ((page, type_name),)

    fields: set[str] = set()
    for row in table.find_all("tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) < 2:
            continue
        name_code = cells[0].find("code")
        if name_code is None:
            continue
        # Repeated fields are rendered as "name[]"; arrays are flattened without index
        name = next(name_code.stripped_strings, "").removesuffix("[]")
        if not name or name in REST_REFERENCE_EXCLUDED_FIELDS:
            continue
        path = f"{prefix}.{name}"
        description = cells[1].get_text(" ", strip=True)
        if (
            "Output only." in description
            and path not in REST_REFERENCE_OUTPUT_ONLY_KEPT
        ):
            continue
        apitype = cells[1].find("code", class_="apitype")
        apitype_text = apitype.get_text(" ", strip=True) if apitype else ""
        link = apitype.find("a", href=True) if apitype else None
        if (
            link
            and "/docs/reference/rest/" in link["href"]
            and apitype_text.startswith(("object", "array (object"))
        ):
            nested_url = urljoin(page, link["href"])
            nested_page, _, nested_type = nested_url.partition("#")
            if (nested_page, nested_type) not in stack and len(
                stack
            ) <= MAX_REST_REFERENCE_DEPTH:
                nested_fields = _scrape_rest_reference_fields(nested_url, path, stack)
                if nested_fields:
                    fields |= nested_fields
                    continue
        fields.add(path)
    return fields


def _parse_fields_reference_table(table) -> dict[str, list[str]]:
    """Parse a summary table whose "fields reference" column links to REST docs.

    Args:
        table: ``<table>`` with the resource type in the first column and a link
            to the REST reference of that resource in the last column.

    Returns:
        Mapping of ``resource_type`` to a sorted list of ``resource.*`` field paths.
    """
    resource_fields: dict[str, list[str]] = {}
    for row in table.find_all("tr"):
        cells = row.find_all("td")
        if len(cells) < 2:
            continue
        code = cells[0].find("code", string=re.compile(r"\w+\.googleapis\.com/"))
        link = cells[-1].find("a", href=True)
        if code is None or link is None:
            continue
        resource_fields[code.get_text(strip=True)] = sorted(
            _scrape_rest_reference_fields(urljoin(BASE_URL, link["href"]))
        )
    return resource_fields


@lru_cache(maxsize=300)
def fetch_fields(doc_url: str | None) -> list[str] | dict[str, list[str]]:
    """Fetch supported fields, grouped by resource type when the page names them.

    Args:
        doc_url: Documentation URL from the services table, if available.

    Returns:
        Sorted field paths or a mapping of resource types to sorted paths.

    Raises:
        requests.RequestException: A documentation request failed.
        ValueError: The field table or a linked reference has an unexpected layout.
    """
    if not doc_url:
        return []
    try:
        resp = _http_get_with_retry(doc_url)
        soup = BeautifulSoup(resp.text, "html.parser")

        custom = CUSTOM_SCRAPERS.get(doc_url)
        if custom is not None:
            return custom(soup)

        def parse_resource_field_table(
            table: Tag, header_cells: list[str]
        ) -> dict[str | None, set[str]]:
            resource_idx = None
            field_idx = None
            for i, h in enumerate(header_cells):
                if "resource" in h:
                    resource_idx = i
                if "field" in h:
                    field_idx = i
            if resource_idx and resource_idx != 0:
                raise ValueError(f"Different table for resource types in {doc_url}")
            if field_idx and field_idx != 1:
                raise ValueError(f"Different table for fields in {doc_url}")
            if field_idx is None:
                return {}
            resource_fields: dict[str | None, set[str]] = {}
            current_resource = None
            for row in table.find_all("tr"):
                cells = row.find_all(["td", "th"])
                if not cells or all(not c.get_text(strip=True) for c in cells):
                    continue
                if resource_idx is None:
                    field_cell = cells[field_idx]
                elif len(cells) == 2:
                    current_resource = cells[resource_idx].get_text(strip=True)
                    field_cell = cells[field_idx]
                elif len(cells) == 1:
                    # A rowspan on the preceding resource covers this row.
                    field_cell = cells[0]
                else:
                    continue
                for item in field_cell.find_all("li") or [field_cell]:
                    val = item.get_text(strip=True)
                    if val and "field" not in val.lower():
                        if not val.startswith("resource."):
                            val = "resource." + val
                        resource_fields.setdefault(current_resource, set()).add(val)
            return resource_fields

        for table in soup.find_all("table"):
            headers = [th.get_text(strip=True).lower() for th in table.find_all("th")]
            if not any("field" in h for h in headers):
                continue
            if any("field" in h and "reference" in h for h in headers):
                return _parse_fields_reference_table(table)
            resource_fields = parse_resource_field_table(table, headers)
            # If only one resource_type in this doc, attach all fields to it
            if None in resource_fields:
                # Try to infer the resource_type from the doc context
                resource_type = None
                code = soup.find("code", string=re.compile(r"\w+\.googleapis\.com/"))
                if code:
                    resource_type = code.get_text(strip=True)
                if not resource_type:
                    return sorted(resource_fields[None])
                return {resource_type: sorted(resource_fields[None])}
            else:
                return {k: sorted(v) for k, v in resource_fields.items() if k}

        # Find all <code> tags with text starting with 'resource.'
        fields = set()
        for code in soup.find_all("code"):
            txt = code.get_text(strip=True)
            field = _extract_resource_field(txt)
            if field:
                fields.add(field)

        return sorted(fields)

    except Exception as e:
        print(f"Failed to fetch fields from {doc_url}: {e}")
        raise


def main() -> None:
    """Fetch the supported resources and write their field lists to the directory.

    Raises:
        requests.RequestException: A required documentation request failed.
        ValueError: The documentation layout was not recognized.
        OSError: The directory could not be written.
    """
    print("Fetching main table...")
    table = fetch_main_table()
    print("Parsing table...")
    constraints = parse_table(table)
    print(f"Found {len(constraints)} resource types. Fetching fields...")

    for c in constraints:
        original = c["doc_url"]
        if original in OVERWRITE_URL:
            print(f"Overwrite {original} to {OVERWRITE_URL[original]}")
            c["doc_url"] = OVERWRITE_URL[original]

    url_count = Counter(c["doc_url"] for c in constraints if c["doc_url"])

    for c in constraints:
        if c["doc_url"]:
            time.sleep(0.5)  # Be polite to GCP docs
            try:
                fields = fetch_fields(c["doc_url"])
            except requests.exceptions.HTTPError as http_err:
                if (
                    c["doc_url"] in URLS_WITH_TEMPORARY_ISSUES
                    and getattr(http_err.response, "status_code", None) == 404
                    and datetime.now(UTC) < URLS_WITH_TEMPORARY_ISSUES[c["doc_url"]]
                ):
                    continue
                raise
            if isinstance(fields, list) and url_count[c["doc_url"]] == 1:
                c["fields"] = fields
            elif isinstance(fields, dict):
                c["fields"] = fields.get(c["resource_type"], [])
            else:
                c["fields"] = []
        else:
            c["fields"] = []
    out = {"constraints": constraints}
    try:
        repo_root = Path(__file__).resolve().parents[2]
        out_path = repo_root / "custom_constraints.json"
    except (OSError, RuntimeError, IndexError):
        out_path = Path.cwd() / "custom_constraints.json"
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("w", encoding="utf-8") as f:
            json.dump(out, f, indent=2, ensure_ascii=False)
        print(f"Wrote {out_path}")
    except OSError:
        fallback_path = Path.cwd() / "custom_constraints.json"
        with fallback_path.open("w", encoding="utf-8") as f:
            json.dump(out, f, indent=2, ensure_ascii=False)
        print(f"Wrote {fallback_path}")


if __name__ == "__main__":
    main()
