"""处理器架构与真实型号是不同的调度约束。"""

_ARCH_ALIASES = {
    "amd64": "x86_64", "x64": "x86_64", "x86-64": "x86_64",
    "arm64": "aarch64", "arm64v8": "aarch64", "loong64": "loongarch64",
}
_KNOWN_ARCHES = frozenset({"x86_64", "i386", "i686", "aarch64", "arm", "armv7l",
                           "loongarch64", "riscv64", "ppc64le", "s390x"})


def normalize_cpu_architecture(value: object) -> str:
    """归一化 CPU 架构别名（如 amd64 → x86_64）。"""
    raw = str(value or "").strip().casefold()
    return _ARCH_ALIASES.get(raw, raw)


def legacy_cpu_architecture(model: object) -> str:
    """兼容旧客户端曾把架构写入 CPU 型号约束的记录。"""
    value = normalize_cpu_architecture(model)
    return value if value in _KNOWN_ARCHES else ""


def cpu_pool_constraints_match(pool_model: object, requested_model: object, requested_architecture: object) -> bool:
    """校验显式用户池型号约束，旧架构数据不能与真实型号混淆。"""
    pool = str(pool_model or "").strip().casefold()
    request = str(requested_model or "").strip().casefold()
    pool_arch = legacy_cpu_architecture(pool)
    request_arch = legacy_cpu_architecture(request)
    explicit_arch = normalize_cpu_architecture(requested_architecture)
    if pool_arch:
        return all(not arch or arch == pool_arch for arch in (request_arch, explicit_arch))
    return not pool or not request or bool(request_arch) or pool == request
