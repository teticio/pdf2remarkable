"""file2rm

Upload supported documents (PDF/EPUB) to reMarkable Cloud from the CLI.
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from base64 import b64encode
from typing import Optional
from uuid import uuid4
from xml.etree import ElementTree

import requests

from .utils import sanitize_filename


logger = logging.getLogger("file2rm")
logger.setLevel(logging.INFO)
handler = logging.StreamHandler()
handler.setLevel(logging.INFO)
logger.addHandler(handler)


def _open_url(url: str) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(url)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", url])
        else:
            subprocess.Popen(
                ["xdg-open", url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except OSError:
        pass


def _read_text_from_zip(zf: zipfile.ZipFile, name: str) -> Optional[str]:
    try:
        with zf.open(name, "r") as f:
            return f.read().decode("utf-8", errors="replace")
    except KeyError:
        return None


def extract_epub_title(epub_bytes: bytes) -> Optional[str]:
    """Extract title from an EPUB's OPF metadata (dc:title)."""
    try:
        with zipfile.ZipFile(io.BytesIO(epub_bytes)) as zf:
            container_xml = _read_text_from_zip(zf, "META-INF/container.xml")
            if not container_xml:
                return None

            container_root = ElementTree.fromstring(container_xml)
            rootfile_el = container_root.find(".//{*}rootfile")
            if rootfile_el is None:
                return None

            opf_path = rootfile_el.attrib.get("full-path")
            if not opf_path:
                return None

            opf_xml = _read_text_from_zip(zf, opf_path)
            if not opf_xml:
                return None

            opf_root = ElementTree.fromstring(opf_xml)
            title_el = opf_root.find(".//{http://purl.org/dc/elements/1.1/}title")
            if title_el is None:
                title_el = opf_root.find(".//{*}title")

            if title_el is None or not title_el.text:
                return None

            title = " ".join(title_el.text.split()).strip()
            return title or None
    except (zipfile.BadZipFile, ElementTree.ParseError):
        return None


def extract_pdf_title(pdf_bytes: bytes) -> Optional[str]:
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(pdf_bytes))
        title = reader.metadata.title
        if not title:
            return None
        title = " ".join(str(title).split()).strip()
        return title or None
    except Exception:
        return None


def _tool_exists(name: str) -> bool:
    return shutil.which(name) is not None


def convert_epub_to_pdf(epub_path: str, timeout_s: int = 300) -> bytes:
    """Convert an EPUB file to PDF using an external tool.

    Tries Calibre's `ebook-convert` first, then `pandoc`.
    """
    with tempfile.TemporaryDirectory(prefix="file2rm-") as td:
        out_pdf = os.path.join(td, "out.pdf")

        if _tool_exists("ebook-convert"):
            subprocess.run(
                ["ebook-convert", epub_path, out_pdf],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout_s,
            )
        elif _tool_exists("pandoc"):
            subprocess.run(
                ["pandoc", epub_path, "-o", out_pdf],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout_s,
            )
        else:
            raise RuntimeError(
                "No EPUB converter found. Install `ebook-convert` (Calibre) or `pandoc`, "
                    "or use --epub-convert never.\n"
                    "(Ubuntu: apt install calibre | pandoc · Arch: pacman -S calibre | pandoc)"
            )

        with open(out_pdf, "rb") as f:
            return f.read()


