"""Runtime 存储指标：卷水位 vs 本库体积。"""

from __future__ import annotations

from pathlib import Path

from ekbs.runtime import Runtime, _disk_used_pct_from_df


def test_data_dir_bytes_sums_files_only(tmp_path) -> None:
    data = tmp_path / "var"
    data.mkdir()
    (data / "raw").mkdir()
    (data / "raw" / "a.bin").write_bytes(b"x" * 100)
    (data / "parse").mkdir()
    (data / "parse" / "b.bin").write_bytes(b"y" * 50)

    class _Settings:
        @property
        def data_dir(self):
            return data

    runtime = Runtime.__new__(Runtime)
    runtime.settings = _Settings()
    assert runtime.data_dir_bytes() == 150


def test_disk_used_pct_from_df_parses_capacity_column(tmp_path, monkeypatch) -> None:
    target = tmp_path / "var"
    target.mkdir()

    def fake_run(argv, **_kwargs):
        assert argv[:2] == ["df", "-Pk"]
        out = f"/dev/sda1 1000 800 200 80% {target}\n"
        from subprocess import CompletedProcess

        return CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr("subprocess.run", fake_run)
    assert _disk_used_pct_from_df(Path(target)) == 80.0
