from datetime import date, datetime
from types import SimpleNamespace

import pytest
from zotero_arxiv_daily import backfill as b


def test_missed_dates():
    dates = b.missed_dates('2026-09-12', '2026-10-06',
                          '2026-09-13,2026-09-14,2026-09-19,2026-09-20,2026-09-21,2026-09-22')
    assert len(dates) == 19
    assert date(2026, 9, 22) not in dates
    assert dates[-1] == date(2026, 10, 6)


@pytest.mark.parametrize('start,end', [('2026-10-06','2026-09-12'),
                                      ('2026-01-01','2026-10-06')])
def test_invalid_range(start, end):
    with pytest.raises(ValueError):
        b.missed_dates(start, end, '')


@pytest.mark.parametrize('timestamp,expected', [
    ('2026-09-10T17:59:00+00:00', '2026-09-12'),  # Thu before 14:00 EDT
    ('2026-09-10T18:00:00+00:00', '2026-09-15'),  # Thu after cutoff -> Sun -> Tue
    ('2026-09-11T17:59:00+00:00', '2026-09-15'),
    ('2026-09-11T18:00:00+00:00', '2026-09-16'),  # Fri after cutoff -> Mon -> Wed
    ('2026-09-13T12:00:00+00:00', '2026-09-16'),
    ('2026-09-14T17:59:00+00:00', '2026-09-16'),
    ('2026-09-14T18:00:00+00:00', '2026-09-17'),
    ('2026-01-06T18:59:00+00:00', '2026-01-08'),  # winter EST, cutoff 19 UTC
])
def test_inferred_schedule(timestamp, expected):
    assert b.inferred_run_date(datetime.fromisoformat(timestamp)) == date.fromisoformat(expected)


def test_afternoon_schedule_defers_thanksgiving_batch():
    deferred = frozenset({date(2026, 11, 26)})
    for timestamp in ('2026-11-25T19:00:00+00:00', '2026-11-27T18:59:00+00:00'):
        assert b.inferred_run_date(datetime.fromisoformat(timestamp), afternoon=True,
                                   deferred_announcements=deferred) == date(2026, 11, 30)
    assert b.inferred_run_date(datetime.fromisoformat('2026-11-27T19:00:00+00:00'),
                               afternoon=True, deferred_announcements=deferred) == date(2026, 12, 1)


def test_limits():
    assert b.select_recommendations([1, 2, 3], -1) == [1, 2, 3]
    assert b.select_recommendations([1, 2, 3], 1) == [1]
    assert b.select_recommendations([1], 0) == []
    with pytest.raises(ValueError):
        b.select_recommendations([], -2)


def entry(id='2609.12345v1', published='2026-09-10T12:00:00Z'):
    return SimpleNamespace(id=f'http://arxiv.org/abs/{id}', published=published,
                           title='A  paper', summary='An abstract',
                           authors=[SimpleNamespace(name='Author')],
                           get=lambda key, default=None: {'term': 'cs.AI'} if key == 'arxiv_primary_category' else default)


def test_retrieval_filters_dates_and_deduplicates(config, monkeypatch):
    calls = []
    def fetch(params):
        calls.append(params)
        return SimpleNamespace(feed=SimpleNamespace(opensearch_totalresults='3'),
                               entries=[entry(), entry(), entry('2609.45678', '2026-09-14T12:00:00Z')])
    monkeypatch.setattr(b, 'fetch_page', fetch)
    papers, metadata = b.retrieve_candidates(config, [date(2026, 9, 12)])
    assert len(papers) == 1
    assert papers[0].url == 'https://arxiv.org/abs/2609.12345v1'
    assert papers[0].full_text is None
    assert metadata[papers[0].url]['estimated_missed_run_date'] == '2026-09-12'
    assert 'cat:cs.AI OR cat:cs.CV' in calls[0]['search_query']


def test_incomplete_page_fails(config, monkeypatch):
    monkeypatch.setattr(b, 'fetch_page', lambda params: SimpleNamespace(
        feed=SimpleNamespace(opensearch_totalresults='5'), entries=[]))
    with pytest.raises(RuntimeError, match='Empty arXiv page'):
        b.retrieve_candidates(config, [date(2026, 9, 12)])


