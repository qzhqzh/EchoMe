"""Unexpected local files must block publishing without logging their names."""

import pytest

from scripts.check_release_artifacts import check_payload


@pytest.mark.parametrize(
    ("names", "content"),
    [
        (["app.py", "META", "personal.txt"], {"app.py": b"code"}),
        (["app.py", "META", "app.py"], {"app.py": b"code"}),
        (["app.py", "META"], {"app.py": b"local edits"}),
        (["META"], {}),
    ],
)
def test_artifact_drift_is_rejected_without_naming_files(
    names: list[str], content: dict[str, bytes]
) -> None:
    with pytest.raises(ValueError) as error:
        check_payload(names, content, {"app.py": b"code"}, {"META"})
    assert "personal.txt" not in str(error.value)
    assert "local edits" not in str(error.value)
