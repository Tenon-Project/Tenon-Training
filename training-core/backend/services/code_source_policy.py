from __future__ import annotations

from urllib.parse import urlsplit


def source_archive_egress(repository_url: str, *, managed: bool) -> str:
    if type(repository_url) is not str or type(managed) is not bool:
        raise ValueError('source repository policy input is invalid')
    parsed = urlsplit(repository_url)
    if managed and parsed.scheme == 'ssh' and parsed.hostname in {'localhost', '127.0.0.1'} and parsed.port == 443:
        return 'managed_local_code_sources'
    return 'code_sources'
