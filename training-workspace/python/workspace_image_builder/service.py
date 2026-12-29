"""工作区运行时镜像构建服务：提交构建任务、执行构建与扫描、校验产物并提供 HTTP 接口。"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import selectors
import shutil
import ssl
import stat
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import boto3
from aiohttp import web

from .protocol import (
    DIGEST, VERSION, PLATFORMS, MAX_LOG_EVENTS, STAGES, canonical, job_parts, validate,
    validate_settings, pinned_base, verify_manifest, extract_lock, put_evidence, clean_scan,
    validate_scan_database, validate_scan_database_provenance, package_proxy_args,
)
ASSETS = Path(__file__).resolve().parents[2] / "deploy" / "code-server"


def store(path, data):
    """以临时文件加原子替换方式将数据写入路径（权限 0600）。"""
    temp = path.with_suffix(".tmp")
    temp.write_bytes(canonical(data))
    os.chmod(temp, 0o600)
    temp.replace(path)


def run(*args, cwd=None, timeout=300):
    """同步执行命令并捕获 stdout（非零退出抛异常）。"""
    return subprocess.run(args, cwd=cwd, timeout=timeout, check=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout


def record_event(directory, status, line):
    """追加一条日志事件（有上限）并持久化构建状态。"""
    path = directory / "events.json"
    events = json.loads(path.read_bytes()) if path.exists() else []
    if len(events) < MAX_LOG_EVENTS:
        events.append(line)
        store(path, events)
    status["event_seq"] = len(events)
    store(directory / "result.json", status)


def record_stage(directory, status, stage):
    """更新当前构建阶段并记录阶段事件（终态补记完成时间）。"""
    status["stage"] = STAGES[stage]
    if status["state"] in ("succeeded", "failed"):
        status["finished_at"] = datetime.now(timezone.utc).isoformat()
    record_event(directory, status, STAGES[stage])


def persist_failed_log(directory, settings, status):
    """将失败日志持久化到 S3 作为兜底（S3 不可用时保留本地记录）。"""
    # Dependency failures must still publish their terminal status when S3
    # itself is unavailable; retain the durable local event record as fallback.
    try:
        name = directory.name.replace(":", "-")
        key = "workspace/builds/jobs/" + name + "/logs.json"
        lines = json.loads((directory / "events.json").read_bytes())
        client = boto3.client("s3", endpoint_url=settings["s3_endpoint"])
        client.put_object(Bucket=settings["bucket"], Key=key,
                          Body=canonical({"job_id": directory.name, "lines": lines}),
                          ContentType="application/json")
        status["log_ref"] = "minio-object://" + settings["bucket"] + "/" + key
        store(directory / "result.json", status)
    except Exception:
        pass


def copy_wheelhouse(settings, context):
    """只复制有界限、经运维审查的离线 wheel 清单。"""
    if settings.get("pip_wheelhouse") is None:
        return
    source = Path(settings["pip_wheelhouse"])
    expected = settings["pip_wheelhouse_hashes"]
    if source.is_symlink() or not source.is_dir() or {entry.name for entry in source.iterdir()} != set(expected):
        raise ValueError("Offline wheel inventory changed")
    target = context / "wheels"
    target.mkdir(mode=0o700)
    total = 0
    for name, digest in sorted(expected.items()):
        path = source / name
        destination = target / name
        # Check the opened descriptor, not a pathname that could change
        # between size validation and copying. Bound bytes even for mutation.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream, destination.open("xb") as output:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Offline wheel must be regular file")
            size = info.st_size
            total += size
            if not 0 < size <= 2 * 1024**3 or total > 8 * 1024**3:
                raise ValueError("Offline wheel inventory exceeds limit")
            checksum = hashlib.sha256()
            remaining = size
            while remaining:
                chunk = stream.read(min(remaining, 1024**2))
                if not chunk:
                    raise ValueError("Offline wheel truncated")
                output.write(chunk)
                checksum.update(chunk)
                remaining -= len(chunk)
            if stream.read(1) or checksum.hexdigest() != digest:
                raise ValueError("Offline wheel digest mismatch")


def run_build(*args, cwd, timeout, log):
    """只暴露 BuildKit 步骤完成事件，绝不泄露任意 RUN 脚本文本。"""
    proc = subprocess.Popen(args, cwd=cwd, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    deadline = time.monotonic() + timeout
    pending = b""
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        try:
            while True:
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(args, timeout)
                if not selector.select(timeout=min(1, max(0, deadline - time.monotonic()))):
                    continue
                chunk = os.read(proc.stdout.fileno(), 8192)
                if not chunk:
                    break
                parts = (pending + chunk).split(b"\n")
                pending = parts.pop()[-4096:]
                for line in parts:
                    matched = re.fullmatch(rb"#([0-9]{1,5}) (DONE(?: [0-9.]+s)?|CACHED)", line.strip())
                    if matched:
                        log("BuildKit #" + matched[1].decode() + " " + matched[2].decode())
                    failed = re.match(rb"#([0-9]{1,5}) ERROR:", line.strip())
                    if failed:
                        log("BuildKit #" + failed[1].decode() + " ERROR")
            remaining = max(0.01, deadline - time.monotonic())
            if proc.wait(timeout=remaining) != 0:
                raise subprocess.CalledProcessError(proc.returncode, args)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()


def build(directory, settings):
    """执行一次镜像构建：基础镜像校验、构建、扫描与证据收集，落盘终态。"""
    job = directory.name
    frozen = json.loads((directory / "input.json").read_bytes())
    data, base = frozen["request"], frozen["base"]
    validate(job, data)
    recipe, arch = data["recipe"], data["arch"]
    status = {"job_id": job, "arch": arch, "state": "building", "recipe_hash": data["recipe_hash"]}
    stage = "base"

    def phase(name):
        """记录进入某一构建阶段。"""
        nonlocal stage
        stage = name
        record_stage(directory, status, stage)

    try:
        phase("base")
        if base is None and arch in settings.get("base_repositories", {}):
            # A manually entered version is resolved only from the
            # operator-owned curated base repository, never from user input
            # as a registry URL. Persist the concrete digest before use.
            upstream = settings["base_repositories"][arch]
            requested = upstream + ":" + recipe["code_server"] + "-" + arch
            try:
                resolved = run("crane", "digest", requested, timeout=20).decode("ascii").strip()
                if not DIGEST.fullmatch(resolved):
                    raise ValueError("Invalid base digest")
                base = upstream + "@" + resolved
                frozen["base"] = pinned_base(base)
                store(directory / "input.json", frozen)
            except Exception:
                base = None
        if base is None:
            status.update(state="failed", error_code="unsupported_base", failed_stage=stage)
            phase("unsupported")
            persist_failed_log(directory, settings, status)
            return
        pinned_base(base)
        status["base_digest"] = base.rsplit("@", 1)[1]
        verify_manifest(run("crane", "manifest", base, timeout=20), status["base_digest"])
        base_config = json.loads(run("crane", "config", base, timeout=20))
        if (base_config.get("os") + "/" + base_config.get("architecture") != PLATFORMS[arch]
                or base_config["config"].get("User") != "coder"
                or base_config["config"].get("Entrypoint") != ["/opt/tenon/bin/code-server-entrypoint"]):
            raise ValueError("Base runtime architecture or entrypoint mismatch")
        repo = settings["repository"]
        name = repo + ":" + job.replace(":", "-")
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            root = Path(tmp)
            shutil.copyfile(ASSETS / "Dockerfile.environment", root / "Dockerfile")
            shutil.copyfile(ASSETS / "install_environment.py", root / "install_environment.py")
            (root / "recipe.json").write_bytes(canonical(recipe))
            if any(package["kind"] == "pip" for package in recipe["packages"]):
                copy_wheelhouse(settings, root)
            phase("build")
            run_build("docker", "buildx", "build", "--builder", settings["builders"][arch],
                "--build-arg", "WORKSPACE_BASE=" + base, "--platform", PLATFORMS[arch],
                "--network", settings.get("build_network", "default"), *package_proxy_args(settings), "--provenance=false",
                "--progress", "plain", "--metadata-file", str(directory / "metadata.json"),
                "--push", "-t", name, ".", cwd=tmp, timeout=5400,
                log=lambda line: record_event(directory, status, line))
        digest = json.loads((directory / "metadata.json").read_bytes())["containerimage.digest"]
        if not DIGEST.fullmatch(digest):
            raise ValueError("Invalid digest")
        image = repo + "@" + digest
        phase("manifest")
        raw = verify_manifest(run("crane", "manifest", image), digest)
        config = json.loads(run("crane", "config", image))
        if (config["os"] + "/" + config["architecture"] != PLATFORMS[arch] or config["config"]["User"] != "coder"
                or config["config"].get("Entrypoint") != ["/opt/tenon/bin/code-server-entrypoint"]):
            raise ValueError("Invalid runtime")
        phase("scan")
        report_path = directory / "scan.json"
        cache_path = Path(os.environ.get("TRIVY_CACHE_DIR", str(Path.home() / ".cache" / "trivy")))
        if os.environ.get("TRIVY_SKIP_DB_UPDATE", "").lower() == "true":
            validate_scan_database_provenance(cache_path)
        run("trivy", "image", "--quiet", "--image-src", "remote", "--exit-code", "0", "--format", "json",
            "--scanners", "vuln", "--output", str(report_path), image, timeout=900)
        validate_scan_database(cache_path)
        if report_path.stat().st_size > 32 * 1024 * 1024:
            raise ValueError("Scanner report exceeds limit")
        report = report_path.read_bytes()
        client = boto3.client("s3", endpoint_url=settings["s3_endpoint"])
        scan_ref = put_evidence(client, settings, digest, "scan.json", report)
        if not clean_scan(report):
            status.update(state="failed", error_code="vulnerabilities", failed_stage=stage, scan_ref=scan_ref)
            phase("failed")
            persist_failed_log(directory, settings, status)
            return
        phase("evidence")
        sbom = run("trivy", "image", "--quiet", "--image-src", "remote", "--format", "cyclonedx", image, timeout=600)
        sbom_document = json.loads(sbom)
        if sbom_document.get("bomFormat") != "CycloneDX" or not sbom_document.get("components"):
            raise ValueError("Scanner omitted software inventory")
        sbom_ref = put_evidence(client, settings, digest, "sbom.json", sbom)
        lock, extension_digest, startup_digest = extract_lock(run, image, directory, recipe)
        lock_ref = put_evidence(client, settings, digest, "packages.json", lock)
        # Persist bounded sanitized logs separately from arbitrary build output.
        # The state directory also retains the paginated log, including failures.
        events_path = directory / "events.json"
        log_lines = json.loads(events_path.read_bytes())
        if len(log_lines) < MAX_LOG_EVENTS:
            log_lines.append(STAGES["succeeded"])
        log_ref = put_evidence(client, settings, digest, "jobs/" + job.replace(":", "-") + "/logs.json",
                               canonical({"job_id": job, "lines": log_lines}))
        status.update(state="succeeded", digest=digest, manifest=raw.decode(),
                      registry_repository=repo, image_ref=image, scan="clean",
                      sbom_ref=sbom_ref, scan_ref=scan_ref, lock_ref=lock_ref, log_ref=log_ref,
                      extension_digest=extension_digest, startup_digest=startup_digest)
        if frozen.get("runtime_profile") is not None:
            status["runtime_profile"] = frozen["runtime_profile"]
        phase("succeeded")
    except subprocess.TimeoutExpired:
        status.update(state="failed", error_code="timeout", failed_stage=stage)
        phase("timeout")
        persist_failed_log(directory, settings, status)
    except Exception:
        # Never expose raw process output or argv; custom scripts may print
        # credentials and the platform must not deliver that text to browsers.
        status.update(state="failed", error_code="build_failed", failed_stage=stage)
        phase("failed")
        persist_failed_log(directory, settings, status)


def application(settings, secret):
    """构建并返回 aiohttp 应用（含路由、构建队列与生命周期）。"""
    validate_settings(settings)
    if not isinstance(secret, bytes) or len(secret) < 32 or any(not 32 < byte < 127 for byte in secret):
        raise ValueError("Builder credential missing")
    root = Path(settings["state"])
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    tasks = set()
    queue = asyncio.Queue(maxsize=64)
    checks = asyncio.Semaphore(4)

    async def worker():
        """后台工作协程：从队列取构建任务并在线程中执行。"""
        while True:
            directory = await queue.get()
            try:
                await asyncio.to_thread(build, directory, settings)
            except Exception:
                # A damaged local state record is isolated to that job, not
                # allowed to crash the worker and strand other architectures.
                try:
                    _, arch, _ = job_parts(directory.name)
                    frozen = json.loads((directory / "input.json").read_bytes())
                    status = {"job_id": directory.name, "arch": arch, "state": "failed",
                              "recipe_hash": frozen["request"]["recipe_hash"], "error_code": "invalid_state"}
                    record_stage(directory, status, "failed")
                except Exception:
                    pass
            finally:
                tasks.discard(directory)
                queue.task_done()

    async def lifecycle(app):
        """应用生命周期钩子：启动与取消 worker 协程。"""
        runners = [asyncio.create_task(worker()) for _ in range(2)]
        try:
            yield
        finally:
            for runner in runners:
                runner.cancel()
            await asyncio.gather(*runners, return_exceptions=True)

    def directory_for(request):
        """校验 Bearer 令牌与任务名，返回任务状态目录。"""
        if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), b"Bearer " + secret):
            raise web.HTTPUnauthorized()
        job = request.match_info["job"]
        try:
            job_parts(job)
        except ValueError:
            raise web.HTTPBadRequest()
        return root / job

    async def handle(request):
        """处理任务 PUT/GET：提交构建请求或查询构建状态并入队。"""
        directory = directory_for(request)
        job = directory.name
        build_id, arch, number = job_parts(job)
        source, output = directory / "input.json", directory / "result.json"
        if request.method == "PUT":
            try:
                body = await request.json()
                validate(job, body)
            except (ValueError, TypeError):
                raise web.HTTPBadRequest()
            directory.mkdir(mode=0o700, exist_ok=True)
            if source.exists() and json.loads(source.read_bytes())["request"] != body:
                raise web.HTTPConflict()
            if not source.exists():
                base = settings["bases"].get(arch, {}).get(body["recipe"]["code_server"])
                profile = settings.get("runtime_profile")
                if number > 1:
                    first = root / f"{build_id}:{arch}:1" / "input.json"
                    if first.exists():
                        previous = json.loads(first.read_bytes())
                        if previous["request"] != body:
                            raise web.HTTPConflict()
                        if previous["base"] is not None:
                            base = previous["base"]
                        profile = previous.get("runtime_profile")
                store(source, {"request": body, "base": base, "runtime_profile": profile})
        if not source.exists():
            raise web.HTTPNotFound()
        frozen = json.loads(source.read_bytes())
        result = json.loads(output.read_bytes()) if output.exists() else {
            "job_id": job, "arch": arch, "state": "queued", "stage": STAGES["queued"],
            "recipe_hash": frozen["request"]["recipe_hash"], "event_seq": 0}
        if result["state"] in ("queued", "building") and directory not in tasks:
            if queue.full():
                raise web.HTTPServiceUnavailable()
            tasks.add(directory)
            queue.put_nowait(directory)
        return web.json_response(result, status=202 if result["state"] in ("queued", "building") else 200)

    async def logs(request):
        """分页返回任务日志事件（带游标与完成标记）。"""
        directory = directory_for(request)
        if not (directory / "input.json").exists():
            raise web.HTTPNotFound()
        if set(request.query) != {"cursor"} or not request.query["cursor"].isascii() or not request.query["cursor"].isdigit():
            raise web.HTTPBadRequest()
        raw_cursor = request.query["cursor"]
        if len(raw_cursor) > 3 or int(raw_cursor) > MAX_LOG_EVENTS:
            raise web.HTTPBadRequest()
        cursor = int(raw_cursor)
        path = directory / "events.json"
        lines = json.loads(path.read_bytes()) if path.exists() else []
        if cursor > len(lines):
            raise web.HTTPConflict()
        result = directory / "result.json"
        done = result.exists() and json.loads(result.read_bytes())["state"] in ("succeeded", "failed")
        next_cursor = min(len(lines), cursor + 32)
        return web.json_response({"job_id": directory.name, "lines": lines[cursor:next_cursor],
                                  "next_cursor": next_cursor, "done": bool(done and next_cursor == len(lines))})

    def check_artifact(result):
        """校验构建产物的仓库、摘要、清单与平台未被篡改。"""
        if (result["registry_repository"] != settings["repository"] or not DIGEST.fullmatch(result["digest"])
                or result["image_ref"] != settings["repository"] + "@" + result["digest"]):
            raise ValueError("Artifact repository changed")
        image = result["image_ref"]
        manifest = verify_manifest(run("crane", "manifest", image, timeout=4), result["digest"])
        if manifest.decode() != result["manifest"]:
            raise ValueError("Artifact manifest changed")
        config = json.loads(run("crane", "config", image, timeout=4))
        if (config["os"] + "/" + config["architecture"] != PLATFORMS[result["arch"]]
                or config["config"]["User"] != "coder"
                or config["config"].get("Entrypoint") != ["/opt/tenon/bin/code-server-entrypoint"]):
            raise ValueError("Artifact platform changed")

    async def verify(request):
        """校验任务成功状态与产物完整性，返回结果。"""
        directory = directory_for(request)
        if request.query:
            raise web.HTTPBadRequest()
        output = directory / "result.json"
        if not output.exists():
            raise web.HTTPNotFound()
        result = json.loads(output.read_bytes())
        if result.get("state") != "succeeded" or result.get("scan") != "clean":
            raise web.HTTPConflict()
        try:
            async with checks:
                await asyncio.to_thread(check_artifact, result)
        except Exception:
            raise web.HTTPConflict() from None
        return web.json_response(result)

    catalog_cache = {"expires": 0.0, "value": None}
    catalog_lock = asyncio.Lock()

    def read_catalog():
        """读取基础镜像版本目录（摘要固定，标签探测失败时容错保留）。"""
        result = {arch: set(settings["bases"].get(arch, {})) for arch in PLATFORMS}
        for arch, repository in settings.get("base_repositories", {}).items():
            try:
                tags = run("crane", "ls", repository, timeout=10).decode().splitlines()
                suffix = "-" + arch
                for tag in tags:
                    if tag.endswith(suffix) and VERSION.fullmatch(tag[:-len(suffix)]):
                        result[arch].add(tag[:-len(suffix)])
            except Exception:
                # Keep the digest-pinned catalog even when tag discovery is
                # unavailable. A manually entered version is verified at build.
                continue
        return {"architectures": {arch: sorted(values, key=lambda v: tuple(map(int, v.split("."))), reverse=True)[:256]
                                  for arch, values in result.items()}}

    async def catalog(request):
        """对外提供基础镜像版本目录（带鉴权与缓存）。"""
        if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), b"Bearer " + secret):
            raise web.HTTPUnauthorized()
        if request.query:
            raise web.HTTPBadRequest()
        async with catalog_lock:
            if catalog_cache["expires"] <= time.monotonic():
                catalog_cache["value"] = await asyncio.to_thread(read_catalog)
                catalog_cache["expires"] = time.monotonic() + 60
        return web.json_response(catalog_cache["value"])

    async def health(_request):
        """健康检查端点，返回 ok。"""
        return web.Response(text="ok")

    app = web.Application(client_max_size=512000)
    app.cleanup_ctx.append(lifecycle)
    app.router.add_put("/v1/jobs/{job}", handle)
    app.router.add_get("/v1/jobs/{job}", handle)
    app.router.add_get("/v1/jobs/{job}/logs", logs)
    app.router.add_get("/v1/jobs/{job}/verify", verify)
    app.router.add_get("/v1/catalog", catalog)
    app.router.add_get("/healthz", health)
    return app


if __name__ == "__main__":
    config = json.loads(Path(os.environ["WORKSPACE_BUILDER_CONFIG"]).read_bytes())
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(config["cert_file"], config["key_file"])
    web.run_app(application(config, Path(config["token_file"]).read_bytes().strip()),
                host=config["listen"], port=int(config.get("port", 443)), ssl_context=context, access_log=None)
