"""Lectura avanzada de documentos (PDF texto/visual/OCR, Office DOCX/XLSX/PPTX,
OpenDocument ODT/ODS/ODP, libros EPUB, bases de datos SQLite en solo lectura,
imágenes con Visión Turbo + OCR ONNX/Tesseract y captura de pantalla gobernada).
"""
from __future__ import annotations

import base64
import html as html_mod
import io
import os
import posixpath
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from .base import (
    ALLOWED_IMAGE_EXTENSIONS,
    MAX_DOCUMENT_TEXT_CHARS,
    MAX_IMAGE_BYTES,
    MAX_IMAGE_PIXELS,
    MAX_OCR_CHARS,
    MAX_OFFICE_BYTES,
    MAX_PDF_BYTES,
    MAX_PDF_PAGES,
    MAX_SPREADSHEET_ROWS,
    ToolError,
    _is_private_path,
    _relative_label,
    _resolve_project_path,
)

ALLOWED_DOCUMENT_EXTENSIONS = {".docx", ".xlsx", ".pptx", ".epub", ".odt", ".ods", ".odp"}
ALLOWED_SQLITE_EXTENSIONS = {".db", ".sqlite", ".sqlite3"}
MAX_SQLITE_BYTES = 200 * 1024 * 1024
MAX_SQLITE_ROWS = 200
DEFAULT_VISION_MAX_PX = 1024

_RAPID_OCR_LOCK = threading.Lock()
_RAPID_OCR_INSTANCE: Any = None
_RAPID_OCR_FAILED = False


def _get_rapid_ocr() -> Any:
    global _RAPID_OCR_INSTANCE, _RAPID_OCR_FAILED
    if _RAPID_OCR_FAILED:
        return None
    if _RAPID_OCR_INSTANCE is not None:
        return _RAPID_OCR_INSTANCE
    with _RAPID_OCR_LOCK:
        if _RAPID_OCR_INSTANCE is not None:
            return _RAPID_OCR_INSTANCE
        if _RAPID_OCR_FAILED:
            return None
        try:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore
            _RAPID_OCR_INSTANCE = RapidOCR()
        except Exception:
            _RAPID_OCR_FAILED = True
            return None
        return _RAPID_OCR_INSTANCE


def _resolve_read_file(
    arguments: dict[str, Any],
    allowed_extensions: set[str],
    description: str,
) -> tuple[str, Path, Path]:
    root_name, root_path, file_path = _resolve_project_path(
        arguments.get("root", "mykos"), arguments.get("path"), allow_root=False
    )
    raw_path = arguments.get("path")
    if isinstance(raw_path, str) and (root_path / Path(raw_path)).is_symlink():
        raise ToolError("No se leerán enlaces simbólicos.")
    if file_path.suffix.lower() not in allowed_extensions:
        allowed = ", ".join(sorted(allowed_extensions))
        raise ToolError(f"{description} requiere una extensión permitida: {allowed}.")
    if not file_path.is_file():
        raise ToolError(f"No existe un archivo normal en '{_relative_label(file_path, root_path)}'.")
    return root_name, root_path, file_path


def _image_mime_type(image_format: str, suffix: str) -> str:
    formats = {
        "PNG": "image/png",
        "JPEG": "image/jpeg",
        "WEBP": "image/webp",
        "GIF": "image/gif",
        "BMP": "image/bmp",
        "TIFF": "image/tiff",
    }
    return formats.get(image_format.upper(), {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".bmp": "image/bmp",
        ".tif": "image/tiff",
        ".tiff": "image/tiff",
    }.get(suffix.lower(), "application/octet-stream"))


def _clamp_vision_px(raw_val: Any, default: int = DEFAULT_VISION_MAX_PX) -> int:
    if raw_val is None:
        return default
    try:
        val = int(raw_val)
    except (TypeError, ValueError) as err:
        raise ToolError("max_vision_px debe ser un número entero entre 384 y 2048.") from err
    return max(384, min(val, 2048))


def _encode_vision_payload(image: Any, max_vision_px: int = DEFAULT_VISION_MAX_PX) -> tuple[bytes, str, int, int, bool]:
    """Prepara una copia optimizada para visión VLM (Visión Turbo).

    Reescala con LANCZOS si supera max_vision_px y comprime a JPEG limpio de alta calidad,
    reduciendo 3x-4x la latencia de mmproj en CPU sin tocar el archivo original.
    """
    from PIL import Image  # type: ignore

    w, h = image.size
    resized = False
    work = image
    if max(w, h) > max_vision_px:
        scale = max_vision_px / float(max(w, h))
        nw = max(1, int(round(w * scale)))
        nh = max(1, int(round(h * scale)))
        work = image.resize((nw, nh), Image.Resampling.LANCZOS)
        resized = True

    if work.mode in ("RGBA", "LA") or (work.mode == "P" and "transparency" in work.info):
        rgba = work.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        rgb = bg
    else:
        rgb = work.convert("RGB")

    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=88, optimize=True)
    return buf.getvalue(), "image/jpeg", rgb.width, rgb.height, resized


