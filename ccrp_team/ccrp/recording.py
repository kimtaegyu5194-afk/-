"""Append-only trial journals, with flushed records and artifact checksums."""
from datetime import datetime,timezone
import hashlib
import json
from pathlib import Path
import re
import time


class TrialJournal:
    def __init__(self,folder,metadata):
        self.folder=Path(folder)
        self.folder.mkdir(parents=True,exist_ok=True)
        self.sequence=0
        self.counts={}
        self.began_ns=time.monotonic_ns()
        implementation=metadata.get('manifest',{}).get('implementation')
        if implementation is not None:
            from .provenance import archive_snapshot
            archive_snapshot(self.folder/'implementation.pyz',implementation)
        with (self.folder/'trial.json').open('x',encoding='utf-8') as stream:
            json.dump({'schema':1,'state':'started','created_utc':datetime.now(timezone.utc).isoformat(),
                       'clock':metadata.get('logical_clock','Gazebo simulation seconds'),'frame':'ENU','units':'m,s,kg',
                       'source_archive':'implementation.pyz' if implementation is not None else None,
                       'record_flush':'each_record','metadata':metadata},stream,ensure_ascii=False,allow_nan=False)
            stream.write('\n')

    def append(self,name,record):
        if re.fullmatch(r'[a-z_]+',name) is None:raise ValueError('invalid journal stream')
        path=self.folder/(name+'.jsonl')
        # Exclusive creation protects old raw streams from accidental reuse.
        mode='a' if name in self.counts else 'x'
        sequence=self.sequence+1
        row={**record,'log_sequence':sequence,'wall_elapsed_ns':time.monotonic_ns()-self.began_ns}
        encoded=json.dumps(row,ensure_ascii=False,allow_nan=False,separators=(',',':'))+'\n'
        with path.open(mode,encoding='utf-8') as stream:
            stream.write(encoded)
            stream.flush()
        self.sequence=sequence
        self.counts[name]=self.counts.get(name,0)+1
        return sequence

    def finish(self,status):
        files={}
        for path in sorted(self.folder.iterdir()):
            if path.is_file() and path.name not in ('artifacts.json','summary.json'):
                digest=hashlib.sha256()
                with path.open('rb') as stream:
                    for chunk in iter(lambda:stream.read(1024*1024),b''):digest.update(chunk)
                files[path.name]={'bytes':path.stat().st_size,'sha256':digest.hexdigest(),
                                  'records':self.counts.get(path.stem)}
        with (self.folder/'artifacts.json').open('x',encoding='utf-8') as stream:
            json.dump({'schema':1,'state':'finished','status':status,'created_utc':datetime.now(timezone.utc).isoformat(),
                       'records':self.sequence,'mutable_files':['summary.json'],'files':files},stream,indent=2,ensure_ascii=False)
            stream.write('\n')


def recover_records(path):
    """Read a partial journal, tolerating only a torn final line after a crash."""
    with Path(path).open(encoding='utf-8') as stream:
        previous=stream.readline()
        while previous:
            following=stream.readline()
            try:yield json.loads(previous)
            except json.JSONDecodeError:
                if following or previous.endswith('\n'):raise
            previous=following
