from src.plugin_sdk.data import DataQuery, DataSort

from ..exceptions import Conflict


def delete_unversioned(repository, filters, fields):
    remaining = None
    while True:
        page = repository.list(DataQuery(
            filters=filters, ordering=(DataSort("id"),), select=fields, page_size=500,
        ))
        if (remaining is not None and remaining != page.total) or len(page.records) != min(500, page.total):
            raise Conflict("删除范围已变化")
        if not page.records:
            return
        repository.delete_many(tuple(row.key for row in page.records))
        remaining = page.total - len(page.records)


def scan_jobs(data, fields, filters=()):
    return scan_rows(data, "TrainingJob", fields, filters)


def scan_rows(data, model, fields, filters=()):
    repository = data.repository(model)
    total = None
    offset = 0
    previous = None
    while True:
        page = repository.list(DataQuery(
            filters=filters, ordering=(DataSort("id"),), select=fields,
            page=offset // 500 + 1, page_size=500,
        ))
        if total is None:
            total = page.total
        if total != page.total or len(page.records) != min(500, total - offset):
            raise Conflict("任务引用检查范围已变化")
        for row in page.records:
            current = row.key.id
            if previous is not None and current <= previous:
                raise Conflict("任务引用检查顺序异常")
            previous = current
            yield row
        offset += len(page.records)
        if offset == total:
            return
