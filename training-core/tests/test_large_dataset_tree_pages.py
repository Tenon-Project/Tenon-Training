"""Real PostgreSQL path paging, declared data access, and large overview contracts."""
from dataclasses import replace
from time import perf_counter
from urllib.parse import urlencode
from uuid import uuid4

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, grant_permissions, get_with_token


@pytest.fixture(autouse=True)
def _plugin(monkeypatch):
    return F.bind_declared_worker_plugin(monkeypatch)


def add_files(version, paths):
    File=F.get_model('DatasetFile')
    rows=[]
    for path in paths:
        mime='image/png' if path.lower().endswith('.png') else 'text/plain'
        rows.append(File(id=uuid4(),version_id=version.id,path=path,size_bytes=3,
                         mime_type=mime,blob_hash='f'*64,is_symlink=False))
    File.objects.bulk_create(rows,batch_size=500)


@pytest.mark.django_db(transaction=True)
def test_same_directory_9999_10000_10001_stable_pages_and_exact_lookup():
    from backend.services import dataset as ds
    project=F.make_project(owner_user_id=81)
    actor=F.actor(81)
    version=F.make_dataset_version(project_id=project.id,created_by_id=81)
    # Observe each threshold on the same immutable prefix fixture before the next insertion.
    paths=[f'images/{i:05}.png' for i in range(10001)]
    add_files(version,paths[:9999])
    for count in (9999,10000,10001):
        if count>9999: add_files(version,paths[count-1:count])
        seen=[]
        start=perf_counter()
        for page in range(1,(count+499)//500+1):
            meta={}
            items=ds.list_version_tree(actor,str(version.id),prefix='images/',page=page,page_size=500,metadata=meta)
            assert meta==dict(total=count,page=page,page_size=500)
            seen.extend(item['path'] for item in items)
        assert seen==paths[:count]
        assert len(set(seen))==count
        assert ds.list_version_tree(actor,str(version.id),prefix='images/',page=(count+499)//500+1,page_size=500)==[]
        print(f'same-directory-{count}: full 500-size pagination {perf_counter()-start:.3f}s')
    exact=ds.list_version_tree(actor,str(version.id),recursive=True,file_path=paths[-1],page_size=1)
    assert [item['path'] for item in exact]==[paths[-1]]
    assert ds.list_version_tree(actor,str(version.id),recursive=True,file_path='Images/10000.png',page_size=1)==[]
    assert ds.list_version_tree(actor,str(version.id),recursive=True,file_path='images/',page_size=1)==[]


@pytest.mark.django_db(transaction=True)
def test_distributed_12005_overview_search_http_scope_and_query_plan():
    from backend.services import dataset as ds
    owner,token=bootstrap_plain_user('tree-large-owner')
    outsider,outsider_token=bootstrap_plain_user('tree-large-outsider')
    grant_permissions(owner,('plugin.training-core.dataset.read',))
    grant_permissions(outsider,('plugin.training-core.dataset.read',))
    project=F.make_project(owner_user_id=owner.id)
    other=F.make_project(owner_user_id=owner.id)
    version=F.make_dataset_version(project_id=project.id,created_by_id=owner.id)
    paths=[f'images/group-{i//400:02}/{i:05}.png' for i in range(6000)]
    paths += [f'labels/group-{i//400:02}/{i:05}.txt' for i in range(6000)]
    paths += ['README.md','a.txt','labels/root.txt','Images/case.png','folder.with.dot/noext']
    add_files(version,paths)
    File=F.get_model('DatasetFile')
    # MIME fallback and symlink exclusion are independent of extension.
    File.objects.filter(version_id=version.id,path='folder.with.dot/noext').update(mime_type='application/json')
    File.objects.filter(version_id=version.id,path='Images/case.png').update(is_symlink=True)
    actor=F.actor(owner.id)
    meta={}
    with CaptureQueriesContext(connection) as captured:
        root=ds.list_version_tree(actor,str(version.id),summary=True,overview=True,metadata=meta,page_size=200)
    assert meta['files']==12005 and meta['bytes']==36015
    assert meta['total']==6
    assert {x['path'] for x in root}=={'Images','images','labels','folder.with.dot','README.md','a.txt'}
    assert all(row['path'].startswith('images/') and row['mime_type']=='image/png' for row in meta['images'])
    assert len(meta['images'])==5
    counts={(row['extension'],row['mime_type']):row['count'] for row in meta['formats']}
    assert counts[('png','image/png')]==6001
    assert counts[('txt','text/plain')]==6002
    assert counts[('','application/json')]==1
    assert sum(counts.values())==12005 and not meta['formats_truncated']
    assert not ds.list_version_tree(actor,str(version.id),prefix='image/')
    assert [x['path'] for x in ds.list_version_tree(actor,str(version.id),recursive=True,search='CASE.PNG')]==['Images/case.png']
    assert [x['path'] for x in ds.list_version_tree(actor,str(version.id),prefix='labels/',search='GROUP-14')]==['labels/group-14']
    # Directory switching has no version-wide sum or extension aggregate.
    child_meta={}
    start=perf_counter()
    with CaptureQueriesContext(connection) as child:
        folder=ds.list_version_tree(actor,str(version.id),prefix='images/group-14/',page=2,page_size=200,metadata=child_meta)
    assert [x['path'] for x in folder]==paths[5800:6000]
    assert child_meta==dict(total=400,page=2,page_size=200)
    table=File._meta.db_table
    queries=[q['sql'] for q in child if table in q['sql']]
    assert len(queries)<=3 and not any('SUM(' in sql.upper() or 'REVERSE(' in sql.upper() for sql in queries)
    print(f'distributed-12005 child-page {perf_counter()-start:.3f}s; file queries={len(queries)}; overview total queries={len(captured)}')
    if connection.vendor=='postgresql':
        with connection.cursor() as cursor:
            cursor.execute(f'ANALYZE "{table}"')
            cursor.execute("SELECT indexname,indexdef FROM pg_indexes WHERE tablename=%s",(table,))
            indexes=cursor.fetchall()
            assert any('"version_id", "path"' in x[1] or '(version_id, path)' in x[1] for x in indexes)
            print('INDEXES',indexes)
            for sql in queries:
                cursor.execute('EXPLAIN (ANALYZE, BUFFERS) '+sql)
                print('PLAN', '\n'.join(row[0] for row in cursor.fetchall()))
            sql=File.objects.filter(version_id=version.id,path=paths[-1]).query
            statement,params=sql.sql_with_params()
            cursor.execute('EXPLAIN (ANALYZE, BUFFERS) '+statement,params)
            print('EXACT PLAN','\n'.join(row[0] for row in cursor.fetchall()))
    base=f'/api/plugins/training-core/projects/{project.id}/datasets/{version.dataset_id}/versions/{version.id}/tree'
    client=Client()
    q=urlencode({'path':paths[5999],'recursive':'true','page_size':1})
    response=get_with_token(client,f'{base}?{q}',token=token)
    assert response.status_code==200,response.content
    assert [x['path'] for x in response.json()['data']['list']]==[paths[5999]]
    for absent in ('images/group-14/','not-there.txt',paths[5999].upper()):
        r=get_with_token(client,f'{base}?'+urlencode({'path':absent,'recursive':'true','page_size':1}),token=token)
        assert r.status_code==200 and r.json()['data']['list']==[]
    bad=get_with_token(client,f'{base}?'+urlencode({'path':paths[5999],'recursive':'false'}),token=token)
    assert bad.status_code==400,bad.content
    assert get_with_token(client,f'{base}?{q}',token=outsider_token).status_code==403
    wrong=base.replace(str(project.id),str(other.id),1)
    assert get_with_token(client,f'{wrong}?{q}',token=token).status_code==400


@pytest.mark.django_db(transaction=True)
def test_generic_path_page_rejects_hidden_fields_unsupported_options_and_scope():
    from src.apps.core.plugin_services.contracts import PluginInvocationIdentity
    from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract
    from src.apps.plugin.core.plugin_data import PluginDataGateway
    from src.apps.plugin.core.data_contracts import ModelScopeGrant
    from src.plugin_sdk.data import DataQuery, DataFilter, DataSort, RelationPath
    from src.plugin_sdk.errors import PluginPermissionError, PluginValidationError, PluginQuotaError
    from training_core_manifest_utils import effective_manifest
    manifest=effective_manifest()
    contract=normalize_api_v2_data_contract({"api_version":2,"database_models":manifest["database_models"]})
    grant=next(g for g in contract.plugin_models if g.name=='DatasetFile')
    project=F.make_project(owner_user_id=82)
    a=F.make_dataset_version(project_id=project.id,created_by_id=82,version='a')
    b=F.make_dataset_version(project_id=project.id,created_by_id=82,version='b')
    add_files(a,['a.png']);add_files(b,['private/b.png'])
    identity=PluginInvocationIdentity('training-core',82,(str(a.id),),str(uuid4()),'worker')
    confined=replace(grant,scope=ModelScopeGrant('project',project_field='version_id'))
    def call(query=None,field='path',size='size_bytes',prefix='',search='',extensions=False,mime='',g=confined):
        gateway=PluginDataGateway(plugin_id='training-core',identity=identity,grants=(g,))
        return gateway.call('DatasetFile','path_page',(query or DataQuery(),field,size,prefix,True,True,search,extensions,mime))
    dirs,records,total,stats=call()
    assert dirs==[] and total==1 and stats=={'files':1,'bytes':3}
    assert records[0].fields['path']=='a.png'
    assert call(DataQuery(filters=(DataFilter('version_id','eq',str(b.id)),)))[2]==0
    for g in (replace(confined,operations=frozenset()),replace(confined,readable_fields=confined.readable_fields-{'size_bytes'})):
        with pytest.raises(PluginPermissionError): call(g=g)
    with pytest.raises(PluginPermissionError):call(DataQuery(select=('not_declared',),filters=(DataFilter('version_id','eq',str(b.id)),)))
    with pytest.raises(PluginPermissionError):call(DataQuery(filters=(DataFilter('not_declared','eq','x'),)))
    with pytest.raises(PluginPermissionError):call(extensions=True,mime='not_declared')
    with pytest.raises(PluginValidationError):call(size='mime_type')
    with pytest.raises(PluginValidationError):call(DataQuery(ordering=(DataSort('path'),)))
    with pytest.raises(PluginValidationError):call(DataQuery(include=(RelationPath('version'),)))
    with pytest.raises(PluginQuotaError):call(DataQuery(page_size=11),g=replace(confined,max_page_size=10))
    no_contains=replace(confined,filters=tuple((name,ops-{'contains'}) if name=='path' else (name,ops) for name,ops in confined.filters))
    with pytest.raises(PluginPermissionError):call(search='png',g=no_contains)


@pytest.mark.django_db(transaction=True)
def test_composite_prefix_index_dynamic_schema_and_multi_version_plan():
    if connection.vendor != 'postgresql':
        pytest.skip('PostgreSQL operator classes')
    from src.apps.plugin.core.database import ensure_model_table
    from backend.services import dataset as ds
    File=F.get_model('DatasetFile')
    index=next(i for i in File._meta.indexes if tuple(i.opclasses)==('uuid_ops','varchar_pattern_ops'))
    table=File._meta.db_table
    project=F.make_project(owner_user_id=83)
    versions=[F.make_dataset_version(project_id=project.id,created_by_id=83,version=f'plan-{i}') for i in range(5)]
    paths=[f'images/group-{i//400:02}/{i:05}.png' for i in range(12005)]
    for version in versions:
        add_files(version,paths)
    assert File.objects.filter(version_id__in=[v.id for v in versions]).count()==60025
    with connection.schema_editor() as editor:
        editor.remove_index(File,index)
    with connection.cursor() as cursor:
        cursor.execute(f'ANALYZE "{table}"')
    with CaptureQueriesContext(connection) as captured:
        first=ds.list_version_tree(F.actor(83),str(versions[0].id),prefix='images/group-14/',page_size=200)
    queries=[q['sql'] for q in captured if table in q['sql']]
    def plans(label):
        output=[]
        with connection.cursor() as cursor:
            for sql in queries:
                cursor.execute('EXPLAIN (ANALYZE, BUFFERS) '+sql)
                result='\n'.join(r[0] for r in cursor.fetchall())
                output.append(result)
                print(label,result)
        return output
    before=plans('WITHOUT COMPOSITE PATTERN')
    start=perf_counter()
    ensure_model_table(File,timeout_seconds=30)
    elapsed=perf_counter()-start
    ensure_model_table(File,timeout_seconds=30)
    with connection.cursor() as cursor:
        cursor.execute('SELECT indexdef FROM pg_indexes WHERE tablename=%s AND indexname=%s',(table,index.name))
        definition=cursor.fetchone()[0]
        cursor.execute('SELECT pg_relation_size(%s::regclass)',(index.name,))
        size=cursor.fetchone()[0]
        cursor.execute(f'ANALYZE "{table}"')
    assert 'version_id' in definition and 'path varchar_pattern_ops' in definition
    after=plans('WITH COMPOSITE PATTERN')
    assert any(index.name in p and '~>=~' in p and '~<~' in p and 'version_id' in p for p in after)
    assert ds.list_version_tree(F.actor(83),str(versions[0].id),prefix='images/group-14/',page_size=200)==first
    assert File.objects.filter(version_id__in=[v.id for v in versions]).count()==60025
    print(f'60,025-row index build {elapsed:.3f}s; {size} bytes; {definition}')
    with CaptureQueriesContext(connection) as root:
        ds.list_version_tree(F.actor(83),str(versions[0].id),page_size=200)
    with connection.cursor() as cursor:
        for query in root:
            if table in query['sql']:
                cursor.execute('EXPLAIN (ANALYZE, BUFFERS) '+query['sql'])
                print('ROOT AGGREGATE PLAN','\n'.join(r[0] for r in cursor.fetchall()))


def test_index_opclasses_are_typed_and_allowlisted():
    from src.apps.plugin.core.database import _build_indexes
    from src.apps.plugin.core.database import PluginDatabaseError
    model={'table':'items','fields':{'id':{'type':'uuid'},'path':{'type':'str'}}}
    def create(opclasses):
        return _build_indexes('sample',dict(model,indexes=[{'fields':['id','path'],'name':'sample_idx','opclasses':opclasses}]))
    assert create(['uuid_ops','varchar_pattern_ops'])[0].opclasses==('uuid_ops','varchar_pattern_ops')
    assert create([])[0].opclasses==()
    for invalid in (['uuid_ops'],['varchar_pattern_ops','uuid_ops'],['uuid_ops','varchar_pattern_ops;drop'],None):
        with pytest.raises(PluginDatabaseError): create(invalid)
