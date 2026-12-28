"""Training 插件域验收套件契约测试。

验收套件是数据（由宿主 ``src.acceptance`` 双根约定发现，经
``acceptance run --suite training-core`` 引用），本测试锁定套件 YAML /
浏览器配置 / spec 三者的一致性：YAML 合法、每个浏览器点的 config/spec
文件就位、``test_title`` 在对应 spec 中真实出现——防止套件声明与 spec
实现漂移成「声明了但收集不到」的空点（运行前宿主的 ``--list`` 对账
还会再做一次精确校验，这里是离线兜底）。
"""
from src.tests.plugin_modules import REPOSITORY_ROOT
from pathlib import Path

from src.acceptance.suites import load_suite

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = REPOSITORY_ROOT
SUITE_FILE = TESTS_DIR / 'acceptance-suites.yml'


def _suite():
    """加载 training-core 验收套件 YAML。"""
    return load_suite(SUITE_FILE)


def test_suite_loads_with_expected_points() -> None:
    """验证套件按预期顺序加载全部浏览器验收点，且参数声明正确。"""
    suite = _suite()
    assert suite.id == 'training-core'
    assert [point.id for point in suite.points] == [
        'training_projects_list', 'training_projects_create',
        'training_projects_search',
        'training_datasets_tab', 'training_datasets_upload',
        'training_dataset_version', 'training_dataset_version_flow',
        'training_submit', 'training_submit_prefill',
        'training_idor_missing', 'training_idor_cross_project',
        'training_idor_api_sampling',
    ]
    assert all(point.kind == 'browser' for point in suite.points)
    # 干净栈必须自带插件启用参数（页面仅插件启用后渲染）
    assert suite.params.get('plugins_to_enable') == 'training-core'
    # 版本 UUID 是运行期产出参数（套件声明），不经硬编码
    assert 'dataset_version_id' in suite.param_declarations
    assert suite.param_declarations['dataset_version_id']['kind'] == 'str'


def test_dataset_version_parameter_flow_edges() -> None:
    """数据集生命周期两点的依赖契约：显式前置（上传→回读）+ 参数流
    自动边（回读 produces → 参数流回读 requires）。产出方必须声明在
    消费方之前（声明序=执行序，宿主校验期即拒绝反向）。"""
    suite = _suite()
    by_id = {point.id: point for point in suite.points}
    assert by_id['training_dataset_version'].depends == ('training_datasets_upload',)
    assert by_id['training_dataset_version'].produces == ('dataset_version_id',)
    assert by_id['training_dataset_version_flow'].requires == ('dataset_version_id',)
    ids = [point.id for point in suite.points]
    assert ids.index('training_dataset_version') < \
        ids.index('training_dataset_version_flow')


def test_submit_point_gated_on_experiment_param() -> None:
    suite = _suite()
    submit = next(p for p in suite.points if p.id == 'training_submit')
    # 无既有实验的环境整点 SKIP（环境适配裁剪），不视为失败
    assert submit.requires == ('training_experiment_id',)
    # 深链预勾选点双重门控：既有实验 + 参数流产出的版本 UUID
    prefill = next(p for p in suite.points if p.id == 'training_submit_prefill')
    assert prefill.requires == ('training_experiment_id', 'dataset_version_id')
    # 参数流自动边方向：版本回读点（produces）声明在预勾选点（requires）之前
    ids = [point.id for point in suite.points]
    assert ids.index('training_dataset_version') < ids.index('training_submit_prefill')


def test_browser_configs_specs_and_titles_exist() -> None:
    """config/spec 文件就位且 test_title 真实出现在对应 spec 中
    （离线对账：标题改名/删除在 CI 即暴露，不等运行期 --list）。"""
    suite = _suite()
    for point in suite.points:
        if point.kind != 'browser':
            continue
        config = REPO_ROOT / point.config
        assert config.is_file(), f'浏览器配置未就位：{point.config}'
        spec = REPO_ROOT / point.spec
        assert spec.is_file(), f'spec 未就位：{point.spec}'
        assert spec.parent == config.parent, \
            f'spec 与 config 须同目录：{point.spec}'
        text = spec.read_text(encoding='utf-8')
        assert point.test_title in text, \
            f'test_title 未出现在 spec 中（标题漂移）：{point.test_title}'
