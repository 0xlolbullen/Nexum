"""Dependency-free PDF writer for simple documents such as payslips.

Writes PDF 1.4 with the standard Helvetica fonts in WinAnsi encoding (so Swedish letters
render), uncompressed content streams and a correct cross-reference table. Coordinates are
points measured from the top-left corner of the page.
"""

from __future__ import annotations

A4 = (595.28, 841.89)

# Glyph widths (1/1000 em) for ASCII 32..126 from the Helvetica and Helvetica-Bold metrics.
_REGULAR = (
    *(278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278),
    *(556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556),
    *(1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778),
    *(667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556),
    *(333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556),
    *(556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584),
)
_BOLD = (
    *(278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278),
    *(556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 333, 333, 584, 584, 584, 611),
    *(975, 722, 722, 722, 722, 667, 611, 778, 722, 278, 556, 722, 611, 833, 722, 778),
    *(667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 333, 278, 333, 584, 556),
    *(333, 556, 611, 556, 611, 556, 333, 611, 611, 278, 278, 556, 278, 889, 611, 611),
    *(611, 611, 389, 556, 333, 611, 556, 778, 556, 556, 500, 389, 280, 389, 584),
)
assert len(_REGULAR) == len(_BOLD) == 95


def _literal(text: str) -> bytes:
    """A PDF literal string in WinAnsi (cp1252) with the delimiters escaped."""
    out = bytearray()
    for byte in text.encode("cp1252", "replace"):
        if byte in (0x28, 0x29, 0x5C):  # ( ) \
            out += b"\\" + bytes([byte])
        elif byte < 32 or byte > 126:
            out += f"\\{byte:03o}".encode()
        else:
            out.append(byte)
    return bytes(out)


class Pdf:
    """Collect drawing operations page by page and render the finished file."""

    def __init__(self, *, size: tuple[float, float] = A4) -> None:
        self.width, self.height = size
        self._pages: list[list[bytes]] = []
        self.new_page()

    @property
    def page_count(self) -> int:
        return len(self._pages)

    def new_page(self) -> None:
        self._pages.append([])

    def text_width(self, text: str, size: float = 10.0, bold: bool = False) -> float:
        table = _BOLD if bold else _REGULAR
        fallback = 611 if bold else 556
        total = 0
        for char in text:
            code = ord(char)
            total += table[code - 32] if 32 <= code <= 126 else fallback
        return total * size / 1000

    def text(
        self,
        x: float,
        y: float,
        text: str,
        *,
        size: float = 10.0,
        bold: bool = False,
        align: str = "left",
        gray: float = 0.0,
    ) -> None:
        """Draw ``text`` with its baseline ``y`` points below the top edge."""
        if align == "right":
            x -= self.text_width(text, size, bold)
        elif align == "center":
            x -= self.text_width(text, size, bold) / 2
        font = "/F2" if bold else "/F1"
        prefix = f"{gray:.2f} g BT {font} {size:.1f} Tf {x:.2f} {self.height - y:.2f} Td ("
        self._pages[-1].append(prefix.encode("latin-1") + _literal(text) + b") Tj ET")

    def line(
        self, x1: float, y1: float, x2: float, y2: float, *, width: float = 0.5, gray: float = 0.6
    ) -> None:
        ops = (
            f"{width:.2f} w {gray:.2f} G {x1:.2f} {self.height - y1:.2f} m "
            f"{x2:.2f} {self.height - y2:.2f} l S"
        )
        self._pages[-1].append(ops.encode("latin-1"))

    def rect(self, x: float, y: float, w: float, h: float, *, gray: float = 0.95) -> None:
        """A filled rectangle whose top-left corner is at (x, y)."""
        ops = f"{gray:.2f} g {x:.2f} {self.height - y - h:.2f} {w:.2f} {h:.2f} re f"
        self._pages[-1].append(ops.encode("latin-1"))

    def render(self) -> bytes:
        objects: list[bytes] = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"",  # the page tree, filled in once the pages are numbered
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold "
            b"/Encoding /WinAnsiEncoding >>",
        ]
        kids: list[str] = []
        for ops in self._pages:
            content = b"\n".join(ops)
            page_number = len(objects) + 1
            objects.append(
                (
                    f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {self.width:.2f} "
                    f"{self.height:.2f}] /Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> "
                    f"/Contents {page_number + 1} 0 R >>"
                ).encode("latin-1")
            )
            objects.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
            kids.append(f"{page_number} 0 R")
        objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode()
        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets: list[int] = []
        for number, body in enumerate(objects, start=1):
            offsets.append(len(out))
            out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
        xref_at = len(out)
        out += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
        for offset in offsets:
            out += f"{offset:010d} 00000 n \n".encode()
        out += (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n"
        ).encode()
        return bytes(out)
