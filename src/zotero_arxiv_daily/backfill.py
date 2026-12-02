"""One-off approximate recovery; never changes the daily RSS pipeline.

The original submission timestamp is NOT the actual announcement timestamp.
Infer the ordinary announcement schedule and the following Beijing 06:00 run
after RSS refresh. Moderation delays, holidays, replacements and cross-list
changes cannot be reconstructed by this first-submission search.
"""
import html
import json
import os
import re
from datetime import date, datetime, time, timedelta
from email.utils import parsedate_to_datetime
from fnmatch import fnmatchcase
from pathlib import Path
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import feedparser
import hydra
import requests
from loguru import logger
from omegaconf import DictConfig
from time import sleep

from zotero_arxiv_daily.construct_email import render_email
from zotero_arxiv_daily.executor import Executor
from zotero_arxiv_daily.protocol import Paper
from zotero_arxiv_daily.retriever.arxiv_retriever import _retry_delay
from zotero_arxiv_daily.utils import send_email
from zotero_arxiv_daily.sent_history import SentHistory, arxiv_parts

API_URL = 'https://export.arxiv.org/api/query'
OAI_URL = 'https://oaipmh.arxiv.org/oai'
OAI_NS = {'o': 'http://www.openarchives.org/OAI/2.0/', 'a': 'http://arxiv.org/OAI/arXivRaw/'}
# This targeted mode is for subscriptions wholly inside the OAI physics group.
OAI_PHYSICS_ARCHIVES = {'astro-ph', 'cond-mat', 'gr-qc', 'hep-ex', 'hep-lat',
                       'hep-ph', 'hep-th', 'math-ph', 'nucl-ex', 'nucl-th', 'physics', 'quant-ph'}
PAGE_SIZE = 100
MAX_RESULTS = 20000
EASTERN = ZoneInfo('America/New_York')


def missed_dates(start: str, end: str, excluded: str) -> list[date]:
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if not 0 <= (last - first).days <= 90:
        raise ValueError('Backfill range must be between 1 and 91 days')
    skip = {date.fromisoformat(v.strip()) for v in excluded.split(',') if v.strip()}
    return [first + timedelta(days=i) for i in range((last-first).days+1)
            if first + timedelta(days=i) not in skip]


def inferred_run_date(submitted: datetime, *, afternoon: bool = False,
                      deferred_announcements: frozenset[date] = frozenset()) -> date:
    """Ordinary Eastern 14:00 cutoff -> announcement -> refreshed RSS -> 06:00 CST.

    Before-cutoff Friday submissions announce Sunday; after-cutoff Friday
    through before-cutoff Monday announce Monday. No Friday/Saturday postings.
    The 06:00 Beijing cron is BEFORE the same day's RSS refresh, so it reads
    the preceding refresh. Hence the run date is announcement date + 2 days.
    """
    eastern = submitted.astimezone(EASTERN)
    cutoff = eastern.date()
    if eastern.time() >= time(14):
        cutoff += timedelta(days=1)
    if cutoff.weekday() == 4:
        announcement = cutoff + timedelta(days=2)
    elif cutoff.weekday() == 5:
        announcement = cutoff + timedelta(days=2)
    elif cutoff.weekday() == 6:
        announcement = cutoff + timedelta(days=1)
    else:
        announcement = cutoff
    while announcement in deferred_announcements:
        announcement += timedelta(days=1)
        while announcement.weekday() in (4, 5):
            announcement += timedelta(days=1)
    # Beijing 14:17 is after Eastern midnight in both EST and EDT.
    return announcement + timedelta(days=1 if afternoon else 2)


def fetch_page(params: dict):
    for attempt in range(5):
        headers = {}
        try:
            response = requests.get(API_URL, params=params, timeout=(10, 90))
            headers = response.headers
            if 400 <= response.status_code < 500 and response.status_code not in {408, 429}:
                response.raise_for_status()
            if response.status_code >= 400:
                raise requests.RequestException(f'HTTP {response.status_code}')
            feed = feedparser.parse(response.content)
            if feed.get('bozo') or 'opensearch_totalresults' not in feed.feed:
                raise ValueError('Invalid arXiv API feed; refusing partial recovery')
            return feed
        except requests.HTTPError:
            raise
        except (requests.RequestException, ValueError) as exc:
            if attempt == 4:
                raise RuntimeError('Historical arXiv retrieval exhausted retries') from exc
            delay = _retry_delay(attempt, headers)
            logger.warning(f'Historical arXiv request failed ({type(exc).__name__}); retry in {delay:.0f}s')
            sleep(delay)
    raise AssertionError('unreachable')


