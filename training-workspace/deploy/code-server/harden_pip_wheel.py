"""Remove the unused vulnerable pkg_resources backend from the pinned pip wheel.

The workspace image uses Python 3.13 only. pip already defaults to importlib.metadata
on Python >=3.11, and removes the old backend for 3.14. Remove the actual code,
not just the scanner inventory, and rebuild RECORD for normal wheel installation
and ensurepip/venv use. The original APK wheel is authenticated by its exact SHA.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import sys
import zipfile

ORIGINAL_SHA = "e51d2d930ea22da4b19fec2595e08071b4af3d8527b3bec35810e7ada1a4b095"
# Exact PyPI publisher-attested wheel, independent of Wolfi packaging.
PYPI_SHA = "5a08f47025d7d2502ca1434017098ba9ad26ab253cbfde8065aa4accc0d22afb"
PREFIX = "pip-26.3.1.dist-info/"
RECORD = PREFIX + "RECORD"
METADATA = "pip/_internal/metadata/__init__.py"
LEGACY = "pip/_internal/metadata/pkg_resources.py"
VENDOR = "pip/_vendor/vendor.txt"
VENDORED = "pip/_vendor/pkg_resources"

def hashed(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode("ascii").rstrip("=")

def patch(source: Path, destination: Path) -> None:
    upstream_sha = hashlib.sha256(source.read_bytes()).hexdigest()
    if upstream_sha not in (ORIGINAL_SHA, PYPI_SHA):
        raise ValueError("Unexpected upstream pip wheel digest")
    with zipfile.ZipFile(source) as z:
        names = z.namelist()
        if len(set(names)) != len(names) or any(PurePosixPath(n).is_absolute() or ".." in PurePosixPath(n).parts for n in names):
            raise ValueError("Unexpected wheel members")
        entries = {n: z.read(n) for n in names}
        infos = {n: z.getinfo(n) for n in names}
    old_rows = list(csv.reader(io.StringIO(entries[RECORD].decode("utf-8"))))
    if len(old_rows) != len(entries) or {r[0] for r in old_rows} != set(entries):
        raise ValueError("Unexpected upstream RECORD inventory")
    for n, digest, size in old_rows:
        if n == RECORD:
            assert digest == size == ""
        elif digest != hashed(entries[n]) or size != str(len(entries[n])):
            raise ValueError("Upstream RECORD mismatch: " + n)
    removed = [n for n in entries if n.startswith(VENDORED + "/") or n == VENDORED + ".pyi"]
    # Wolfi adds a typing stub; PyPI ships exactly the two upstream entries.
    expected_count = 3 if upstream_sha == ORIGINAL_SHA else 2
    assert len(removed) == expected_count and LEGACY in entries
    if upstream_sha == PYPI_SHA:
        entries[PREFIX + "TENON-PATCH-SETUPTOOLS-LICENSE.txt"] = entries[VENDORED + "/LICENSE"]
    for n in [*removed, LEGACY]:
        del entries[n]
    s = entries[METADATA].decode("utf-8")
    start = s.index("def _should_use_importlib_metadata() -> bool:")
    end = s.index("class Backend(Protocol):", start)
    assert "sys.version_info >= (3, 14)" in s[start:end] and "_PIP_USE_IMPORTLIB_METADATA" in s[start:end]
    s = s[:start] + s[end:]
    start = s.index("@functools.cache\ndef select_backend() -> Backend:")
    end = s.index("\n\ndef get_default_environment", start)
    assert "from . import pkg_resources" in s[start:end]
    s = s[:start] + """@functools.cache
def select_backend() -> Backend:
    # Tenon ships Python 3.13 and only the supported importlib.metadata backend.
    from . import importlib

    return cast(Backend, importlib)
""" + s[end:]
    for line in (
        "import contextlib\n", "import os\n", "import sys\n",
        "from pip._internal.utils.deprecation import deprecated\n",
        "from pip._internal.utils.misc import strtobool\n",
    ):
        assert s.count(line) == 1
        s = s.replace(line, "")
    s = s.replace('Literal["importlib", "pkg_resources"]', 'Literal["importlib"]')
    compile(s, METADATA, "exec")
    entries[METADATA] = s.encode("utf-8")
    # No remaining code should import the removed module.
    for n, data in entries.items():
        if n.endswith(".py"):
            for line in data.decode("utf-8").splitlines():
                line = line.strip()
                assert not ("pkg_resources" in line and line.startswith(("import ", "from ")) and not line.startswith("#")), (n, line)
    vendor = entries[VENDOR].decode("utf-8")
    assert vendor.count("setuptools==70.3.0\n") == 1
    entries[VENDOR] = vendor.replace("setuptools==70.3.0\n", "").encode("utf-8")
    # The upstream wheel also ships a CycloneDX manifest. Reconcile the
    # inventory with the actual removed source code; retain all unrelated
    # components, dependencies and the original manifest digest.
    bom_path = "pip/_vendor/bom.cdx.json"
    upstream_bom = entries[bom_path]
    bom = json.loads(upstream_bom)
    removed_ref = "pkg:pypi/setuptools@70.3.0"
    removed_components = [x for x in bom["components"] if x.get("bom-ref") == removed_ref]
    assert len(removed_components) == 1 and removed_components[0]["version"] == "70.3.0"
    bom["components"] = [x for x in bom["components"] if x.get("bom-ref") != removed_ref]
    assert sum(x.get("ref") == removed_ref for x in bom["dependencies"]) == 1
    bom["dependencies"] = [x for x in bom["dependencies"] if x.get("ref") != removed_ref]
    removed_edges = 0
    for dependency in bom["dependencies"]:
        if removed_ref in dependency.get("dependsOn", []):
            assert dependency["dependsOn"].count(removed_ref) == 1
            dependency["dependsOn"].remove(removed_ref)
            removed_edges += 1
    assert removed_edges == 1
    bom["version"] += 1
    bom["metadata"].setdefault("properties", []).append({
        "name": "tenon:upstream-vendor-sbom-sha256",
        "value": hashlib.sha256(upstream_bom).hexdigest(),
    })
    entries[bom_path] = (json.dumps(bom, indent=2, sort_keys=True) + "\n").encode("utf-8")
    note = PREFIX + "TENON-PATCH.txt"
    entries[note] = (
        "Tenon downstream Python 3.13-only build: removed the unused legacy pkg_resources backend and its"
        " setuptools 70.3.0 implementation; importlib.metadata remains. Original wheel SHA256: "
        + upstream_sha + "\n"
    ).encode("ascii")
    # Preserve upstream license notices, even for the removed vendor component.
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    for n, raw in entries.items():
        if n != RECORD:
            writer.writerow((n, hashed(raw), len(raw)))
    writer.writerow((RECORD, "", ""))
    entries[RECORD] = out.getvalue().encode("utf-8")
    tmp = destination.with_suffix(".tmp")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for n, data in entries.items():
            info = infos.get(n) or zipfile.ZipInfo(n, (1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            if n == note:
                info.external_attr = 0o100644 << 16
                info.create_system = 3
            z.writestr(info, data)
    os.chmod(tmp, 0o644)
    os.replace(tmp, destination)
    print("TENON_PIP_LEGACY_BACKEND_REMOVED", len(removed) + 1, "WHEEL_SHA256", hashlib.sha256(destination.read_bytes()).hexdigest())

if __name__ == "__main__":
    if sys.version_info[:2] != (3, 13):
        raise SystemExit("Only the pinned Python 3.13 runtime is supported")
    patch(Path(sys.argv[1]), Path(sys.argv[2]))
