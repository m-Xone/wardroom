from __future__ import annotations

import base64
import json

import pytest

from helpers import manifest_header
from stoa.manifest import ManifestError, parse_manifest, parse_manifest_header, validate_name


@pytest.mark.parametrize("name", ["abc", "trip-planner", "a1b", "x" * 40, "app-2"])
def test_valid_names(name: str) -> None:
    assert validate_name(name) == name


@pytest.mark.parametrize(
    "name",
    ["", "ab", "x" * 41, "Trip", "1abc", "-abc", "abc-", "a_b", "a.b", "a b", "abc\n", "../etc", "été",
     "stoa", "www", "api", "localhost", "p-abc123", "p-x"],
)  # fmt: skip
def test_invalid_or_reserved_names(name: str) -> None:
    with pytest.raises(ManifestError):
        validate_name(name)


def test_service_manifest_is_normalised() -> None:
    manifest, note = parse_manifest(
        {"kind": "service", "start": "node server.js", "install": "npm ci", "port": 3000,
         "env": {"NODE_ENV": "production"}, "description": "d", "thread_id": "th_1", "note": "first"}
    )  # fmt: skip
    assert note == "first"
    assert manifest.to_json() == {
        "kind": "service", "start": "node server.js", "install": "npm ci", "port": 3000,
        "env": {"NODE_ENV": "production"}, "spa": False, "description": "d", "thread_id": "th_1",
    }  # fmt: skip


def test_static_manifest_defaults_and_tolerates_empty_service_fields() -> None:
    manifest, note = parse_manifest(
        {"kind": "static", "spa": True, "start": None, "install": "", "port": None, "env": {},
         "description": "site", "thread_id": "th_9"}
    )  # fmt: skip
    assert note == ""
    assert manifest.to_json() == {
        "kind": "static", "start": None, "install": None, "port": None, "env": {}, "spa": True,
        "description": "site", "thread_id": "th_9",
    }  # fmt: skip


@pytest.mark.parametrize(
    "document",
    [
        [],
        "static",
        {},
        {"kind": "lambda"},
        {"kind": "static", "bogus": 1},
        {"kind": "static", "start": "node x.js"},
        {"kind": "static", "port": 3000},
        {"kind": "static", "spa": "yes"},
        {"kind": "service", "port": 3000},
        {"kind": "service", "start": "  ", "port": 3000},
        {"kind": "service", "start": "x"},
        {"kind": "service", "start": "x", "port": "3000"},
        {"kind": "service", "start": "x", "port": True},
        {"kind": "service", "start": "x", "port": 0},
        {"kind": "service", "start": "x", "port": 70000},
        {"kind": "service", "start": "x\x00y", "port": 3000},
        {"kind": "service", "start": "x", "port": 3000, "spa": True},
        {"kind": "service", "start": "x", "port": 3000, "install": 5},
        {"kind": "service", "start": "x", "port": 3000, "env": ["A=1"]},
        {"kind": "service", "start": "x", "port": 3000, "env": {"1A": "v"}},
        {"kind": "service", "start": "x", "port": 3000, "env": {"A-B": "v"}},
        {"kind": "service", "start": "x", "port": 3000, "env": {"A=B": "v"}},
        {"kind": "service", "start": "x", "port": 3000, "env": {"A": 1}},
        {"kind": "service", "start": "x", "port": 3000, "env": {"A": "line1\nline2"}},
        {"kind": "service", "start": "x", "port": 3000, "env": {"A": "nul\x00"}},
        {"kind": "service", "start": "x", "port": 3000, "env": {"PORT": "1"}},
        {"kind": "service", "start": "x", "port": 3000, "env": {"STOA_DATA_DIR": "/"}},
        {"kind": "service", "start": "x", "port": 3000, "thread_id": "a\nb"},
        {"kind": "service", "start": "x", "port": 3000, "description": 7},
        {"kind": "service", "start": "x" * 5000, "port": 3000},
    ],
)
def test_invalid_manifests_are_rejected(document: object) -> None:
    with pytest.raises(ManifestError) as raised:
        parse_manifest(document)
    assert raised.value.status == 400


def test_header_round_trip_with_and_without_padding() -> None:
    document = {"kind": "static", "description": "héllo ✓"}
    unpadded = manifest_header(document)
    padded = base64.urlsafe_b64encode(json.dumps(document).encode()).decode()
    assert parse_manifest_header(unpadded)[0].description == "héllo ✓"
    assert parse_manifest_header(padded)[0].description == "héllo ✓"


@pytest.mark.parametrize(
    "value",
    [None, "", "!!!not-base64!!!", "a", base64.urlsafe_b64encode(b"not json").decode(),
     base64.urlsafe_b64encode(b"\xff\xfe").decode(), base64.b64encode(b'{"kind":"static"}').decode() + "+/"],
)  # fmt: skip
def test_bad_headers_are_rejected(value: str | None) -> None:
    with pytest.raises(ManifestError):
        parse_manifest_header(value)


def test_oversized_manifest_is_rejected() -> None:
    with pytest.raises(ManifestError, match="larger than"):
        parse_manifest_header(manifest_header({"kind": "static", "description": "x" * 40_000}))