def test_oai_filters_subjects_uses_exact_latest_versions_and_paginates(config, monkeypatch):
    config.source.arxiv.category = ['quant-ph']
    config.source.arxiv.include_all_announce_types = True

    def record(identifier, categories, timestamp='Wed, 25 Nov 2026 19:00:00 GMT'):
        return f'''<record><header/><metadata><arXivRaw xmlns="http://arxiv.org/OAI/arXivRaw/">
        <id>{identifier}</id><version version="v1"><date>Mon, 13 Jul 2026 13:00:00 GMT</date></version>
        <version version="v2"><date>{timestamp}</date></version><categories>{categories}</categories>
        <title>Public paper</title><authors>First Author, Second Author</authors><abstract>Public abstract</abstract>
        </arXivRaw></metadata></record>'''

    def page(body):
        return b.ElementTree.fromstring('<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
                                        f'<ListRecords>{body}</ListRecords></OAI-PMH>')

    good = record('2611.55555', 'cond-mat.str-el quant-ph')
    pages = iter([page(good + record('2611.55556', 'astro-ph') + '<resumptionToken>cursor</resumptionToken>'),
                  page(good + record('2611.55557', 'quant-ph', 'Wed, 18 Nov 2026 19:00:00 GMT')
                       + '<record><header status="deleted"/></record>')])
    calls = []
    monkeypatch.setattr(b, 'fetch_oai_page', lambda session, params: (calls.append(params), next(pages))[1])
    monkeypatch.setattr(b, 'sleep', lambda seconds: None)
    papers, meta = b.retrieve_oai_candidates(config, [date(2026, 11, 30)], {date(2026, 11, 26)})
    expected = 'https://arxiv.org/abs/2611.55555v2'
    assert [p.url for p in papers] == [expected]
    assert papers[0].pdf_url == 'https://arxiv.org/pdf/2611.55555v2'
    assert meta[expected]['estimated_missed_run_date'] == '2026-11-30'
    assert calls[0]['set'] == 'physics'
    assert calls[1] == {'verb': 'ListRecords', 'resumptionToken': 'cursor'}


def test_retry_http_429(monkeypatch):
    replies = iter([SimpleNamespace(status_code=429, headers={'Retry-After': '42'}),
                    SimpleNamespace(status_code=200, headers={}, content=b'feed')])
    monkeypatch.setattr(b.requests, 'get', lambda *args, **kwargs: next(replies))
    delays = []
    monkeypatch.setattr(b, 'sleep', delays.append)
    # Real feedparser objects support get() and attribute/dict access.
    parsed = b.feedparser.FeedParserDict(feed={'opensearch_totalresults': '0'}, entries=[])
    monkeypatch.setattr(b.feedparser, 'parse', lambda content: parsed)
    assert b.fetch_page({}) is parsed
    assert len(delays) == 1 and delays[0] >= 42