def _run_rapid_ocr_on_image(file_path_or_pil: Path | Any, max_chars: int) -> dict[str, Any] | None:
    engine = _get_rapid_ocr()
    if engine is None:
        return None
    try:
        import numpy as np  # type: ignore
        from PIL import Image  # type: ignore

        if isinstance(file_path_or_pil, Path):
            with Image.open(file_path_or_pil) as im:
                rgb = im.convert("RGB")
                if max(rgb.size) > 2200:
                    sc = 2200.0 / float(max(rgb.size))
                    rgb = rgb.resize((max(1, int(rgb.width * sc)), max(1, int(rgb.height * sc))), Image.Resampling.LANCZOS)
                arr = np.array(rgb)
        else:
            rgb = file_path_or_pil.convert("RGB")
            if max(rgb.size) > 2200:
                sc = 2200.0 / float(max(rgb.size))
                rgb = rgb.resize((max(1, int(rgb.width * sc)), max(1, int(rgb.height * sc))), Image.Resampling.LANCZOS)
            arr = np.array(rgb)

        result, _ = engine(arr)
        lines = [str(item[1]).strip() for item in (result or []) if isinstance(item, (list, tuple)) and len(item) >= 2 and str(item[1]).strip()]
        text = "\n".join(lines)
        return {
            "available": True,
            "performed": True,
            "engine": "rapidocr-onnx",
            "text": text[:max_chars],
            "truncated": len(text) > max_chars,
        }
    except Exception as err:
        return {
            "available": True,
            "performed": False,
            "engine": "rapidocr-onnx",
            "text": "",
            "reason": f"Error en RapidOCR: {str(err)[:240]}",
        }


