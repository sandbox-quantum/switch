import pytest

from switch_core.sessions.attachments import (
    ACTIVE_MEDIA_TYPES,
    GUESS_HEAD_BYTES,
    MEDIA_TYPE_BY_EXTENSION,
    guess_media_type,
    sniffed_image,
)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("demo.mp4", "video/mp4"),
        ("DEMO.MP4", "video/mp4"),
        ("clip.mov", "video/quicktime"),
        ("clip.webm", "video/webm"),
        ("call.mp3", "audio/mpeg"),
        ("memo.m4a", "audio/mp4"),
        ("take.wav", "audio/wav"),
        (
            "report.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ),
        (
            "model.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
        (
            "deck.pptx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ),
        ("digest.md", "text/markdown"),
        ("data.csv", "text/csv"),
        ("out/dir.v2/data.json", "application/json"),
        ("C:\\work\\photo.JPG", "image/jpeg"),
    ],
)
def test_a_generic_type_is_replaced_by_the_extensions(name: str, expected: str) -> None:
    assert guess_media_type(name, b"", "application/octet-stream") == expected
    assert guess_media_type(name, b"", "") == expected


@pytest.mark.parametrize(
    ("head", "expected"),
    [
        (b"\x00\x00\x00\x18ftypmp42\x00\x00", "video/mp4"),
        (b"\x00\x00\x00\x20ftypisom\x00\x00", "video/mp4"),
        (b"\x00\x00\x00\x14ftypqt  \x00\x00", "video/quicktime"),
        (b"\x00\x00\x00\x20ftypM4A \x00\x00", "audio/mp4"),
        (b"\x00\x00\x00\x18ftyp3gp4\x00\x00", "video/3gpp"),
        (b"\x00\x00\x00\x18ftypheic\x00\x00", "image/heic"),
        (b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\x82\x84webm", "video/webm"),
        (
            b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\x82\x88matroska",
            "video/x-matroska",
        ),
        (b"RIFF\x00\x00\x00\x00WAVEfmt ", "audio/wav"),
        (b"RIFF\x00\x00\x00\x00AVI LIST", "video/x-msvideo"),
        (b"ID3\x04\x00", "audio/mpeg"),
        (b"\xff\xfb\x90\x00", "audio/mpeg"),
        (b"OggS\x00\x02", "audio/ogg"),
        (b"fLaC\x00\x00", "audio/flac"),
        (b"%PDF-1.7", "application/pdf"),
        (b"PK\x03\x04", "application/zip"),
        (b"\x1f\x8b\x08", "application/gzip"),
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"\xff\xd8\xff\xe0", "image/jpeg"),
        (b"GIF89a", "image/gif"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp"),
    ],
)
def test_with_no_known_extension_the_first_bytes_decide(
    head: bytes, expected: str
) -> None:
    assert guess_media_type("upload", head, "application/octet-stream") == expected
    assert guess_media_type("upload.bin", head, "") == expected


def test_the_extension_wins_over_the_bytes() -> None:
    assert guess_media_type("notes.txt", b"%PDF-1.7", "") == "text/plain"


def test_only_the_head_is_read() -> None:
    head = b"\x00" * GUESS_HEAD_BYTES + b"%PDF-"
    assert guess_media_type("upload", head, "") == "application/octet-stream"


def test_a_file_nothing_recognises_stays_octet_stream() -> None:
    assert guess_media_type("blob.zzz", b"hello", "") == "application/octet-stream"
    assert guess_media_type("noextension", b"", "") == "application/octet-stream"
    assert guess_media_type(".hidden", b"", "") == "application/octet-stream"


@pytest.mark.parametrize(
    ("name", "head"),
    [
        ("page.html", b"<!doctype html><script>alert(1)</script>"),
        ("page.htm", b"<html>"),
        (
            "page.xhtml",
            b"<?xml version='1.0'?><html xmlns='http://www.w3.org/1999/xhtml'>",
        ),
        ("logo.svg", b"<svg xmlns='http://www.w3.org/2000/svg' onload='x'>"),
        ("feed.xml", b"<?xml version='1.0'?>"),
        ("upload", b"<!doctype html><html>"),
        ("upload", b"<svg onload='x'>"),
    ],
)
def test_a_guess_is_never_an_active_type(name: str, head: bytes) -> None:
    assert guess_media_type(name, head, "application/octet-stream") == (
        "application/octet-stream"
    )
    assert guess_media_type(name, head, "") == "application/octet-stream"


def test_no_extension_maps_to_an_active_type() -> None:
    assert not set(MEDIA_TYPE_BY_EXTENSION.values()) & ACTIVE_MEDIA_TYPES


@pytest.mark.parametrize(
    ("declared", "kept"),
    [
        ("video/mp4", "video/mp4"),
        ("Text/Plain; charset=utf-8", "text/plain"),
        ("text/html", "text/html"),
        ("image/svg+xml", "image/svg+xml"),
    ],
)
def test_a_specific_declared_type_is_kept(declared: str, kept: str) -> None:
    assert guess_media_type("demo.mp4", b"%PDF-", declared) == kept


@pytest.mark.parametrize(
    "declared",
    [
        "",
        "application/octet-stream",
        "Application/Octet-Stream; x=y",
        "binary/octet-stream",
    ],
)
def test_generic_declared_types_are_guessed_over(declared: str) -> None:
    assert guess_media_type("demo.mp4", b"", declared) == "video/mp4"


def test_sniffed_image_knows_only_raster_images() -> None:
    assert sniffed_image(b"\x00\x00\x01\x00") == "image/x-icon"
    assert sniffed_image(b"<svg>") is None
    assert sniffed_image(b"%PDF-") is None