def retrieve_candidates(config: DictConfig, days: list[date], *, afternoon: bool = False,
                        deferred_announcements: frozenset[date] = frozenset()) -> tuple[list[Paper], dict]:
    if not days:
        return [], {}
    categories = list(config.source.arxiv.category or [])
    if not categories or any(not re.fullmatch(r'[A-Za-z0-9.*-]+', c) for c in categories):
        raise ValueError('Backfill requires valid arXiv category names')
    # A full preceding week includes the weekend submission cutoff window.
    lower = min(days) - timedelta(days=7)
    upper = max(days)
    query = '(' + ' OR '.join(f'cat:{c}' for c in categories) + ')'
    query += f' AND submittedDate:[{lower:%Y%m%d}0000 TO {upper:%Y%m%d}2359]'
    target = set(days)
    candidates, metadata, seen = [], {}, set()
    offset, expected = 0, None
    include_cross = (config.source.arxiv.get('include_cross_list', False)
                     or config.source.arxiv.get('include_all_announce_types', False))
    while True:
        if offset:
            sleep(3)  # arXiv API asks for at least three seconds between requests.
        feed = fetch_page({'search_query': query, 'start': offset,
                           'max_results': PAGE_SIZE, 'sortBy': 'submittedDate',
                           'sortOrder': 'ascending'})
        total = int(feed.feed.opensearch_totalresults)
        if total > MAX_RESULTS:
            raise RuntimeError('Too many results; narrow the dates instead of silently truncating')
        if expected is None:
            expected = total
        elif total != expected:
            raise RuntimeError('arXiv result count changed during pagination; retry later')
        entries = feed.entries
        if not entries and offset < total:
            raise RuntimeError('Empty arXiv page before end; refusing incomplete email')
        for entry in entries:
            submitted = datetime.fromisoformat(entry.published.replace('Z', '+00:00'))
            run_day = inferred_run_date(submitted, afternoon=afternoon,
                                        deferred_announcements=deferred_announcements)
            if run_day not in target:
                continue
            primary = entry.get('arxiv_primary_category', {}).get('term', '')
            if not include_cross and primary not in categories:
                continue
            paper_id = entry.id.rsplit('/abs/', 1)[-1]
            if paper_id in seen:
                continue
            seen.add(paper_id)
            url = f'https://arxiv.org/abs/{paper_id}'
            paper = Paper(source='arxiv', title=' '.join(entry.title.split()),
                          authors=[a.name for a in entry.authors],
                          abstract=' '.join(entry.summary.split()), url=url,
                          pdf_url=f'https://arxiv.org/pdf/{paper_id}')
            candidates.append(paper)
            metadata[url] = {'original_submission_utc': submitted.isoformat(),
                             'estimated_missed_run_date': run_day.isoformat()}
        offset += len(entries)
        logger.info(f'Historical pages processed: {offset}/{total}; candidates: {len(candidates)}')
        if offset >= total:
            break
    return candidates, metadata


def select_recommendations(papers: list[Paper], limit: int) -> list[Paper]:
    if limit == -1:
        return papers
    if limit < 0:
        raise ValueError('max_paper_num must be -1 or nonnegative')
    return papers[:limit]


def fetch_oai_page(session, params):
    for attempt in range(5):
        headers = {}
        try:
            with session.get(OAI_URL, params=params, timeout=(20, 90), stream=True) as response:
                headers = response.headers
                if response.status_code in (408, 429) or response.status_code >= 500:
                    raise requests.RequestException(f'HTTP {response.status_code}')
                response.raise_for_status()
                data = bytearray()
                for chunk in response.iter_content(64 * 1024):
                    data.extend(chunk)
                    if len(data) > 32 * 1024 * 1024:
                        raise ValueError('arXiv OAI page exceeds 32 MiB')
                return ElementTree.fromstring(data)
        except requests.HTTPError:
            raise
        except (requests.RequestException, ElementTree.ParseError) as exc:
            if attempt == 4:
                raise RuntimeError('Historical OAI retrieval exhausted retries') from exc
            delay = max(3, _retry_delay(attempt, headers))
            logger.warning(f'Historical OAI request failed ({type(exc).__name__}); retry in {delay:.0f}s')
            sleep(delay)


