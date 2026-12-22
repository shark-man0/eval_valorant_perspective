import os

import pytest

from valorant_ai_coach.temporal import checkpoint as module


def test_checkpoint_does_not_require_unix_only_fchmod(tmp_path, monkeypatch):
    monkeypatch.delattr(module.os, "fchmod", raising=False)
    directory = tmp_path / "cache_PRIVATE"
    cache = module.ObservationCheckpoint(directory, {"source": "synthetic"})
    rows = [{"measurement": {"label": "合成観測"}}]
    cache.save("coarse", {"start": 0}, rows, complete=False)
    reloaded = module.ObservationCheckpoint(directory, {"source": "synthetic"})
    assert reloaded.load("coarse", {"start": 0}) == (rows, False)


BINDING = {"source": "synthetic"}
REQUEST = {"start": 0}
FIRST = [{"measurement": {"generation": 1}}]
SECOND = [*FIRST, {"measurement": {"generation": 2}}]


class Crash(BaseException):
    """Stands for the process ending at this point; no handler may recover from it."""


def _crash_at_replace(monkeypatch, number, *, after):
    """End the process just before or just after the ``number``-th rename."""
    real, calls = os.replace, []

    def replace(source, target):
        calls.append(target)
        if len(calls) == number and not after:
            raise Crash
        real(source, target)
        if len(calls) == number:
            raise Crash

    monkeypatch.setattr(module.os, "replace", replace)


@pytest.mark.parametrize("first_save", [True, False])
@pytest.mark.parametrize(
    ("number", "after", "committed"),
    [(1, False, False), (1, True, False), (2, False, False), (2, True, True)],
)
def test_crash_at_each_save_boundary_leaves_one_whole_generation(
    tmp_path, monkeypatch, first_save, number, after, committed
):
    directory = tmp_path / "cache_PRIVATE"
    cache = module.ObservationCheckpoint(directory, BINDING)
    if not first_save:
        cache.save("coarse", REQUEST, FIRST, complete=False)
    with monkeypatch.context() as patch, pytest.raises(Crash):
        _crash_at_replace(patch, number, after=after)
        cache.save("coarse", REQUEST, SECOND, complete=True)

    reopened = module.ObservationCheckpoint(directory, BINDING)
    before = None if first_save else (FIRST, False)
    assert reopened.load("coarse", REQUEST) == ((SECOND, True) if committed else before)
    # The run can go on from there, and nothing of the interrupted save is left.
    reopened.save("coarse", REQUEST, SECOND, complete=True)
    again = module.ObservationCheckpoint(directory, BINDING)
    assert again.load("coarse", REQUEST) == (SECOND, True)
    assert len(list(directory.iterdir())) == 2


def test_a_killed_write_leaves_a_temporary_file_that_does_not_block_reopening(tmp_path):
    directory = tmp_path / "cache_PRIVATE"
    directory.mkdir()
    (directory / f".manifest_PRIVATE.json.{'0' * 32}.tmp").write_bytes(b"{")
    cache = module.ObservationCheckpoint(directory, BINDING)
    cache.save("coarse", REQUEST, FIRST, complete=False)
    assert len(list(directory.iterdir())) == 2
    other = tmp_path / "foreign_PRIVATE"
    other.mkdir()
    (other / "something.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="Unmanifested"):
        module.ObservationCheckpoint(other, BINDING)


def test_saving_one_pass_keeps_every_other_pass(tmp_path):
    directory = tmp_path / "cache_PRIVATE"
    cache = module.ObservationCheckpoint(directory, BINDING)
    for name in ("dense_0001", "dense_0002"):
        cache.save(name, REQUEST, FIRST, complete=True)
    cache.save("dense_0001", REQUEST, SECOND, complete=True)
    reopened = module.ObservationCheckpoint(directory, BINDING)
    assert reopened.load("dense_0001", REQUEST) == (SECOND, True)
    assert reopened.load("dense_0002", REQUEST) == (FIRST, True)
