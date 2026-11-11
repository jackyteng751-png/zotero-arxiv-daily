import importlib.util
import io
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location('restore_sent_history',
    Path(__file__).resolve().parents[1] / 'scripts/restore_sent_history.py')
restore = importlib.util.module_from_spec(spec)
spec.loader.exec_module(restore)


def data():
    return {'schema_version': 2, 'papers': {'a' * 64: {'status': 'sent'}}}


def session(replies):
    replies = iter(replies)
    def get(*args, **kwargs):
        value = next(replies)
        return SimpleNamespace(status_code=200, json=lambda: value, content=value)
    return SimpleNamespace(headers={}, get=get)


def test_restore_latest_default_branch_history_even_from_failed_send(tmp_path):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as z:
        z.writestr('sent-paper-history.json', json.dumps(data()))
    artifacts = [{'id': 5, 'name': 'sent-paper-history', 'expired': False, 'workflow_run':
                  {'head_branch': 'main', 'head_repository_id': 42, 'id': 99}}]
    fake = session([{'id': 42, 'default_branch': 'main'}, {'artifacts': artifacts},
                    {'path': '.github/workflows/main.yml', 'event': 'schedule', 'conclusion': 'failure'},
                    archive.getvalue()])
    destination = tmp_path / 'history.json'
    restore.restore_history('owner/repo', 'fake', destination, tmp_path / 'unused', session=fake)
    assert json.loads(destination.read_text()) == data()


def test_expired_or_untrusted_history_never_falls_back_to_empty_seed(tmp_path):
    fake = session([{'id': 42, 'default_branch': 'main'}, {'artifacts': [
        {'id': 1, 'name': 'sent-paper-history', 'expired': True, 'workflow_run': {}}]}])
    with pytest.raises(RuntimeError, match='No usable trusted'):
        restore.restore_history('owner/repo', 'fake', tmp_path/'history.json', tmp_path/'seed', session=fake)
    assert not (tmp_path/'history.json').exists()


def test_bootstrap_window_and_expiration(tmp_path):
    seed = tmp_path/'seed.json'
    initial = {**data(), 'bootstrap_until': '2026-11-13T23:59:59+00:00'}
    seed.write_text(json.dumps(initial))
    fake = session([{'id': 42, 'default_branch': 'main'}, {'artifacts': []}])
    restore.restore_history('owner/repo', 'fake', tmp_path/'history.json', seed,
                            now=datetime(2026,11,11,tzinfo=timezone.utc), session=fake)
    assert json.loads((tmp_path/'history.json').read_text()) == initial
    fake = session([{'id': 42, 'default_branch': 'main'}, {'artifacts': []}])
    with pytest.raises(RuntimeError, match='bootstrap window'):
        restore.restore_history('owner/repo', 'fake', tmp_path/'missing.json', seed,
                                now=datetime(2026,11,14,tzinfo=timezone.utc), session=fake)


def test_all_email_workflows_share_lock_and_read_only_permissions():
    import yaml
    root = Path(__file__).resolve().parents[1]
    for name in ['main','test','backfill','send-saved-papers']:
        cfg = yaml.load((root/f'.github/workflows/{name}.yml').read_text(encoding='utf-8'),Loader=yaml.BaseLoader)
        assert cfg['concurrency']['group'] == 'paper-email-delivery'
        assert all(value == 'read' for value in cfg['permissions'].values())
        assert cfg['env']['SENT_HISTORY_REQUIRED'] == 'true'
        steps = next(iter(cfg['jobs'].values()))['steps']
        assert any('restore_sent_history.py' in s.get('run','') for s in steps)
        assert any(s.get('with',{}).get('name')=='sent-paper-history' and 'always()' in s.get('if','') for s in steps)


def test_fork_history_is_rejected(tmp_path):
    fake=session([{'id':42,'default_branch':'main'},{'artifacts':[
        {'id':1,'name':'sent-paper-history','expired':False,'workflow_run':
         {'id':99,'head_branch':'main','head_repository_id':777}}]}])
    with pytest.raises(RuntimeError,match='No usable trusted'):
        restore.restore_history('owner/repo','fake',tmp_path/'history.json',tmp_path/'seed',session=fake)


def test_confirmed_seed_contains_60_paper_hashes_only():
    root=Path(__file__).resolve().parents[1]
    seed=json.loads((root/'config/sent_history_seed.json').read_text())
    restore.SentHistory.validate_data(seed)
    assert len(seed['papers'])==60
    assert all(record['status']=='sent' for record in seed['papers'].values())
    assert 'arxiv.org' not in json.dumps(seed)


def test_real_seed_migrates_legacy_60_without_blocking_revision(tmp_path):
    seed_path=Path(__file__).resolve().parents[1]/'config/sent_history_seed.json'
    seed=json.loads(seed_path.read_text())
    legacy={'schema_version':1,'papers':{key:{'status':'sent'} for key in seed['legacy_aliases']}}
    archive=io.BytesIO()
    with zipfile.ZipFile(archive,'w') as z:
        z.writestr('sent-paper-history.json',json.dumps(legacy))
    artifact={'id':5,'name':'sent-paper-history','expired':False,'workflow_run':
              {'id':99,'head_branch':'main','head_repository_id':42}}
    fake=session([{'id':42,'default_branch':'main'},{'artifacts':[artifact]},
                  {'path':'.github/workflows/ci.yml','event':'push'},archive.getvalue()])
    path=tmp_path/'history.json'
    restore.restore_history('owner/repo','fake',path,seed_path,session=fake)
    history=restore.SentHistory(path)
    assert history.data['schema_version']==2 and len(history.data['papers'])==60
    old={'source':'arxiv','url':'https://arxiv.org/abs/2610.29279v1'}
    revision={'source':'arxiv','url':'https://arxiv.org/abs/2610.29279v2'}
    assert history.filter_new([old,revision])==[revision]
