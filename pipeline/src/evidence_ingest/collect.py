from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from .hashing import canonical_json_bytes, sha256_bytes
from .pipeline import process_file
from .projection import build_projection, write_outputs

MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024


def _validate_url(url: str, allowed_hosts: set[str]) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"Only explicit HTTPS targets are allowed: {url}")
    if parsed.username is not None or parsed.password is not None or parsed.port not in (None, 443):
        raise ValueError("Public targets must use the default HTTPS port without credentials")
    if parsed.hostname.lower() not in allowed_hosts:
        raise ValueError(f"Host is not allow-listed: {parsed.hostname}")
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)}
    except socket.gaierror as error:
        raise ValueError(f"DNS resolution failed for {parsed.hostname}") from error
    for address in addresses:
        parsed_address = ipaddress.ip_address(address)
        if any(
            (
                parsed_address.is_private,
                parsed_address.is_loopback,
                parsed_address.is_link_local,
                parsed_address.is_reserved,
                parsed_address.is_multicast,
                parsed_address.is_unspecified,
            )
        ):
            raise ValueError(f"Private or loopback destination is forbidden: {address}")


def _extension(content_type: str, url: str) -> str:
    suffix = Path(urllib.parse.urlparse(url).path).suffix.lower()
    if suffix in {".pdf", ".hwp", ".hwpx", ".html", ".htm", ".csv", ".txt", ".md"}:
        return suffix
    if "html" in content_type:
        return ".html"
    if "pdf" in content_type:
        return ".pdf"
    return ".bin"


class _PublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_hosts: set[str], redirect_urls: list[str]) -> None:
        self.allowed_hosts = allowed_hosts
        self.redirect_urls = redirect_urls

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_url(newurl, self.allowed_hosts)
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            self.redirect_urls.append(redirected.full_url)
        return redirected


class _HostHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, contexts: dict[str, ssl.SSLContext]) -> None:
        super().__init__()
        self.contexts = contexts

    def https_open(self, request):
        host = urllib.parse.urlsplit(request.full_url).hostname
        context = self.contexts.get(host)
        if context is None:
            return super().https_open(request)
        return self.do_open(http.client.HTTPSConnection, request, context=context)


def _tls_contexts(profile_path: Path, profile: dict, allowed_hosts: set[str]) -> dict[str, ssl.SSLContext]:
    intermediate = profile.get("tls_intermediate")
    if intermediate is None:
        return {}
    hosts = {host.lower() for host in intermediate["hosts"]}
    if not hosts or not hosts.issubset(allowed_hosts):
        raise ValueError("TLS intermediates must be limited to allow-listed hosts")
    certificate = profile_path.with_name(intermediate["file"]).read_text(encoding="ascii")
    if sha256_bytes(ssl.PEM_cert_to_DER_cert(certificate)) != intermediate["sha256"]:
        raise ValueError("TLS intermediate certificate fingerprint does not match the profile")
    context = ssl.create_default_context()
    # Require the chain to reach an existing trusted root even with the intermediate in the store.
    context.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
    context.load_verify_locations(cadata=certificate)
    return dict.fromkeys(hosts, context)


def _download(
    url: str,
    allowed_hosts: set[str],
    user_agent: str,
    timeout: int,
    redirect_urls: list[str],
    tls_contexts: dict[str, ssl.SSLContext],
) -> tuple[bytes, str, str]:
    _validate_url(url, allowed_hosts)
    request = urllib.request.Request(url, headers={"User-Agent": user_agent, "Accept": "*/*"})
    opener = urllib.request.build_opener(
        _PublicRedirectHandler(allowed_hosts, redirect_urls),
        _HostHTTPSHandler(tls_contexts),
    )
    with opener.open(request, timeout=timeout) as response:
        final_url = response.geturl()
        _validate_url(final_url, allowed_hosts)
        content_type = response.headers.get_content_type()
        content_length = response.headers.get("Content-Length")
        if content_length and int(content_length) > MAX_DOWNLOAD_BYTES:
            raise ValueError(f"Download exceeds {MAX_DOWNLOAD_BYTES} bytes")
        data = response.read(MAX_DOWNLOAD_BYTES + 1)
        if len(data) > MAX_DOWNLOAD_BYTES:
            raise ValueError(f"Download exceeds {MAX_DOWNLOAD_BYTES} bytes")
        return data, final_url, content_type


def _failure_code(error: Exception, reason: object) -> str:
    if isinstance(error, urllib.error.HTTPError):
        return f"HTTP_{error.code}"
    if isinstance(reason, ssl.SSLCertVerificationError):
        return "TLS_CERT_VERIFY_FAILED"
    if isinstance(reason, ssl.SSLError):
        return "TLS_ERROR"
    if isinstance(reason, TimeoutError):
        return "TIMEOUT"
    if isinstance(error, urllib.error.URLError):
        return "NETWORK_ERROR"
    return "COLLECTION_ERROR"


