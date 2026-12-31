import io
import os
import tarfile

import pytest

from antrack.tracking import radiosources
from antrack.tracking.radiosources import RadioSourceCatalog
from antrack.tracking.spacecrafts import SpacecraftRepo


def test_spacecraft_repo_reads_csv_catalog_without_header_entry(tmp_path):
    (tmp_path / "spacecrafts.txt").write_text(
        "Name,RA_hms,Dec_dms\n"
        "ACE,16:57:13.28,-17:41:02.4\n"
        "Voyager 1,17:15:35.09,+12:02:47.0\n",
        encoding="utf-8",
    )

    repo = SpacecraftRepo(str(tmp_path))

    assert repo.list_spacecrafts() == ["ACE", "Voyager 1"]
    ra_hours, dec_degrees = repo.catalog_radec("ace")
    assert ra_hours == pytest.approx(16 + 57 / 60 + 13.28 / 3600)
    assert dec_degrees == pytest.approx(-(17 + 41 / 60 + 2.4 / 3600))


def test_spacecraft_catalog_status_switches_to_horizons_after_first_refresh(tmp_path, monkeypatch):
    local = tmp_path / "spacecrafts.txt"
    local.write_text(
        "Name,RA_hms,Dec_dms,Horizons_ID\n"
        "Local probe,10:13:56.37,+13:21:24.0,\n",
        encoding="utf-8",
    )
    os.utime(local, (1_600_000_000, 1_600_000_000))
    repo = SpacecraftRepo(str(tmp_path))
    assert repo.data_status()["updated_at"] == local.stat().st_mtime

    monkeypatch.setattr(repo.horizons, "_request", lambda _params: "-31 Voyager 1 (spacecraft)\n")
    assert repo.refresh_remote_if_due() is True
    catalog = repo.horizons.catalog_path
    os.utime(catalog, (1_700_000_000, 1_700_000_000))

    status = repo.data_status()
    assert status["updated_at"] == catalog.stat().st_mtime
    assert status["source"] == "JPL Horizons"
    assert status["auto_update"] is True
    assert status["count"] == 2

    fallback = repo.data_status("Local probe")
    assert fallback["updated_at"] == local.stat().st_mtime
    assert "spacecrafts.txt" in fallback["source"]
    assert fallback["auto_update"] is False


def test_spacecraft_repo_merges_curated_and_horizons_lists_without_id_duplicates(tmp_path):
    (tmp_path / "spacecrafts.txt").write_text(
        "Name,RA_hms,Dec_dms,Horizons_ID\n"
        "Hope (EMM),10:13:56.57,+13:21:38.5,-62\n"
        "Curiosity (approx. landing site),10:13:56.37,+13:21:24.0,\n",
        encoding="utf-8",
    )
    cache = tmp_path / "horizons_cache"
    cache.mkdir()
    (cache / "spacecraft_catalog.csv").write_text(
        "Horizons_ID,Name\n-31,Voyager 1\n-62,Emirates Mars Mission\n",
        encoding="utf-8",
    )

    repo = SpacecraftRepo(str(tmp_path))

    assert repo.list_spacecrafts() == [
        "Curiosity (approx. landing site)",
        "Hope (EMM)",
        "Voyager 1",
    ]
    assert repo.horizons.target_id("Hope (EMM)") == "-62"
    assert repo.horizons.target_id("Curiosity (approx. landing site)") is None
    assert repo.list_groups() == ["Active", "Archived"]
    assert repo.list_spacecrafts("Active") == [
        "Curiosity (approx. landing site)",
        "Hope (EMM)",
    ]
    assert repo.list_spacecrafts("Archived") == ["Voyager 1"]

    repo.horizons._availability["-31"] = ("active", 0.0, "")
    assert repo.list_spacecrafts("Active") == [
        "Curiosity (approx. landing site)",
        "Hope (EMM)",
        "Voyager 1",
    ]


def test_spacecraft_repo_keeps_legacy_name_per_line_format(tmp_path):
    (tmp_path / "spacecrafts.txt").write_text(
        "# SPICE targets\nJUNO\nVOYAGER 1\n",
        encoding="utf-8",
    )

    repo = SpacecraftRepo(str(tmp_path))

    assert repo.list_spacecrafts() == ["JUNO", "VOYAGER 1"]
    assert repo.catalog_radec("JUNO") is None


def test_radio_source_and_spacecraft_catalogs_share_radec_format(tmp_path):
    radio_dir = tmp_path / "radiosources"
    radio_dir.mkdir()
    (radio_dir / "Calibrators.csv").write_text(
        "Name,RA_hms,Dec_dms\n3C 273,12:29:06.7,+02:03:08.6\n",
        encoding="utf-8",
    )

    catalog = RadioSourceCatalog(str(radio_dir))

    assert catalog.list_sources("Calibrators") == ["3C 273"]
    assert catalog.resolve("3c 273") == pytest.approx((12.4851944444, 2.0523888889))


def test_atnf_database_parser_extracts_named_positions():
    text = """
PSRJ J0002+6216
RAJ 00:02:58.1
DECJ +62:16:09.4
@-----------------------------------------------------------------
PSRB B0531+21
RAJ 05:34:31.9
DECJ +22:00:52
@
PSRJ J0100+20
RAJ 01:00
DECJ +20
@-----------------------------------------------------------------
    """

    rows = RadioSourceCatalog._parse_psrcat_database(text)

    assert rows == [
        ("J0002+6216", "00:02:58.1", "+62:16:09.4"),
        ("B0531+21", "05:34:31.9", "+22:00:52"),
        ("J0100+20", "01:00:00", "+20:00:00"),
    ]


def test_atnf_refresh_writes_catalog_atomically(tmp_path, monkeypatch):
    database = b"PSRJ J0002+6216\nRAJ 00:02:58.1\nDECJ +62:16:09.4\n@\n"
    package = io.BytesIO()
    with tarfile.open(fileobj=package, mode="w:gz") as archive:
        info = tarfile.TarInfo("psrcat_tar/psrcat.db")
        info.size = len(database)
        archive.addfile(info, io.BytesIO(database))

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return package.getvalue()

    monkeypatch.setattr(radiosources, "urlopen", lambda *args, **kwargs: FakeResponse())
    monkeypatch.setattr(RadioSourceCatalog, "MIN_ATNF_ROWS", 1)
    catalog = RadioSourceCatalog(str(tmp_path))

    assert catalog.refresh_remote_if_due(force=True) is True
    assert catalog.list_sources("Pulsars_atnf") == ["J0002+6216"]
    assert catalog.data_status("Pulsars_atnf")["auto_update"] is True
