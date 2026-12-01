"""Serial catalog downloader with SSE hints, conditional polling and durable cache."""
import json
import logging
import math
import os
from pathlib import Path
import random
import re
import tempfile
import threading
import time
from backend_service import BackendService, BackendServiceError, BackendHTTPError, _setting
from product_catalog import normalize_products

CACHE_PATH = Path(__file__).resolve().parent / 'product_images/cache/catalog_snapshot.json'


def validate_snapshot(snapshot):
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get('revision'), str) or not re.fullmatch(r'[0-9]+', snapshot['revision']) or int(snapshot['revision']) <= 0:
        raise ValueError('Invalid catalog revision')
    rows = snapshot.get('items')
    if not isinstance(rows, list): raise ValueError('Invalid catalog items')
    ids, codes = set(), set()
    for row in rows:
        if not isinstance(row, dict): raise ValueError('Invalid catalog row')
        pid, code, price = row.get('product_id'), row.get('product_code'), row.get('price_per_kg_vnd')
        if (type(pid) is not int or not 1 <= pid <= 2147483647 or pid in ids or
            not isinstance(code, str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', code) or code in codes or
            not isinstance(row.get('name'), str) or not row['name'].strip() or
            type(price) is not int or not 0 <= price <= 2147483647 or
            type(row.get('is_active')) is not bool or
            row.get('ai_label') is not None and not isinstance(row['ai_label'], str) or
            row.get('image_url') is not None and not isinstance(row['image_url'], str)):
            raise ValueError('Invalid catalog identity/price/status')
        ids.add(pid); codes.add(code)
    return normalize_products(rows, include_inactive=True)


def save_snapshot(path, snapshot, etag):
    path=Path(path); path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w',dir=path.parent,prefix='.catalog-',delete=False,encoding='utf-8') as f:
        temporary=Path(f.name)
        try:
            json.dump({'snapshot':snapshot,'etag':etag},f,ensure_ascii=False)
            f.flush();os.fsync(f.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True);raise
    try:
        os.replace(temporary,path)
        directory=os.open(path.parent,os.O_RDONLY | os.O_DIRECTORY)
        try:os.fsync(directory)
        finally:os.close(directory)
    except BaseException:
        temporary.unlink(missing_ok=True);raise


def parse_sse(stream):
    """Read framed UTF-8 lines; events are hints, never catalog rows."""
    event, data, size = '', [], 0
    for raw in stream:
        line=raw.decode('utf-8').rstrip('\r\n') if isinstance(raw,bytes) else raw.rstrip('\r\n')
        if not line:
            if data:yield event, json.loads('\n'.join(data))
            event,data,size='',[],0
        elif not line.startswith(':'):
            field,_,value=line.partition(':');value=value.removeprefix(' ')
            size+=len(line)
            if size>65536:raise ValueError('SSE frame too large')
            if field=='event':event=value
            elif field=='data':data.append(value)


class CatalogSync:
    def __init__(self, on_snapshot, on_status=None, backend_factory=BackendService, cache_path=CACHE_PATH, poll_seconds=None, on_images=None):
        self.on_images=on_images
        self.on_snapshot=on_snapshot;self.on_status=on_status or (lambda _:None)
        self.backend_factory=backend_factory;self.cache_path=Path(cache_path)
        try:interval=float(poll_seconds if poll_seconds is not None else _setting('CATALOG_POLL_SECONDS') or 3)
        except (ValueError,TypeError):interval=3
        self.poll_seconds=max(1,min(60,interval)) if math.isfinite(interval) else 3
        self.revision=None;self.etag=None
        self._stop=threading.Event();self._wake=threading.Event();self._force=threading.Event()
        self._serial=threading.Lock();self._threads=[];self._stream=None;self._auth_blocked=False

    def load_cache(self):
        try:
            cached=json.loads(self.cache_path.read_text())
            products=validate_snapshot(cached['snapshot'])
            self.on_snapshot(products,cached['snapshot']['revision'])
            self.revision=cached['snapshot']['revision'];self.etag=cached.get('etag')
            self.on_status({'state':'CACHED','revision':self.revision})
            return True
        except (OSError, ValueError, KeyError, TypeError):return False

    def sync_once(self, force=False):
        with self._serial:
            try:
                snapshot,etag=self.backend_factory().get_catalog(None if force else self.etag)
                if snapshot is not None:
                    products=validate_snapshot(snapshot)
                    # Persist before publishing a revision; errors retain the last good state.
                    save_snapshot(self.cache_path,snapshot,etag)
                    if not self._stop.is_set():self.on_snapshot(products,snapshot['revision'])
                    self.revision=snapshot['revision'];self.etag=etag
                elif self.revision is None:
                    raise ValueError('304 without a usable catalog')
                self._auth_blocked=False
                self.on_status({'state':'ONLINE','revision':self.revision})
                if snapshot is not None and self.on_images and not self._stop.is_set():
                    try:self.on_images(products)
                    except Exception:logging.warning('Catalog images unavailable; catalog remains usable')
                return True
            except (BackendServiceError,OSError,ValueError,TypeError,KeyError) as exc:
                self._auth_blocked=isinstance(exc,BackendHTTPError) and exc.status in {401,403,404}
                self.on_status({'state':'CONFIG_ERROR' if self._auth_blocked else 'OFFLINE','revision':self.revision})
                logging.warning('Catalog sync unavailable; retaining last snapshot')
                return False

    def start(self):
        self._force.set();self._wake.set()
        for target in (self._download_loop,self._event_loop):
            thread=threading.Thread(target=target,name='catalog-sync',daemon=True);self._threads.append(thread);thread.start()

    def _download_loop(self):
        failures=0
        while not self._stop.is_set():
            self._wake.clear();force=self._force.is_set();self._force.clear()
            ok=self.sync_once(force=force)
            failures=0 if ok else failures+1
            delay=self.poll_seconds if ok else min(60,2**min(failures,6))+random.random()
            if self._auth_blocked:delay=60
            if self._auth_blocked:self._stop.wait(delay)
            else:self._wake.wait(delay)

    def _event_loop(self):
        failures=0
        while not self._stop.is_set():
            try:
                if self._auth_blocked:
                    self._stop.wait(60);continue
                stream=self.backend_factory().open_catalog_events(self.revision)
                self._stream=stream;first=True
                with stream:
                    for event,data in parse_sse(iter(lambda:stream.readline(65537),b'')):
                        if self._stop.is_set():break
                        if event=='catalog.unavailable':raise BackendServiceError('Catalog unavailable')
                        if event!='catalog.updated':continue
                        revision=data.get('revision') if isinstance(data,dict) else None
                        if not isinstance(revision,str) or not revision.isdecimal():raise ValueError('Invalid SSE revision')
                        if first:self._force.set()
                        if first or revision!=self.revision:self._wake.set()
                        first=False;failures=0
            except (OSError,ValueError,BackendServiceError):failures+=1
            finally:self._stream=None
            self._stop.wait(min(60,2**min(max(1,failures),6))+random.random())

    def stop(self):
        self._stop.set();self._wake.set()
        # Daemon reader has a finite socket read timeout; avoid blocking the main
        # thread on a remote stream or closing its buffer during a read.
        for thread in self._threads:thread.join(timeout=1)
