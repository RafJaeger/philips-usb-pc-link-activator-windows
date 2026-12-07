"""VB-CABLE: download, unpack and the signature check, without the network."""

from __future__ import annotations

import io
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

import vbcable


def pack_bytes(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as pack:
        for name, data in files.items():
            pack.writestr(name, data)
    return buffer.getvalue()


class FakeResponse:
    def __init__(self, data: bytes):
        self.data = data

    def read(self, size=-1):
        return self.data if size < 0 else self.data[:size]

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())

    def test_takes_the_first_pack_that_works(self):
        tried = []

        def opener(request, timeout):
            tried.append(request.full_url)
            if request.full_url.endswith("Pack46.zip"):
                raise OSError("404")
            return FakeResponse(pack_bytes({"a.txt": b"x"}))

        path = vbcable.download_pack(self.folder, urls=("https://x/Pack46.zip", "https://x/Pack45.zip"),
                                     opener=opener)
        self.assertEqual(path.name, "Pack45.zip")
        self.assertEqual(len(tried), 2)

    def test_something_that_is_not_a_zip_is_refused(self):
        opener = lambda _r, timeout: FakeResponse(b"<html>erro</html>")  # noqa: E731
        with self.assertRaises(vbcable.InstallError) as error:
            vbcable.download_pack(self.folder, urls=("https://x/Pack46.zip",), opener=opener)
        self.assertIn("Nao consegui baixar", str(error.exception))


class UnpackTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())

    def write(self, files):
        path = self.folder / "pack.zip"
        path.write_bytes(pack_bytes(files))
        return path

    def test_finds_the_setup(self):
        setup = vbcable.setup_name()
        path = vbcable.extract_pack(self.write({setup: b"MZ", "readme.txt": b"x"}), self.folder / "out")
        self.assertEqual(path.name, setup)

    def test_unsafe_names_are_refused(self):
        for name in ("../fora.exe", "C:/fora.exe"):
            with self.subTest(name=name), self.assertRaises(vbcable.InstallError):
                vbcable.extract_pack(self.write({name: b"MZ"}), self.folder / "out")
        self.assertFalse((self.folder / "fora.exe").exists())

    def test_pack_without_setup(self):
        with self.assertRaises(vbcable.InstallError):
            vbcable.extract_pack(self.write({"readme.txt": b"x"}), self.folder / "out")


@unittest.skipUnless(sys.platform == "win32", "Windows only")
class SignatureTests(unittest.TestCase):
    def test_unsigned_file_is_refused(self):
        path = Path(tempfile.mkdtemp()) / "VBCABLE_Setup_x64.exe"
        path.write_bytes(b"MZ" + b"\0" * 100)
        with self.assertRaises(vbcable.InstallError):
            vbcable.check_setup(path)

    def test_signed_by_someone_else_is_refused(self):
        python = Path(sys.executable)
        if not vbcable.signature_ok(python):
            self.skipTest("this python is not signed")
        with self.assertRaises(vbcable.InstallError) as error:
            vbcable.check_setup(python)
        self.assertIn("nao pela VB-Audio", str(error.exception))


if __name__ == "__main__":
    unittest.main()
