"""HTML parsing for the aDIS catalog pages (no Home Assistant imports).

aDIS is a stateful web application: every page has one form ("Form0") with hidden
fields (identity, requestCount, ...). Links are JavaScript handlers that submit this
form with selected="ZTEXT       <code>"; buttons submit it with their own name.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag

from .const import (
    COVER_PATH,
    COLUMN_DUE,
    COLUMN_HINT,
    COLUMN_LIBRARY,
    COLUMN_TITLE,
    HINT_RENEWABLE,
    LINK_LOANS_PATTERN,
    NON_SORT_MARK,
    TERM_CARD_VALID,
)
from .models import Loan

# Prefix aDIS puts in front of a link code (htmlOnLink in aDISMain.js)
LINK_PREFIX = "ZTEXT       "

_FN_RE = re.compile(r"function\s+(fn\d+)\s*\(e\)\s*\{[^}]*?htmlOnLink\(\s*[\"']([^\"']+)[\"']\s*\)")
_BIND_RE = re.compile(r"getElementById\(\s*[\"'](idfn\d+)[\"']\s*\)\??\.addEventListener\(\s*[\"']click[\"']\s*,\s*(fn\d+)")
_DATE_RE = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})")


@dataclass
class AdisPage:
    """The parts of an aDIS page the client needs to continue."""

    url: str
    action: str | None
    hidden: dict[str, str] = field(default_factory=dict)
    links: dict[str, str] = field(default_factory=dict)  # link text -> link code
    anchors: dict[str, str] = field(default_factory=dict)  # link id (idfnN) -> link code
    buttons: dict[str, tuple[str, str | None]] = field(default_factory=dict)  # value -> (name, data-fld)
    submits: list[tuple[str, str, str | None]] = field(default_factory=list)  # all (name, value, data-fld) in order
    soup: BeautifulSoup | None = None


def _text(tag: Tag | None) -> str:
    return " ".join(tag.get_text(" ", strip=True).split()) if tag else ""


def clean(text: str) -> str:
    """Catalog text without the non-sorting marks around leading articles ("¬Die¬ Stadt" -> "Die Stadt")."""
    return " ".join(text.replace(NON_SORT_MARK, "").split())


def _lines(tag: Tag) -> list[str]:
    """Text of a cell split at <br> (and other line breaks)."""
    return [" ".join(part.split()) for part in tag.get_text("\n").split("\n") if part.strip()]


def parse_date(value: str) -> date | None:
    """Parse a German date (dd.mm.yyyy) anywhere in the text."""
    match = _DATE_RE.search(value or "")
    if not match:
        return None
    day, month, year = (int(x) for x in match.groups())
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_page(html: str, url: str) -> AdisPage:
    """Read form, hidden fields, link codes and buttons of an aDIS page."""
    soup = BeautifulSoup(html, "html.parser")
    form = soup.find("form", attrs={"name": "Form0"}) or soup.find("form")
    page = AdisPage(url=url, action=None, soup=soup)
    if form is None:
        return page
    page.action = urljoin(url, form.get("action") or url)
    for inp in form.find_all("input", attrs={"type": "hidden"}):
        if inp.get("name"):
            page.hidden[inp["name"]] = inp.get("value", "")
    for inp in form.find_all("input", attrs={"type": "submit"}):
        if inp.get("name") and inp.get("value"):
            # the same button can appear twice (above and below a table); keep the first
            page.buttons.setdefault(inp["value"].strip(), (inp["name"], inp.get("data-fld")))
            page.submits.append((inp["name"], inp["value"].strip(), inp.get("data-fld")))

    scripts = "\n".join(s.get_text() for s in soup.find_all("script") if not s.get("src"))
    codes = dict(_FN_RE.findall(scripts))  # fn name -> code
    bound = {link_id: codes.get(fn) for link_id, fn in _BIND_RE.findall(scripts)}
    for anchor in soup.find_all("a", id=re.compile(r"^idfn\d+$")):
        # handlers are named after the link id (idfn22 -> fn22); the binding is the fallback
        code = codes.get(anchor["id"][2:]) or bound.get(anchor["id"])
        text = _text(anchor)
        if code:
            page.anchors[anchor["id"]] = code
        if code and text:
            page.links.setdefault(text, code)
    return page


def find_link(page: AdisPage, text: str | None = None, pattern: str | None = None) -> str | None:
    """Code of a link by exact text or regular expression."""
    if text is not None:
        return page.links.get(text)
    regex = re.compile(pattern or "")
    return next((code for label, code in page.links.items() if regex.search(label)), None)


def loans_link(page: AdisPage) -> tuple[str | None, int]:
    """Code of the "N Ausleihen" link and the number in it (no link means no loans)."""
    regex = re.compile(LINK_LOANS_PATTERN)
    for label, code in page.links.items():
        match = regex.match(label)
        if match:
            return code, int(match.group(1))
    return None, 0


# ---- login page (OpenID Connect form, not an aDIS page) ----------------------------


def _password_input(page: AdisPage) -> Tag | None:
    return page.soup.find("input", attrs={"type": "password"}) if page.soup else None


def is_login_page(page: AdisPage) -> bool:
    """True if the page contains a password field (login form)."""
    return _password_input(page) is not None


def parse_login_form(page: AdisPage) -> tuple[str, dict[str, str], str, str] | None:
    """Action, hidden fields, user field and password field of the login form."""
    password = _password_input(page)
    form = password.find_parent("form") if password else None
    if form is None:
        return None
    hidden: dict[str, str] = {}
    user_field = None
    for inp in form.find_all("input"):
        name, kind = inp.get("name"), (inp.get("type") or "text").lower()
        if not name:
            continue
        if kind == "hidden":
            hidden[name] = inp.get("value", "")
        elif kind in ("text", "tel", "number", "email") and user_field is None:
            user_field = name
    if user_field is None:
        return None
    return urljoin(page.url, form.get("action") or page.url), hidden, user_field, password["name"]


def login_submit_button(page: AdisPage, name: str, label: str) -> tuple[str, str] | None:
    """Name and value of the login button, by field name first (the label depends on the language)."""
    if page.soup is None:
        return None
    buttons = [b for b in page.soup.find_all("input", attrs={"type": "submit"}) if b.get("name")]
    for button in buttons:
        if button["name"] == name:
            return button["name"], button.get("value", "")
    for button in buttons:
        if (button.get("value") or "").strip() == label:
            return button["name"], button["value"]
    return None


def login_error(page: AdisPage) -> str | None:
    """Error message shown on the login page, if any."""
    if page.soup is None:
        return None
    for selector in (".error", ".alert", ".fehler", "[role=alert]", ".message"):
        tag = page.soup.select_one(selector)
        if tag and _text(tag):
            return _text(tag)
    return None


# ---- account pages -------------------------------------------------------------


def parse_card_valid_until(page: AdisPage) -> date | None:
    """Date after "Ausweis gültig bis" on the account overview."""
    if page.soup is None:
        return None
    for term in page.soup.find_all("dt"):
        if _text(term).startswith(TERM_CARD_VALID):
            return parse_date(_text(term.find_next_sibling("dd")))
    return None


def page_message(page: AdisPage) -> str | None:
    """General message above the loans table (e.g. after a renewal)."""
    if page.soup is None:
        return None
    for tag in page.soup.find_all(string=re.compile("verlängern", re.I)):
        text = " ".join(str(tag).split())
        if text.startswith("Sie haben"):
            return text
    return None


def _split_title(full: str) -> tuple[str, str | None]:
    if " / " in full:
        title, author = full.split(" / ", 1)
        return title.strip(), author.split(" ; ")[0].strip() or None
    return full.strip(), None


def parse_loans(page: AdisPage) -> list[Loan]:
    """Rows of the loans table, columns found by their header text."""
    if page.soup is None:
        return []
    for table in page.soup.find_all("table"):
        headers = [_text(th) for th in table.find_all("th")]
        if COLUMN_DUE in headers and COLUMN_TITLE in headers:
            break
    else:
        return []

    index = {name: headers.index(name) for name in (COLUMN_DUE, COLUMN_LIBRARY, COLUMN_TITLE, COLUMN_HINT) if name in headers}
    body = table.find("tbody") or table
    loans: list[Loan] = []
    for row in body.find_all("tr"):
        cells = row.find_all("td")
        if len(cells) < len(headers):
            continue
        # title cell: [media type]<br>title line<br>shelf mark<br>barcode (media type only for non-books)
        lines = [clean(line) for line in _lines(cells[index[COLUMN_TITLE]])]
        if not lines:
            continue
        barcode = lines.pop() if len(lines) > 1 and re.fullmatch(r"\d{6,}", lines[-1]) else None
        shelf_mark = lines.pop() if len(lines) > 1 else None
        media_type = None
        if len(lines) > 1 and re.fullmatch(r"\[.+\]", lines[0]):
            media_type = lines.pop(0)[1:-1]
        full_title = " ".join(lines)
        hint_lines = _lines(cells[index[COLUMN_HINT]]) if COLUMN_HINT in index else []
        hint = ", ".join(hint_lines)
        checkbox = row.find("input", attrs={"type": "checkbox"})
        title, author = _split_title(full_title)
        loans.append(
            Loan(
                barcode=barcode or full_title,
                title=title,
                author=author,
                full_title=full_title,
                shelf_mark=shelf_mark,
                library=_text(cells[index[COLUMN_LIBRARY]]) if COLUMN_LIBRARY in index else "",
                due_date=parse_date(_text(cells[index[COLUMN_DUE]])),
                hint=hint,
                renewable=bool(hint_lines) and hint_lines[0].lower().startswith(HINT_RENEWABLE),
                checkbox=checkbox.get("value") if checkbox else None,
                media_type=media_type,
            )
        )
    return loans


# ---- catalog search (cover lookup) ------------------------------------------------


@dataclass
class SearchForm:
    """Field names of the advanced search form ("Erweiterte Suche")."""

    fields: list[tuple[str, str]]  # every field of the form with its current value, in order
    texts: list[tuple[str, str]]  # the text and search inputs among them
    library: str  # select with the libraries
    rows: list[tuple[str, str]]  # (field select, text input) per search row, in order
    operators: list[str]  # selects between the rows (UND/ODER/NICHT)
    submit: tuple[str, str, str | None]  # the search button of the form (not the one in the header)


def parse_search_form(page: AdisPage, field_options: tuple[str, ...], operator: str, submit_label: str) -> SearchForm | None:
    """Find library select, search rows and operators by their options, independent of the generated names."""
    if page.soup is None:
        return None
    form = page.soup.find("form", attrs={"name": "Form0"}) or page.soup.find("form")
    if form is None:
        return None
    fields: list[tuple[str, str]] = []
    texts: list[tuple[str, str]] = []
    library = None
    rows: list[tuple[str, str]] = []
    operators: list[str] = []
    pending_select = None
    for element in form.find_all(["input", "select", "textarea"]):
        name = element.get("name")
        if not name:
            continue
        if element.name == "select":
            options = [o.get("value", o.get_text(strip=True)) for o in element.find_all("option")]
            chosen = element.find("option", selected=True) or (element.find("option") if options else None)
            fields.append((name, chosen.get("value", chosen.get_text(strip=True)) if chosen else ""))
            if all(option in options for option in field_options):
                pending_select = name
            elif operator in options:
                operators.append(name)
            elif library is None and len(options) > 10 and not any(o in options for o in field_options):
                library = name
            continue
        kind = (element.get("type") or "text").lower()
        if kind in ("submit", "button", "checkbox", "radio", "image", "reset"):
            continue
        fields.append((name, element.get("value", "")))
        if kind in ("text", "search"):
            texts.append((name, element.get("value", "")))
        if kind in ("text", "search") and pending_select:
            rows.append((pending_select, name))
            pending_select = None
    submit = next((s for s in reversed(page.submits) if s[1] == submit_label), None)
    if library is None or len(rows) < 2 or not operators or submit is None:
        return None
    return SearchForm(fields, texts, library, rows, operators, submit)


@dataclass
class ResultEntry:
    """One entry of a result list ("Trefferliste")."""

    title: str
    statement: str  # line below the title: statement of responsibility, edition, publisher
    code: str  # link code of the title (opens the full record)


def parse_result_list(page: AdisPage) -> list[ResultEntry]:
    """Entries of a result list; empty on other pages."""
    if page.soup is None:
        return []
    entries = []
    for wrapper in page.soup.find_all("div", class_="rList_grid_wrapper"):
        anchor = wrapper.select_one(".rList_titel a[id]")
        code = page.anchors.get(anchor["id"]) if anchor else None
        if not code:
            continue
        statement = next((_text(tag) for tag in wrapper.select(".rList_name") if _text(tag)), "")
        entries.append(ResultEntry(clean(_text(anchor)), clean(statement), code))
    return entries


def _comparable(text: str) -> str:
    return re.sub(r"[^\w]+", " ", clean(text).casefold()).strip()


def pick_result(entries: list[ResultEntry], full_title: str) -> ResultEntry | None:
    """The one entry with the loan's title and statement of responsibility (e.g. not the comic edition)."""
    title, _, statement = full_title.partition(" / ")
    matches = [
        entry
        for entry in entries
        if _comparable(entry.title) == _comparable(title) and _comparable(entry.statement).startswith(_comparable(statement))
    ]
    return matches[0] if len(matches) == 1 else None