def collect_profile(profile_path: Path, output_root: Path, *, timeout: int = 45) -> dict:
    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    institution_id = profile["institution_id"]
    allowed_hosts = {host.lower() for host in profile["allowed_hosts"]}
    tls_contexts = _tls_contexts(profile_path, profile, allowed_hosts)
    user_agent = profile.get("user_agent", "EvidenceLedgerCollector/1.0 (+public-record-integrity)")
    projections: list[dict] = []
    failures: list[dict] = []

    for target in sorted(profile["targets"], key=lambda item: item["source_id"]):
        source_id = target["source_id"]
        if not target.get("enabled", True):
            continue
        redirect_urls: list[str] = []
        observation = {
            "requested_url": target["url"],
            "started_at_utc": datetime.now(UTC).isoformat(),
            "redirect_urls": redirect_urls,
        }
        stage = "download"
        try:
            data, final_url, content_type = _download(
                target["url"], allowed_hosts, user_agent, timeout, redirect_urls, tls_contexts
            )
            stage = "process"
            suffix = _extension(content_type, final_url)
            raw_dir = output_root / institution_id / source_id / "raw"
            raw_dir.mkdir(parents=True, exist_ok=True)
            source_path = raw_dir / f"source{suffix}"
            source_path.write_bytes(data)
            result, normalized_text = process_file(
                source_path,
                institution_id=institution_id,
                source_id=source_id,
                expected_terms=tuple(target.get("expected_terms", [])),
            )
            document_root = output_root / institution_id / source_id
            write_outputs(result, normalized_text, document_root)
            projection = build_projection(result, normalized_text)
            projections.append(
                {
                    **observation,
                    "final_url": final_url,
                    "completed_at_utc": datetime.now(UTC).isoformat(),
                    "projection": projection,
                }
            )
        except Exception as error:
            reason = error.reason if isinstance(error, urllib.error.URLError) else error
            failure = {
                **observation,
                "source_id": source_id,
                "completed_at_utc": datetime.now(UTC).isoformat(),
                "stage": stage,
                "error_type": type(error).__name__,
                "error_code": _failure_code(error, reason),
                "message": str(error),
            }
            if isinstance(reason, ssl.SSLCertVerificationError) and hasattr(reason, "verify_code"):
                failure["tls_verify_code"] = reason.verify_code
            failures.append(failure)

    index = {
        "runtime_contract": "collection-index/1.0.0",
        "institution_id": institution_id,
        "documents": projections,
        "failures": failures,
    }
    output_root.mkdir(parents=True, exist_ok=True)
    index_path = output_root / institution_id / "collection-index.json"
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_bytes(canonical_json_bytes(index) + b"\n")
    return index


def collection_status(index: dict) -> str:
    if not index["failures"]:
        return "success"
    return "partial_failure" if index["documents"] else "failed"


def write_public_snapshot(
    index: dict,
    archive_root: Path,
    snapshot_date: str,
    *,
    run_id: int | None = None,
    run_attempt: int = 1,
    recovery_of_run_id: int | None = None,
    recovered_from: tuple[int, str] | None = None,
) -> Path:
    document_fields = ("requested_url", "final_url", "projection")
    failure_fields = ("source_id", "error_type")
    if run_id is not None:
        if run_id < 1 or run_attempt < 1 or (recovery_of_run_id is not None and recovery_of_run_id < 1):
            raise ValueError("Run IDs and attempt numbers must be positive")
        timing_fields = ("started_at_utc", "completed_at_utc")
        document_fields += timing_fields
        failure_fields += ("requested_url", "stage", "error_code") + timing_fields
    snapshot = {
        "snapshot_contract": "public-collection-snapshot/1.0.0",
        "snapshot_date": snapshot_date,
        "institution_id": index["institution_id"],
        "documents": [
            {key: document[key] for key in document_fields if key in document}
            for document in index["documents"]
        ],
        "failures": [
            {key: failure[key] for key in failure_fields if key in failure}
            for failure in index["failures"]
        ],
    }
    directory = archive_root / index["institution_id"] / snapshot_date
    if run_id is not None:
        snapshot.update(
            snapshot_contract="public-collection-snapshot/2.0.0",
            run_id=run_id,
            run_attempt=run_attempt,
            status=collection_status(index),
        )
        if recovery_of_run_id is not None:
            snapshot["recovery_of_run_id"] = recovery_of_run_id
        if recovered_from is not None:
            artifact_id, zip_sha256 = recovered_from
            snapshot["recovered_from"] = {"artifact_id": artifact_id, "zip_sha256": zip_sha256}
        directory = directory / str(run_id) / str(run_attempt)
    snapshot["snapshot_sha256"] = sha256_bytes(canonical_json_bytes(snapshot))
    payload = canonical_json_bytes(snapshot) + b"\n"
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / "collection-index.json"
    if run_id is None:
        destination.write_bytes(payload)
        return destination
    try:
        with destination.open("xb") as output:
            output.write(payload)
    except FileExistsError:
        if destination.read_bytes() != payload:
            raise
    return destination
