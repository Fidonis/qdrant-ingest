"""Converts generated documents with a real docling-serve and checks the result.

Run through docling.compose.yml (see there). Exits non-zero on the first
failed check. Prints the chunks, so a reviewer sees what a search would find.
"""

import io
import os
import sys
import tempfile
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
from verify import make_docx, make_pdf, make_xlsx  # noqa: E402

from catalog.schema import ChunkingConfig, ExtractionConfig  # noqa: E402
from config import Settings  # noqa: E402
from extract import DoclingClient, TikaClient, process_file  # noqa: E402

DOCLING_URL = os.environ["DOCLING_URL"]
GERMAN = "Die Rechnung für den Workshop beträgt 1.250 Euro zuzüglich Umsatzsteuer."
SCAN_LINES = [
    "Angebot Nr. 2026-117",
    "Die Rechnung für den Workshop beträgt",
    "1.250 Euro zuzüglich Umsatzsteuer.",
    "Größe, Übergabe, Öffnungszeiten, Maßnahme.",
]
UMLAUT_WORDS = ("für", "beträgt", "zuzüglich", "Größe", "Übergabe", "Öffnungszeiten", "Maßnahme")


def wait_ready(url: str, path: str, timeout: float = 600.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if httpx.get(url + path, timeout=5.0).status_code < 500:
                return
        except httpx.HTTPError:
            pass
        time.sleep(3)
    raise SystemExit(f"{url} did not become ready")


def scanned_png() -> bytes:
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (1400, 480), "white")
    draw = ImageDraw.Draw(image)
    # A font with umlauts: Pillow's built-in default has none, and the scan
    # would test the font instead of the OCR.
    font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 44)
    for index, line in enumerate(SCAN_LINES):
        draw.text((40, 40 + index * 100), line, fill="black", font=font)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def check(condition: bool, message: str) -> None:
    print(("ok   " if condition else "FAIL ") + message, flush=True)
    if not condition:
        raise SystemExit(1)


def main() -> None:
    wait_ready(DOCLING_URL, "/health")
    wait_ready(os.environ["TIKA_URL"], "/tika")
    settings = Settings(tika_url=os.environ["TIKA_URL"])
    tika = TikaClient(settings.tika_url)
    docling = DoclingClient(DOCLING_URL, api_key=os.environ["DOCLING_KEY"], timeout=600.0)
    check(docling.ping(), "docling-serve answers /health")

    rows = [["Position", "Menge", "Preis"]] + [
        [f"Leistung {i}", str(i), f"{i * 120},00"] for i in range(1, 61)
    ]
    files = {
        "angebot.docx": make_docx(
            ["Angebot für den KI-Strategieworkshop", GERMAN, "Zahlbar innerhalb 14 Tagen."]
        ),
        "kalkulation.xlsx": make_xlsx(rows),
        "brief.pdf": make_pdf(
            ["Sehr geehrte Damen und Herren,", GERMAN, "Mit freundlichen Gruessen"]
        ),
        "scan.png": scanned_png(),
    }
    extraction = ExtractionConfig(engine="docling", fallback=False)
    chunking = ChunkingConfig(words=120, overlap=20, max_chars=4000)
    with tempfile.TemporaryDirectory() as tmp:
        for name, content in files.items():
            path = Path(tmp) / name
            path.write_bytes(content)
            started = time.monotonic()
            result = process_file(
                path, name, chunking, settings, tika, extraction=extraction, docling=docling
            )
            took = time.monotonic() - started
            print(f"\n== {name}: {result.status}, {len(result.chunks)} chunks, {took:.1f} s")
            for chunk in result.chunks[:3]:
                print("   " + chunk[:400].replace("\n", "\n   "))
            check(result.status == "ok", f"{name} converted")
            check(result.extraction == "docling", f"{name} went through docling")
            text = "\n".join(result.chunks)
            if name == "kalkulation.xlsx":
                check(len(result.chunks) > 1, "the 60-row sheet is cut into row groups")
                check(
                    all(chunk.splitlines()[0].startswith("| Position") for chunk in result.chunks),
                    "every row group repeats the table header",
                )
                check(sum(c.count("Leistung ") for c in result.chunks) == 60, "no row lost")
            if name in ("angebot.docx", "brief.pdf"):
                check("1.250 Euro" in text, f"{name} keeps the German sentence")
            if name == "scan.png":
                for word in UMLAUT_WORDS:
                    check(word in text, f"OCR reads the umlaut word '{word}'")
    check(docling.clear_stale_results(1.0), "docling-serve accepts the stale-result cleanup")
    print("\nAll docling checks passed.")


if __name__ == "__main__":
    main()
