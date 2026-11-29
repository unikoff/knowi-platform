"""Record real pytest phases in Core wide runs; local CI evidence only."""
import json
import os
from pathlib import Path
from uuid import uuid4

_path = Path(os.environ['CORE_E_EVENTS']) / (str(uuid4()) + '.jsonl')

def emit(**record):
    with _path.open('a', encoding='utf8') as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + '\n')
        stream.flush()
        os.fsync(stream.fileno())

def pytest_collection_finish(session):
    for item in session.items:
        emit(kind='collected', id=item.nodeid)

def pytest_runtest_logreport(report):
    emit(kind='phase', id=report.nodeid, phase=report.when, outcome=report.outcome,
         reason=str(report.longrepr) if report.skipped else '', xfail=bool(getattr(report, 'wasxfail', False)))

def pytest_sessionfinish(session, exitstatus):
    emit(kind='end', exitstatus=int(exitstatus))
