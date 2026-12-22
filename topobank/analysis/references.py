"""
The papers that analyses ask to be cited.

Analyses record the references of the methods they use (`WorkflowResult.dois`),
from the `@doi` decorators of SurfaceTopography and ContactMechanics and from
SurfaceTopography's default references. Most are DOIs; a work without a DOI is
recorded as a short citation of its own. This module knows the works behind
them, so that they can be cited in full, in the compact style of physics
journals:

    T. D. B. Jacobs, T. Junge, L. Pastewka, Surf. Topogr.: Metrol. Prop. 5,
    013001 (2017)

A citation is a sequence of segments, each plain, italic (journal or book) or
bold (volume of a journal), so that the web interface can set it the way
journals do and text files can join the segments as plain text.

A reference that is not listed here is cited by its link (a DOI) or as recorded.
When a library starts recording a new one, add its work to `REFERENCES`.
"""

from dataclasses import dataclass

ITALIC = "italic"
BOLD = "bold"


def _segment(text: str, style: str | None = None) -> dict:
    return {"text": text, "style": style}


@dataclass(frozen=True)
class Article:
    """A journal article."""

    #: Authors as initials and family name, e.g. "T. D. B. Jacobs"
    authors: tuple[str, ...]
    #: Abbreviated journal name (ISO 4)
    journal: str
    volume: str
    #: First page or article number
    page: str
    year: int

    def segments(self) -> list[dict]:
        return [
            _segment(f"{', '.join(self.authors)}, "),
            _segment(self.journal, ITALIC),
            _segment(" "),
            _segment(self.volume, BOLD),
            _segment(f", {self.page} ({self.year})"),
        ]


@dataclass(frozen=True)
class Chapter:
    """A chapter in a book, e.g. of a book series."""

    authors: tuple[str, ...]
    book: str
    editors: tuple[str, ...]
    publisher: str
    place: str
    year: int
    #: First page
    page: str
    #: Volume of the book series, if any
    volume: str | None = None

    def segments(self) -> list[dict]:
        volume = f", Vol. {self.volume}" if self.volume else ""
        return [
            _segment(f"{', '.join(self.authors)}, in "),
            _segment(self.book, ITALIC),
            _segment(
                f"{volume}, edited by {', '.join(self.editors)} "
                f"({self.publisher}, {self.place}, {self.year}), p. {self.page}"
            ),
        ]


def citation_text(segments: list[dict]) -> str:
    """A citation as plain text."""
    return "".join(segment["text"] for segment in segments)


