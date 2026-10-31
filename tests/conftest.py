"""Shared fixtures.  Everything runs against temporary folders; nothing touches ./instance."""
from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from energyaudit import auth, sampledata  # noqa: E402
from energyaudit.analysis import analyse_all  # noqa: E402
from energyaudit.db import Ctx  # noqa: E402
from energyaudit.ingest import import_csv  # noqa: E402


def make_project(tmp: Path, toml_patch: dict | None = None) -> Path:
    (tmp / "config").mkdir(parents=True, exist_ok=True)
    text = (ROOT / "config" / "settings.toml").read_text()
    for pat, rep in (toml_patch or {}).items():
        text = re.sub(pat, rep, text, flags=re.M)
    cfg = tmp / "config" / "settings.toml"
    cfg.write_text(text)
    return cfg


@pytest.fixture()
def empty_ctx(tmp_path):
    return Ctx.load(make_project(tmp_path))


@pytest.fixture(scope="session")
def sample_dir(tmp_path_factory):
    d = tmp_path_factory.mktemp("sample")
    info = sampledata.generate(d, days=120)
    return d, info


@pytest.fixture(scope="session")
def loaded(sample_dir, tmp_path_factory):
    """A database holding the 120-day synthetic building, analysed once for the whole test session."""
    d, info = sample_dir
    tmp = tmp_path_factory.mktemp("proj")
    ctx = Ctx.load(make_project(tmp))
    conn = ctx.connect()
    s = ctx.settings(conn)
    for f in info["files"]:
        rep = import_csv(conn, s, (d / f).read_bytes(), f, "test")
        assert rep.ok, rep.fatal
    analyse_all(conn, s)
    conn.close()
    return ctx, info, d


@pytest.fixture()
def conn(loaded):
    ctx, _, _ = loaded
    c = ctx.connect()
    yield c
    c.close()


@pytest.fixture()
def settings(loaded, conn):
    ctx, _, _ = loaded
    return ctx.settings(conn)
