"""Tests for zotero_arxiv_daily.construct_email: render_email, get_stars, get_block_html."""

from zotero_arxiv_daily.construct_email import render_email, get_stars, get_block_html, get_empty_html
from tests.canned_responses import make_sample_paper


def test_render_email_with_papers():
    papers = [make_sample_paper(score=7.5, tldr="A great paper.", affiliations=["MIT"])]
    html = render_email(papers)
    assert "Sample Paper Title" in html
    assert "A great paper." in html
    assert "MIT" in html


def test_render_email_empty_list():
    html = render_email([])
    assert "No Papers Today" in html


def test_render_email_author_truncation():
    authors = [f"Author {i}" for i in range(10)]
    paper = make_sample_paper(authors=authors, score=7.0, tldr="ok")
    html = render_email([paper])
    assert "Author 0" in html
    assert "Author 1" in html
    assert "Author 2" in html
    assert "..." in html
    assert "Author 8" in html
    assert "Author 9" in html
    # Middle authors should be truncated
    assert "Author 5" not in html


def test_render_email_affiliation_truncation():
    affiliations = [f"Uni {i}" for i in range(8)]
    paper = make_sample_paper(affiliations=affiliations, score=7.0, tldr="ok")
    html = render_email([paper])
    assert "Uni 0" in html
    assert "Uni 4" in html
    assert "..." in html
    assert "Uni 7" not in html


def test_render_email_no_affiliations():
    paper = make_sample_paper(affiliations=None, score=7.0, tldr="ok")
    html = render_email([paper])
    assert "Unknown Affiliation" in html


def test_get_stars_low_score():
    assert get_stars(5.0) == ""
    assert get_stars(6.0) == ""


def test_get_stars_high_score():
    stars = get_stars(8.0)
    assert stars.count("full-star") == 5


def test_get_stars_mid_score():
    stars = get_stars(7.0)
    assert "star" in stars
    assert stars.count("full-star") + stars.count("half-star") > 0


def test_get_block_html_contains_all_fields():
    html = get_block_html("Title", "Auth", "3.5", "Summary", "http://pdf.url", "MIT")
    assert "Title" in html
    assert "Auth" in html
    assert "3.5" in html
    assert "Summary" in html
    assert "http://pdf.url" in html
    assert "MIT" in html


def test_get_empty_html():
    html = get_empty_html()
    assert "No Papers Today" in html


def test_cards_have_both_arxiv_and_pdf_links():
    from html.parser import HTMLParser
    class Links(HTMLParser):
        def __init__(self):
            super().__init__()
            self.links = []
        def handle_starttag(self, tag, attrs):
            if tag == 'a':
                self.links.append(dict(attrs)['href'])
    paper = make_sample_paper(score=7, tldr='A summary')
    paper.source = 'arxiv'
    paper.url = 'https://arxiv.org/abs/2611.12345v1'
    paper.pdf_url = 'https://arxiv.org/pdf/2611.12345v1'
    parser = Links()
    html = render_email([paper])
    parser.feed(html)
    assert parser.links == [paper.url, paper.pdf_url]
    assert '>arXiv v1</a>' in html and '>PDF</a>' in html


def test_article_link_survives_when_pdf_missing_and_content_is_escaped():
    paper = make_sample_paper(score=7, title='<script>bad</script>', tldr='<img src=x>')
    paper.url = 'https://arxiv.org/abs/2611.12345'
    paper.pdf_url = None
    html = render_email([paper])
    assert paper.url in html
    assert 'href="None"' not in html
    assert '<script>' not in html and '<img src=x>' not in html
    assert '&lt;script&gt;' in html


def test_card_uses_exact_pdf_version_when_article_link_is_unversioned():
    paper = make_sample_paper(score=7, tldr='Updated')
    paper.source = 'arxiv'
    paper.url = 'https://arxiv.org/abs/2611.12345'
    paper.pdf_url = 'https://arxiv.org/pdf/2611.12345v2'
    html = render_email([paper])
    assert 'href="https://arxiv.org/abs/2611.12345v2"' in html
    assert '>arXiv v2</a>' in html
