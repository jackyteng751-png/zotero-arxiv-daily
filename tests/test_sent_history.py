import json
from types import SimpleNamespace

import pytest

from zotero_arxiv_daily.protocol import Paper
from zotero_arxiv_daily.sent_history import SentHistory, paper_hash, paper_identity


def paper(url='https://arxiv.org/abs/2611.01234v1'):
    return Paper('arxiv', 'A paper', ['Author'], 'Abstract', url)


@pytest.mark.parametrize('url', [
    'https://arxiv.org/abs/2611.01234v1', 'http://arxiv.org/abs/2611.01234v9',
    'https://export.arxiv.org/pdf/2611.01234v2.pdf',
    'https://arxiv.org/html/2611.01234v3', 'oai:arXiv.org:2611.01234v4',
    'https://arxiv.org/abs/2611.01234?context=quant-ph#section',
])
def test_versions_and_link_forms_have_one_identity(url):
    assert paper_identity(paper(url)) == 'arxiv:2611.01234'
    assert paper_hash(paper(url)) == paper_hash(paper())


def test_legacy_identifier():
    assert paper_identity(paper('https://arxiv.org/abs/cond-mat/0301234v2')) == 'arxiv:cond-mat/0301234'


def test_unknown_arxiv_identifier_is_not_guessed():
    with pytest.raises(ValueError):
        paper_hash(paper('https://example.com/unrelated'))


def test_same_batch_and_cross_run_deduplication(tmp_path):
    path = tmp_path / 'history.json'
    first = SentHistory(path)
    p = paper()
    other_version = paper('https://arxiv.org/pdf/2611.01234v3.pdf')
    assert first.filter_new([p, other_version]) == [p]
    first.reserve([p])
    # A crash/uncertain SMTP result must not silently cause another send.
    assert SentHistory(path).filter_new([other_version]) == []
    first.mark_sent([p])
    assert SentHistory(path).filter_new([other_version]) == []
    assert json.loads(path.read_text())['papers'][paper_hash(p)]['status'] == 'sent'


def test_history_contains_no_titles_urls_or_email_addresses(tmp_path):
    history = SentHistory(tmp_path / 'history.json')
    history.reserve([paper()])
    raw = history.path.read_text()
    assert 'A paper' not in raw and 'arxiv.org' not in raw and '@' not in raw


def test_re_reserving_or_duplicate_batch_is_rejected(tmp_path):
    history = SentHistory(tmp_path / 'history.json')
    with pytest.raises(RuntimeError):
        history.reserve([paper(), paper()])
    history.reserve([paper()])
    with pytest.raises(RuntimeError):
        history.reserve([paper()])


def test_corrupt_history_is_not_reset(tmp_path):
    path = tmp_path / 'history.json'
    path.write_text('{broken')
    with pytest.raises(ValueError):
        SentHistory(path)
    path.write_text('{"schema_version": 999, "papers": {}}')
    with pytest.raises(ValueError):
        SentHistory(path)


def test_required_history_missing_fails_closed(config, monkeypatch, tmp_path):
    config.executor.deduplicate_sent = True
    monkeypatch.setenv('SENT_HISTORY_REQUIRED', 'true')
    monkeypatch.setenv('SENT_HISTORY_PATH', str(tmp_path / 'missing.json'))
    with pytest.raises(RuntimeError):
        SentHistory.from_config(config)


def test_non_main_cloud_send_is_blocked(config, monkeypatch, tmp_path):
    config.executor.deduplicate_sent = True
    monkeypatch.setenv('SENT_HISTORY_REQUIRED', 'true')
    monkeypatch.setenv('GITHUB_REF', 'refs/heads/feature/test')
    monkeypatch.setenv('SENT_HISTORY_PATH', str(tmp_path/'history.json'))
    with pytest.raises(RuntimeError, match='main-only'):
        SentHistory.from_config(config)


def test_executor_filters_before_ranking_and_fills_from_unseen(config, monkeypatch, tmp_path):
    from zotero_arxiv_daily.executor import Executor
    config.executor.deduplicate_sent = True
    config.executor.sent_history_path = str(tmp_path / 'history.json')
    config.executor.max_paper_num = 1
    config.executor.send_empty = False
    first = paper()
    version = paper('https://arxiv.org/abs/2611.01234v2')
    second = paper('https://arxiv.org/abs/2611.05678v1')
    rankings, generated, sent = [], [], []
    def rank(candidates, corpus):
        rankings.append(list(candidates))
        return candidates
    executor = SimpleNamespace(config=config, fetch_zotero_corpus=lambda: ['corpus'],
        filter_corpus=lambda c: c, retrievers={'arxiv': SimpleNamespace(retrieve_papers=lambda: [first, version, second])},
        reranker=SimpleNamespace(rerank=rank), openai_client=None)
    monkeypatch.setattr(Paper, 'generate_tldr', lambda self, *args: generated.append(self.url))
    monkeypatch.setattr(Paper, 'generate_affiliations', lambda *args: None)
    monkeypatch.setattr('zotero_arxiv_daily.executor.send_email', lambda cfg, body: sent.append(body))
    Executor.run(executor)
    Executor.run(executor)
    Executor.run(executor)
    assert rankings == [[first, second], [second]]
    assert generated == [first.url, second.url]
    assert len(sent) == 2


def test_smtp_failure_keeps_pending_record(config, monkeypatch, tmp_path):
    from zotero_arxiv_daily.executor import Executor
    config.executor.deduplicate_sent = True
    config.executor.sent_history_path = str(tmp_path / 'history.json')
    config.executor.send_empty = False
    p = paper()
    executor = SimpleNamespace(config=config, fetch_zotero_corpus=lambda: ['corpus'],
        filter_corpus=lambda c: c, retrievers={'arxiv': SimpleNamespace(retrieve_papers=lambda: [p])},
        reranker=SimpleNamespace(rerank=lambda p, c: p), openai_client=None)
    monkeypatch.setattr(Paper, 'generate_tldr', lambda *args: None)
    monkeypatch.setattr(Paper, 'generate_affiliations', lambda *args: None)
    calls = []
    def uncertain_send(*args):
        calls.append(True)
        raise RuntimeError('SMTP outcome uncertain')
    monkeypatch.setattr('zotero_arxiv_daily.executor.send_email', uncertain_send)
    with pytest.raises(RuntimeError):
        Executor.run(executor)
    Executor.run(executor)
    assert len(calls) == 1
    history = SentHistory(config.executor.sent_history_path)
    assert history.data['papers'][paper_hash(p)]['status'] == 'pending'
