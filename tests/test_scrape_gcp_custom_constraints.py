from unittest.mock import patch

import pytest
import requests
from scrape_gcp_custom_constraints import fetch_fields, fetch_main_table, parse_table


def test_documentation_links() -> None:
    """Resolve links from the services table while preserving missing links."""
    html = """
        <h2 id="supported_service_resources">Supported service resources</h2>
        <table>
          <tr><td>Storage</td><td><code>
            <a href="//firebase.google.com/docs/storage/custom-constraints">
              example.googleapis.com/Bucket
            </a>
          </code></td><td>GA</td></tr>
          <tr><td><code>
            <a href="/storage/docs/custom-constraints">example.googleapis.com/Job</a>
          </code></td><td>GA</td></tr>
          <tr><td><code>
            <a href="https://example.com/docs#fields">example.googleapis.com/File</a>
          </code></td><td>GA</td></tr>
          <tr><td><code>example.googleapis.com/Object</code></td><td>Preview</td></tr>
        </table>
    """
    with patch("requests.get") as get:
        get.return_value.text = html
        rows = parse_table(fetch_main_table())

    assert [row["doc_url"] for row in rows] == [
        "https://firebase.google.com/docs/storage/custom-constraints",
        "https://docs.cloud.google.com/storage/docs/custom-constraints",
        "https://example.com/docs#fields",
        None,
    ]


def test_fields_in_list_and_single_value_cells() -> None:
    """Keep fields separate within a list and across rows sharing a resource."""
    html = """
        <table>
          <tr><th>Resource</th><th>Supported fields</th></tr>
          <tr>
            <td rowspan="2"><code>example.googleapis.com/Bucket</code></td>
            <td><ul>
              <li><code>resource.location</code></li>
              <li><code>resource.storageClass</code></li>
            </ul></td>
          </tr>
          <tr><td><code>name</code></td></tr>
        </table>
    """
    with patch("requests.get") as get:
        get.return_value.text = html
        fields = fetch_fields("https://example.com/constraints")
    fetch_fields.cache_clear()

    assert fields == {
        "example.googleapis.com/Bucket": [
            "resource.location",
            "resource.name",
            "resource.storageClass",
        ]
    }


@pytest.mark.parametrize(("status", "attempts"), [(404, 1), (503, 2)])
def test_fetch_error_preserves_response(status: int, attempts: int) -> None:
    """Surface the original response immediately or after retry exhaustion.

    Args:
        status: HTTP error returned by the documentation server.
        attempts: Expected request count with a two-attempt limit.
    """
    response = requests.Response()
    response.status_code = status
    with (
        patch("scrape_gcp_custom_constraints.MAX_HTTP_RETRIES", 2),
        patch("time.sleep"),
        patch("requests.get", return_value=response) as get,
        pytest.raises(requests.HTTPError) as error,
    ):
        fetch_main_table()

    assert error.value.response is response
    assert get.call_count == attempts
