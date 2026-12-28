"""training-cvat 导入续作跨插件委托服务。

在执行 training-core 插件 API 调用前，校验导入任务身份、参数与
当前状态一致，签发限时的用户与项目委托租约，再以委托方式完成调用。
"""

from src.plugin_sdk.time import system_now
from src.plugin_sdk.service import PluginService

from ..dtos import ActorContext, actor_plugin_payload
from ..exceptions import CvatForbidden
from ..repositories import CvatDataRepository, CvatImportRunRecord

_APIS = frozenset({'training.project.get', 'training.dataset.external_tree_import.start',
    'training.dataset.external_tree_import.finalize', 'training.dataset.external_tree_import.abort',
    'training.dataset.external_tree_import.inspect',
    'training.dataset.consumption.register'})


def call_import_core(plugin: PluginService, row: CvatImportRunRecord, api: str, *args: object, notification_read: bool = False) -> object:
    """按持久导入记录执行限时的用户与项目委托调用。

    校验当前导入记录与传入记录一致、api 在白名单内、终态任务仅允许
    abort 或只读通知；再核对参数与记录字段逐项匹配，签发 5 分钟
    委托租约并复验记录版本未变，最后以委托方式调用 training-core。

    Args:
        plugin: 插件服务对象。
        row: 当前持有的导入任务记录。
        api: 要调用的 training-core 插件 API 名。
        args: API 调用参数。
        notification_read: 是否为通知链路（仅允许项目成员资格校验）。

    Returns:
        training-core 的 API 调用结果。

    Raises:
        CvatForbidden: 身份不匹配、参数不属于当前任务、任务已变更或
            通知链路发起非只读调用时。
    """
    if notification_read and api != 'training.project.get':
        raise CvatForbidden('通知只允许校验项目成员资格')
    current = CvatDataRepository().get_import_run(row.id)
    if (current is None or current.project_id != row.project_id
            or current.created_by_user_id != row.created_by_user_id or api not in _APIS
            or (current.status in {'completed', 'failed', 'cancelled'}
                and api != 'training.dataset.external_tree_import.abort' and not notification_read)):
        raise CvatForbidden('导入任务身份不匹配')
    if api == 'training.project.get':
        valid = args == (current.project_id,)
    elif len(args) != 1 or type(args[0]) is not dict:
        valid = False
    elif api == 'training.dataset.external_tree_import.start':
        valid = (args[0].get('project_id') == current.project_id
            and args[0].get('actor_user_id') == current.created_by_user_id
            and args[0].get('caller_plugin_id') == 'training-cvat'
            and args[0].get('dataset_name') == current.dataset_name
            and args[0].get('version') == current.requested_version
            and args[0].get('source_uri') == f'cvat://connection/{current.connection_id}/{current.source_kind}/{current.source_id}'
            and args[0].get('target_dataset_id') == current.target_dataset_id
            and args[0].get('target_branch_id') == current.target_branch_id
            and args[0].get('source_version_id') == current.source_version_id
            and args[0].get('bootstrap_main', False) is current.bootstrap_main)
    elif api == 'training.dataset.consumption.register':
        valid = args[0].get('dataset_version_id') == current.dataset_version_id
    elif api == 'training.dataset.external_tree_import.inspect':
        valid = bool(current.external_lease_id) and args[0] == {'lease_id': current.external_lease_id}
    else:
        valid = bool(current.external_lease_id) and args[0].get('lease_id') == current.external_lease_id
    if not valid:
        raise CvatForbidden('请求不属于当前导入任务')
    purpose = f'cvat-import:{current.id}:{api}'
    lease = plugin.host_issue_invocation_delegation(caller_plugin_id='training-cvat',
        target_plugin_id='training-core', api_name=api, final_user_id=current.created_by_user_id,
        project_ids=(current.project_id,), purpose=purpose, expires_at=int(system_now().timestamp()) + 300)
    checked = CvatDataRepository().get_import_run(current.id)
    if checked is None or checked.version != current.version:
        raise CvatForbidden('导入任务已变更，请重试')
    return plugin.call_plugin_api_delegated('training-core', api, lease.reference, purpose,
        actor_plugin_payload(ActorContext(user_id=current.created_by_user_id)), *args)
