"""What every statement reader shares: the result types, the registry of readers and a few helpers.

A reader turns the text of one kind of statement into an `AccountStatement` (a current account) or a
`Statement` (a credit card). See "Adding a statement reader" in CONTRIBUTING.md for the convention every
reader follows: detect cheaply, return signed minor-unit amounts and ISO dates, check the lines against the
statement's own totals, and never put statement content in an error message.
"""

import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Callable

MAX_PDF_BYTES = 5_000_000
MAX_XLSX_UNPACKED = 20_000_000      # all the XML in a workbook together, unpacked


class StatementError(ValueError):
    """A problem the owner can act on. Messages never include statement content."""


class NotLinked(StatementError):
    """The statement's account is not one of the linked accounts; the owner can say which it is."""


@dataclass
class Line:
    """One line of a credit card statement."""
    date: str                  # when the purchase was made (ISO)
    settled: str               # when it was settled (ISO)
    kind: str                  # purchase | payment | refund | fee
    amount_minor: int          # as on the statement: positive = a charge, negative = money paid in
    merchant: str | None = None
    note: str | None = None
    iban: str | None = None    # who paid the card, on a repayment
    text: str = ""


@dataclass
class Plan:
    merchant: str
    started: str
    initial_minor: int
    installment_minor: int
    number: str
    remaining_minor: int


@dataclass
class Statement:
    """A credit card statement: the lines, what is owed and when it is due."""
    bank: str
    iban: str                  # the card's payment account
    period_start: str
    period_end: str
    owed_minor: int | None = None
    limit_minor: int | None = None
    available_minor: int | None = None
    total_due_minor: int | None = None
    min_due_minor: int | None = None
    due_date: str | None = None
    installments_due_minor: int | None = None
    installments_future_minor: int | None = None
    lines: list[Line] = field(default_factory=list)
    plans: list[Plan] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class AccountLine:
    """One payment of a current account statement."""
    date: str                  # operation date (ISO)
    value_date: str            # (ISO)
    amount_minor: int          # signed: money out is negative
    text: str                  # the description; BRD writes "type|channel|reference|party|account|bank|details"
    counterparty: str | None = None
    iban: str | None = None    # the counterparty's account
    code: str | None = None    # the kind of payment, matched by `bank_code_rules` ("Up top-up")


@dataclass
class AccountStatement:
    """A current account statement. `iban` or `alias` says which linked account it belongs to.

    `standalone`: the account has no bank connection at all (a meal voucher card), so the statement is its only
    source: it gets an account of its own, identified by `holder` (stored only as a hash), and every line is
    kept as it is."""
    bank: str
    currency: str
    period_start: str
    period_end: str
    iban: str | None = None
    alias: str | None = None
    start_minor: int | None = None
    end_minor: int | None = None
    lines: list[AccountLine] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    standalone: bool = False
    holder: str | None = None
    name: str | None = None        # the account's name when it is created


@dataclass(frozen=True)
class Reader:
    id: str                              # "brd-account"
    bank: str
    kind: str                            # "account" | "card"
    label: str                           # "BRD current account", shown to the owner
    detect: Callable[[str], bool]        # cheap: does this text look like this statement?
    parse: Callable[[str], "Statement | AccountStatement"]


_READERS: dict[str, Reader] = {}


def register(reader: Reader) -> Reader:
    _READERS[reader.id] = reader
    return reader


def readers() -> list[Reader]:
    return list(_READERS.values())


def parse_statement(text: str) -> "Statement | AccountStatement":
    """Reads whichever supported statement this is."""
    found = [r for r in _READERS.values() if r.detect(text)]
    if len(found) == 1:
        return found[0].parse(text)
    if found:
        raise StatementError("This statement matches more than one reader: " + ", ".join(r.label for r in found) + ".")
    raise StatementError("This does not look like a statement Bank Hub can read (" +
                         ", ".join(r.label for r in _READERS.values()) + "). Otherwise, import a CSV.")


def warn_unless(statement: "Statement | AccountStatement", ok: bool, message: str) -> None:
    """The reconciliation every reader does: the lines read must add up to the statement's own totals."""
    if not ok:
        statement.warnings.append(message)


def money(text: str) -> int:
    """'-1.234,56' -> -123456 (Romanian style); readers for other formats parse their own numbers."""
    return int(text.replace(".", "").replace(",", ""))


