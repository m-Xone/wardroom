import subprocess
import sys

import pytest
from calc import mean


def test_mean():
    assert mean([1, 2, 3]) == 2


def test_empty():
    with pytest.raises(ZeroDivisionError):
        mean([])


def test_tmp(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    assert (tmp_path / "a.txt").read_text() == "x"


def test_child():
    assert subprocess.run([sys.executable, "-c", "print(7)"], capture_output=True, text=True).stdout.strip() == "7"