class File2RM:
    """Client to upload documents to reMarkable Cloud."""

    def __init__(self):
        self.auth = self.get_auth_token()

    def get_auth_token(self) -> str:
        # Prefer new dotfile but keep backwards compatibility.
        dotfile_new = os.path.join(os.path.expanduser("~"), ".config/file2rm")
        dotfile_old = os.path.join(os.path.expanduser("~"), ".pdf2remarkable")

        dotfile_path = dotfile_new
        if not os.path.exists(dotfile_new) and os.path.exists(dotfile_old):
            dotfile_path = dotfile_old

        if not os.path.exists(dotfile_path):
            url = "https://my.remarkable.com/device/browser/connect"
            _open_url(url)

            otc = input(f"Please visit {url} and paste your OTC here: ")
            response = requests.post(
                "https://webapp.cloud.remarkable.com/token/json/2/device/new",
                data=json.dumps(
                    {
                        "code": otc,
                        "deviceID": str(uuid4()),
                        "deviceDesc": "browser-chrome",
                    }
                ),
                timeout=300,
            )
            response.raise_for_status()
            os.makedirs(os.path.dirname(dotfile_new), exist_ok=True)
            with open(dotfile_new, "w", encoding="utf-8") as f:
                f.write(response.text.strip() + "\n")
            dotfile_path = dotfile_new

        with open(dotfile_path, "r", encoding="utf-8") as f:
            token = f.read().strip()
            if not token:
                raise RuntimeError(f"Empty auth token in {dotfile_path}")
            return token

    def upload_document(self, data: bytes, title: str, content_type: str) -> None:
        headers = {
            "authorization": f"Bearer {self.auth}",
        }

        response = requests.post(
            "https://webapp.cloud.remarkable.com/token/json/2/user/new",
            headers=headers,
            timeout=300,
        )
        response.raise_for_status()
        token = response.text.strip()
        if not token:
            raise RuntimeError("Empty upload token from reMarkable")

        metadata = {"file_name": title}
        headers = {
            "authorization": f"Bearer {token}",
            "content-type": content_type,
            "rm-meta": b64encode(json.dumps(metadata).encode("utf-8")).decode("ascii"),
        }

        response = requests.post(
            "https://eu.tectonic.remarkable.com/doc/v2/files",
            headers=headers,
            data=data,
            timeout=300,
        )
        response.raise_for_status()


def _should_try_conversion(status_code: Optional[int]) -> bool:
    if status_code is None:
        return False
    if status_code in (401, 403):
        return False
    return status_code in (400, 413, 415, 422, 500)


def upload_path(
    client: File2RM,
    file_path: str,
    title_override: Optional[str] = None,
    epub_convert: str = "auto",
) -> str:
    ext = os.path.splitext(file_path)[1].lower()

    with open(file_path, "rb") as f:
        data = f.read()

    if ext == ".pdf":
        title = title_override or extract_pdf_title(data)
        if not title:
            title = os.path.splitext(os.path.basename(file_path))[0]
        title = sanitize_filename(title)
        client.upload_document(data, title, "application/pdf")
        return title

    if ext != ".epub":
        raise ValueError(f"Unsupported file type: {ext}")

    title = title_override or extract_epub_title(data)
    if not title:
        title = os.path.splitext(os.path.basename(file_path))[0]
    title = sanitize_filename(title)

    if epub_convert == "always":
        pdf = convert_epub_to_pdf(file_path)
        client.upload_document(pdf, title, "application/pdf")
        return title

    if epub_convert not in ("auto", "never"):
        raise ValueError("--epub-convert must be one of: auto, never, always")

    if epub_convert == "never":
        client.upload_document(data, title, "application/epub+zip")
        return title

    try:
        client.upload_document(data, title, "application/epub+zip")
        return title
    except requests.HTTPError as e:
        status = getattr(e.response, "status_code", None)
        if not _should_try_conversion(status):
            raise
        logger.info("EPUB upload failed (%s); trying conversion fallback...", status)
        pdf = convert_epub_to_pdf(file_path)
        client.upload_document(pdf, title, "application/pdf")
        return title


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Upload PDF/EPUB to reMarkable from the CLI."
    )
    parser.add_argument("input", help="PDF or EPUB file path")
    parser.add_argument(
        "--title",
        help="Override title (otherwise extracted from metadata or filename)",
    )
    parser.add_argument(
        "--epub-convert",
        choices=["auto", "never", "always"],
        default="auto",
        help="For EPUBs: upload native, or convert to PDF using ebook-convert/pandoc",
    )
    args = parser.parse_args(argv)

    try:
        client = File2RM()
        title = upload_path(
            client,
            args.input,
            title_override=args.title,
            epub_convert=args.epub_convert,
        )
        logger.info('"%s" uploaded to reMarkable.', title)
        return 0
    except Exception as e:
        logger.error(e)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