def retrieve_oai_candidates(config: DictConfig, days: list[date], deferred_announcements):
    # OAI datestamps are metadata modification dates, not submission dates.
    # Read forward from before the first target batch, then filter actual
    # version timestamps locally. arXivRaw carries text for the latest version.
    if (max(days) - min(days)).days > 31:
        raise ValueError('OAI catch-up supports a date span of at most 32 days')
    categories = list(config.source.arxiv.category or [])
    if not categories or any(not re.fullmatch(r'[A-Za-z0-9.*-]+', c)
                             or c.split('.', 1)[0].split('*', 1)[0] not in OAI_PHYSICS_ARCHIVES
                             or ('.' not in c and '*' in c) for c in categories):
        raise ValueError('OAI catch-up requires subscriptions within the physics group')
    include_cross = (config.source.arxiv.get('include_cross_list', False)
                     or config.source.arxiv.get('include_all_announce_types', False))
    lower = (min(days) - timedelta(days=2)).isoformat()
    params = {'verb': 'ListRecords', 'metadataPrefix': 'arXivRaw', 'set': 'physics', 'from': lower}
    target, candidates, metadata, tokens = set(days), [], {}, set()
    with requests.Session() as session:
        for page in range(30):
            if page:
                sleep(3)
            root = fetch_oai_page(session, params)
            errors = root.findall('o:error', OAI_NS)
            if errors:
                if page == 0 and [e.get('code') for e in errors] == ['noRecordsMatch']:
                    return [], {}
                raise RuntimeError('arXiv OAI returned an error; refusing partial recovery')
            listing = root.find('o:ListRecords', OAI_NS)
            if listing is None:
                raise ValueError('Invalid arXiv OAI response')
            for record in listing.findall('o:record', OAI_NS):
                header = record.find('o:header', OAI_NS)
                if header is not None and header.get('status') == 'deleted':
                    continue
                item = record.find('o:metadata/a:arXivRaw', OAI_NS)
                if item is None:
                    raise ValueError('Unexpected arXiv OAI metadata format')
                subjects = (item.findtext('a:categories', '', OAI_NS) or '').split()
                if not any(fnmatchcase(subject, pattern) for pattern in categories
                           for subject in (subjects if include_cross else subjects[:1])):
                    continue
                versions = item.findall('a:version', OAI_NS)
                if not versions or any(not re.fullmatch(r'v[1-9]\d*', v.get('version', '')) for v in versions):
                    raise ValueError('Missing or invalid exact arXiv version')
                latest = max(versions, key=lambda v: int(v.get('version')[1:]))
                submitted = parsedate_to_datetime(latest.findtext('a:date', '', OAI_NS))
                if submitted.utcoffset() is None:
                    raise ValueError('Missing time zone for arXiv version timestamp')
                run_day = inferred_run_date(submitted, afternoon=True, deferred_announcements=deferred_announcements)
                if run_day not in target:
                    continue
                exact_id = item.findtext('a:id', '', OAI_NS) + latest.get('version')
                url = f'https://arxiv.org/abs/{exact_id}'
                if arxiv_parts(url) is None:
                    raise ValueError('Invalid arXiv paper identifier')
                if url in metadata:
                    continue
                title = ' '.join(item.findtext('a:title', '', OAI_NS).split())
                abstract = ' '.join(item.findtext('a:abstract', '', OAI_NS).split())
                if not title or not abstract:
                    continue
                authors = ' '.join(item.findtext('a:authors', '', OAI_NS).split())
                candidates.append(Paper(source='arxiv', title=title, authors=[authors] if authors else [],
                                        abstract=abstract, url=url, pdf_url=f'https://arxiv.org/pdf/{exact_id}'))
                metadata[url] = {'estimated_missed_run_date': run_day.isoformat()}
            logger.info(f'Historical OAI pages processed: {page + 1}; candidates: {len(candidates)}')
            if (token := (listing.findtext('o:resumptionToken', '', OAI_NS) or '').strip()):
                if token in tokens:
                    raise RuntimeError('Repeated arXiv OAI cursor; refusing partial recovery')
                tokens.add(token)
                params = {'verb': 'ListRecords', 'resumptionToken': token}
            else:
                return candidates, metadata
    raise RuntimeError('Too many arXiv OAI pages; refusing partial recovery')


