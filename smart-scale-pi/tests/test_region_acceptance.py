"""Geometry diagnostics never certify scene purity or weaken kiosk guards."""
import pytest
from recognition_policy import detection_geometry,competing_region_evidence
from evaluate_incremental_memory import research_acceptance


def box(label,xy,confidence=.9):
    return dict(label=label,bbox=xy,confidence=confidence)


def test_competing_labels_are_not_automatically_multiple_objects_or_pure_scene():
    g=detection_geometry([box('carrot',[190,190,388,344]),box('tomato',[204,192,389,345],.5565)])
    result=competing_region_evidence(g,None)
    assert result['region_hypotheses']==1 and result['competing_labels']
    assert g['ambiguous_classes'] and not g['hard_mixed']
    assert result['action']=='keep_guard' and not result['purity_verified']


@pytest.mark.parametrize('detections',[
    [box('carrot',[0,0,100,100]),box('tomato',[110,0,210,100])],
    [box('carrot',[0,0,100,100]),box('tomato',[10,10,40,40])],
    [box('carrot',[0,0,100,100]),box('tomato',[7,0,107,100]),box('chilli',[14,0,114,100])],
])
def test_separation_containment_and_overlap_chains_do_not_collapse(detections):
    result=competing_region_evidence(detection_geometry(detections),None)
    assert result['region_hypotheses']>=2
    assert result['action']=='keep_guard'


def test_same_label_multiple_objects_remain_multiple_region_hypotheses():
    result=competing_region_evidence(detection_geometry([
        box('carrot',[0,0,100,100]),box('carrot',[110,0,210,100])]),None)
    assert result['region_hypotheses']==2 and not result['competing_labels']
    assert not result['purity_verified']


def test_unseen_product_cannot_be_rejected_by_margin_alone():
    # A high margin against distant bank SKUs is not open-set validation.
    scores={'new_sku':[.921,.89,.86],'distant_sku':[.59]}
    assert research_acceptance(scores,.9,'nearest')=='new_sku'
    assert research_acceptance(scores,.9,'hybrid') is None
    assert research_acceptance(scores,.95,'nearest') is None


def test_one_capture_cannot_supply_three_supports():
    scores={'new_sku':[.99],'other':[.5]}
    assert research_acceptance(scores,.95,'one_sample')=='new_sku'
    assert research_acceptance(scores,.95,'hybrid') is None
    assert research_acceptance({},.8,'nearest') is None
    with pytest.raises(ValueError):research_acceptance(scores,.9,'unknown')
