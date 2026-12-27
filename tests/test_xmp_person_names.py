"""`spool.xmp_person_names`: XMP sidecars without person names and face regions (#194)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from mako.template import Template

from cloudalbumsync import spool
from cloudalbumsync.canary import check_osxphotos_cli
from cloudalbumsync.cli import main
from cloudalbumsync.config import load_config, render_default_config
from cloudalbumsync.exceptions import CanaryFailedError, ConfigError, SpoolError
from cloudalbumsync.health import run_doctor
from cloudalbumsync.models import AppConfig, ImmichConfig, NasConfig, PhotosConfig, SpoolConfig
from cloudalbumsync.run_gate import RunGate
from cloudalbumsync.spool import build_osxphotos_command, person_free_template, run_spool_export
from cloudalbumsync.sync_db import SKIP_UUIDS_FILE, SyncStateStore
from cloudalbumsync.transfer import run_transfer

OSXPHOTOS_TEMPLATE = Path(__file__).parent / "fixtures/sidecars/osxphotos_xmp_sidecar.mako"
SETTING_LINE = "  xmp_person_names: true\n"
UUID = "11111111-1111-4111-8111-111111111111"
MEDIA = "2026/12/a_11111111.heic"
XMP = f"{MEDIA}.xmp"

RDF = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
PERSON_BLOCKS = frozenset(
    {
        "{http://iptc.org/std/Iptc4xmpExt/2008-02-29/}PersonInImage",
        "{http://www.metadataworkinggroup.com/schemas/regions/}Regions",
        "{http://ns.microsoft.com/photo/1.2/}RegionInfo",
    }
)


def _cfg(root: Path, *, sidecar_xmp: bool = True, xmp_person_names: bool = False) -> AppConfig:
    return AppConfig(
        state_dir=root / "state",
        spool=SpoolConfig(
            dir=root / "spool",
            free_min_gb=0.0,
            sidecar_xmp=sidecar_xmp,
            xmp_person_names=xmp_person_names,
        ),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/photos"),
        immich=ImmichConfig(mode="disabled"),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary"),
    )


# --- Setting (AC 1) ---


def _load(path: Path, text: str) -> AppConfig:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return load_config(path)


def test_setting_defaults_to_true_and_accepts_only_booleans(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    starter = render_default_config()
    assert starter.count(SETTING_LINE) == 1
    before = starter[: starter.index(SETTING_LINE)].splitlines()[-1]
    assert before.lstrip().startswith("#")

    assert _load(root / "a.yaml", starter).spool.xmp_person_names is True
    omitted = starter.replace(SETTING_LINE, "")
    assert _load(root / "b.yaml", omitted).spool.xmp_person_names is True
    off = starter.replace(SETTING_LINE, "  xmp_person_names: false\n")
    assert _load(root / "c.yaml", off).spool.xmp_person_names is False
    bad = starter.replace(SETTING_LINE, '  xmp_person_names: "sometimes"\n')
    with pytest.raises(ConfigError, match=r"spool\.xmp_person_names"):
        _load(root / "d.yaml", bad)


# --- Command line (AC 1, 2, 6) ---


def _command(cfg: AppConfig) -> list[str]:
    with (
        patch.object(spool, "resolve_trusted_binary", side_effect=lambda name: f"/opt/{name}"),
        patch("cloudalbumsync.spool.sys.platform", "linux"),
    ):
        return build_osxphotos_command(cfg)


def test_default_command_is_unchanged(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve(), xmp_person_names=True)
    assert _command(cfg) == [
        "/opt/osxphotos",
        "export",
        str(cfg.spool.dir),
        "--library",
        str(cfg.photos.library_path),
        "--update",
        "--export-by-date",
        "--filename",
        "{original_name}_{uuid|slice(0:8)}",
        "--download-missing",
        "--retry",
        "3",
        "--touch-file",
        "--exportdb",
        str(cfg.state_dir / "export.db"),
        "--sidecar",
        "XMP",
    ]


def test_setting_off_swaps_only_the_sidecar_option(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    default = _command(replace(cfg, spool=replace(cfg.spool, xmp_person_names=True)))
    # Both options together would write the same file twice.
    assert _command(cfg) == [
        *default[:-2],
        "--sidecar-template",
        str(person_free_template()),
        "{filepath}.xmp",
        "write_skipped,strip_lines",
    ]


@pytest.mark.parametrize("person_names", [True, False])
def test_no_sidecar_option_when_sidecars_are_off(tmp_path: Path, person_names: bool) -> None:
    cfg = _cfg(tmp_path.resolve(), sidecar_xmp=False, xmp_person_names=person_names)
    default = _command(replace(cfg, spool=SpoolConfig(dir=cfg.spool.dir)))
    assert _command(cfg) == default[: default.index("--sidecar")]


def test_template_is_the_packaged_file() -> None:
    path = person_free_template()
    assert path.is_file()
    assert path.parent == Path(spool.__file__).resolve().parent / "templates"


def test_missing_template_stops_the_export(tmp_path: Path) -> None:
    with (
        patch("cloudalbumsync.spool.resources.files", return_value=tmp_path),
        pytest.raises(SpoolError, match="missing from this installation"),
    ):
        person_free_template()


# --- Golden comparison with osxphotos' own template (AC 2, 3) ---


@dataclass(frozen=True)
class Area:
    x: float = 0.5
    y: float = 0.4
    w: float = 0.1
    h: float = 0.2


@dataclass(frozen=True)
class Face:
    name: str
    roll: int = 0
    mwg_rs_area: Area = Area()
    mpri_reg_rect: Area = Area()


@dataclass(frozen=True)
class Photo:
    """The attributes of osxphotos' `PhotoInfo` that the templates read."""

    title: str | None = None
    description: str = ""
    keywords: list[str] = field(default_factory=list)
    face_info: list[Face] = field(default_factory=list)
    date: datetime = datetime(2026, 12, 20, 12, 30, tzinfo=UTC)
    location: tuple[float | None, float | None] = (None, None)
    rating: int | None = None
    width: int = 4032
    height: int = 3024
    orientation: int = 1


