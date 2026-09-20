import pytest

from ynab2sheets.cli import main


def test_rename_is_available_as_a_subcommand(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_status:
        main(["rename", "--help"])

    assert exit_status.value.code == 0
    assert "usage: ynab2sheets rename" in capsys.readouterr().out


def test_sync_reports_that_it_is_not_implemented(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_status:
        main(["sync"])

    assert exit_status.value.code == 2
    assert "not implemented" in capsys.readouterr().out
