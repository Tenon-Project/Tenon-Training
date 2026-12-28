"""复现信息的公共字段边界。"""
from collections.abc import Mapping


SUBMISSION_INTENT_FIELD = '_submission_intent_sha256'


def public_repro_bundle(value: Mapping[str, object]) -> dict[str, object]:
    """返回剔除提交意图指纹字段后的公开复现包字段。"""
    return {key: item for key, item in value.items() if key != SUBMISSION_INTENT_FIELD}
