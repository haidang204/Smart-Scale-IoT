"""Durable enrollment journal and bounded background indexing; no transaction IO."""
import hashlib
import json
import logging
import os
from pathlib import Path
import threading
import time

import numpy as np
from PIL import Image


class SampleQualityError(ValueError):
    pass


def check_sample_quality(path, samples_dir, background=None):
    """Reject corrupt/flat/grossly blurred or near-identical new views.

    Empty/truncation checks need actual evidence. A bbox touching an edge alone
    never proves a cut product; no crop is labelled from the chosen scene SKU.
    Existing confirmed data is not retrospectively rejected or rewritten.
    """
    try:
        with Image.open(path) as source:
            source.load()
            if source.format!='JPEG' or min(source.size)<48:
                raise SampleQualityError('INVALID_IMAGE')
            rgb=source.convert('RGB')
        small=rgb.resize((160,120),Image.Resampling.BILINEAR)
        gray=np.asarray(small.convert('L'),dtype=np.float32)
        gradient=np.concatenate((np.abs(np.diff(gray,axis=0)).ravel(),
                                 np.abs(np.diff(gray,axis=1)).ravel()))
        if gray.std()<1 or float(np.percentile(gradient,99))<.5:
            raise SampleQualityError('EMPTY_OR_SEVERELY_BLURRED_IMAGE')
        # Fresh, provenance-checked reference only; a scene identical to empty
        # cannot enroll. Unknown segmentation remains unknown, never invented.
        if background is not None and background.usable and background.background is not None:
            fresh=background.valid_until is None or time.time()<=background.valid_until.timestamp()
            if fresh:
                ref=np.asarray(background.background.resize(small.size),dtype=np.float32)
                pixels=np.asarray(small,dtype=np.float32)
                delta=pixels-ref;delta-=np.median(delta.reshape(-1,3),axis=0)
                if float((np.max(np.abs(delta),axis=2)>24).mean())<.005:
                    raise SampleQualityError('VERIFIED_EMPTY_SCENE')
        # Conservative view-level duplicate screen. Different views/specimens
        # remain eligible; a near-copy is not an independent sample.
        fp=np.asarray(rgb.resize((32,32)),dtype=np.float32)
        hg=np.asarray(rgb.convert('L').resize((9,8)))
        dh=hg[:,1:]>hg[:,:-1]
        for old in Path(samples_dir).glob('*.jpg'):
            try:
                with Image.open(old) as source:
                    oldfp=np.asarray(source.convert('RGB').resize((32,32)),dtype=np.float32)
                    oldg=np.asarray(source.convert('L').resize((9,8)))
            except OSError:
                continue
            if np.abs(fp-oldfp).mean()<=3 and np.count_nonzero(dh!=(oldg[:,1:]>oldg[:,:-1]))<=4:
                raise SampleQualityError('NEAR_DUPLICATE_VIEW')
        return dict(version='scene_quality_v1',empty_check='reference' if background and background.usable else 'unverified',
                    truncation_check='unverified',focus_gradient_p99=float(np.percentile(gradient,99)))
    except SampleQualityError:
        raise
    except (OSError,ValueError) as exc:
        raise SampleQualityError('INVALID_IMAGE') from exc


