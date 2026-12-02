"""Shared delivery history. arXiv hashes identify an exact paper version.

Reserve before SMTP, then confirm after SMTP returns. An uncertain send stays
reserved rather than being silently resent. All mail workflows serialize on
the same concurrency group and restore/upload a rolling history artifact.
"""
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

from loguru import logger

ARXIV_ID = re.compile(r'(\d{4}\.\d{4,5}|[a-z][a-z0-9.-]*/\d{7})(v[1-9]\d*)?', re.I)
LEGACY_SEED = Path(__file__).resolve().parents[2] / 'config/sent_history_seed.json'


def arxiv_parts(url: str):
    parsed = urlsplit(url)
    host = (parsed.hostname or '').lower()
    identifier = ''
    if url.lower().startswith('oai:arxiv.org:'):
        identifier = url.split(':', 2)[-1]
    elif host in {'arxiv.org', 'www.arxiv.org', 'export.arxiv.org', 'rss.arxiv.org'}:
        identifier = re.sub(r'^/(?:abs|pdf|html|src)/', '', unquote(parsed.path))
        identifier = identifier.removesuffix('.pdf').rstrip('/')
    match = ARXIV_ID.fullmatch(identifier)
    if match:
        return match.group(1).lower(), (match.group(2) or '').lower()
    return None


def paper_identity(paper) -> str:
    row = paper if isinstance(paper, dict) else vars(paper)
    source = row.get('source', 'arxiv').lower()
    url = row.get('url', '')
    parts = arxiv_parts(url)
    if parts:
        base, version = parts
        pdf_parts = arxiv_parts(row.get('pdf_url') or '')
        if pdf_parts:
            if pdf_parts[0] != base or (version and pdf_parts[1] and version != pdf_parts[1]):
                raise ValueError('Conflicting arXiv paper/version links')
            version = version or pdf_parts[1]
        if not version:
            raise ValueError('An exact arXiv version is required; do not guess from an unversioned link')
        return 'arxiv:' + base + version
    if source == 'arxiv':
        raise ValueError('Cannot identify an arXiv paper safely for deduplication')
    parsed = urlsplit(url)
    host = (parsed.hostname or '').lower()
    if parsed.scheme not in {'http', 'https'} or not host:
        raise ValueError('A stable paper URL is required for deduplication')
    return source + ':' + urlunsplit(('https', parsed.netloc.lower(), parsed.path.rstrip('/'), parsed.query, ''))


def paper_hash(paper) -> str:
    return hashlib.sha256(paper_identity(paper).encode('utf-8')).hexdigest()


class SentHistory:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding='utf-8'))
        else:
            self.data = {'schema_version': 2, 'papers': {}}
        self.validate_data(self.data, allow_legacy=True)
        if self.data.get('schema_version') == 1:
            seed = json.loads(LEGACY_SEED.read_text(encoding='utf-8'))
            self.data = self.migrate_legacy(self.data, seed)
        self.validate_data(self.data)

    @staticmethod
    def validate_data(data, allow_legacy=False):
        versions = {1, 2} if allow_legacy else {2}
        if (not isinstance(data, dict) or data.get('schema_version') not in versions or not isinstance(data.get('papers'), dict)
            or any(not re.fullmatch(r'[a-f0-9]{64}', key)
                   or not isinstance(record, dict) or record.get('status') not in {'sent', 'pending'}
                   for key, record in data['papers'].items())):
            raise ValueError('Invalid sent history; do not silently reset it')

    @staticmethod
    def migrate_legacy(data, seed):
        SentHistory.validate_data(data, allow_legacy=True)
        if data['schema_version'] == 2:
            return data
        SentHistory.validate_data(seed)
        aliases = seed.get('legacy_aliases', {})
        if any(key not in aliases for key in data['papers']):
            raise ValueError('Legacy history lacks exact version mappings; manual reconciliation required')
        records = {aliases[key]: dict(record) for key, record in data['papers'].items()}
        if len(records) != len(data['papers']):
            raise ValueError('Ambiguous legacy history migration')
        migrated = {**data, 'schema_version': 2, 'papers': records}
        SentHistory.validate_data(migrated)
        return migrated

    @classmethod
    def from_config(cls, config):
        if not config.executor.get('deduplicate_sent', True):
            return None
        path = os.environ.get('SENT_HISTORY_PATH') or config.executor.get(
            'sent_history_path', 'outputs/sent-paper-history.json')
        if (os.environ.get('SENT_HISTORY_REQUIRED') == 'true'
            and os.environ.get('GITHUB_REF', 'refs/heads/main') != 'refs/heads/main'):
            raise RuntimeError('Shared-history delivery is main-only; use offline tests on other branches')
        if os.environ.get('SENT_HISTORY_REQUIRED') == 'true' and not Path(path).exists():
            raise RuntimeError('Shared sent history is missing; refusing to send without it')
        return cls(path)

    def filter_new(self, papers: list) -> list:
        seen = set(self.data['papers'])
        result = []
        for paper in papers:
            key = paper_hash(paper)
            if key not in seen:
                result.append(paper)
                seen.add(key)
        logger.info(f'Delivery deduplication: {len(papers)} candidates, {len(result)} unseen')
        return result

    def has_delivery(self, delivery_key: str) -> bool:
        return any(record.get('delivery_key') == delivery_key for record in self.data['papers'].values())

    def reserve(self, papers: list, *, delivery_key: str | None = None):
        if not papers:
            return
        keys = [paper_hash(p) for p in papers]
        if ((delivery_key is not None and self.has_delivery(delivery_key))
                or len(keys) != len(set(keys)) or any(k in self.data['papers'] for k in keys)):
            raise RuntimeError('Paper already sent or reserved; refusing a duplicate email')
        now = datetime.now(timezone.utc).isoformat()
        for key in keys:
            self.data['papers'][key] = {'status': 'pending', 'reserved_at': now,
                                        'run_id': os.environ.get('GITHUB_RUN_ID')}
            if delivery_key is not None:
                self.data['papers'][key]['delivery_key'] = delivery_key
        self._save('reserve delivery')

    def mark_sent(self, papers: list):
        if not papers:
            return
        now = datetime.now(timezone.utc).isoformat()
        for paper in papers:
            key = paper_hash(paper)
            if self.data['papers'].get(key, {}).get('status') != 'pending':
                raise RuntimeError('Cannot confirm an unreserved paper')
            self.data['papers'][key].update(status='sent', sent_at=now)
        self._save('confirm delivery')

    def _save(self, reason: str):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix('.json.tmp')
        temporary.write_text(json.dumps(self.data, sort_keys=True, indent=2) + '\n', encoding='utf-8')
        temporary.replace(self.path)
