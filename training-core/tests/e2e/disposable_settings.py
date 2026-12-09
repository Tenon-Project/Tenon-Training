"""独立训练验收栈的数据库、存储和认证配置。"""
import os
import ipaddress
from pathlib import Path
from urllib.parse import urlsplit

from acceptance_network import load_network

if os.environ.get('TRAINING_E2E_DISPOSABLE') != '1':
    raise RuntimeError('只允许显式的一次性训练验收环境')
for name in ('DATABASE_URL', 'REDIS_URL', 'DJANGO_SECRET_KEY', 'JWT_SECRET_KEY',
             'S3_ACCESS_KEY', 'S3_SECRET_KEY', 'S3_ENDPOINT', 'S3_PUBLIC_ENDPOINT'):
    if not os.environ.get(name):
        raise RuntimeError(f'缺少独立验收配置 {name}')
if os.environ.get('TENON_FORCE_SQLITE', '').lower() == 'true':
    raise RuntimeError('独立验收禁止继承 SQLite 强制开关')
_database_url = urlsplit(os.environ['DATABASE_URL'])
_network_file = os.environ.get('TRAINING_E2E_NETWORK_CONFIG')
if not _network_file:
    raise RuntimeError('缺少独立验收网络配置 TRAINING_E2E_NETWORK_CONFIG')
_network = load_network(Path(_network_file))
_local_host = _network.container_host if os.environ.get('TRAINING_E2E_CONTAINER') == '1' else _network.bind_host
if (_database_url.scheme != 'postgresql' or _database_url.hostname != _local_host
        or _database_url.port != _network.database_port or _database_url.path != '/training_acceptance'):
    raise RuntimeError('数据库必须指向独立验收 PostgreSQL')

# 继承主 settings 后校验 Django 实际生效的 DATABASES / TDENGINE / S3 /
# ALLOWED_HOSTS 是否已被独立栈接管。放在 force-SQLite 检查之后，保证该开关
# 仍在加载宿主配置之前就被拒绝。
from Tenon.settings import *  # noqa: F401,F403,E402

_database = DATABASES['default']  # noqa: F405
if (_database['ENGINE'] not in {'django.db.backends.postgresql', 'django.db.backends.postgresql_psycopg2'} or _database['NAME'] != 'training_acceptance'
        or _database['HOST'] != _local_host or int(_database['PORT']) != _network.database_port):
    raise RuntimeError('Django 实际数据库不属于独立验收栈')

_public_hostname = urlsplit('https://' + os.environ['S3_PUBLIC_ENDPOINT']).hostname
if _public_hostname == 'host.docker.internal':
    # Docker Desktop 容器无法访问宿主机 LAN 地址，验收栈允许经该固定别名
    # 访问宿主机私有入口；其他主机名仍必须解析为明确的私网 IP。
    _public_address = None
else:
    _public_address = ipaddress.ip_address(_public_hostname)
    if not _public_address.is_private or _public_address.is_unspecified or _public_address.is_multicast:
        raise RuntimeError('独立验收入口必须为明确的私网地址')
ALLOWED_HOSTS = [_network.bind_host, 'localhost', _network.container_host, _public_hostname]
S3 = {
    'ENDPOINT': os.environ['S3_ENDPOINT'],
    'PUBLIC_ENDPOINT': os.environ['S3_PUBLIC_ENDPOINT'],
    'ACCESS_KEY': os.environ['S3_ACCESS_KEY'],
    'SECRET_KEY': os.environ['S3_SECRET_KEY'],
    'BUCKET': 'training-acceptance',
    'SECURE': False,
    'PUBLIC_SECURE': True,
}
TDENGINE = {'URL': f'http://{_local_host}:{_network.telemetry_port}', 'USER': 'root',
    'PASSWORD': os.environ['TRAINING_E2E_TDENGINE_PASSWORD'], 'DATABASE': 'training_acceptance', 'KEEP_DAYS': 180}
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
MEDIA_ROOT = str(Path(os.environ['TRAINING_E2E_STATE_DIRECTORY']) / 'media')
