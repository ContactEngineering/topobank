"""Tests for the citations of the papers that analyses ask to be cited."""

import pathlib
import re

import SurfaceTopography

from topobank.analysis.references import REFERENCES, cite, get_reference, reference_dict

JACOBS_2017 = "10.1088/2051-672X/aa51f8"


def test_citation_in_compact_physics_style():
    assert get_reference(JACOBS_2017).citation == (
        "T. D. B. Jacobs, T. Junge, L. Pastewka, Surf. Topogr.: Metrol. Prop. 5, "
        "013001 (2017)"
    )


def test_dois_are_looked_up_regardless_of_case():
    assert get_reference(JACOBS_2017) is not None
    assert get_reference(JACOBS_2017.lower()) is get_reference(JACOBS_2017)


def test_cite_follows_the_citation_with_the_link():
    assert cite(JACOBS_2017) == (
        "T. D. B. Jacobs, T. Junge, L. Pastewka, Surf. Topogr.: Metrol. Prop. 5, "
        f"013001 (2017), https://doi.org/{JACOBS_2017}"
    )


def test_unknown_doi_is_cited_by_its_link():
    assert get_reference("10.1000/xyz") is None
    assert cite("10.1000/xyz") == "https://doi.org/10.1000/xyz"


def test_reference_dict():
    assert reference_dict(JACOBS_2017) == {
        "doi": JACOBS_2017,
        "url": f"https://doi.org/{JACOBS_2017}",
        "authors": ["T. D. B. Jacobs", "T. Junge", "L. Pastewka"],
        "journal": "Surf. Topogr.: Metrol. Prop.",
        "volume": "5",
        "page": "013001",
        "year": 2017,
    }
    unknown = reference_dict("10.1000/xyz")
    assert unknown["url"] == "https://doi.org/10.1000/xyz"
    assert unknown["authors"] is None and unknown["journal"] is None


def test_keys_are_lower_case():
    assert all(doi == doi.lower() for doi in REFERENCES)


def test_every_doi_surface_topography_records_is_known():
    """A DOI that SurfaceTopography starts recording would otherwise be cited by
    its link only: add its paper to `REFERENCES`."""
    package = pathlib.Path(SurfaceTopography.__file__).parent
    recorded = set()
    for path in package.rglob("*.py"):
        for arguments in re.findall(r"^\s*@doi\(([^)]*)\)", path.read_text(), re.M):
            recorded |= set(re.findall(r"['\"](10\.[^'\"]+)['\"]", arguments))
    assert recorded, "no @doi decorators found; has SurfaceTopography changed?"
    assert {doi.lower() for doi in recorded} <= set(REFERENCES)
