"""Record real pytest phases in Core wide runs; local CI evidence only."""
from collections import defaultdict
import json
import os
from pathlib import Path
from uuid import uuid4
from _pytest.subtests import SubtestReport

_path = Path(os.environ['CORE_E_EVENTS']) / (str(uuid4()) + '.jsonl')
_subtest_ordinals = defaultdict(int)

def emit(**record):
    with _path.open('a', encoding='utf8') as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + '\n')
        stream.flush()
        os.fsync(stream.fileno())

def pytest_collection_finish(session):
    for item in session.items:
        emit(kind='collected', id=item.nodeid)

def pytest_runtest_logreport(report):
    if isinstance(report, SubtestReport):
        _subtest_ordinals[report.nodeid] += 1
        emit(kind='subtest', id=f'{report.nodeid}::subtest[{_subtest_ordinals[report.nodeid]}]',
             parent=report.nodeid, outcome=report.outcome, xfail=bool(getattr(report, 'wasxfail', False)))
        return
    emit(kind='phase', id=report.nodeid, phase=report.when, outcome=report.outcome,
         reason=str(report.longrepr) if report.skipped else '', xfail=bool(getattr(report, 'wasxfail', False)))

def pytest_sessionfinish(session, exitstatus):
    emit(kind='end', exitstatus=int(exitstatus), junit=Path(session.config.option.xmlpath).name if session.config.option.xmlpath else None)