NAMED_FACES = Photo(
    title="Picnic",
    description="By the lake",
    keywords=["lake", "summer"],
    face_info=[Face("Testa Beispiel"), Face("Muster Fiktiv", roll=12)],
    location=(47.5, -8.25),
    rating=5,
)
SPECIAL_TEXT = Photo(
    title="Salt & <Pepper>",
    description="Crème brûlée < 5 & \"très\" 'bon'",
    keywords=["Café", "rock & roll", "a<b"],
    face_info=[Face("Zoë Übung")],
    location=(-33.75, 151.5),
    rating=0,
)
PHOTOS = [
    pytest.param(NAMED_FACES, id="named-faces"),
    pytest.param(Photo(title="Alps", keywords=["snow"], location=(46.0, 7.5)), id="no-people"),
    pytest.param(Photo(), id="no-metadata"),
    pytest.param(SPECIAL_TEXT, id="special-characters"),
]


def _render(template: Path, photo: Photo, extension: str, exported: str) -> str:
    """Render like osxphotos does, with its variables and without blank lines."""
    text = Template(filename=str(template)).render(
        photo=photo,
        photo_path=Path("/spool") / exported,
        sidecar_path=Path("/spool") / f"{exported}.xmp",
        description=photo.description,
        keywords=photo.keywords,
        persons=sorted(face.name for face in photo.face_info),
        subjects=photo.keywords,
        extension=extension,
        location=photo.location,
        version="0.78.3",
        rating=photo.rating,
    )
    return "\n".join(line for line in str(text).split("\n") if line.strip())


def _osxphotos(photo: Photo, exported: str = "a.heic") -> str:
    # `--sidecar XMP` passes the extension of the exported file.
    return _render(OSXPHOTOS_TEMPLATE, photo, Path(exported).suffix[1:], exported)


def _shipped(photo: Photo, exported: str = "a.heic", original_extension: str = "heic") -> str:
    # `--sidecar-template` passes the extension of the original file name.
    return _render(person_free_template(), photo, original_extension, exported)


def _content(xml: str) -> str:
    """Canonical XML without person blocks and without the `rdf:Description` left empty by them."""
    root = ET.fromstring(xml)
    rdf = root.find(f"{RDF}RDF")
    assert rdf is not None
    for description in list(rdf):
        for block in [child for child in description if child.tag in PERSON_BLOCKS]:
            description.remove(block)
        if len(description) == 0:
            rdf.remove(description)
    return ET.canonicalize(ET.tostring(root, encoding="unicode"), strip_text=True)


