from __future__ import annotations

from backend.dtos import CvatExportFormat


AVAILABLE_FORMATS = (
    CvatExportFormat('Ultralytics YOLO Detection 1.0', True, '2d', True, True),
    CvatExportFormat('Ultralytics YOLO Segmentation 1.0', True, '2d', True, True),
    CvatExportFormat('Ultralytics YOLO Pose 1.0', True, '2d', True, True),
    CvatExportFormat('Ultralytics YOLO OBB 1.0', True, '2d', True, True),
    CvatExportFormat('COCO 1.0', True, '2d', True, True),
    CvatExportFormat('CVAT for images 1.1', True, '2d', True, True),
)


def entries_for(paths):
    from backend.services.templates import ImportedTreeEntry

    return tuple(ImportedTreeEntry(path=path, size_bytes=1) for path in sorted(paths))


def test_yolo_detect_requires_data_yaml_images_and_matching_labels():
    from backend.services.templates import resolve_template, validate_imported_tree

    result = validate_imported_tree(
        resolve_template('ultralytics-yolo-detect', AVAILABLE_FORMATS),
        entries_for({'images/train/a.jpg', 'labels/train/a.txt'}),
    )

    assert result.valid is False
    assert any('data.yaml' in error for error in result.errors)


def test_yolo_detect_valid_tree_produces_training_profile():
    from backend.services.templates import resolve_template, validate_imported_tree

    template = resolve_template('ultralytics-yolo-detect', AVAILABLE_FORMATS)
    result = validate_imported_tree(
        template,
        entries_for({'data.yaml', 'images/train/a.jpg', 'labels/train/a.txt'}),
    )

    assert result.valid is True
    assert result.data_entry_path == 'data.yaml'
    assert template.entrypoint == 'yolo'
    assert template.args == ('detect', 'train')
    assert template.environment_requirement == 'ultralytics'
    assert template.runtime_format_name == 'Ultralytics YOLO Detection 1.0'


def test_yolo_detection_preserves_background_frames_without_counting_train_list_as_labels():
    from backend.services.templates import resolve_template, validate_imported_tree

    result = validate_imported_tree(
        resolve_template('ultralytics-yolo-detect', AVAILABLE_FORMATS),
        entries_for({'data.yaml', 'train.txt', 'images/train/frame_000508.jpg',
                     'labels/train/frame_000508.txt', 'images/train/frame_000509.jpg'}),
    )
    assert result.valid
    assert result.summary == {'image_count': 2, 'label_count': 1, 'background_count': 1}


def test_yolo_rejects_image_without_matching_label():
    from backend.services.templates import resolve_template, validate_imported_tree

    result = validate_imported_tree(
        resolve_template('ultralytics-yolo-segment', AVAILABLE_FORMATS),
        entries_for({'data.yaml', 'images/train/a.jpg'}),
    )

    assert result.valid is False
    assert any('labels/train/a.txt' in error for error in result.errors)


def test_coco_requires_annotation_json_and_images():
    from backend.services.templates import resolve_template, validate_imported_tree

    invalid = validate_imported_tree(
        resolve_template('coco-detection', AVAILABLE_FORMATS),
        entries_for({'images/train/a.jpg'}),
    )
    valid = validate_imported_tree(
        resolve_template('coco-detection', AVAILABLE_FORMATS),
        entries_for({'annotations/instances_train.json', 'images/train/a.jpg'}),
    )

    assert invalid.valid is False
    assert valid.valid is True
    assert valid.data_entry_path == 'annotations/instances_train.json'


def test_raw_cvat_template_has_no_training_entrypoint():
    from backend.services.templates import resolve_template, validate_imported_tree

    template = resolve_template('raw-cvat', AVAILABLE_FORMATS)
    result = validate_imported_tree(template, entries_for({'annotations.xml'}))

    assert result.valid is True
    assert template.entrypoint == ''
    assert template.environment_requirement == ''


def test_template_is_disabled_when_runtime_format_is_unavailable():
    from backend.exceptions import CvatValidationError
    from backend.services.templates import resolve_template

    try:
        resolve_template('ultralytics-yolo-obb', AVAILABLE_FORMATS[:-3])
    except CvatValidationError as exc:
        assert exc.code == 'training_cvat.format_unavailable'
    else:
        raise AssertionError('缺少运行时格式时必须拒绝模板')
