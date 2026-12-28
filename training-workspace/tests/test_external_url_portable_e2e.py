"""allow_portable_e2e_http 开关接线的单元测试。

锁定 ``is_https_or_loopback_http`` 的三态行为：
- HTTPS 源接受任意主机与任意端口（端口可达性由反向代理与运行时 egress
  allowlist 决定，URL 校验不维护端口白名单）；
- 开关关闭（默认 / 缺失 / 异常）：loopback http 高端口一律拒绝；
- 开关开启：仅放行精确临时域名形态（``localhost`` 或
  ``workspace-<12 位十六进制>.localhost``）的 loopback http（任意端口），
  look-alike 后缀、凭据、query/fragment 一律 fail-closed 拒绝。

断言用真实 ``urlsplit`` 解析，不 mock URL 解析；插件 stub 仅实现
``get_setting``，验证 fail-closed 读取（返回 None/异常均视为关闭）。
"""

from __future__ import annotations

from urllib.parse import urlsplit

import pytest

from backend.services import external_url
from backend.services.editor_repository import EditorRepository
from backend.services.provisioning import _valid_clone_urls


def _parse(url: str):
    """用真实 urlsplit 解析 URL，不 mock 解析行为。"""
    return urlsplit(url)


class _SettingPlugin:
    """只实现 get_setting 的最小插件桩（开关读取是唯一依赖）。"""

    def __init__(self, value: object, raise_error: bool = False) -> None:
        self._value = value
        self._raise = raise_error

    def get_setting(self, key: str, default=None):
        if self._raise:
            raise RuntimeError("settings unavailable")
        assert key == external_url.PORTABLE_E2E_GIT_HTTP_SETTING_KEY
        return self._value if self._value is not None else default


class TestSwitchDisabledMatchesStrictBaseline:
    """开关关闭时必须与严格规则完全等价（生产默认路径零行为变化）。"""

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("http://localhost", True),
            ("http://127.0.0.1", True),
            ("https://panel.example.com", True),
            ("https://panel.example.com:443/w", True),
            ("http://localhost:55312/w", False),
            ("http://127.0.0.1:55312/w", False),
            ("http://workspace-0123456789ab.localhost:55312/w", False),
            ("https://workspaces.example.com:55312", True),
            ("http://workspaces.example.com", False),
            ("http://user:pw@localhost", False),
        ],
    )
    def test_disabled_equals_strict_rules(self, url: str, expected: bool) -> None:
        """开关关闭时与严格规则完全等价，显式传 False 与缺省一致。"""
        assert external_url.is_https_or_loopback_http(_parse(url)) is expected
        # 显式传 False 与不传 keyword 行为一致
        assert external_url.is_https_or_loopback_http(
            _parse(url), allow_portable_e2e_git_http=False
        ) is expected


class TestSwitchEnabledAllowsExactTemporaryHostsOnly:
    """开关开启时仅放行精确临时域名 loopback http 高端口形态。"""

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("http://workspace-0123456789ab.localhost:55312/w", True),
            ("http://localhost:55312/w", True),
            ("http://localhost:80/w", True),
            ("http://127.0.0.1:55312/w", False),
            ("https://workspace-0123456789ab.localhost:55312/w", True),
            ("http://workspace-0123456789ab.localhost.evil.com:55312", False),
            ("http://workspace-0123456789a.localhost:55312", False),
            ("http://workspace-0123456789abc.localhost:55312", False),
            ("http://evilworkspace-0123456789ab.localhost:55312", False),
            ("http://user:pw@workspace-0123456789ab.localhost:55312", False),
            ("http://workspace-0123456789ab.localhost:55312/w?q=1", False),
            ("http://workspace-0123456789ab.localhost:55312/w#f", False),
        ],
    )
    def test_enabled_accepts_only_exact_temporary_forms(
        self, url: str, expected: bool
    ) -> None:
        assert external_url.is_https_or_loopback_http(
            _parse(url), allow_portable_e2e_git_http=True
        ) is expected

    def test_https_accepts_any_port_when_enabled(self) -> None:
        """HTTPS 公开源在开关开启时同样按任意端口放行。"""
        assert external_url.is_https_or_loopback_http(
            _parse("https://gitea.example.com:8443"),
            allow_portable_e2e_git_http=True,
        ) is True
        assert external_url.is_https_or_loopback_http(
            _parse("https://panel.example.com:443"),
            allow_portable_e2e_git_http=True,
        ) is True