@pytest.mark.parametrize("photo", PHOTOS)
def test_shipped_template_matches_osxphotos_without_people(photo: Photo) -> None:
    assert _content(_shipped(photo)) == _content(_osxphotos(photo))


@pytest.mark.parametrize("photo", PHOTOS)
def test_shipped_template_has_no_person_data(photo: Photo) -> None:
    shipped = _shipped(photo)
    assert not PERSON_BLOCKS & {element.tag for element in ET.fromstring(shipped).iter()}
    for text in ("PersonInImage", "RegionInfo", "mwg-rs", "MPReg"):
        assert text not in shipped
    for face in photo.face_info:
        assert face.name not in shipped


def test_osxphotos_template_does_write_the_blocks_that_are_removed() -> None:
    tags = {element.tag for element in ET.fromstring(_osxphotos(NAMED_FACES)).iter()}
    assert tags >= PERSON_BLOCKS


def test_shipped_template_keeps_all_other_metadata() -> None:
    root = ET.fromstring(_shipped(SPECIAL_TEXT))
    texts = [element.text for element in root.iter() if element.text and element.text.strip()]
    assert SPECIAL_TEXT.title in texts
    assert SPECIAL_TEXT.description in texts
    for keyword in SPECIAL_TEXT.keywords:
        assert texts.count(keyword) == 2  # dc:subject and digiKam:TagsList
    for value in ("2026-12-20T12:30:00+00:00", "2026-12-20T12:30:00", "0", "33,45.0S", "151,30.0E"):
        assert value in texts


@pytest.mark.parametrize("exported", ["a_edited.jpeg", "a.mov", "noextension"])
def test_extension_comes_from_the_exported_file(exported: str) -> None:
    shipped = _shipped(NAMED_FACES, exported, original_extension="HEIC")
    assert _content(shipped) == _content(_osxphotos(NAMED_FACES, exported))
    assert "HEIC" not in shipped


# --- osxphotos version (AC 4) ---


@contextmanager
def _osxphotos_version(version: str) -> Iterator[None]:
    reply = subprocess.CompletedProcess([], 0, stdout=f"osxphotos, version {version}\n", stderr="")
    with (
        patch("cloudalbumsync.canary.resolve_trusted_binary", return_value="/opt/osxphotos"),
        patch("cloudalbumsync.canary.subprocess.run", return_value=reply),
    ):
        yield


@pytest.mark.parametrize(
    ("version", "person_names", "accepted"),
    [
        ("0.67.9", True, False),
        ("0.68.0", True, True),
        ("0.74.1", True, True),
        ("0.67.9", False, False),
        ("0.74.1", False, False),
        ("0.74.2", False, True),
        ("0.78.3", False, True),
    ],
)
def test_minimum_version_depends_on_the_setting(
    version: str, person_names: bool, accepted: bool
) -> None:
    with _osxphotos_version(version):
        if accepted:
            assert version in check_osxphotos_cli(xmp_person_names=person_names)
            return
        with pytest.raises(CanaryFailedError) as error:
            check_osxphotos_cli(xmp_person_names=person_names)
    message = str(error.value)
    assert ("0.68.0" if person_names else "0.74.2") in message
    assert ("spool.xmp_person_names" in message) is not person_names


