"""Opt-in scalar Product Memory diagnostics; never log vectors or image bytes."""
import logging
from backend_service import _setting, BackendServiceError


def memory_log(event, **fields):
    try:enabled=_setting('PRODUCT_MEMORY_DEBUG').lower() in {'1','true','yes','on'}
    except (BackendServiceError,OSError):return
    if not enabled:
        return
    values=[]
    for key,value in fields.items():
        if not isinstance(value,(str,int,float,bool,type(None))):continue
        if isinstance(value,float):value=f'{value:.4f}'
        values.append(f'{key.upper()}={value}')
    logging.info('MEMORY,%s,%s',event,','.join(values))
