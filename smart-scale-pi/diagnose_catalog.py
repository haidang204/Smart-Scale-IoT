"""Read-only live Device API diagnostics; no orders, credentials, or production writes."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import time
from urllib.parse import urlsplit

from backend_service import BackendService, BackendHTTPError
from catalog_sync import CACHE_PATH, CatalogSync, validate_snapshot


def failure(exc):
    """Keep transport facts without recording request headers or response bodies."""
    cause=exc
    while cause.__cause__ is not None:cause=cause.__cause__
    reason=getattr(cause,'reason',cause)
    return dict(error_type=type(exc).__name__,cause_type=type(reason).__name__,
                errno=getattr(reason,'errno',None),http_status=getattr(exc,'status',None),
                timed_out=isinstance(reason,(TimeoutError,socket.timeout)) or 'timed out' in str(reason).lower())


def run(output,sku=None):
    output=Path(output)
    if output.exists():raise ValueError('Output directory must be new')
    output.mkdir(parents=True)
    backend=BackendService(timeout=4);url=urlsplit(backend.base_url)
    report=dict(checked_at=datetime.now(timezone.utc).isoformat(),base_url=backend.base_url,
                process_url_override='BACKEND_BASE_URL' in os.environ,production_cache_written=False,
                effective_poll_seconds=CatalogSync(lambda *_:None,cache_path=output/'unused.json').poll_seconds,probe_results=[])
    try:
        cached=json.loads(CACHE_PATH.read_text());products=validate_snapshot(cached['snapshot'])
        report['cache']=dict(revision=cached['snapshot']['revision'],etag=cached.get('etag'),
            modified_at=datetime.fromtimestamp(CACHE_PATH.stat().st_mtime,timezone.utc).isoformat(),
            sku_matches=[p for p in products if sku is None or p['product_code']==sku],product_count=len(products))
    except (OSError,KeyError,ValueError,TypeError) as exc:report['cache']=failure(exc)
    started=time.perf_counter()
    try:
        with socket.create_connection((url.hostname,url.port or (443 if url.scheme=='https' else 80)),timeout=3):pass
        report['tcp']=dict(connected=True)
    except OSError as exc:report['tcp']=dict(connected=False,**failure(exc))
    report['tcp']['elapsed_ms']=(time.perf_counter()-started)*1000
    for name,call in [('catalog_full',lambda:backend.get_catalog()),
                      ('order_products',backend.get_order_products),
                      ('catalog_events',backend.open_catalog_events)]:
        started=time.perf_counter();row=dict(probe=name)
        try:
            result=call();row['ok']=True
            if name=='catalog_full':
                snapshot,etag=result;products=validate_snapshot(snapshot)
                row.update(revision=snapshot['revision'],etag=etag,product_count=len(products),
                    sku_matches=[p for p in products if sku is None or p['product_code']==sku])
                # Real client callback and cache round trip, isolated from production.
                applied=[]
                sync=CatalogSync(lambda rows,revision:applied.append(dict(revision=revision,products=rows)),
                                 cache_path=output/'diagnostic_catalog_cache.json')
                row['sync_once_applied_without_restart']=sync.sync_once(force=True)
                row['applied_revisions']=[p['revision'] for p in applied]
                conditional,conditional_etag=backend.get_catalog(etag)
                row['conditional_not_modified']=conditional is None
                row['conditional_etag']=conditional_etag
            elif name=='catalog_events':
                # Validate finite initial frames; do not wait for an Admin change forever.
                with result:
                    result.fp.raw._sock.settimeout(3)
                    row['content_type']=result.headers.get_content_type()
                    events=[];revisions=[]
                    for _ in range(8):
                        line=result.readline(65537)
                        if not line:break
                        text=line.decode('utf-8').strip()
                        if text.startswith('event:'):events.append(text.partition(':')[2].strip())
                        if text.startswith('data:'):
                            data=json.loads(text.partition(':')[2].strip())
                            if isinstance(data,dict) and isinstance(data.get('revision'),str):revisions.append(data['revision'])
                        if not text and events:break
                    row['initial_event_types']=events
                    row['initial_revisions']=revisions
            else:row.update(product_count=len(result),sku_matches=[p for p in result if sku is None or p['product_code']==sku])
        except Exception as exc:row.update(ok=False,**failure(exc))
        row['elapsed_ms']=(time.perf_counter()-started)*1000
        report['probe_results'].append(row)
        (output/'catalog_diagnostics.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
        print(json.dumps(row,ensure_ascii=False),flush=True)
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--sku')
    args=parser.parse_args();run(args.output,args.sku)
