"""Restore the latest trusted history artifact using repository read access only."""
import io
import json
import os
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from loguru import logger
from zotero_arxiv_daily.sent_history import SentHistory

HISTORY_WORKFLOWS = {'.github/workflows/main.yml', '.github/workflows/test.yml',
                     '.github/workflows/backfill.yml', '.github/workflows/send-saved-papers.yml',
                     '.github/workflows/ci.yml'}


def get_json_or_bytes(session, url, as_json=True):
    try:
        response = session.get(url, timeout=(10, 60))
    except requests.RequestException:
        raise RuntimeError('Cannot download shared sent history; no email will be sent') from None
    if response.status_code != 200:
        raise RuntimeError(f'Cannot restore sent history (HTTP {response.status_code}); no email will be sent')
    return response.json() if as_json else response.content


def restore_history(repository: str, token: str, destination: Path, seed_path: Path,
                    now=None, session=None):
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository):
        raise ValueError('Invalid current repository')
    if session is None:
        session = requests.Session()
        session.mount('https://', HTTPAdapter(max_retries=Retry(
            total=3, backoff_factor=2, status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods={'GET'}, respect_retry_after_header=True)))
    session.headers.update({'Authorization': 'Bearer ' + token,
                            'Accept': 'application/vnd.github+json'})
    base = 'https://api.github.com/repos/' + repository
    repo = get_json_or_bytes(session, base)
    artifacts = [a for a in get_json_or_bytes(session, base + '/actions/artifacts?name=sent-paper-history&per_page=100')['artifacts']
                 if a.get('name') == 'sent-paper-history']
    candidates = sorted((a for a in artifacts if not a['expired']
                         and a.get('workflow_run', {}).get('head_branch') == repo['default_branch']
                         and a.get('workflow_run', {}).get('head_repository_id') == repo['id']),
                        key=lambda a: a['id'], reverse=True)
    data = None
    for artifact in candidates:
        run_id = artifact['workflow_run']['id']
        run = get_json_or_bytes(session, base + f'/actions/runs/{run_id}')
        if run.get('path') not in HISTORY_WORKFLOWS or run.get('event') not in {'push', 'schedule', 'workflow_dispatch'}:
            continue
        # This is always the current repository, never an arbitrary artifact URL.
        payload = get_json_or_bytes(session, base + f"/actions/artifacts/{artifact['id']}/zip", False)
        if len(payload) > 10_000_000:
            raise ValueError('Shared history archive is too large')
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            members = archive.infolist()
            if len(members) != 1 or members[0].filename != 'sent-paper-history.json' or members[0].file_size > 30_000_000:
                raise ValueError('Unexpected shared history archive contents')
            data = json.loads(archive.read(members[0]))
        logger.info(f'Restoring shared sent history from run {run_id}')
        break
    if data is None:
        if artifacts:
            raise RuntimeError('No usable trusted sent history; restore it manually instead of resetting')
        data = json.loads(seed_path.read_text(encoding='utf-8'))
        deadline = datetime.fromisoformat(data['bootstrap_until'])
        if (now or datetime.now(timezone.utc)) > deadline:
            raise RuntimeError('No shared history after the initial bootstrap window; manual recovery required')
        logger.info('Initializing history from confirmed prior deliveries')
    SentHistory.validate_data(data, allow_legacy=True)
    if data['schema_version'] == 1:
        seed = json.loads(seed_path.read_text(encoding='utf-8'))
        data = SentHistory.migrate_legacy(data, seed)
        logger.info('Migrated legacy history to exact arXiv paper versions')
    SentHistory.validate_data(data)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, sort_keys=True, indent=2) + '\n', encoding='utf-8')
    temporary.replace(destination)
    logger.info(f'Restored {len(data["papers"])} sent/reserved paper hashes')


if __name__ == '__main__':
    restore_history(os.environ['GITHUB_REPOSITORY'], os.environ['SENT_HISTORY_TOKEN'],
                    Path(os.environ['SENT_HISTORY_PATH']), Path('config/sent_history_seed.json'))