def _isbn10_to_13(isbn10: str) -> str:
    core = "978" + isbn10[:9]
    total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(core))
    return core + str((10 - total % 10) % 10)


def parse_isbn(page: AdisPage) -> str | None:
    """ISBN-13 (or EAN) of a full record page ("Vollanzeige"); None on result lists or other pages."""
    if page.soup is None:
        return None
    values: dict[str, str] = {}
    for header in page.soup.find_all(["th", "dt"]):
        label = _text(header)
        cell = header.find_next_sibling(["td", "dd"])
        if label in ("ISBN", "Nummer") and cell is not None and label not in values:
            values[label] = cell.get_text(" ")
    # books: ISBN-13 (978/979), other media such as games: any EAN-13
    eans = re.findall(r"\b(\d{13})\b", values.get("Nummer", ""))
    ean = next((e for e in eans if e.startswith(("978", "979"))), eans[0] if eans else None)
    if ean:
        return ean
    for token in re.findall(r"[0-9Xx][0-9Xx-]{8,16}", values.get("ISBN", "")):
        digits = token.replace("-", "").upper()
        if len(digits) == 13 and digits.isdigit():
            return digits
        if len(digits) == 10 and digits[:9].isdigit():
            return _isbn10_to_13(digits)
    return None


def parse_cover_src(page: AdisPage) -> str | None:
    """Absolute URL of the cover image on a full record page (the catalog's own cover service)."""
    if page.soup is None:
        return None
    for img in page.soup.find_all("img"):
        src = img.get("src") or ""
        if COVER_PATH in src:
            return urljoin(page.url, src)
    return None
