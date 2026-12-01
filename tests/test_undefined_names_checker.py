from pathlib import Path

from tools.check_undefined_names import check_file


def test_implicit_class_cell_is_not_reported(tmp_path):
    source = tmp_path / "class_cell.py"
    source.write_text(
        "class Handler:\n"
        "    def handle(self):\n"
        "        return __class__\n",
        encoding="utf-8",
    )
    assert check_file(source) == []


def test_undefined_global_still_reported(tmp_path):
    source = tmp_path / "missing_global.py"
    source.write_text(
        "def handle():\n"
        "    return MISSING_GLOBAL\n",
        encoding="utf-8",
    )
    assert check_file(source) == [("handle.MISSING_GLOBAL", "MISSING_GLOBAL")]
