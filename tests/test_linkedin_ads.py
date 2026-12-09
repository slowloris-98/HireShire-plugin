import sys

from hireshire import paths

sys.path.insert(0, str(paths.ROOT / "scripts"))
import linkedin_ads as la  # noqa: E402


def test_real_hiring_ads_match():
    assert la.classify("We're hiring an AI Builder, AI Engineer, and more.")[1] == "AI Builder"
    assert la.classify("HIRING: Senior Applied AI Engineers, remote")[1] == "AI Engineers"
    assert la.classify("Now hiring a Machine Learning Engineer in Berlin")
    assert la.classify("We're looking for an AI-Native Product Engineer, fully remote")[1] == \
        "AI-Native Product Engineer"


def test_keyword_noise_from_the_library_does_not_match():
    # the real false positives LinkedIn returned for "hiring ai builder"
    assert la.classify("save the cost of hiring an attorney. The builder asks the questions") is None
    assert la.classify("We're hiring a Senior Specialist. We're building agentic AI everywhere.") is None
    assert la.classify("Try our AI website builder. Stop hiring agencies.") is None
    # both present but far apart: two unrelated sentences
    assert la.classify("hiring is hard. " + "x" * 400 + " meet our AI engineer") is None


def test_parse_page_reads_ids_and_token():
    html = ('<a href="/ad-library/detail/111">x</a><a href="/ad-library/detail/111">y</a>'
            '<a href="/ad-library/detail/222">z</a>'
            '<code id="paginationMetadata" style="display: none"><!--{"isLastPage":false,'
            '"paginationToken":"222-1796347520016"}--></code>')
    assert la.parse_page(html) == (["111", "222"], "222-1796347520016", False)
    assert la.token_ms("222-1796347520016") == 1796347520016
    assert la.parse_page("<html></html>") == ([], None, True)
