"""Regression through the actual signed Venv bundle and host offline installer."""

import asyncio
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import time
from uuid import uuid4
import zipfile
import pytest

from src.tests.plugin_modules import REPOSITORY_ROOT, plugin_paths_for

NODE_REPOSITORY_ROOT = REPOSITORY_ROOT / "node"
assert (NODE_REPOSITORY_ROOT / "node_agent").is_dir(), NODE_REPOSITORY_ROOT
if str(NODE_REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(NODE_REPOSITORY_ROOT))


from aiohttp import web
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey

from node_agent.plugins.bundle_installer import NodePluginBundleInstaller
from node_agent.plugins.bundle_trust import canonical_bundle_signature_payload
from node_agent.protocol.parsers import parse_plugin_sync
from node_agent.rpc.handlers.plugins import invoke_plugin, plugin_pb2
from utils.plugin_manager import NodePluginManager, NodePluginSandbox


OWNER = "training-runner-venv"


def _wheelhouse(public_setuptools=None):
    name = "fixture_offline-1.0-py3-none-any.whl"
    dist = "fixture_offline-1.0.dist-info"
    files = {
        "fixture_offline.py": b"VALUE = 42\n",
        f"{dist}/METADATA": b"Metadata-Version: 2.1\nName: fixture-offline\nVersion: 1.0\n",
        f"{dist}/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        "fixture_offline/_vendor/aux-2.0.dist-info/METADATA": b"Metadata-Version: 2.1\nName: aux\nVersion: 2.0\n",
    }
    files[f"{dist}/RECORD"] = ("\n".join(f"{path},," for path in (*files, f"{dist}/RECORD")) + "\n").encode()
    wheel = io.BytesIO()
    with zipfile.ZipFile(wheel, "w") as archive:
        for path, data in files.items():
            archive.writestr(path, data)
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        entry = tarfile.TarInfo(name)
        entry.size = len(wheel.getvalue())
        archive.addfile(entry, io.BytesIO(wheel.getvalue()))
        if public_setuptools is not None:
            entry = tarfile.TarInfo("setuptools-84.2.1-py3-none-any.whl")
            entry.size = len(public_setuptools)
            archive.addfile(entry, io.BytesIO(public_setuptools))
    return out.getvalue()


def _actual_bundle():
    root = plugin_paths_for(__file__).root / "node"
    version = json.loads((root / "plugin.json").read_text())["version"]
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        for name in ("plugin.json", "handler.py"):
            data = (root / name).read_bytes()
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            entry.mode = 0o644
            archive.addfile(entry, io.BytesIO(data))
    return version, out.getvalue()