class TestSettingResolverFailClosed:
    """is_portable_e2e_git_http_enabled 读取失败/类型不符一律视为关闭。"""

    @pytest.mark.parametrize("value", [None, 0, 1, "true", "True", [True], {True: 1}])
    def test_non_boolean_values_are_closed(self, value: object) -> None:
        """非布尔设置值一律视为开关关闭。"""
        plugin = _SettingPlugin(value)
        assert external_url.is_portable_e2e_git_http_enabled(plugin) is False

    def test_explicit_true_only(self) -> None:
        """仅显式布尔 True 才开启开关，False 保持关闭。"""
        plugin = _SettingPlugin(True)
        assert external_url.is_portable_e2e_git_http_enabled(plugin) is True
        assert external_url.is_portable_e2e_git_http_enabled(_SettingPlugin(False)) is False

    def test_setting_read_error_fail_closed(self) -> None:
        """设置读取抛错时 fail-closed，视为开关关闭。"""
        plugin = _SettingPlugin(True, raise_error=True)
        assert external_url.is_portable_e2e_git_http_enabled(plugin) is False


def _editor_value(**changes: object) -> dict[str, object]:
    """构造编辑器仓库默认值并应用测试覆盖项。"""
    value: dict[str, object] = {
        "project_id": "123e4567-e89b-12d3-a456-426614174001",
        "repository_id": "aa10e567-e89b-12d3-a456-426614174002",
        "user_id": 7,
        "membership_version": 3,
        "name": "workspace-repo",
        "url": "ssh://git@workspace-0123456789ab.localhost:2222/training/workspace-repo.git",
        "web_url": "http://workspace-0123456789ab.localhost:55312/training/workspace-repo",
        "default_branch": "main",
    }
    value.update(changes)
    return value


class TestEditorRepositoryWiring:
    """编辑器仓库 web_url 校验透传开关（临时域名高端口 ON 才放行）。"""

    def test_off_rejects_temporary_high_port_web_url(self) -> None:
        """开关关闭时拒绝临时域名高端口 web_url。"""
        with pytest.raises(Exception) as exc_info:
            EditorRepository.parse(
                _editor_value(), project_id="123e4567-e89b-12d3-a456-426614174001", user_id=7
            )
        assert "URLs are invalid" in str(exc_info.value)

    def test_on_accepts_temporary_high_port_web_url(self) -> None:
        """开关开启时放行临时域名高端口 web_url。"""
        parsed = EditorRepository.parse(
            _editor_value(),
            project_id="123e4567-e89b-12d3-a456-426614174001",
            user_id=7,
            allow_portable_e2e_git_http=True,
        )
        assert parsed.web_url == "http://workspace-0123456789ab.localhost:55312/training/workspace-repo"

    def test_on_still_rejects_lookupalike_web_url(self) -> None:
        """开关开启时仍拒绝 look-alike 后缀的 web_url。"""
        with pytest.raises(Exception):
            EditorRepository.parse(
                _editor_value(
                    web_url="http://workspace-0123456789ab.localhost.evil.com:55312/x",
                ),
                project_id="123e4567-e89b-12d3-a456-426614174001",
                user_id=7,
                allow_portable_e2e_git_http=True,
            )


class TestProvisioningCloneUrlWiring:
    """SCM clone URL 校验透传开关（https 侧临时域名高端口 ON 才放行）。"""

    def test_off_rejects_high_port_self_managed_clone_urls(self) -> None:
        """开关关闭时拒绝自管理 clone URL 的高端口形态。"""
        assert _valid_clone_urls(
            "http://workspace-0123456789ab.localhost:55312/training/workspace-repo.git",
            "ssh://git@workspace-0123456789ab.localhost:2222/training/workspace-repo.git",
        ) is False

    def test_on_accepts_high_port_temporary_clone_urls(self) -> None:
        """开关开启时放行临时域名高端口 clone URL。"""
        assert _valid_clone_urls(
            "http://workspace-0123456789ab.localhost:55312/training/workspace-repo.git",
            "ssh://git@workspace-0123456789ab.localhost:2222/training/workspace-repo.git",
            allow_portable_e2e_git_http=True,
        ) is True

    def test_on_still_rejects_lookalike_clone_https_url(self) -> None:
        """开关开启时仍拒绝 look-alike 后缀的 clone https URL。"""
        assert _valid_clone_urls(
            "http://workspace-0123456789ab.localhost.evil.com:55312/x.git",
            "ssh://git@workspace-0123456789ab.localhost:2222/x.git",
            allow_portable_e2e_git_http=True,
        ) is False