#: The works behind the references that analyses record, by reference in lower
#: case (DOIs are case-insensitive). The metadata of the articles is from their
#: DOI registration (doi.org); journal names are abbreviated as in
#: Röttger et al., Surf. Topogr.: Metrol. Prop. 10, 035032 (2022).
REFERENCES = {
    # SurfaceTopography: default reference, recorded by every analysis that
    # uses SurfaceTopography
    "10.1088/2051-672x/ac860a": Article(
        authors=(
            "M. C. Röttger",
            "A. Sanner",
            "L. A. Thimons",
            "T. Junge",
            "A. Gujrati",
            "J. M. Monti",
            "W. G. Nöhring",
            "T. D. B. Jacobs",
            "L. Pastewka",
        ),
        journal="Surf. Topogr.: Metrol. Prop.",
        volume="10",
        page="035032",
        year=2022,
    ),
    # SurfaceTopography: power spectral density
    "10.1088/2051-672x/aa51f8": Article(
        authors=("T. D. B. Jacobs", "T. Junge", "L. Pastewka"),
        journal="Surf. Topogr.: Metrol. Prop.",
        volume="5",
        page="013001",
        year=2017,
    ),
    # SurfaceTopography: autocorrelation
    "10.1016/j.triboint.2018.02.002": Article(
        authors=("A. Wang", "M. H. Müser"),
        journal="Tribol. Int.",
        volume="123",
        page="224",
        year=2018,
    ),
    # SurfaceTopography: scale-dependent statistics, fractional derivatives,
    # scanning probe artifacts
    "10.1016/j.apsadv.2021.100190": Article(
        authors=(
            "A. Sanner",
            "W. G. Nöhring",
            "L. A. Thimons",
            "T. D. B. Jacobs",
            "L. Pastewka",
        ),
        journal="Appl. Surf. Sci. Adv.",
        volume="7",
        page="100190",
        year=2022,
    ),
    # ContactMechanics: periodic FFT elastic half-space
    "10.1115/1.2833523": Article(
        authors=("H. M. Stanley", "T. Kato"),
        journal="J. Tribol.",
        volume="119",
        page="481",
        year=1997,
    ),
    "10.1103/physrevb.74.075420": Article(
        authors=("C. Campañá", "M. H. Müser"),
        journal="Phys. Rev. B",
        volume="74",
        page="075420",
        year=2006,
    ),
    "10.1103/physrevb.86.075459": Article(
        authors=("L. Pastewka", "T. A. Sharp", "M. O. Robbins"),
        journal="Phys. Rev. B",
        volume="86",
        page="075459",
        year=2012,
    ),
    # ContactMechanics: free (nonperiodic) FFT elastic half-space. Hockney's
    # chapter has no DOI; ContactMechanics records this text instead.
    "hockney, methods comput. phys. 9, 135 (1970)": Chapter(
        authors=("R. W. Hockney",),
        book="Methods in Computational Physics",
        editors=("B. A. Alder", "S. Fernbach", "M. Rotenberg"),
        publisher="Academic",
        place="New York",
        year=1970,
        page="135",
        volume="9",
    ),
    "10.1016/s0043-1648(00)00427-0": Article(
        authors=("S. Liu", "Q. Wang", "G. Liu"),
        journal="Wear",
        volume="243",
        page="101",
        year=2000,
    ),
    "10.1063/1.4950802": Article(
        authors=("L. Pastewka", "M. O. Robbins"),
        journal="Appl. Phys. Lett.",
        volume="108",
        page="221601",
        year=2016,
    ),
    # ContactMechanics: constrained conjugate gradients
    "10.1016/s0043-1648(99)00113-1": Article(
        authors=("I. A. Polonsky", "L. M. Keer"),
        journal="Wear",
        volume="231",
        page="206",
        year=1999,
    ),
    "10.1016/j.triboint.2005.11.008": Article(
        authors=("A. Almqvist", "F. Sahlin", "R. Larsson", "S. Glavatskih"),
        journal="Tribol. Int.",
        volume="40",
        page="574",
        year=2007,
    ),
    "10.1038/s41467-018-02981-y": Article(
        authors=(
            "B. Weber",
            "T. Suhina",
            "T. Junge",
            "L. Pastewka",
            "A. M. Brouwer",
            "D. Bonn",
        ),
        journal="Nat. Commun.",
        volume="9",
        page="888",
        year=2018,
    ),
}


def get_reference(reference: str) -> Article | Chapter | None:
    """The work behind a recorded reference, or None if it is not known."""
    return REFERENCES.get(reference.strip().lower())


def is_doi(reference: str) -> bool:
    return reference.strip().startswith("10.")


def doi_url(reference: str) -> str | None:
    """The link that resolves a DOI to the work; None for a reference that is
    not a DOI."""
    return f"https://doi.org/{reference.strip()}" if is_doi(reference) else None


def cite(reference: str) -> str:
    """The full citation of a recorded reference as plain text, followed by the
    link to the work if it has a DOI. A reference that is not known is cited by
    its link, or as recorded if it is not a DOI."""
    work = get_reference(reference)
    url = doi_url(reference)
    if work is None:
        return url or reference
    text = citation_text(work.segments())
    return f"{text}, {url}" if url else text


def reference_dict(reference: str) -> dict:
    """A recorded reference for the API: the reference as recorded (`doi`), the
    link to the work (None if it is not a DOI) and the segments of its citation
    (None if the work is not known)."""
    work = get_reference(reference)
    return {
        "doi": reference,
        "url": doi_url(reference),
        "citation": work.segments() if work is not None else None,
    }