@pytest.mark.parametrize("central", [True, False])
def test_signed_venv_prepare_failure_preserves_pip_error_and_releases_cache(tmp_path, monkeypatch, central):
    # The source is executed under the actual restricted builtin set, not an
    # ordinary import that would conceal unavailable exception names.
    builtins = NodePluginSandbox.execution_globals(OWNER)["__builtins__"]
    assert "BaseException" not in builtins and "type" not in builtins

    from peewee import SqliteDatabase
    from utils.model import ManagedUserRecord
    database = SqliteDatabase(str(tmp_path / "registry.db"))
    monkeypatch.setattr(ManagedUserRecord._meta, "database", database)
    database.create_tables([ManagedUserRecord])

    async def scenario():
        private = MLDSA87PrivateKey.from_seed_bytes(bytes(range(32)))
        public = base64.b64encode(private.public_key().public_bytes_raw()).decode()
        version, bundle = _actual_bundle()
        now = int(time.time())
        sync = {"plugin_id": OWNER, "version": version, "bundle_url": "https://objects.invalid/venv.tar.gz",
            "sha256": hashlib.sha256(bundle).hexdigest(), "size_bytes": len(bundle), "archive_format": "tar.gz",
            "sync_request_id": str(uuid4()), "signature_schema": "tenon.node-plugin-bundle.v2",
            "signature_scheme": "ml-dsa-87", "signing_key_id": "test-publisher",
            "bundle_signature": base64.b64encode(bytes(4627)).decode(),
            "signature_issued_at": now, "signature_expires_at": now + 3600}
        sync["bundle_signature"] = base64.b64encode(private.sign(
            canonical_bundle_signature_payload(parse_plugin_sync(sync)))).decode()
        code = io.BytesIO()
        with zipfile.ZipFile(code, "w") as archive:
            archive.writestr("train.py", "print('fixture')\n")
        public_setuptools = None
        if os.environ.get("TENON_TEST_PUBLIC_SETUPTOOLS_WHEEL"):
            public_setuptools = Path(os.environ["TENON_TEST_PUBLIC_SETUPTOOLS_WHEEL"]).read_bytes()
            assert hashlib.sha256(public_setuptools).hexdigest() == "ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2"
        official_requirement = b"setuptools==84.2.1\n" if public_setuptools is not None else b""
        artifacts = {"good": b"fixture-offline==1.0\n" + official_requirement, "bad": b"fixture-offline==99.0\n",
                     "cancel": b"# independently keyed environment\nfixture-offline==1.0\n",
                     "wheelhouse": _wheelhouse(public_setuptools), "code": code.getvalue()}
        if central:
            with tarfile.open(fileobj=io.BytesIO(artifacts.pop("wheelhouse"))) as archive:
                for member in archive:
                    artifacts[member.name] = archive.extractfile(member).read()
        cancel_started = asyncio.Event()
        cancel_continue = asyncio.Event()
        app = web.Application()
        async def serve(request):
            if request.match_info["name"] == "cancel":
                cancel_started.set()
                await cancel_continue.wait()
            return web.Response(body=artifacts[request.match_info["name"]])
        app.router.add_get("/{name}", serve)
        server = web.AppRunner(app)
        await server.setup()
        site = web.TCPSite(server, "127.0.0.1", 0)
        await site.start()
        base = f"http://127.0.0.1:{server.addresses[0][1]}"
        cache = tmp_path.resolve() / "cache"
        cfg = {"safe": {"load_plugins": True, "trusted_download_hosts": "127.0.0.1",
                       "allow_insecure_trusted_download_http": True},
               "plugin_runtime": {"trusted_signing_keys": [f"test-publisher:{public}"],
                    "data_root": str(tmp_path.resolve() / "runtime"),
                    "worker_require_os_sandbox": os.name != "nt",
                    "python_package_installer": "pip",
                    "cache_profiles": {OWNER: {"path": str(cache)}}}}
        messages = []
        class Bridge:
            async def websocket_send_json(self, message):
                messages.append(message)
        NodePluginManager.reset()
        manager = NodePluginManager()
        manager._plugins_dir = str(tmp_path / "plugins")
        installer = NodePluginBundleInstaller(plugins_root=Path(manager._plugins_dir), download_bundle=lambda *_: bundle)
        try:
            await installer.install(parse_plugin_sync(sync), manager=manager, websocket=Bridge(), config_getter=lambda: cfg)
            proxy = manager.get_plugin(OWNER)
            assert proxy and proxy.worker_pid

            async def invoke(action, payload, timeout):
                request = plugin_pb2.PluginInvokeRequest(plugin_id=OWNER,
                    action=f"plugin:{OWNER}:{action}", request_id=payload["request_id"],
                    payload_json=json.dumps(payload).encode(), timeout_seconds=timeout)
                class Stream:
                    async def recv_message(self):
                        return request
                    async def send_message(self, message):
                        self.response = message
                stream = Stream()
                await invoke_plugin(stream)
                response = stream.response
                return response.ok, json.loads(response.result_json) if response.result_json else None, response.error

            async def prepare(name, generation, char, job=None):
                job = job or str(uuid4())
                handle = "dispatch-" + char * 64
                links = {artifact: f"{base}/{artifact}?credential=fixture-offline-secret" for artifact in artifacts}
                digest = {artifact: hashlib.sha256(data).hexdigest() for artifact, data in artifacts.items()}
                payload = {"request_id": handle + "-prepare", "job_id": job, "attempt_id": handle,
                    "attempt_generation": generation, "cache_key": name, "progress_token": "b" * 32,
                    "python_version": f"{sys.version_info.major}.{sys.version_info.minor}",
                    "requirements_url": links[name], "requirements_sha256": digest[name],
                    "code_repo_ref": {"snapshot_id": str(uuid4()), "presigned_url": links["code"],
                        "content_hash": digest["code"], "archive_format": "zip"},
                }
                if central:
                    wheels = [{"filename": key, "size": len(artifacts[key]), "sha256": digest[key],
                               "presigned_url": links[key]} for key in sorted(artifacts) if key.endswith(".whl")]
                    payload["wheel_files"] = wheels
                    payload["wheelhouse_sha256"] = hashlib.sha256("".join(
                        f"{f['filename']}:{f['sha256']}:{f['size']}\n" for f in wheels
                    ).encode()).hexdigest()
                else:
                    payload.update(wheelhouse_url=links["wheelhouse"], wheelhouse_sha256=digest["wheelhouse"])
                result = await invoke("prepare", payload, 120)
                return job, handle, result

            async def cleanup(job, handle, generation):
                ok, result, error = await invoke("cleanup", {
                    "request_id": handle + "-cleanup", "job_id": job, "attempt_id": handle,
                    "attempt_generation": generation, "retain_artifacts": False}, 30)
                assert ok and not error and result["cleaned"], (result, error)
                assert result["attempt_id"] == handle and result["attempt_generation"] == generation

            good_job, good_handle, (ok, result, error) = await prepare("good", 1, "a")
            assert ok and result["ok"] and not error, (result, error)
            assert any((path / "runtime.json").is_file() for path in cache.iterdir() if path.is_dir())
            if public_setuptools is not None:
                assert any(path.name == "setuptools-84.2.1.dist-info" for path in cache.rglob("setuptools-84.2.1.dist-info"))
            await cleanup(good_job, good_handle, 1)
            before = {path.name for path in cache.iterdir() if path.is_dir()}

            bad_job, bad_handle, (ok, _result, error) = await prepare("bad", 1, "c")
            assert not ok and "package install failed" in error and "NameError" not in error, error
            assert "fixture-offline" in error and "fixture-offline-secret" not in error, error
            assert {path.name for path in cache.iterdir() if path.is_dir()} == before
            await cleanup(bad_job, bad_handle, 1)

            # The real worker has already leased its environment and started the
            # authenticated HTTP requirements download. The fast lane must stop
            # exactly this generation without waiting for the serial worker.
            unrelated_job, unrelated_handle, (ok, result, error) = await prepare("good", 1, "d")
            assert ok and result["cache_reused"] and not error
            cancel_job = str(uuid4())
            cancel_handle = "dispatch-" + "e" * 64
            unrelated_process = await asyncio.create_subprocess_exec(sys.executable, "-c", "import time; time.sleep(60)")
            cancelling = asyncio.create_task(prepare("cancel", 1, "e", cancel_job))
            try:
                await asyncio.wait_for(cancel_started.wait(), timeout=30)
                assert not cancelling.done()
                assert {path.name for path in cache.iterdir() if path.is_dir()} > before
                ok, stopped, error = await asyncio.wait_for(invoke("cancel_prepare", {
                    "request_id": cancel_handle + "-cancel-prepare", "job_id": cancel_job,
                    "attempt_id": cancel_handle, "attempt_generation": 1}, 15), timeout=20)
                assert ok and not error and stopped["stopped"], (stopped, error)
                assert stopped["attempt_id"] == cancel_handle and stopped["attempt_generation"] == 1
                assert not cancelling.done() and unrelated_process.returncode is None
                cancel_continue.set()
                _, _, (ok, result, error) = await asyncio.wait_for(cancelling, timeout=30)
                assert not ok and "NameError" not in error, (result, error)
                assert {path.name for path in cache.iterdir() if path.is_dir()} == before
                await cleanup(cancel_job, cancel_handle, 1)
                assert unrelated_process.returncode is None
                retry_job, retry_handle, (ok, result, error) = await prepare("cancel", 1, "f")
                assert ok and not error and not result["cache_reused"], (result, error)
                await cleanup(retry_job, retry_handle, 1)
                await cleanup(unrelated_job, unrelated_handle, 1)
            finally:
                cancel_continue.set()
                if not cancelling.done():
                    await asyncio.gather(cancelling, return_exceptions=True)
                if unrelated_process.returncode is None:
                    unrelated_process.terminate()
                    await unrelated_process.wait()

            events = [msg.get("data", {}) for msg in messages if msg.get("action") == f"plugin:{OWNER}:output"]
            assert any(event.get("stage") == "code_verified" and event.get("size_bytes") == len(artifacts["code"])
                       for event in events)
            installer = [event for event in events if event.get("phase") == "preparation.installer"]
            actual_stdout = b"".join(base64.b64decode(event["bytes_b64"]) for event in installer if event.get("stream") == "stdout")
            actual_stderr = b"".join(base64.b64decode(event["bytes_b64"]) for event in installer if event.get("stream") == "stderr")
            assert b"Successfully installed" in actual_stdout and b"fixture-offline" in actual_stdout, actual_stdout
            if public_setuptools is not None:
                assert b"setuptools-84.2.1" in actual_stdout, actual_stdout
            assert b"No matching distribution" in actual_stderr and b"fixture-offline" in actual_stderr, actual_stderr
            assert "fixture-offline-secret" not in str(messages)
        finally:
            if manager.get_plugin(OWNER):
                pending = set(asyncio.all_tasks())
                manager.unload_plugin(OWNER)
                await asyncio.gather(*(task for task in asyncio.all_tasks() if task not in pending))
            NodePluginManager.reset()
            await server.cleanup()

    try:
        asyncio.run(scenario())
    finally:
        database.close()