def run_per_date(config: DictConfig, days: list[date], history: SentHistory):
    deferred = frozenset(date.fromisoformat(v.strip()) for v in
                         os.environ.get('BACKFILL_DEFERRED', '').split(',') if v.strip())
    report = {'approximate': True, 'mode': 'per_date', 'dates': {}}
    report_path = Path('outputs/backfill/report.json')
    report_path.parent.mkdir(parents=True, exist_ok=True)

    def record(day, status, selected=()):
        report['dates'][day] = {'status': status, 'selected_count': len(selected),
                                'papers': [{'title': p.title, 'url': p.url} for p in selected]}
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')

    outstanding = []
    for day in days:
        day_label = day.isoformat()
        if history.has_delivery('arxiv-catch-up:' + day_label):
            record(day_label, 'already_sent_or_reserved')
        else:
            outstanding.append(day)
    if not outstanding:
        return
    source = os.environ.get('BACKFILL_SOURCE') or 'search'
    if source == 'oai_physics':
        candidates, metadata = retrieve_oai_candidates(config, outstanding, deferred)
    elif source == 'search':
        candidates, metadata = retrieve_candidates(config, outstanding, afternoon=True,
                                                   deferred_announcements=deferred)
    else:
        raise ValueError('Unknown historical metadata source')
    by_day = {d.isoformat(): [] for d in outstanding}
    for paper in history.filter_new(candidates):
        by_day[metadata[paper.url]['estimated_missed_run_date']].append(paper)

    executor = None
    for day_label, papers in by_day.items():
        if not papers:
            record(day_label, 'no_unseen_papers')
            continue
        if executor is None:
            executor = Executor(config)
            corpus = executor.filter_corpus(executor.fetch_zotero_corpus())
            if not corpus:
                raise RuntimeError('No Zotero corpus remains; no catch-up email sent')
        ranked = executor.reranker.rerank(papers, corpus)
        selected = select_recommendations(ranked, int(config.executor.max_paper_num))
        if not selected:
            record(day_label, 'no_recommendations')
            continue
        for paper in selected:
            paper.generate_tldr(executor.openai_client, config.llm)
        notice = (f'<p>Historical catch-up for {day_label} (Beijing time), '
                  f'{len(selected)} recommendations.</p>'
                  '<p>Dates are estimated from submission timestamps and the arXiv '
                  'announcement schedule. Summaries use abstracts only. Revisions from the original '
                  'daily feed cannot be fully reconstructed.</p>')
        content = render_email(selected).replace('<body>', '<body>' + notice, 1)
        history.reserve(selected, delivery_key='arxiv-catch-up:' + day_label)
        record(day_label, 'reserved', selected)
        send_email(config, content, subject=f'arXiv catch-up {day_label} (approximate)')
        history.mark_sent(selected)
        record(day_label, 'sent', selected)
        logger.info(f'Catch-up email sent for {day_label}; selected {len(selected)} papers')


def run_backfill(config: DictConfig):
    history = SentHistory.from_config(config)
    start, end = os.environ['BACKFILL_START'], os.environ['BACKFILL_END']
    excluded = os.environ.get('BACKFILL_EXCLUDE', '')
    days = missed_dates(start, end, excluded)
    if not days:
        raise ValueError('No missed dates selected')
    if os.environ.get('BACKFILL_PER_DATE') == 'true':
        if history is None or not history.path.is_file():
            raise RuntimeError('Per-date catch-up requires the existing shared sent history')
        return run_per_date(config, days, history)
    candidates, metadata = retrieve_candidates(config, days)
    retrieved_count = len(candidates)
    if history:
        candidates = history.filter_new(candidates)
    executor = Executor(config)
    corpus = executor.filter_corpus(executor.fetch_zotero_corpus())
    if not corpus:
        raise RuntimeError('No Zotero corpus remains; no catch-up email sent')
    ranked = executor.reranker.rerank(candidates, corpus) if candidates else []
    selected = select_recommendations(ranked, int(config.executor.max_paper_num))
    # Historical catch-up uses abstracts only: no bulk full-text download and
    # no guessed affiliations. Only selected papers go to the configured LLM.
    for paper in selected:
        paper.generate_tldr(executor.openai_client, config.llm)
    report = {'start': start, 'end': end, 'missed_run_dates': [d.isoformat() for d in days],
              'excluded_successful_dates': excluded, 'approximate': True,
              'candidate_count': len(candidates), 'selected_count': len(selected),
              'retrieved_count': retrieved_count,
              'scope': 'first submissions; inferred schedule; abstracts only; revisions not recovered',
              'papers': [{'title': p.title, 'url': p.url, 'score': float(p.score),
                          **metadata[p.url]} for p in ranked]}
    path = Path('outputs/backfill/report.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    notice = (f'<p>Historical catch-up: {html.escape(start)} to {html.escape(end)}. '
              f'{len(days)} missed run dates; {len(candidates)} candidates; {len(selected)} recommendations.</p>'
              '<p>Approximate recovery from original submission timestamps and normal arXiv schedule. '
              'Successful run dates were excluded by estimate. Moderation delays, holidays, revisions '
              'and historical cross-list changes may cause omissions or duplicates. '
              'Summaries use abstracts only; the original daily configuration is unchanged.</p>')
    content = render_email(selected)
    content = content.replace('<body>', '<body>' + notice, 1)
    if history:
        history.reserve(selected)
    send_email(config, content, subject=f'arXiv catch-up {start} to {end} (approximate)')
    if history:
        history.mark_sent(selected)
    logger.info(f'Catch-up email sent successfully; selected {len(selected)} papers')


@hydra.main(version_base=None, config_path='../../config', config_name='default')
def main(config: DictConfig):
    run_backfill(config)


if __name__ == '__main__':
    main()