class EnrollmentService:
    """JPEG/sidecar are authoritative; journal failure never removes a sample.

    Only this worker refreshes the online bank. Failed jobs back off and stop
    after max_attempts; restart scans confirmed files and retries recovery.
    """
    def __init__(self, memory_factory, samples_dir, catalog, on_status=None,
                 max_attempts=3, retry_seconds=2):
        self.memory_factory=memory_factory
        self.samples_dir=Path(samples_dir)
        self.catalog=catalog
        self.on_status=on_status or (lambda _:None)
        self.max_attempts=max_attempts;self.retry_seconds=retry_seconds
        self.memory=None
        self.journal=self.samples_dir/'enrollment_status.json'
        self._lock=threading.RLock();self._wake=threading.Event();self._stop=threading.Event()
        self._jobs={};self._thread=None
        try:
            self.records=json.loads(self.journal.read_text())['samples']
            if not isinstance(self.records,dict):raise ValueError('Invalid enrollment journal')
        except (OSError,ValueError,KeyError,TypeError):self.records={}

    def _record(self, path, state, reason='', **extra):
        with self._lock:
            key=str(path.relative_to(self.samples_dir))
            row={**self.records.get(key,{}),'state':state,'sku':path.parent.name,
                 'sample':key,'reason':reason,'updated_at':time.time(),'journal_persisted':True,**extra}
            self.records[key]=row
            try:
                self.samples_dir.mkdir(parents=True,exist_ok=True)
                temporary=self.journal.with_suffix('.json.tmp')
                with temporary.open('w') as stream:
                    json.dump({'version':1,'samples':self.records},stream,ensure_ascii=False)
                    stream.flush();os.fsync(stream.fileno())
                os.replace(temporary,self.journal)
                fd=os.open(self.samples_dir,os.O_RDONLY|os.O_DIRECTORY)
                try:os.fsync(fd)
                finally:os.close(fd)
                row['journal_persisted']=True
            except OSError:
                row['journal_persisted']=False
                logging.exception('ENROLLMENT_JOURNAL_FAILED sample=%s',key)
            logging.info('ENROLLMENT STATE=%s SKU=%s SAMPLE=%s REASON=%s INDEXED_IN_RAM=%s CACHE_PERSISTED=%s',
                         state,path.parent.name,key,reason,row.get('indexed_in_ram',False),row.get('cache_persisted',False))
            try:self.on_status(dict(row))
            except Exception:logging.exception('Enrollment status display unavailable')

    def submit(self, path):
        path=Path(path)
        if path.resolve().parent.parent!=self.samples_dir.resolve():
            raise ValueError('Sample outside confirmed bank')
        self._record(path,'SAVED',indexed_in_ram=False,cache_persisted=False)
        with self._lock:self._jobs[str(path)]=(0,time.monotonic())
        self._wake.set()

    def start(self):
        if self._thread is not None:return
        # Recover saved but unindexed files, including a crash before journal IO.
        for path in self.samples_dir.glob('*/*.jpg'):
            self.submit(path)
        self._thread=threading.Thread(target=self._run,name='product-enrollment',daemon=True)
        self._thread.start()

    def _index(self, path):
        meta=json.loads(path.with_suffix('.json').read_text())
        if meta.get('confirmation_type')!='manual_product_selection' or meta.get('product_code')!=path.parent.name:
            raise ValueError('INVALID_CONFIRMATION')
        product=next((p for p in self.catalog() if p['product_code']==meta['product_code']),None)
        if product is None or type(meta.get('product_id')) is not int or meta['product_id']!=product.get('id'):
            raise ValueError('CATALOG_IDENTITY_MISMATCH')
        if self.memory is None:
            self.memory=self.memory_factory()
            if self.memory is None:raise RuntimeError('EXTRACTOR_UNAVAILABLE')
            self.memory.online_index=True
        self.memory.refresh()
        digest=hashlib.sha256(path.read_bytes()).hexdigest()
        with self.memory._lock:
            hashes=self.memory.sample_hashes.get(path.parent.name,[])
            identities=self.memory.sample_ids.get(path.parent.name,[])
            ready=any(h==digest and pid==meta['product_id'] for h,pid in zip(hashes,identities))
            persisted=path.parent.name not in self.memory.cache_failures
            revision=self.memory.revision
        if not ready:raise RuntimeError('EMBEDDING_NOT_INDEXED')
        if not persisted:raise OSError('CACHE_WRITE_FAILED')
        self._record(path,'INDEXED',indexed_in_ram=True,cache_persisted=True,
                     image_sha256=digest,bank_revision=revision,model_id=self.memory.extractor.model_id,
                     product_id=meta['product_id'])
        logging.info('EMBEDDING_SAVED=True SKU=%s BANK_REVISION=%s',path.parent.name,revision)

    def process_once(self):
        with self._lock:
            job=next(((key,value) for key,value in self._jobs.items() if value[1]<=time.monotonic()),None)
            if job is None:return False
            key,(attempt,_) = job
            del self._jobs[key]
        path=Path(key)
        try:self._index(path)
        except Exception as exc:
            attempt+=1
            self._record(path,'FAILED',type(exc).__name__+':'+str(exc),attempts=attempt)
            logging.warning('EMBEDDING_SAVED=False SKU=%s ATTEMPT=%s',path.parent.name,attempt)
            if attempt<self.max_attempts:
                self._record(path,'PENDING_RETRY','INDEX_RETRY_SCHEDULED',attempts=attempt)
                with self._lock:self._jobs[key]=(attempt,time.monotonic()+self.retry_seconds*2**(attempt-1))
        return True

    def _run(self):
        while not self._stop.is_set():
            if not self.process_once():
                self._wake.wait(.25);self._wake.clear()

    def stop(self):
        self._stop.set();self._wake.set()
        if self._thread:self._thread.join(timeout=2)
