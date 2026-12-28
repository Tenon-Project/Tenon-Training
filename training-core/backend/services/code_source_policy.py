"""源码归档的网络出口档位策略：按仓库归属区分平台托管与用户提供。"""
from __future__ import annotations

from urllib.parse import urlsplit


def source_archive_egress(repository_url: str, *, managed: bool) -> str:
    """按仓库归属选择源码归档的网络出口档位。

    托管仓库走 ``managed_local_code_sources``，外部仓库走 ``code_sources``。
    两个档位的可达性都由 manifest 声明与管理员配置的 SCM 入口决定，本函数
    只表达「地址来自平台托管 SCM」还是「地址来自用户提供」这一归属差异，
    不再按主机或端口挑档位。

    Args:
        repository_url: 仓库克隆地址。
        managed: 该仓库是否由平台托管（存在 SCM 侧的受管标识）。

    Returns:
        出口档位名称。
    """
    if type(repository_url) is not str or type(managed) is not bool:
        raise ValueError('source repository policy input is invalid')
    parsed = urlsplit(repository_url)
    if managed and parsed.scheme == 'ssh':
        return 'managed_local_code_sources'
    return 'code_sources'