def iso(text: str, fmt: str = "%d/%m/%Y") -> str:
    return datetime.strptime(text, fmt).date().isoformat()


def statement_text(data: bytes) -> str:
    """The text of an uploaded statement: a PDF's text, an Excel workbook's first sheet as tab-separated rows,
    or an XML/OFX file decoded as it is."""
    if data.startswith(b"%PDF-"):
        return pdf_text(data)
    if data.startswith(b"PK\x03\x04"):
        return xlsx_text(data)
    if len(data) > MAX_PDF_BYTES:
        raise StatementError("That file is larger than 5 MB.")
    if b"\x00" in data[:4096]:
        raise StatementError("That file is not a statement Bank Hub can read (PDF, Excel, CAMT.053 XML or OFX).")
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def pdf_text(data: bytes) -> str:
    """The text of a PDF with its columns kept (poppler's pdftotext)."""
    if not data.startswith(b"%PDF-"):
        raise StatementError("That file is not a PDF.")
    if len(data) > MAX_PDF_BYTES:
        raise StatementError("That PDF is larger than 5 MB.")
    exe = shutil.which("pdftotext")
    if not exe:
        raise StatementError("Reading PDFs needs pdftotext (poppler-utils) on the server.")
    with tempfile.TemporaryDirectory() as tmp:       # private to this process
        path = Path(tmp) / "statement.pdf"
        path.write_bytes(data)
        try:
            out = subprocess.run([exe, "-layout", "-q", str(path), "-"], capture_output=True, timeout=30, check=True)
        except (subprocess.SubprocessError, OSError):
            raise StatementError("The PDF could not be read (is it password protected?).")
    return out.stdout.decode("utf-8", "replace")


_XL = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _xml(z: zipfile.ZipFile, name: str):
    text = z.read(name)
    if b"<!DOCTYPE" in text[:2000].upper():
        raise StatementError("That workbook declares a document type, which is not accepted.")
    return ET.fromstring(text)


def _column(ref: str) -> int:
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group(0):
        n = n * 26 + ord(ch) - 64
    return n - 1


def xlsx_text(data: bytes) -> str:
    """The first sheet of an .xlsx workbook, one line per row and a tab between cells, each cell in its own
    column. Numbers are written as stored ("-23.5"); readers parse them. Standard library only: no macros,
    formulas are not evaluated (their last saved value is used), and the size of the unpacked XML is capped."""
    if len(data) > MAX_PDF_BYTES:
        raise StatementError("That file is larger than 5 MB.")
    try:
        z = zipfile.ZipFile(__import__("io").BytesIO(data))
        names = z.namelist()
        if sum(i.file_size for i in z.infolist()) > MAX_XLSX_UNPACKED or len(names) > 200:
            raise StatementError("That workbook is too large to read.")
        sheets = sorted((n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)),
                        key=lambda n: int(re.search(r"\d+", n.rsplit("/", 1)[1]).group(0)))
        if not sheets:
            raise StatementError("That file is not an Excel workbook Bank Hub can read (.xlsx).")
        shared = []
        if "xl/sharedStrings.xml" in names:
            for si in _xml(z, "xl/sharedStrings.xml").iterfind(f"{_XL}si"):
                shared.append("".join(t.text or "" for t in si.iter(f"{_XL}t")))
        out = []
        for row in _xml(z, sheets[0]).iter(f"{_XL}row"):
            cells: dict[int, str] = {}
            for c in row.iterfind(f"{_XL}c"):
                kind, v = c.get("t"), c.find(f"{_XL}v")
                if kind == "inlineStr":
                    value = "".join(t.text or "" for t in c.iter(f"{_XL}t"))
                elif v is None or v.text is None:
                    continue
                elif kind == "s":
                    value = shared[int(v.text)]
                else:
                    value = v.text
                if c.get("r"):
                    cells[_column(c.get("r"))] = value.replace("\t", " ").replace("\n", " ").strip()
            out.append("\t".join(cells.get(i, "") for i in range(max(cells) + 1)) if cells else "")
        return "\n".join(out)
    except (zipfile.BadZipFile, KeyError, ValueError, IndexError, ET.ParseError) as e:
        if isinstance(e, StatementError):
            raise
        raise StatementError("That Excel file could not be read.")
