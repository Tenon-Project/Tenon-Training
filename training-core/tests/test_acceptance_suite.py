"""Training 插件域验收套件契约测试。

验收套件是数据（由宿主 ``src.acceptance`` 经 ``--suite-file`` 载入），本测试
锁定套件 YAML / 浏览器配置 / spec 标签三者的一致性：YAML 合法、阶段 config
文件就位、grep 标签在对应 spec 目录中真实出现——防止套件声明与 spec 实现
漂移成「声明了但收集不到」的空阶段。
"""
from pathlib import Path

from src.acceptance.runner import BrowserPhase
from src.acceptance.suites import load_suite

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parents[4]  # tests → training-core → training → src/plugins → src → 仓库根
SUITE_FILE = TESTS_DIR / 'acceptance-suites.yml'


def _suite():
    return load_suite(SUITE_FILE)


def test_suite_loads_with_expected_phases() -> None:
    suite = _suite()
    assert suite.id == 'training-core'
    phases = [phase for phase in suite.phases if isinstance(phase, BrowserPhase)]
    assert [phase.id for phase in phases] == [
        'training_projects', 'training_datasets', 'training_submit', 'training_idor',
    ]


def test_submit_phase_gated_on_experiment_param() -> None:
    suite = _suite()
    submit = next(p for p in suite.phases if p.id == 'training_submit')
    # 无既有实验的环境整阶段 SKIP（环境适配裁剪），不视为失败
    assert submit.requires == ('training_experiment_id',)


def test_browser_configs_exist_and_grep_tags_covered() -> None:
    suite = _suite()
    for phase in suite.phases:
        if not isinstance(phase, BrowserPhase):
            continue
        config = REPO_ROOT / phase.config
        assert config.is_file(), f'浏览器配置未就位：{phase.config}'
        specs = ''.join(
            item.read_text(encoding='utf-8')
            for item in config.parent.glob('*.spec.ts')
        )
        assert phase.grep in specs, f'grep 标签无对应 spec：{phase.grep}'
