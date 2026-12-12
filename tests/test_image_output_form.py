"""切换输出模式时，未使用的目录名草稿不阻止保存和导出。"""
import pytest
from PyQt6.QtWidgets import QApplication

from app_common.image_output_form import ImageOutputOptionsForm
from app_common.image_output_paths import ImageOutputOptions, output_directory

_APP = QApplication.instance() or QApplication([])


@pytest.mark.parametrize('draft', ['', '../错误', 'NUL'])
def test_disabled_subdir_retains_draft_without_blocking_other_modes(tmp_path, draft):
    form = ImageOutputOptionsForm({'split_subdir': '原目录名'}, prefix='split')
    try:
        form.subdir.setText(draft)
        assert form.validation_error()
        for mode in ('ask', 'source_dir', 'fixed'):
            form.mode.setCurrentIndex(form.mode.findData(mode))
            assert not form.subdir.isEnabled()
            if mode == 'fixed':
                assert form.validation_error()
                form.directory.setText(str(tmp_path / '输出'))
            assert not form.validation_error()
            values = form.selected_options()
            assert values['split_subdir'] == '原目录名'
            if mode != 'ask':
                options = ImageOutputOptions(**{key.removeprefix('split_'): value for key, value in values.items()})
                expected = tmp_path if mode == 'source_dir' else tmp_path / '输出'
                assert output_directory(tmp_path / '照片.jpg', options) == expected
        form.mode.setCurrentIndex(form.mode.findData('sibling_dir'))
        assert form.subdir.text() == draft and form.validation_error()
        form.subdir.setText('新目录名')
        form.mode.setCurrentIndex(form.mode.findData('ask'))
        assert form.selected_options()['split_subdir'] == '新目录名'
    finally:
        form.deleteLater()