@pytest.mark.parametrize("command", ["sync", "export"])
def test_old_osxphotos_stops_the_run_before_the_export(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    root = tmp_path.resolve()
    text = f"""\
state_dir: "{root}/state"
spool:
  dir: "{root}/spool"
  xmp_person_names: false
nas: {{host: nas.example.invalid, user: sync, remote_path: /volume1/photos}}
immich: {{mode: disabled}}
photos: {{library_path: "{root}/Photos.photoslibrary", writeback_enabled: false}}
"""
    cfg_file = root / "config.yaml"
    _load(cfg_file, text)
    with (
        _osxphotos_version("0.74.1"),
        patch("cloudalbumsync.cli._require_isolated_profile"),
        patch("cloudalbumsync.cli._GateCheck.__call__", return_value=RunGate(mode="full")),
        patch("cloudalbumsync.cli.send_notification"),
        patch("cloudalbumsync.cli.verify_photos_library_schema") as schema,
        patch("cloudalbumsync.cli.run_spool_export") as export,
        patch("cloudalbumsync.cli.run_transfer") as transfer,
    ):
        assert main(["--config", str(cfg_file), command]) == 1
    for later in (schema, export, transfer):
        later.assert_not_called()
    error = capsys.readouterr().err
    assert "spool.xmp_person_names" in error
    assert "0.74.2" in error


def test_doctor_reports_an_osxphotos_too_old_for_the_setting(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    with _osxphotos_version("0.74.1"):
        off = run_doctor(cfg)["checks"]["osxphotos_version"]
        default = replace(cfg, spool=replace(cfg.spool, xmp_person_names=True))
        on = run_doctor(default)["checks"]["osxphotos_version"]
    assert off.startswith("ERROR: ")
    assert "spool.xmp_person_names" in off
    assert "0.74.2" in off
    assert on == "osxphotos, version 0.74.1"


# --- Spool cycle (AC 5, 6) ---


def _nas(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
    marker = json.dumps({"library_uuid": "LIB"}) if "cat " in cmd[-1] else ""
    return subprocess.CompletedProcess(cmd, 0, stdout=marker, stderr="")


def _fake_osxphotos(cfg: AppConfig, cmd: list[str]) -> None:
    """Write what osxphotos 0.74.2 or later leaves behind for one photo and this command."""
    written = {MEDIA: b"photo"}
    if "--sidecar-template" in cmd:
        template, name, _options = cmd[cmd.index("--sidecar-template") + 1 :][:3]
        sidecar = name.replace("{filepath}", MEDIA)
        written[sidecar] = _render(Path(template), NAMED_FACES, "heic", MEDIA).encode()
    conn = sqlite3.connect(cfg.state_dir / "export.db")
    conn.execute("CREATE TABLE export_data (uuid, filepath, dest_size INTEGER)")
    for rel, data in written.items():
        path = cfg.spool.dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        conn.execute("INSERT INTO export_data VALUES (?, ?, ?)", (UUID, rel, len(data)))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("sidecar_xmp", [True, False])
@pytest.mark.parametrize("outcome", ["ok", "paused_user"])
def test_photo_goes_through_the_whole_cycle(
    tmp_path: Path, outcome: str, sidecar_xmp: bool
) -> None:
    cfg = _cfg(tmp_path.resolve(), sidecar_xmp=sidecar_xmp)
    store = SyncStateStore(cfg.state_dir)
    snapshot = {UUID: {"mod_ts": 100.0, "original_filename": "a.heic", "date": "2026-12-20"}}
    (cfg.state_dir / "photos_snapshot.json").write_text(json.dumps(snapshot), encoding="utf-8")

    def attempt(cmd: list[str], *_args: object, **_kwargs: object) -> tuple[str, str]:
        _fake_osxphotos(cfg, cmd)
        return outcome, ""

    with (
        patch.object(spool, "resolve_trusted_binary", side_effect=lambda name: f"/opt/{name}"),
        patch.object(spool, "_run_watched_attempt", side_effect=attempt),
    ):
        assert run_spool_export(cfg, store).status == outcome
    expected = {MEDIA, XMP} if sidecar_xmp else {MEDIA}
    in_spool = {p.relative_to(cfg.spool.dir).as_posix() for p in cfg.spool.dir.rglob("*.*")}
    assert in_spool == expected

    with (
        patch("cloudalbumsync.transfer.resolve_trusted_binary", side_effect=lambda n, **_: n),
        patch("cloudalbumsync.transfer.maybe_backup_export_db", return_value="skipped"),
    ):
        result = run_transfer(cfg, store, library_uuid="LIB", runner=_nas)
    assert (result.files_transferred, result.files_pruned) == (len(expected), len(expected))
    assert store.synced_count() == 1
    assert (cfg.state_dir / SKIP_UUIDS_FILE).read_text(encoding="utf-8").split() == [UUID]
    assert not list(cfg.spool.dir.rglob("*.*"))
