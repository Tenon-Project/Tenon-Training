"""Private, owner-bound immutable log/archive object keys.

The guarded namespace is NOT in the ordinary plugin object bucket. Only the
host guarded API may read, create, or tombstone these keys.
"""
from __future__ import annotations
import re
from uuid import UUID

GUARDED_ROOT = 'guarded/jobs/'
HASH = re.compile(r'[0-9a-f]{64}')
HANDLE = re.compile(r'[A-Za-z0-9_-]{1,128}')
LOG_LIMIT = 8192
ARCHIVE_PART_LIMIT = 512 * 1024
ARCHIVE_TOTAL_LIMIT = 128 * 1024 * 1024


def uuid_text(value):
    if type(value) is not str or str(UUID(value)) != value:
        raise ValueError('invalid guarded object UUID')
    return value


def digest_text(value):
    if type(value) is not str or HASH.fullmatch(value) is None:
        raise ValueError('invalid guarded object digest')
    return value


def bounded_int(value, *, lower=0, upper=2**63-1):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError('invalid guarded object position/size')
    return value


def reliable_log_prefix(job, handle, stream):
    uuid_text(job)
    if type(handle) is not str or HANDLE.fullmatch(handle) is None or stream not in ('stdout','stderr'):
        raise ValueError('invalid guarded log scope')
    return f'{GUARDED_ROOT}{job}/executions/{handle}/reliable-logs/{stream}/'


def reliable_log_key(job, handle, stream, digest, offset):
    return f'{reliable_log_prefix(job,handle,stream)}{digest_text(digest)}/{bounded_int(offset):020d}.bin'


_LOG_RE = re.compile(r'guarded/jobs/([^/]+)/executions/([^/]+)/reliable-logs/(stdout|stderr)/([0-9a-f]{64})/([0-9]{20})\.bin')


def parse_reliable_log_key(key):
    match = _LOG_RE.fullmatch(key) if type(key) is str else None
    if match is None:
        raise ValueError('invalid guarded log object key')
    job,handle,stream,digest,offset = match.groups()
    offset = int(offset)
    if key != reliable_log_key(job,handle,stream,digest,offset):
        raise ValueError('noncanonical guarded log object key')
    return job,handle,stream,digest,offset


def is_guarded_key(key):
    return type(key) is str and key.startswith(GUARDED_ROOT)


def archive_prefix(job, experiment, bundle_digest, claim_version):
    return (f'{GUARDED_ROOT}{uuid_text(job)}/archives/{uuid_text(experiment)}/'
            f'{digest_text(bundle_digest)}/claim-{bounded_int(claim_version)}/')


def archive_part_key(job, experiment, bundle_digest, claim_version, index, digest):
    return (archive_prefix(job,experiment,bundle_digest,claim_version)+
            f'parts/{bounded_int(index,upper=999999):06d}-{digest_text(digest)}.bin')


def archive_manifest_key(job, experiment, bundle_digest, claim_version, digest, size):
    return (archive_prefix(job,experiment,bundle_digest,claim_version)+
            f'manifest-{digest_text(digest)}-{bounded_int(size,lower=1,upper=ARCHIVE_PART_LIMIT)}.json')


_ARCHIVE_BASE = re.compile(r'guarded/jobs/([^/]+)/archives/([^/]+)/([0-9a-f]{64})/claim-([0-9]+)/(.*)')


def parse_archive_key(key):
    match = _ARCHIVE_BASE.fullmatch(key) if type(key) is str else None
    if match is None:
        raise ValueError('invalid guarded archive key')
    job,experiment,bundle,version,suffix = match.groups()
    version = int(version)
    if m := re.fullmatch(r'parts/([0-9]{6})-([0-9a-f]{64})\.bin',suffix):
        index,digest = int(m.group(1)),m.group(2)
        if key != archive_part_key(job,experiment,bundle,version,index,digest):
            raise ValueError('noncanonical guarded archive part key')
        return job,experiment,bundle,version,'part',index,digest,None
    if m := re.fullmatch(r'manifest-([0-9a-f]{64})-([0-9]+)\.json',suffix):
        digest,size = m.group(1),int(m.group(2))
        if key != archive_manifest_key(job,experiment,bundle,version,digest,size):
            raise ValueError('noncanonical guarded archive manifest key')
        return job,experiment,bundle,version,'manifest',None,digest,size
    raise ValueError('invalid guarded archive object suffix')

