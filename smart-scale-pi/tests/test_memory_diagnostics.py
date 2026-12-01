"""Diagnostics must explain current policy without changing its decisions or data."""
import logging
from unittest.mock import patch

import pytest
from memory_diagnostics import memory_log
from recognition_policy import MemoryVotes, memory_evidence_reason
from test_recognition_fusion import PRED, cycle, evidence, flow


def test_debug_is_opt_in_and_never_logs_vectors_or_image_bytes(monkeypatch,caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv('PRODUCT_MEMORY_DEBUG','false')
    memory_log('QUERY',sku='cai_thia');assert not caplog.records
    monkeypatch.setenv('PRODUCT_MEMORY_DEBUG','true')
    memory_log('QUERY',sku='cai_thia',sim=.96,embedding=[1,2],image=b'private')
    assert 'SKU=cai_thia' in caplog.text and 'SIM=0.9600' in caplog.text
    assert 'EMBEDDING' not in caplog.text and 'private' not in caplog.text
    from backend_service import BackendServiceError
    with patch('memory_diagnostics._setting',side_effect=BackendServiceError('unreadable env')):
        memory_log('QUERY',sku='cai_thia')  # Diagnostics must never interrupt recognition.


@pytest.mark.parametrize('enabled',['false','true'])
@pytest.mark.parametrize('count,phase,reason',[
    (1,'LOW_CONFIDENCE','INCONSISTENT_CYCLES'),
    (2,'LOW_CONFIDENCE','INCONSISTENT_CYCLES'),
    (16,'LOW_CONFIDENCE','INCONSISTENT_CYCLES')])
def test_bbox_count_does_not_replace_evidence_gates(monkeypatch,caplog,enabled,count,phase,reason):
    monkeypatch.setenv('PRODUCT_MEMORY_DEBUG',enabled);caplog.set_level(logging.INFO)
    f,ui=flow();pred={**PRED,'detections':[dict(PRED['detections'][0]) for _ in range(count)]}
    mem={**evidence(),'object_count':count,'candidates':[evidence()['candidate'],
        dict(product_code='dua_leo',similarity=.75,sample_count=3,support_count=0)]}
    cycle(f,mem,pred)
    assert f.phase==phase and f.candidate is None
    assert f._recognition_reason==reason
    if enabled=='true':
        assert f'BBOX_COUNT={count}' in caplog.text and 'DISTINCT_CLASSES=1' in caplog.text
        assert 'STABLE_TOP1' in caplog.text and 'SKU=cai_thia' in caplog.text
        assert 'STABLE_TOP2' in caplog.text and 'SIM=0.7500' in caplog.text
        assert f'PHASE={phase}' in caplog.text and f'REASON={reason}' in caplog.text
        assert 'UI_SKU=None' in caplog.text
    else:assert 'MEMORY,' not in caplog.text


def test_two_cycle_diagnostics_distinguish_duplicate_expiry_and_success(monkeypatch,caplog):
    monkeypatch.setenv('PRODUCT_MEMORY_DEBUG','true');caplog.set_level(logging.INFO)
    votes=MemoryVotes()
    with patch('recognition_policy.time.monotonic',side_effect=[1,2,122,123]):
        assert not votes.observe(1,evidence())
        assert not votes.observe(1,evidence())
        assert votes.last_diagnostic['cycles']==1
        assert not votes.observe(2,evidence())
        assert votes.last_diagnostic['matching_cycles']==1
        assert votes.observe(3,evidence())
    assert votes.last_diagnostic['reason']=='ACCEPTED'
    assert 'CONSISTENT=True' in caplog.text


def test_diagnostic_policy_matches_original_gate_formula():
    import itertools
    for status,sim,samples,support,margin in itertools.product(
            ('auto','suggest','none'),(.94,.95,.99),(1,3),(0,3),(.01,.08)):
        mem=dict(status=status,margin=margin,candidate=dict(product_id=40,product_code='cai_thia',
            similarity=sim,sample_count=samples,support_count=support))
        expected=(status=='auto' and sim>=.95 and samples>=3 and support>=3 and margin>=.08)
        votes=MemoryVotes()
        assert not votes.observe(1,mem)
        assert votes.observe(2,mem)==expected


def test_yolo_initial_label_is_separate_from_final_memory_and_manual_sku(monkeypatch,caplog):
    monkeypatch.setenv('PRODUCT_MEMORY_DEBUG','true');caplog.set_level(logging.INFO)
    f,ui=flow();cycle(f,evidence());cycle(f,evidence())
    assert f.candidate['product_code']=='cai_thia'
    assert 'SOURCE=MEMORY,UI_SKU=cai_thia' in caplog.text and 'YOLO_LABEL=cucumber' in caplog.text
    assert f.open_catalog() and f.select('dua_leo')
    assert 'SOURCE=MANUAL' in caplog.text and 'UI_SKU=dua_leo' in caplog.text
    f.recognized(f.cycle_id,PRED,'images/late.jpg',evidence())
    assert f.candidate['product_code']=='dua_leo' and 'STALE_OR_ALREADY_HANDLED' in caplog.text


@pytest.mark.parametrize('mem,reason',[
    ({'reason':'IMAGE_INVALID'},'IMAGE_INVALID'),
    ({'reason':'SKU_NOT_FOUND'},'SKU_NOT_FOUND'),
    ({'status':'suggest','candidate':{'sample_count':1}},'NOT_ENOUGH_SAMPLES'),
    ({**evidence(),'margin':.01},'LOW_MARGIN'),
    ({**evidence(),'status':'suggest'},'LOW_SIMILARITY'),
    ({**evidence(),'candidate':{**evidence()['candidate'],'support_count':0}},'LOW_SIMILARITY')])
def test_evidence_rejection_reasons(mem,reason):
    assert memory_evidence_reason(mem)==reason


def test_other_mixture_branches_have_specific_reasons(monkeypatch,caplog):
    monkeypatch.setenv('PRODUCT_MEMORY_DEBUG','true');caplog.set_level(logging.INFO)
    f,ui=flow()
    cycle(f,dict(status='uncertain_mixture',mixture_checked=True,products=[]))
    assert f.phase=='UNCERTAIN_MIXTURE' and f._recognition_reason=='MIXTURE_VERIFIER_UNCERTAIN_OR_CONFLICT'
    assert 'CONSISTENT=False' in caplog.text
    mem=evidence();mem['objects']=[dict(status='suggest',candidate=dict(product_code=c))
        for c in ('cai_thia','dua_leo')]
    cycle(f,mem);assert f.phase=='UNCERTAIN_MIXTURE' and f._recognition_reason=='UNRESOLVED_MEMORY_REGIONS'
    pred={**PRED,'detections':PRED['detections']+[dict(label='tomato',confidence=.9,bbox=[100,1,180,80])]}
    cycle(f,None,pred);assert f.phase=='MULTI_CLASS' and f._recognition_reason=='SPATIALLY_DISTINCT_YOLO_CLASSES'


def test_no_samples_and_bad_query_produce_diagnostic_reasons(tmp_path,monkeypatch,caplog):
    from product_memory import ProductMemory
    from test_recognition_fusion import Extractor, PRODUCTS
    monkeypatch.setenv('PRODUCT_MEMORY_DEBUG','true');caplog.set_level(logging.INFO)
    mem=ProductMemory(Extractor(),tmp_path)
    assert mem.match(tmp_path/'missing.jpg',PRODUCTS)['reason']=='NOT_ENOUGH_SAMPLES'
    with patch.object(mem,'refresh'),patch.object(mem.extractor,'extract_embedding',side_effect=ValueError('bad JPEG')):
        mem.samples={'cai_thia':[[1,0]]}
        assert mem.match(tmp_path/'missing.jpg',PRODUCTS)['reason']=='IMAGE_INVALID'
    assert 'IMAGE_INVALID' in caplog.text
