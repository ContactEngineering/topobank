"""Tests for the citations of the works that analyses ask to be cited."""

import ast
import pathlib

import pytest
import SurfaceTopography
import SurfaceTopography.Support.Bibliography

from topobank.analysis.references import (
    REFERENCES,
    citation_text,
    cite,
    get_reference,
    reference_dict,
)

JACOBS_2017 = "10.1088/2051-672X/aa51f8"
HOCKNEY_1970 = "Hockney, Methods Comput. Phys. 9, 135 (1970)"


def test_article_in_compact_physics_style():
    assert citation_text(get_reference(JACOBS_2017).segments()) == (
        "T. D. B. Jacobs, T. Junge, L. Pastewka, Surf. Topogr.: Metrol. Prop. 5, "
        "013001 (2017)"
    )


def test_article_sets_journal_in_italics_and_volume_in_bold():
    styled = [
        (segment["text"], segment["style"])
        for segment in get_reference(JACOBS_2017).segments()
        if segment["style"] is not None
    ]
    assert styled == [("Surf. Topogr.: Metrol. Prop.", "italic"), ("5", "bold")]


def test_chapter_in_compact_physics_style():
    segments = get_reference(HOCKNEY_1970).segments()
    assert citation_text(segments) == (
        "R. W. Hockney, in Methods in Computational Physics, Vol. 9, edited by "
        "B. A. Alder, S. Fernbach, M. Rotenberg (Academic, New York, 1970), p. 135"
    )
    assert [s["text"] for s in segments if s["style"] == "italic"] == [
        "Methods in Computational Physics"
    ]


def test_references_are_looked_up_regardless_of_case():
    assert get_reference(JACOBS_2017) is not None
    assert get_reference(JACOBS_2017.lower()) is get_reference(JACOBS_2017)


def test_cite_follows_the_citation_with_the_link():
    assert cite(JACOBS_2017) == (
        "T. D. B. Jacobs, T. Junge, L. Pastewka, Surf. Topogr.: Metrol. Prop. 5, "
        f"013001 (2017), https://doi.org/{JACOBS_2017}"
    )


def test_work_without_doi_is_cited_without_link():
    assert cite(HOCKNEY_1970).startswith("R. W. Hockney, in Methods")
    assert "doi.org" not in cite(HOCKNEY_1970)


def test_unknown_references_are_cited_by_link_or_as_recorded():
    assert get_reference("10.1000/xyz") is None
    assert cite("10.1000/xyz") == "https://doi.org/10.1000/xyz"
    assert cite("Someone, Some J. 1, 2 (2000)") == "Someone, Some J. 1, 2 (2000)"


def test_reference_dict():
    reference = reference_dict(JACOBS_2017)
    assert reference["doi"] == JACOBS_2017
    assert reference["url"] == f"https://doi.org/{JACOBS_2017}"
    assert reference["citation"] == get_reference(JACOBS_2017).segments()

    assert reference_dict(HOCKNEY_1970)["url"] is None
    assert reference_dict(HOCKNEY_1970)["citation"] is not None

    unknown = reference_dict("10.1000/xyz")
    assert unknown["url"] == "https://doi.org/10.1000/xyz"
    assert unknown["citation"] is None


def test_keys_are_lower_case():
    assert all(key == key.lower() for key in REFERENCES)


def _recorded_by_decorators(package) -> set[str]:
    """The references in the `@doi(...)` decorators of a package."""
    recorded = set()
    for path in pathlib.Path(package.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            for decorator in getattr(node, "decorator_list", []):
                if (
                    isinstance(decorator, ast.Call)
                    and getattr(decorator.func, "id", None) == "doi"
                ):
                    recorded |= {
                        arg.value
                        for arg in decorator.args
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                    }
    return recorded


def _assert_known(recorded: set[str]):
    """A reference that a library starts recording would otherwise be cited by
    its link or as recorded only: add its work to `REFERENCES`."""
    assert {reference.lower() for reference in recorded} <= set(REFERENCES)


def test_every_reference_surface_topography_records_is_known():
    recorded = _recorded_by_decorators(SurfaceTopography)
    assert recorded, "no @doi decorators found in SurfaceTopography"
    assert SurfaceTopography.Support.Bibliography._default_dois
    _assert_known(recorded | set(SurfaceTopography.Support.Bibliography._default_dois))


def test_every_reference_contact_mechanics_records_is_known():
    # ContactMechanics is a dependency of the contact mechanics plugin, not of
    # topobank: this runs where the plugin is installed, e.g. in the devbox
    ContactMechanics = pytest.importorskip("ContactMechanics")
    recorded = _recorded_by_decorators(ContactMechanics)
    assert recorded, "no @doi decorators found in ContactMechanics"
    _assert_known(recorded)