PLATFORM_LOG_LIMIT = 64 * 1024
PLATFORM_LOG_INTENT_EVENT = 'training.job.guarded_platform_log.write_intent'
PLATFORM_LOG_PUSH_EVENT = 'training.job.guarded_platform_log.committed'
DOCKER_PREPARATION_STAGES = {
    ('stdout', 1_000_000): ('docker_code_requested', 'docker_container_requested'),
    ('stdout', 16_000_000): ('docker_code_ready', 'docker_container_ready'),
    ('stderr', 18_000_000): ('docker_prepare_unconfirmed',),
}
_PLATFORM_SOURCE = re.compile(r'prep|collection-[0-9a-f]{64}')
_PLATFORM_RE = re.compile(r'guarded/jobs/([^/]+)/executions/([^/]+)/platform-logs/([^/]+)/(stdout|stderr)/([0-9a-f]{64})/([0-9]{20})\.bin')


def platform_log_key(job,handle,source,stream,digest,offset):
    uuid_text(job)
    if (type(handle) is not str or HANDLE.fullmatch(handle) is None or type(source) is not str
            or _PLATFORM_SOURCE.fullmatch(source) is None or stream not in ('stdout','stderr')):
        raise ValueError('invalid guarded platform log scope')
    return (f'{GUARDED_ROOT}{job}/executions/{handle}/platform-logs/{source}/{stream}/'
            f'{digest_text(digest)}/{bounded_int(offset):020d}.bin')


def parse_platform_log_key(key):
    match=_PLATFORM_RE.fullmatch(key) if type(key) is str else None
    if match is None: raise ValueError('invalid guarded platform log key')
    job,handle,source,stream,digest,offset=match.groups();offset=int(offset)
    if key!=platform_log_key(job,handle,source,stream,digest,offset):
        raise ValueError('noncanonical guarded platform log key')
    return job,handle,source,stream,digest,offset


def parse_guarded_log_key(key):
    if type(key) is str and _PLATFORM_RE.fullmatch(key):
        return parse_platform_log_key(key)
    job,handle,stream,digest,offset=parse_reliable_log_key(key)
    return job,handle,'formal',stream,digest,offset


def validate_platform_intent(payload,*,job,project):
    if (type(payload) is not dict or set(payload)!={'job_id','project_id','handle','runner_kind','source','stream','offset',
            'digest','size','key','state','log_sequence','chunk_id'} or payload['job_id']!=job or payload['project_id']!=project
            or payload['runner_kind'] not in ('venv','docker')):
        raise ValueError('invalid platform log write intent scope')
    handle,source,stream,digest,offset=payload['handle'],payload['source'],payload['stream'],payload['digest'],payload['offset']
    size=bounded_int(payload['size'],lower=1,upper=PLATFORM_LOG_LIMIT)
    if payload['key'] != platform_log_key(job,handle,source,stream,digest,offset):
        raise ValueError('platform log intent key mismatch')
    if source=='prep':
        if size>2048 or offset>100_000_000 or (
                payload['runner_kind']=='docker' and (stream,offset) not in DOCKER_PREPARATION_STAGES):
            raise ValueError('invalid preparation log intent')
    if source.startswith('collection-') and offset!=0:
        raise ValueError('invalid collection log offset')
    if payload['state']=='pending':
        if payload['log_sequence'] is not None or payload['chunk_id'] is not None:raise ValueError('invalid pending log intent')
    elif payload['state']=='committed':
        bounded_int(payload['log_sequence'])
        chunk=payload['chunk_id']
        if type(chunk) is not str or re.fullmatch(r'[1-9][0-9]{0,18}',chunk) is None or int(chunk)>2**63-1:
            raise ValueError('invalid committed platform log chunk id')
    else: raise ValueError('invalid platform log intent state')
    return payload