def test_backfill_sends_once_and_report_has_no_corpus(config, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('BACKFILL_START', '2026-09-12')
    monkeypatch.setenv('BACKFILL_END', '2026-09-12')
    monkeypatch.setenv('BACKFILL_EXCLUDE', '')
    p = b.Paper('arxiv', 'Public paper', ['Author'], 'Public abstract', 'https://arxiv.org/abs/2609.12345')
    p.score = 1.5
    monkeypatch.setattr(b, 'retrieve_candidates', lambda config, days: ([p], {p.url: {}}))
    fake = SimpleNamespace(fetch_zotero_corpus=lambda: ['PRIVATE CORPUS'],
                           filter_corpus=lambda corpus: corpus,
                           reranker=SimpleNamespace(rerank=lambda papers, corpus: papers),
                           openai_client=None)
    monkeypatch.setattr(b, 'Executor', lambda cfg: fake)
    monkeypatch.setattr(b.Paper, 'generate_tldr', lambda *args: None)
    sent = []
    monkeypatch.setattr(b, 'send_email', lambda config, content, subject: sent.append((content, subject)))
    b.run_backfill(config)
    assert len(sent) == 1
    assert 'approximate' in sent[0][1]
    report = (tmp_path / 'outputs/backfill/report.json').read_text()
    assert 'PRIVATE CORPUS' not in report
    assert 'selected_count' in report


def test_backfill_shares_daily_history_before_llm(config, monkeypatch, tmp_path):
    from zotero_arxiv_daily.sent_history import SentHistory
    config.executor.deduplicate_sent = True
    config.executor.sent_history_path = str(tmp_path/'history.json')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('BACKFILL_START', '2026-11-10')
    monkeypatch.setenv('BACKFILL_END', '2026-11-11')
    monkeypatch.setenv('BACKFILL_EXCLUDE', '')
    old = b.Paper('arxiv','Old',['Author'],'Abstract','https://arxiv.org/abs/2611.00001v1',score=8)
    new = b.Paper('arxiv','New',['Author'],'Abstract','https://arxiv.org/abs/2611.00002v1',score=7)
    history = SentHistory(config.executor.sent_history_path)
    history.reserve([old])
    history.mark_sent([old])
    monkeypatch.setattr(b, 'retrieve_candidates', lambda cfg, days: ([old,new], {old.url:{},new.url:{}}))
    fake = SimpleNamespace(fetch_zotero_corpus=lambda:['private'],filter_corpus=lambda c:c,
                           reranker=SimpleNamespace(rerank=lambda p,c:p),openai_client=None)
    monkeypatch.setattr(b,'Executor',lambda cfg:fake)
    generated, sent = [], []
    monkeypatch.setattr(b.Paper,'generate_tldr',lambda self,*args:generated.append(self.url))
    monkeypatch.setattr(b,'send_email',lambda *args,**kwargs:sent.append(True))
    b.run_backfill(config)
    assert generated == [new.url] and len(sent)==1
    assert SentHistory(config.executor.sent_history_path).filter_new([old,new]) == []


@pytest.mark.parametrize('failed_mail', [False, True])
def test_per_date_mail_skip_empty_deduplicate_and_resume(config, monkeypatch, tmp_path, failed_mail):
    import json

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('BACKFILL_START', '2026-11-21')
    monkeypatch.setenv('BACKFILL_END', '2026-11-24')
    monkeypatch.setenv('BACKFILL_PER_DATE', 'true')
    monkeypatch.setenv('BACKFILL_DEFERRED', '2026-11-26')
    config.executor.deduplicate_sent = True
    config.executor.sent_history_path = str(tmp_path/'history.json')
    config.executor.max_paper_num = 1

    def paper(identifier):
        return b.Paper('arxiv', identifier, ['Author'], 'Abstract', f'https://arxiv.org/abs/{identifier}')

    old, revision, extra, other = map(paper, ('2611.11111v1', '2611.11111v2', '2611.22222v1', '2611.33333v1'))
    history = b.SentHistory(config.executor.sent_history_path)
    history.reserve([old])
    history.mark_sent([old])

    def fetch(cfg, days, *, afternoon, deferred_announcements):
        assert afternoon and deferred_announcements == {date(2026, 11, 26)}
        assignments = [(old, '2026-11-21'), (revision, '2026-11-21'), (revision, '2026-11-21'),
                       (extra, '2026-11-21'), (other, '2026-11-24')]
        targeted = [(p, d) for p, d in assignments if date.fromisoformat(d) in days]
        return [p for p, _ in targeted], {p.url: {'estimated_missed_run_date': d} for p, d in targeted}

    fake = SimpleNamespace(fetch_zotero_corpus=lambda: ['private'], filter_corpus=lambda c: c,
                           reranker=SimpleNamespace(rerank=lambda p,c:p), openai_client=None)
    monkeypatch.setattr(b, 'Executor', lambda cfg: fake)
    monkeypatch.setattr(b, 'retrieve_candidates', fetch)
    summarized, sent = [], []
    monkeypatch.setattr(b.Paper, 'generate_tldr', lambda self,*args: summarized.append(self.url))

    def send(cfg, content, subject):
        sent.append(subject)
        if failed_mail and '2026-11-21' in subject:
            raise OSError('uncertain SMTP result')

    monkeypatch.setattr(b, 'send_email', send)
    if failed_mail:
        with pytest.raises(OSError, match='uncertain SMTP result'):
            b.run_backfill(config)
        report = json.loads((tmp_path/'outputs/backfill/report.json').read_text(encoding='utf-8'))
        assert report['dates']['2026-11-21']['status'] == 'reserved'
    else:
        b.run_backfill(config)
    b.run_backfill(config)
    assert sent == ['arXiv catch-up 2026-11-21 (approximate)', 'arXiv catch-up 2026-11-24 (approximate)']
    assert summarized == [revision.url, other.url]
    report = json.loads((tmp_path/'outputs/backfill/report.json').read_text(encoding='utf-8'))
    assert report['dates']['2026-11-21']['status'] == 'already_sent_or_reserved'
    assert report['dates']['2026-11-22']['status'] == 'no_unseen_papers'
