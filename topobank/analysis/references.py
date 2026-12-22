"""
The papers that analyses ask to be cited.

Analyses record the DOIs of the methods they use (`WorkflowResult.dois`, from
the `@doi` decorators of SurfaceTopography). This module knows the papers behind
those DOIs, so that they can be cited in full instead of by DOI alone, in the
compact style of physics journals:

    T. D. B. Jacobs, T. Junge, L. Pastewka, Surf. Topogr.: Metrol. Prop. 5,
    013001 (2017)

A DOI that is not listed here is cited by its link only. When a library starts
recording a new DOI, add its paper to `REFERENCES`.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Reference:
    """A journal article, with what a compact citation shows of it."""

    #: Authors as initials and family name, e.g. "T. D. B. Jacobs"
    authors: tuple[str, ...]
    #: Abbreviated journal name (ISO 4)
    journal: str
    volume: str
    #: First page or article number
    page: str
    year: int

    @property
    def citation(self) -> str:
        """The citation as plain text, without the DOI."""
        return (
            f"{', '.join(self.authors)}, {self.journal} {self.volume}, "
            f"{self.page} ({self.year})"
        )


#: The papers behind the DOIs that analyses record, by DOI in lower case (DOIs
#: are case-insensitive). The metadata is from the DOI registration (doi.org).
REFERENCES = {
    "10.1088/2051-672x/aa51f8": Reference(
        authors=("T. D. B. Jacobs", "T. Junge", "L. Pastewka"),
        journal="Surf. Topogr.: Metrol. Prop.",
        volume="5",
        page="013001",
        year=2017,
    ),
    "10.1016/j.triboint.2018.02.002": Reference(
        authors=("A. Wang", "M. H. Müser"),
        journal="Tribol. Int.",
        volume="123",
        page="224",
        year=2018,
    ),
    "10.1016/j.apsadv.2021.100190": Reference(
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
}


def get_reference(doi: str) -> Reference | None:
    """The paper with this DOI, or None if it is not known."""
    return REFERENCES.get(doi.lower())


def doi_url(doi: str) -> str:
    """The link that resolves the DOI to the paper."""
    return f"https://doi.org/{doi}"


def cite(doi: str) -> str:
    """The full citation of the paper with this DOI, followed by its link; only
    the link if the paper is not known."""
    reference = get_reference(doi)
    if reference is None:
        return doi_url(doi)
    return f"{reference.citation}, {doi_url(doi)}"


def reference_dict(doi: str) -> dict:
    """The paper with this DOI as a dictionary, for the API. The fields of the
    citation are None if the paper is not known."""
    reference = get_reference(doi)
    return {
        "doi": doi,
        "url": doi_url(doi),
        "authors": list(reference.authors) if reference else None,
        "journal": reference.journal if reference else None,
        "volume": reference.volume if reference else None,
        "page": reference.page if reference else None,
        "year": reference.year if reference else None,
    }