def _run_image_ocr(file_path: Path, max_chars: int) -> dict[str, Any]:
    tesseract = shutil.which("tesseract.exe") or shutil.which("tesseract")
    if tesseract:
        try:
            languages_result = subprocess.run(
                [tesseract, "--list-langs"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            languages = {
                line.strip()
                for line in languages_result.stdout.splitlines()
                if line.strip() and not line.lower().startswith("list of available")
            }
            language = "spa+eng" if {"spa", "eng"}.issubset(languages) else (
                "spa" if "spa" in languages else "eng" if "eng" in languages else ""
            )
            command = [tesseract, str(file_path), "stdout", "--psm", "6"]
            if language:
                command.extend(["-l", language])
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if completed.returncode == 0:
                text = completed.stdout.strip()
                return {
                    "available": True,
                    "performed": True,
                    "engine": "tesseract",
                    "text": text[:max_chars],
                    "truncated": len(text) > max_chars,
                }
        except (subprocess.TimeoutExpired, OSError, subprocess.SubprocessError):
            pass

    rapid = _run_rapid_ocr_on_image(file_path, max_chars)
    if rapid is not None:
        return rapid
    return {"available": False, "performed": False, "text": "", "reason": "No hay motor OCR disponible (ni Tesseract ni RapidOCR)."}


def _rasterize_pdf_page(file_path: Path, page_number: int, dpi: int = 150) -> Any:
    """Renderiza una página concreta (1-indexed) de un PDF a PIL.Image usando pdftoppm."""
    pdftoppm = shutil.which("pdftoppm")
    if not pdftoppm:
        raise ToolError("No está disponible 'pdftoppm' (poppler-utils) para renderizar páginas PDF visualmente.")
    from PIL import Image  # type: ignore

    with tempfile.TemporaryDirectory(prefix="mykos-pdf-") as tmpdir:
        out_prefix = Path(tmpdir) / "page"
        cmd = [
            pdftoppm,
            "-png",
            "-r", str(max(72, min(dpi, 220))),
            "-f", str(page_number),
            "-l", str(page_number),
            "-singlefile",
            str(file_path),
            str(out_prefix),
        ]
        completed = subprocess.run(cmd, capture_output=True, text=True, timeout=25, check=False)
        png_path = Path(f"{out_prefix}.png")
        if completed.returncode != 0 or not png_path.is_file():
            err = (completed.stderr or "").strip()[:240]
            raise ToolError(f"No se pudo renderizar la página {page_number} del PDF: {err or 'error en pdftoppm'}.")
        with Image.open(png_path) as im:
            return im.convert("RGB")


def _read_pdf(arguments: dict[str, Any]) -> dict[str, Any]:
    root_name, root_path, file_path = _resolve_read_file(arguments, {".pdf"}, "El lector PDF")
    size = file_path.stat().st_size
    if size > MAX_PDF_BYTES:
        raise ToolError(f"El PDF supera el límite de {MAX_PDF_BYTES // (1024 * 1024)} MB.")
    try:
        from pypdf import PdfReader  # type: ignore
    except ImportError as error:
        raise ToolError("Falta la dependencia pypdf para leer PDF.") from error

    try:
        reader = PdfReader(str(file_path), strict=False)
        if reader.is_encrypted:
            try:
                decrypted = reader.decrypt("")
            except Exception as error:
                raise ToolError("El PDF está cifrado y no se puede abrir sin contraseña.") from error
            if not decrypted:
                raise ToolError("El PDF está cifrado y no se puede abrir sin contraseña.")
        total_pages = len(reader.pages)
    except ToolError:
        raise
    except Exception as error:
        raise ToolError(f"No se pudo abrir el PDF: {error}") from error

    if total_pages == 0:
        return {
            "ok": True,
            "action": "read_pdf",
            "root": root_name,
            "path": _relative_label(file_path, root_path),
            "size": size,
            "pages": 0,
            "start_page": 1,
            "page_count": 0,
            "text": "",
            "truncated": False,
        }

    render_page_raw = arguments.get("render_page")
    render_page: int | None = None
    if render_page_raw is not None:
        try:
            render_page = int(render_page_raw)
        except (TypeError, ValueError) as err:
            raise ToolError("render_page debe ser un número entero.") from err
        if render_page < 1 or render_page > total_pages:
            raise ToolError(f"render_page debe estar entre 1 y {total_pages}.")

    try:
        default_start = render_page if render_page is not None and "start_page" not in arguments else 1
        default_max = 1 if render_page is not None and "max_pages" not in arguments else min(20, MAX_PDF_PAGES)
        start_page = int(arguments.get("start_page", default_start))
        max_pages = int(arguments.get("max_pages", default_max))
    except (TypeError, ValueError) as error:
        raise ToolError("start_page y max_pages deben ser números enteros.") from error
    if start_page < 1 or start_page > total_pages:
        raise ToolError(f"start_page debe estar entre 1 y {total_pages}.")
    max_pages = max(1, min(max_pages, MAX_PDF_PAGES))
    end_page = min(total_pages, start_page - 1 + max_pages)

    ocr_scanned = bool(arguments.get("ocr_scanned", True))
    ocr_pages_done = 0
    sections: list[str] = []
    for page_index in range(start_page - 1, end_page):
        try:
            page_text = (reader.pages[page_index].extract_text() or "").strip()
        except Exception as error:
            page_text = f"[No se pudo extraer el texto de esta página: {error}]"

        if len(page_text) < 20 and ocr_scanned and ocr_pages_done < 5 and shutil.which("pdftoppm"):
            try:
                pil_page = _rasterize_pdf_page(file_path, page_index + 1, dpi=140)
                ocr_res = _run_rapid_ocr_on_image(pil_page, 8_000)
                if ocr_res and ocr_res.get("performed") and ocr_res.get("text"):
                    page_text = f"[OCR página escaneada]\n{ocr_res['text']}"
                    ocr_pages_done += 1
            except Exception:
                pass
        sections.append(f"--- Página {page_index + 1} ---\n{page_text}".strip())

    text = "\n\n".join(sections)
    result: dict[str, Any] = {
        "ok": True,
        "action": "read_pdf",
        "root": root_name,
        "path": _relative_label(file_path, root_path),
        "size": size,
        "pages": total_pages,
        "start_page": start_page,
        "page_count": end_page - start_page + 1,
        "ocr_pages_performed": ocr_pages_done,
        "text": text[:MAX_DOCUMENT_TEXT_CHARS],
        "truncated": len(text) > MAX_DOCUMENT_TEXT_CHARS or end_page < total_pages,
    }

    if render_page is not None:
        max_vision_px = _clamp_vision_px(arguments.get("max_vision_px"), DEFAULT_VISION_MAX_PX)
        pil_img = _rasterize_pdf_page(file_path, render_page, dpi=150)
        v_bytes, v_mime, vw, vh, v_resized = _encode_vision_payload(pil_img, max_vision_px=max_vision_px)
        result["rendered_page"] = render_page
        result["vision_ready"] = True
        result["vision_width"] = vw
        result["vision_height"] = vh
        result["vision_turbo"] = v_resized
        result["_image_base64"] = base64.b64encode(v_bytes).decode("ascii")
        result["_image_mime_type"] = v_mime
    return result


def _read_image(arguments: dict[str, Any]) -> dict[str, Any]:
    root_name, root_path, file_path = _resolve_read_file(
        arguments, ALLOWED_IMAGE_EXTENSIONS, "El lector de imágenes"
    )
    size = file_path.stat().st_size
    if size > MAX_IMAGE_BYTES:
        raise ToolError(f"La imagen supera el límite de {MAX_IMAGE_BYTES // (1024 * 1024)} MB.")
    try:
        from PIL import Image  # type: ignore
    except ImportError as error:
        raise ToolError("Falta Pillow para leer imágenes.") from error

    max_vision_px = _clamp_vision_px(arguments.get("max_vision_px"), DEFAULT_VISION_MAX_PX)

    try:
        with Image.open(file_path) as image:
            image.verify()
        with Image.open(file_path) as image:
            width, height = image.size
            if width * height > MAX_IMAGE_PIXELS:
                raise ToolError(f"La imagen supera el límite de {MAX_IMAGE_PIXELS:,} píxeles.")
            image_format = str(image.format or file_path.suffix.lstrip(".")).upper()
            mode = str(image.mode)
            frames = int(getattr(image, "n_frames", 1))
            orig_mime = _image_mime_type(image_format, file_path.suffix)
            image_bytes, vision_mime, vw, vh, vision_resized = _encode_vision_payload(
                image, max_vision_px=max_vision_px
            )
    except ToolError:
        raise
    except Exception as error:
        raise ToolError(f"No se pudo abrir la imagen: {error}") from error

    if len(image_bytes) > MAX_IMAGE_BYTES:
        raise ToolError("La imagen convertida supera el límite permitido.")
    try:
        max_ocr_chars = int(arguments.get("max_ocr_chars", MAX_OCR_CHARS))
    except (TypeError, ValueError) as error:
        raise ToolError("max_ocr_chars debe ser un número entero.") from error
    max_ocr_chars = max(500, min(max_ocr_chars, MAX_OCR_CHARS))
    ocr = _run_image_ocr(file_path, max_ocr_chars) if arguments.get("ocr", True) else {
        "available": False,
        "performed": False,
        "text": "",
        "reason": "OCR desactivado para esta lectura.",
    }
    return {
        "ok": True,
        "action": "read_image",
        "root": root_name,
        "path": _relative_label(file_path, root_path),
        "size": size,
        "format": image_format,
        "mime_type": orig_mime,
        "width": width,
        "height": height,
        "vision_width": vw,
        "vision_height": vh,
        "vision_turbo": vision_resized,
        "mode": mode,
        "frames": frames,
        "ocr": ocr,
        "vision_ready": True,
        "_image_base64": base64.b64encode(image_bytes).decode("ascii"),
        "_image_mime_type": vision_mime,
    }


# ─────────────────────── FORMATOS ZIP/XML: PPTX, EPUB, ODT/ODS/ODP ───────────────────────

def _extract_pptx_text(archive: zipfile.ZipFile) -> str:
    slide_names = sorted(
        [n for n in archive.namelist() if re.match(r"^ppt/slides/slide\d+\.xml$", n)],
        key=lambda n: int(re.search(r"slide(\d+)\.xml$", n).group(1)),  # type: ignore[union-attr]
    )
    a_ns = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    sections: list[str] = []
    for s_name in slide_names:
        num_m = re.search(r"slide(\d+)\.xml$", s_name)
        s_num = int(num_m.group(1)) if num_m else len(sections) + 1
        root = ET.fromstring(archive.read(s_name))
        lines: list[str] = []
        for p in root.iter(f"{a_ns}p"):
            txt = "".join((t.text or "") for t in p.iter(f"{a_ns}t")).strip()
            if txt:
                lines.append(txt)
        notes_name = f"ppt/notesSlides/notesSlide{s_num}.xml"
        if notes_name in archive.namelist():
            try:
                n_root = ET.fromstring(archive.read(notes_name))
                n_lines = []
                for p in n_root.iter(f"{a_ns}p"):
                    txt = "".join((t.text or "") for t in p.iter(f"{a_ns}t")).strip()
                    if txt and txt != str(s_num):
                        n_lines.append(txt)
                if n_lines:
                    lines.append("[Notas del orador] " + " | ".join(n_lines))
            except ET.ParseError:
                pass
        body = "\n".join(lines) if lines else "(Diapositiva sin texto)"
        sections.append(f"--- Diapositiva {s_num} ---\n{body}")
    return "\n\n".join(sections)


def _html_bytes_to_clean_text(raw: bytes) -> str:
    txt = raw.decode("utf-8", errors="replace")
    txt = re.sub(r"<(script|style|head)[^>]*>.*?</\1>", " ", txt, flags=re.S | re.I)
    txt = re.sub(r"</?(p|div|h[1-6]|li|tr|br|blockquote|section|article)\b[^>]*>", "\n", txt, flags=re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = html_mod.unescape(txt)
    out_lines = [" ".join(line.split()) for line in txt.splitlines()]
    return "\n".join(line for line in out_lines if line)


def _extract_epub_text(archive: zipfile.ZipFile) -> str:
    names = set(archive.namelist())
    opf_path = ""
    if "META-INF/container.xml" in names:
        try:
            c_root = ET.fromstring(archive.read("META-INF/container.xml"))
            for elem in c_root.iter():
                if elem.tag.endswith("rootfile") and elem.attrib.get("full-path"):
                    opf_path = elem.attrib["full-path"]
                    break
        except ET.ParseError:
            pass
    if not opf_path:
        opf_path = next((n for n in archive.namelist() if n.lower().endswith(".opf")), "")

    header_lines: list[str] = []
    chapter_paths: list[str] = []
    if opf_path and opf_path in names:
        opf_dir = posixpath.dirname(opf_path)
        opf_root = ET.fromstring(archive.read(opf_path))
        manifest_map: dict[str, str] = {}
        for elem in opf_root.iter():
            tag_local = elem.tag.split("}")[-1].lower()
            if tag_local in ("title", "creator", "language") and (elem.text or "").strip():
                header_lines.append(f"{tag_local.capitalize()}: {elem.text.strip()}")
            elif tag_local == "item" and elem.attrib.get("id") and elem.attrib.get("href"):
                media = elem.attrib.get("media-type", "")
                href = urllib.parse.unquote(elem.attrib["href"].split("#")[0])
                full = posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else posixpath.normpath(href)
                if "html" in media or href.lower().endswith((".xhtml", ".html", ".htm")):
                    manifest_map[elem.attrib["id"]] = full
            elif tag_local == "itemref" and elem.attrib.get("idref"):
                target = manifest_map.get(elem.attrib["idref"])
                if target and target in names and target not in chapter_paths:
                    chapter_paths.append(target)

    if not chapter_paths:
        chapter_paths = sorted(n for n in archive.namelist() if n.lower().endswith((".xhtml", ".html", ".htm")))

    parts: list[str] = []
    if header_lines:
        parts.append("--- Metadatos EPUB ---\n" + "\n".join(header_lines))
    for idx, ch_path in enumerate(chapter_paths, 1):
        ch_text = _html_bytes_to_clean_text(archive.read(ch_path))
        if ch_text:
            parts.append(f"--- Capítulo {idx} ({posixpath.basename(ch_path)}) ---\n{ch_text}")
    return "\n\n".join(parts)


def _extract_odf_text(archive: zipfile.ZipFile, suffix: str) -> str:
    if "content.xml" not in archive.namelist():
        raise ToolError(f"El documento {suffix.upper()} no contiene 'content.xml'.")
    root = ET.fromstring(archive.read("content.xml"))
    text_ns = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
    table_ns = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
    draw_ns = "{urn:oasis:names:tc:opendocument:xmlns:drawing:1.0}"

    if suffix == ".ods":
        lines: list[str] = []
        rows_read = 0
        for tbl in root.iter(f"{table_ns}table"):
            t_name = tbl.attrib.get(f"{table_ns}name", "Hoja")
            lines.append(f"--- Hoja: {t_name} ---")
            for row in tbl.iter(f"{table_ns}table-row"):
                cells = ["".join(cell.itertext()).strip() for cell in row.findall(f"{table_ns}table-cell")]
                if any(cells):
                    lines.append("\t".join(cells).rstrip())
                    rows_read += 1
                    if rows_read >= MAX_SPREADSHEET_ROWS:
                        break
        return "\n".join(lines)

    if suffix == ".odp":
        slides: list[str] = []
        for idx, page in enumerate(root.iter(f"{draw_ns}page"), 1):
            p_lines = ["".join(p.itertext()).strip() for p in page.iter(f"{text_ns}p")]
            body = "\n".join(x for x in p_lines if x) or "(Diapositiva sin texto)"
            slides.append(f"--- Diapositiva {idx} ---\n{body}")
        return "\n\n".join(slides)

    paragraphs: list[str] = []
    for elem in root.iter():
        if elem.tag in (f"{text_ns}h", f"{text_ns}p"):
            val = "".join(elem.itertext()).strip()
            if val:
                paragraphs.append(val)
    return "\n".join(paragraphs)


def _read_document(arguments: dict[str, Any]) -> dict[str, Any]:
    root_name, root_path, file_path = _resolve_read_file(
        arguments, ALLOWED_DOCUMENT_EXTENSIONS, "El lector de documentos"
    )
    size = file_path.stat().st_size
    if size > MAX_OFFICE_BYTES:
        raise ToolError(f"El documento supera el límite de {MAX_OFFICE_BYTES // (1024 * 1024)} MB.")

    suffix = file_path.suffix.lower()
    truncated = False
    max_uncompressed_stream = 50 * 1024 * 1024  # 50 MB límite anti zip-bomb por flujo
    max_total_uncompressed = 100 * 1024 * 1024  # 100 MB límite total

    # Validación preventiva anti Zip-Bomb para cualquier contenedor ZIP (Office, EPUB, OpenDocument)
    raw_xml = b""
    try:
        with zipfile.ZipFile(file_path) as archive:
            total_uncompressed = 0
            for info in archive.infolist():
                total_uncompressed += info.file_size
                if info.file_size > max_uncompressed_stream:
                    raise ToolError("El contenido XML/datos del documento supera el límite de descompresión seguro (50 MB).")
                if total_uncompressed > max_total_uncompressed:
                    raise ToolError("El archivo supera el límite de descompresión seguro (100 MB).")
            if suffix == ".docx":
                try:
                    xml_info = archive.getinfo("word/document.xml")
                except KeyError as error:
                    raise ToolError("El documento DOCX no contiene 'word/document.xml'.") from error
                raw_xml = archive.read(xml_info)
            elif suffix == ".pptx":
                text = _extract_pptx_text(archive)
            elif suffix == ".epub":
                text = _extract_epub_text(archive)
            elif suffix in {".odt", ".ods", ".odp"}:
                text = _extract_odf_text(archive, suffix)
    except zipfile.BadZipFile as error:
        raise ToolError(f"El archivo {suffix.upper()} no es un contenedor ZIP válido: {error}") from error
    except ET.ParseError as error:
        raise ToolError(f"No se pudo analizar el XML del documento {suffix.upper()}: {error}") from error
    except ToolError:
        raise
    except OSError as error:
        raise ToolError(f"Error al inspeccionar el archivo {suffix.upper()}: {error}") from error

    if suffix == ".docx":
        try:
            document = ET.fromstring(raw_xml)
        except ET.ParseError as error:
            raise ToolError(f"No se pudo analizar el XML del documento DOCX: {error}") from error

        namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        paragraphs: list[str] = []
        for paragraph in document.iter(f"{namespace}p"):
            value = "".join((node.text or "") for node in paragraph.iter(f"{namespace}t"))
            if value.strip():
                paragraphs.append(value.strip())
        text = "\n".join(paragraphs)
    elif suffix == ".xlsx":
        try:
            from openpyxl import load_workbook  # type: ignore
        except ImportError as error:
            raise ToolError("Falta openpyxl para leer archivos XLSX.") from error

        lines: list[str] = []
        rows_read = 0
        workbook = None
        try:
            workbook = load_workbook(file_path, read_only=True, data_only=True)
            for worksheet in workbook.worksheets:
                lines.append(f"--- Hoja: {worksheet.title} ---")
                for row in worksheet.iter_rows(values_only=True):
                    values = ["" if value is None else str(value) for value in row]
                    if not any(value.strip() for value in values):
                        continue
                    lines.append("\t".join(values).rstrip())
                    rows_read += 1
                    if rows_read >= MAX_SPREADSHEET_ROWS:
                        truncated = True
                        break
                if truncated:
                    break
            text = "\n".join(lines)
        except (OSError, ValueError, zipfile.BadZipFile) as error:
            raise ToolError(f"No se pudo abrir el documento XLSX: {error}") from error
        finally:
            if workbook is not None:
                workbook.close()

    if len(text) > MAX_DOCUMENT_TEXT_CHARS:
        text = text[:MAX_DOCUMENT_TEXT_CHARS]
        truncated = True
    return {
        "ok": True,
        "action": "read_document",
        "root": root_name,
        "path": _relative_label(file_path, root_path),
        "size": size,
        "format": suffix.lstrip("."),
        "text": text,
        "truncated": truncated,
    }


# ─────────────────────── INSPECTOR SQLITE EN SOLO LECTURA ───────────────────────

def _format_sql_value(val: Any) -> Any:
    if isinstance(val, bytes):
        return f"<BLOB {len(val)} bytes>"
    if isinstance(val, str) and len(val) > 500:
        return val[:500] + "…"
    return val


def _inspect_sqlite(arguments: dict[str, Any]) -> dict[str, Any]:
    """Inspecciona esquemas, tablas y filas de una base de datos SQLite en estricto solo lectura."""
    root_name, root_path, file_path = _resolve_read_file(
        arguments, ALLOWED_SQLITE_EXTENSIONS, "El inspector SQLite"
    )
    size = file_path.stat().st_size
    if size > MAX_SQLITE_BYTES:
        raise ToolError(f"La base de datos supera el límite de {MAX_SQLITE_BYTES // (1024 * 1024)} MB.")

    with open(file_path, "rb") as fh:
        header = fh.read(16)
    if size > 0 and not header.startswith(b"SQLite format 3"):
        raise ToolError("El archivo no tiene una cabecera válida de SQLite 3.")

    try:
        limit = max(1, min(int(arguments.get("limit", 20)), MAX_SQLITE_ROWS))
    except (TypeError, ValueError) as err:
        raise ToolError("limit debe ser un número entero.") from err

    table_arg = str(arguments.get("table") or "").strip()
    query_arg = str(arguments.get("query") or "").strip()

    uri = f"file:{urllib.parse.quote(str(file_path))}?mode=ro"
    deadline = time.monotonic() + 5.0

    allowed_actions = {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
    }
    if hasattr(sqlite3, "SQLITE_RECURSIVE"):
        allowed_actions.add(sqlite3.SQLITE_RECURSIVE)

    def _ro_authorizer(action_code: int, arg1: Any, arg2: Any, dbname: Any, source: Any) -> int:
        if action_code in allowed_actions:
            return sqlite3.SQLITE_OK
        if action_code == sqlite3.SQLITE_PRAGMA and str(arg1 or "").lower() in {"table_info", "index_list", "foreign_key_list", "query_only"}:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    def _progress_guard() -> int:
        return 1 if time.monotonic() > deadline else 0

    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.execute("SELECT name FROM sqlite_master LIMIT 1;").fetchall()
    except sqlite3.OperationalError:
        try:
            conn.close()  # type: ignore[PossiblyUnboundVariable]
        except Exception:
            pass
        uri_immutable = f"file:{urllib.parse.quote(str(file_path))}?mode=ro&immutable=1"
        conn = sqlite3.connect(uri_immutable, uri=True, timeout=5.0)
    try:
        conn.execute("PRAGMA query_only = ON;")
        conn.set_authorizer(_ro_authorizer)
        conn.set_progress_handler(_progress_guard, 5_000)

        cur = conn.cursor()
        cur.execute(
            "SELECT name, type, sql FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' ORDER BY type, name;"
        )
        raw_objects = cur.fetchall()

        tables_summary: list[dict[str, Any]] = []
        valid_names: set[str] = set()
        for obj_name, obj_type, obj_sql in raw_objects[:80]:
            valid_names.add(str(obj_name))
            safe_ident = '"' + str(obj_name).replace('"', '""') + '"'
            cols_info = conn.execute(f"PRAGMA table_info({safe_ident});").fetchall()
            columns = [{"name": c[1], "type": c[2], "notnull": bool(c[3]), "pk": bool(c[5])} for c in cols_info]
            row_count: int | None = None
            if obj_type == "table":
                try:
                    row_count = int(conn.execute(f"SELECT COUNT(*) FROM {safe_ident};").fetchone()[0])
                except sqlite3.Error:
                    row_count = None
            tables_summary.append({
                "name": obj_name,
                "type": obj_type,
                "row_count": row_count,
                "columns": columns,
                "sql": (str(obj_sql)[:600] if obj_sql else ""),
            })

        result: dict[str, Any] = {
            "ok": True,
            "action": "inspect_sqlite",
            "root": root_name,
            "path": _relative_label(file_path, root_path),
            "size": size,
            "tables_count": len(raw_objects),
            "tables": tables_summary,
        }

        if query_arg:
            if len(query_arg) > 4_000:
                raise ToolError("La consulta SQL supera el límite de 4.000 caracteres.")
            first_kw = query_arg.lstrip("(").split(None, 1)[0].upper() if query_arg.strip() else ""
            if first_kw not in {"SELECT", "WITH", "EXPLAIN", "PRAGMA"}:
                raise ToolError("Solo se permiten consultas de lectura (SELECT, WITH o EXPLAIN).")
            q_cur = conn.execute(query_arg)
            col_names = [d[0] for d in (q_cur.description or [])]
            fetched = q_cur.fetchmany(limit + 1)
            truncated = len(fetched) > limit
            rows_out = [[_format_sql_value(v) for v in r] for r in fetched[:limit]]
            result["query_result"] = {
                "columns": col_names,
                "rows": rows_out,
                "row_count": len(rows_out),
                "truncated": truncated,
            }
        elif table_arg:
            if table_arg not in valid_names:
                raise ToolError(f"No existe la tabla o vista '{table_arg}'.Disponibles: {', '.join(sorted(valid_names)) or 'ninguna'}.")
            safe_ident = '"' + table_arg.replace('"', '""') + '"'
            q_cur = conn.execute(f"SELECT * FROM {safe_ident} LIMIT ?;", (limit + 1,))
            col_names = [d[0] for d in (q_cur.description or [])]
            fetched = q_cur.fetchall()
            truncated = len(fetched) > limit
            rows_out = [[_format_sql_value(v) for v in r] for r in fetched[:limit]]
            result["sample"] = {
                "table": table_arg,
                "columns": col_names,
                "rows": rows_out,
                "row_count": len(rows_out),
                "truncated": truncated,
            }
        return result
    except sqlite3.OperationalError as err:
        msg = str(err)
        if "interrupted" in msg.lower():
            raise ToolError("La consulta SQLite superó el tiempo máximo permitido (5 s).") from err
        if "not authorized" in msg.lower() or "readonly" in msg.lower():
            raise ToolError("Operación bloqueada: inspect_sqlite es estrictamente de solo lectura.") from err
        raise ToolError(f"Error en consulta SQLite: {msg[:300]}") from err
    except sqlite3.DatabaseError as err:
        raise ToolError(f"No se pudo leer la base de datos SQLite: {str(err)[:300]}") from err
    finally:
        conn.close()


# ─────────────────────── CAPTURA DE PANTALLA GOBERNADA (OJOS EN EL MONITOR) ───────────────────────

def _prepare_capture_screen(arguments: dict[str, Any]) -> dict[str, Any]:
    try:
        delay = float(arguments.get("delay_seconds", 0) or 0)
    except (TypeError, ValueError) as err:
        raise ToolError("delay_seconds debe ser un número entre 0 y 10.") from err
    delay = max(0.0, min(delay, 10.0))
    max_vision_px = _clamp_vision_px(arguments.get("max_vision_px"), DEFAULT_VISION_MAX_PX)
    ocr = bool(arguments.get("ocr", True))

    save_path_raw = str(arguments.get("save_path") or "").strip()
    resolved_rel = ""
    if save_path_raw:
        _, root_path, target_path = _resolve_project_path("workspace", save_path_raw, allow_root=False)
        if target_path.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
            raise ToolError("save_path debe terminar en .png, .jpg o .jpeg.")
        if _is_private_path(target_path):
            raise ToolError("No se puede guardar una captura en una ruta privada.")
        resolved_rel = _relative_label(target_path, root_path)

    detail = f"delay {delay:.1f}s" if delay > 0 else "inmediata"
    if resolved_rel:
        detail += f" · guardar en workspace/{resolved_rel}"
    return {
        "kind": "capture_screen",
        "delay_seconds": delay,
        "max_vision_px": max_vision_px,
        "ocr": ocr,
        "save_path": resolved_rel,
        "summary": f"Capturar pantalla del escritorio ({detail})",
    }


def _execute_capture_screen(action: dict[str, Any]) -> dict[str, Any]:
    from PIL import Image  # type: ignore
    from .shell import _desktop_session_environment

    delay = max(0.0, min(float(action.get("delay_seconds", 0) or 0), 10.0))
    if delay > 0:
        time.sleep(delay)

    max_vision_px = _clamp_vision_px(action.get("max_vision_px"), DEFAULT_VISION_MAX_PX)
    do_ocr = bool(action.get("ocr", True))
    save_rel = str(action.get("save_path") or "").strip()

    env = os.environ.copy()
    env.update(_desktop_session_environment())

    with tempfile.TemporaryDirectory(prefix="mykos-screen-") as tmpdir:
        shot_file = Path(tmpdir) / "screen.png"
        captured = False
        errors: list[str] = []

        if env.get("WAYLAND_DISPLAY") and shutil.which("grim"):
            res = subprocess.run(["grim", str(shot_file)], env=env, capture_output=True, text=True, timeout=10, check=False)
            if res.returncode == 0 and shot_file.is_file():
                captured = True
            else:
                errors.append(f"grim: {(res.stderr or '').strip()[:120]}")

        if not captured and env.get("DISPLAY") and shutil.which("scrot"):
            res = subprocess.run(["scrot", "--overwrite", str(shot_file)], env=env, capture_output=True, text=True, timeout=10, check=False)
            if res.returncode == 0 and shot_file.is_file():
                captured = True
            else:
                errors.append(f"scrot: {(res.stderr or '').strip()[:120]}")

        if not captured and env.get("DISPLAY") and shutil.which("ffmpeg"):
            res = subprocess.run(
                ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "x11grab", "-i", env["DISPLAY"], "-frames:v", "1", str(shot_file)],
                env=env, capture_output=True, text=True, timeout=10, check=False,
            )
            if res.returncode == 0 and shot_file.is_file():
                captured = True
            else:
                errors.append(f"ffmpeg x11grab: {(res.stderr or '').strip()[:120]}")

        if not captured:
            detail = "; ".join(errors) if errors else "no se detectó sesión gráfica X11/Wayland activa"
            raise ToolError(f"No se pudo capturar la pantalla: {detail}.")

        with Image.open(shot_file) as im:
            width, height = im.size
            v_bytes, v_mime, vw, vh, v_resized = _encode_vision_payload(im, max_vision_px=max_vision_px)
            saved_to = ""
            if save_rel:
                _, root_path, target_path = _resolve_project_path("workspace", save_rel, allow_root=False)
                target_path.parent.mkdir(parents=True, exist_ok=True)
                if target_path.suffix.lower() == ".png":
                    im.save(target_path, format="PNG")
                else:
                    im.convert("RGB").save(target_path, format="JPEG", quality=90)
                saved_to = f"workspace/{_relative_label(target_path, root_path)}"

        ocr_res = _run_image_ocr(shot_file, MAX_OCR_CHARS) if do_ocr else {
            "available": False,
            "performed": False,
            "text": "",
            "reason": "OCR desactivado para esta captura.",
        }

    out: dict[str, Any] = {
        "ok": True,
        "action": "capture_screen",
        "width": width,
        "height": height,
        "vision_width": vw,
        "vision_height": vh,
        "vision_turbo": v_resized,
        "ocr": ocr_res,
        "vision_ready": True,
        "_image_base64": base64.b64encode(v_bytes).decode("ascii"),
        "_image_mime_type": v_mime,
    }
    if saved_to:
        out["saved_path"] = saved_to
    return out
