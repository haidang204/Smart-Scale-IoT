"""Confirmed-image catalog, incremental embedding cache, and cosine ranking."""

import json
import hashlib
import threading
from functools import wraps
import logging
import math
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
import numpy as np

from backend_service import _setting
from embedding_service import normalize_embedding
from memory_diagnostics import memory_log
from recognition_policy import detection_geometry


ROOT = Path(__file__).resolve().parent / "learned_samples"
SAFE_CODE = re.compile(r"[a-z0-9][a-z0-9_-]*\Z")


def score_is_strong(candidate, margin):
    return (candidate['similarity'] >= .95 and candidate['support_count'] >= 3
            and margin >= .08)


def memory_regions(size, detections, threshold):
    """Use free strips around one known object; at most two non-overlapping crops."""
    width, height = size
    known = [d for d in detections if d.get("confidence", 0) >= threshold and d.get("bbox")]
    if not known:
        return [(0, 0, width, height)]
    # Only the strongest YOLO box guides search. Other known classes are handled by YOLO.
    x1, y1, x2, y2 = known[0]["bbox"]
    margin_x, margin_y = width * .02, height * .02
    strips = [(0, 0, int(x1 - margin_x), height),
              (int(x2 + margin_x), 0, width, height),
              (0, 0, width, int(y1 - margin_y)),
              (0, int(y2 + margin_y), width, height)]
    strips = [(max(0, a), max(0, b), min(width, c), min(height, d))
              for a, b, c, d in strips]
    strips = [box for box in strips if box[2] - box[0] >= width * .22 and
              box[3] - box[1] >= height * .22]
    strips.sort(key=lambda box: (box[2] - box[0]) * (box[3] - box[1]), reverse=True)
    return strips[:2]


def _float_setting(name, default):
    try:
        value = float(_setting(name) or default)
        if math.isfinite(value) and 0 <= value <= 1:
            return value
    except (TypeError, ValueError):
        pass
    return default


@dataclass(frozen=True)
class MemoryPolicy:
    suggest_threshold: float = 0.80
    auto_threshold: float = 0.95
    min_samples: int = 1
    margin: float = 0.08

    @classmethod
    def from_environment(cls):
        suggest = _float_setting("PRODUCT_MEMORY_SUGGEST_THRESHOLD", 0.80)
        auto = _float_setting("PRODUCT_MEMORY_AUTO_THRESHOLD", 0.95)
        if auto < suggest:
            auto = suggest
        try:
            minimum = max(1, int(_setting("PRODUCT_MEMORY_MIN_SAMPLES") or 1))
        except ValueError:
            minimum = 1
        return cls(suggest, auto, minimum,
                   _float_setting("PRODUCT_MEMORY_MARGIN", 0.08))


def locked(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return call


def refreshing(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._refresh_lock:
            return method(self, *args, **kwargs)
    return call


class ProductMemory:
    def __init__(self, extractor, samples_dir=ROOT, policy=None):
        if extractor is None or not getattr(extractor, "model_id", None):
            raise ValueError("A versioned embedding extractor is required")
        self.extractor = extractor
        self.samples_dir = Path(samples_dir)
        self.policy = policy or MemoryPolicy.from_environment()
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self.online_index = False
        self.revision = 0
        self.cache_failures = set()
        self.sample_ids = {}
        self.sample_hashes = {}
        self.sample_labels = {}
        self.sample_sources = {}
        self.samples = {}
        self.errors = 0

    @refreshing
    def refresh(self, rebuild=False):
        """Scan confirmed JPEGs; reuse vectors whose image and metadata are unchanged."""
        samples = {}
        errors = 0
        sample_ids, sample_hashes, sample_labels = {}, {}, {}
        sample_sources = {}
        cache_failures = set()
        if not self.samples_dir.is_dir():
            with self._lock:
                self.samples, self.errors = samples, errors
                self.sample_ids, self.sample_hashes, self.sample_labels = {}, {}, {}
                self.sample_sources = {}
                self.cache_failures = set()
            return
        for directory in sorted(self.samples_dir.iterdir()):
            if not directory.is_dir() or not SAFE_CODE.fullmatch(directory.name):
                continue
            cache_path = directory / "embeddings.json"
            old = {}
            if not rebuild:
                try:
                    cached = json.loads(cache_path.read_text(encoding="utf-8"))
                    if cached.get("model_id") == self.extractor.model_id:
                        old = cached.get("samples", {})
                except (OSError, ValueError, TypeError, AttributeError):
                    pass
            entries = {}
            vectors, ids, hashes, labels, sources = [], [], [], [], []
            for image in sorted(directory.iterdir()):
                if image.suffix.lower() not in {".jpg", ".jpeg"} or not image.is_file():
                    continue
                metadata_path = image.with_suffix(".json")
                try:
                    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                    if (metadata.get("product_code") != directory.name or
                            metadata.get("confirmation_type") != "manual_product_selection" or
                            not metadata.get("product_name")):
                        raise ValueError("Invalid confirmation metadata")
                    image_stat = image.stat()
                    meta_stat = metadata_path.stat()
                    stamp = [image_stat.st_size, image_stat.st_mtime_ns,
                             meta_stat.st_size, meta_stat.st_mtime_ns]
                    previous = old.get(image.name, {})
                    if previous.get("stamp") == stamp:
                        try:
                            raw_vector = previous["vector"]
                            vector = normalize_embedding(raw_vector)
                            if len(vector) != getattr(self.extractor, 'dimension', len(vector)):
                                raise ValueError('Invalid cached embedding dimension')
                            # Keep a validated unit cache stable across refresh/restart;
                            # repeated normalization otherwise rewrites last-bit noise.
                            if all(abs(a-b)<1e-12 for a,b in zip(vector,raw_vector)):
                                vector = raw_vector
                        except (KeyError, ValueError, TypeError):
                            vector = normalize_embedding(self.extractor.extract_embedding(image))
                    else:
                        vector = normalize_embedding(self.extractor.extract_embedding(image))
                    if len(vector) != getattr(self.extractor, "dimension", len(vector)):
                        raise ValueError("Invalid embedding dimension")
                    pid = metadata.get("product_id")
                    if pid is not None and (type(pid) is not int or pid <= 0):
                        raise ValueError("Invalid sample product_id")
                    digest = previous.get("image_hash") if previous.get("stamp") == stamp else None
                    digest = digest or hashlib.sha256(image.read_bytes()).hexdigest()
                    entries[image.name] = {"stamp": stamp, "vector": vector, "image_hash": digest}
                    # Identical JPEG copies are one piece of evidence, including in the mean.
                    if digest not in hashes:
                        vectors.append(vector); ids.append(pid); hashes.append(digest)
                        labels.append(metadata.get("ai_label_predicted"))
                        confirmation = metadata.get('confirmation') or {}
                        sources.append(confirmation.get('cycle_token') or metadata.get('source_image'))
                except Exception as exc:
                    errors += 1
                    memory_log("SAMPLE_SKIPPED", sku=directory.name, reason="IMAGE_INVALID", error=type(exc).__name__)
                    logging.warning("Product Memory skipped %s: %s", image, exc)
            if vectors:
                samples[directory.name] = vectors
                sample_ids[directory.name] = ids; sample_hashes[directory.name] = hashes
                sample_labels[directory.name] = labels
                sample_sources[directory.name] = sources
            if entries != old or rebuild:
                try:
                    temporary = cache_path.with_suffix(".json.tmp")
                    with temporary.open('w', encoding='utf-8') as stream:
                        json.dump({"model_id": self.extractor.model_id, "samples": entries}, stream)
                        stream.flush(); os.fsync(stream.fileno())
                    os.replace(temporary, cache_path)
                    directory_fd=os.open(directory,os.O_RDONLY|os.O_DIRECTORY)
                    try:os.fsync(directory_fd)
                    finally:os.close(directory_fd)
                except OSError as exc:
                    errors += 1
                    cache_failures.add(directory.name)
                    logging.warning("Product Memory cache unavailable for %s: %s", directory, exc)
        # Extraction and disk IO happen outside the query lock. Publish one
        # complete generation; a query never observes a partially updated bank.
        with self._lock:
            self.samples, self.errors = samples, errors
            self.sample_ids, self.sample_hashes = sample_ids, sample_hashes
            self.sample_labels = sample_labels
            self.sample_sources = sample_sources
            self.cache_failures = cache_failures
            self.revision += 1

    @locked
    def match(self, image_path, products, timings=None):
        """Return ranked candidates and an auto/suggest/none decision."""
        try:
            started = time.perf_counter()
            if not self.online_index:
                self.refresh()
            if not self.samples:
                memory_log("DECISION",reason="NOT_ENOUGH_SAMPLES",samples=0)
                return {"status": "none", "candidates": [], "reason":"NOT_ENOUGH_SAMPLES"}
            if timings is not None:
                timings["memory_refresh_ms"] = (time.perf_counter() - started) * 1000
            started = time.perf_counter()
            if timings is None:
                embedded = self.extractor.extract_embedding(image_path)
            else:
                embedded = self.extractor.extract_embedding(image_path, timings=timings)
            query = normalize_embedding(embedded)
            if timings is not None:
                timings["memory_embedding_ms"] = (time.perf_counter() - started) * 1000
        except Exception as exc:
            memory_log("DECISION",reason="IMAGE_INVALID",error=type(exc).__name__)
            logging.warning("Product Memory query skipped: %s", exc)
            return {"status": "none", "candidates": [], "reason":"IMAGE_INVALID"}
        result=self._rank(query, products, timings)
        # Bind tentative preview evidence to this decoded full scene. Validation
        # does not change retrieval and never writes a sample/cache.
        try:
            from PIL import Image
            with Image.open(image_path) as source:
                pixels=np.asarray(source.convert('L'),dtype=np.float32)
                valid=(source.format=='JPEG' and source.size==(640,480) and
                       float(pixels.std())>=1 and float(np.percentile(np.abs(np.diff(pixels,axis=1)),99))>=.5)
        except (OSError,ValueError):valid=False
        return {**result,'preview_query_validated':bool(valid),
                'query_image_path':str(Path(image_path).resolve())}

    def _rank(self, query, products, timings=None):
        catalog = {p["product_code"]: p for p in products}
        started = time.perf_counter()
        candidates = []
        unmapped = []
        for code, vectors in self.samples.items():
            product = catalog.get(code)
            if product is None:
                # Deleted/orphaned SKU: retain vectors on disk, remove only its live mapping.
                memory_log("SAMPLE_SKIPPED",sku=code,reason="SKU_NOT_FOUND")
                scores = [sum(a*b for a,b in zip(query,v)) for v in vectors if len(v)==len(query)]
                if scores:
                    unmapped.append(dict(product_code=code, nearest_similarity=max(scores),
                        corrected_labels=self.sample_labels.get(code, [])))
                continue
            identities = self.sample_ids.get(code, [None]*len(vectors))
            valid = [i for i,v in enumerate(vectors) if len(v)==len(query) and
                     (identities[i] is None or identities[i]==product.get('id'))]
            scores = np.asarray([vectors[i] for i in valid], dtype=np.float64) @ np.asarray(query,dtype=np.float64) if valid else []
            pairs = [(float(score),index) for score,index in zip(scores,valid)]
            pairs.sort(reverse=True)
            similarities = [score for score,_ in pairs]
            if not similarities:
                memory_log("SAMPLE_SKIPPED",sku=code,reason="PRODUCT_ID_MISMATCH_OR_DIMENSION",samples=len(vectors))
                continue
            score = sum(similarities[:3]) / min(3, len(similarities))
            nearest_index=pairs[0][1]
            memory_log('MATCH_PROVENANCE',sku=code,product_id=product.get('id'),
                bank_revision=self.revision,nearest=similarities[0],mean_top_k=score,
                nearest_image_sha256=self.sample_hashes.get(code,[None]*len(vectors))[nearest_index],
                nearest_capture=self.sample_sources.get(code,[None]*len(vectors))[nearest_index])
            candidates.append({"product_code": code, "product_name": product["name"],
                               "product_id":product.get("id"),
                               "is_active":product.get("is_active", True),
                               "similarity": score, "sample_count": len(similarities),
                               "nearest_similarity": max(similarities),
                               "nearest_identity_confirmed": type(identities[pairs[0][1]]) is int and
                                   identities[pairs[0][1]]==product.get('id'),
                               "confirmed_identity_count": sum(identities[i] == product.get("id") and
                                   type(identities[i]) is int for _,i in pairs),
                               "confirmed_capture_count": len({self.sample_sources[code][i]
                                   for _,i in pairs if type(identities[i]) is int and identities[i]==product.get('id')
                                   and self.sample_sources.get(code,[None]*len(vectors))[i]}),
                               "confirmed_corrected_labels": sorted({str(self.sample_labels[code][i])
                                   for _,i in pairs if type(identities[i]) is int and identities[i]==product.get('id')
                                   and self.sample_labels.get(code,[None]*len(vectors))[i]}),
                               "confirmed_support": sum(s >= max(.95,self.policy.auto_threshold) and
                                   identities[i] == product.get("id") and type(identities[i]) is int for s,i in pairs),
                               "confirmed_capture_support": len({self.sample_sources[code][i]
                                   for s,i in pairs if s >= max(.95,self.policy.auto_threshold) and
                                   identities[i] == product.get('id') and type(identities[i]) is int and
                                   self.sample_sources.get(code,[None]*len(vectors))[i]}),
                               "corrected_labels": sorted({str(self.sample_labels.get(code, [None]*len(vectors))[i])
                                   for _,i in pairs if self.sample_labels.get(code, [None]*len(vectors))[i]}),
                               "support_count":len({self.sample_hashes.get(code,list(range(len(vectors))))[index]
                                   for similarity,index in pairs if similarity >= self.policy.auto_threshold})})
        candidates.sort(key=lambda item: item["similarity"], reverse=True)
        retrieval = self.retrieve_candidates(candidates)
        if timings is not None:
            timings["memory_search_ms"] = (time.perf_counter() - started) * 1000
        if not candidates:
            memory_log("DECISION",reason="SKU_NOT_FOUND",samples=sum(map(len,self.samples.values())))
            return {"status":"none","candidates":[],"reason":"SKU_NOT_FOUND", "unmapped_candidates":unmapped}
        first=candidates[0]
        gap=first["similarity"]-candidates[1]["similarity"] if len(candidates)>1 else float("inf")
        threshold=self.policy.auto_threshold
        reason=("NOT_ENOUGH_SAMPLES" if first["sample_count"]<self.policy.min_samples else
                "LOW_SIMILARITY" if first["similarity"]<threshold else
                "LOW_MARGIN" if gap<self.policy.margin else "ACCEPTED")
        auto=reason=="ACCEPTED"
        nearest_gap = first['nearest_similarity'] - max(
            (c['nearest_similarity'] for c in candidates[1:]), default=0)
        # A nearest confirmed view may propose a SKU. It never supplies three supports.
        proposal = (first['confirmed_identity_count'] >= 1 and
                    first['nearest_similarity'] >= self.policy.suggest_threshold and
                    nearest_gap >= self.policy.margin)
        single_cycle = (auto and first['confirmed_capture_support'] >= 3 and
                        first['confirmed_support'] >= 3 and score_is_strong(first, gap))
        extra = dict(proposal_eligible=proposal, single_cycle_eligible=single_cycle,
                     proposal_margin=nearest_gap, suggest_threshold=self.policy.suggest_threshold,
                     unmapped_candidates=unmapped, retrieval_candidates=retrieval,
                     bank_revision=self.revision)
        memory_log("QUERY",sku=first["product_code"],samples=first["sample_count"],support=first["support_count"])
        for index,item in enumerate(candidates[:2],1):
            memory_log(f"TOP{index}",sku=item["product_code"],sim=item["similarity"])
        memory_log("DECISION",margin=gap,threshold=threshold,reason=reason)
        if first["similarity"]<self.policy.suggest_threshold and not proposal:
            return {"status":"none","candidates":candidates,"margin":gap,"reason":"LOW_SIMILARITY", **extra}
        return {"status":"auto" if auto else "suggest","candidate":first,"candidates":candidates,"margin":gap,"reason":reason, **extra}

    def retrieve_candidates(self, candidates, limit=5):
        """Exact nearest-view retrieval, separate from unchanged mean/strong gates.

        No probability is invented. A close runner-up remains useful for human
        selection even when margin prevents automatic acceptance.
        """
        ordered=sorted(candidates,key=lambda c:c['nearest_similarity'],reverse=True)
        result=[]
        for candidate in ordered[:limit]:
            others=[c['nearest_similarity'] for c in ordered if c is not candidate]
            margin=candidate['nearest_similarity']-max(others,default=0)
            eligible=(candidate['confirmed_identity_count']>=1 and
                      candidate['nearest_similarity']>=max(.80,self.policy.suggest_threshold))
            result.append({**candidate,'mean_similarity':candidate['similarity'],
                'margin':margin,'evidence_source':'MEMORY_NEAREST',
                'suggestion_eligible':eligible,
                'decision_reason':('LOW_SIMILARITY' if not eligible else
                                   'HUMAN_CHOICE_REQUIRED' if margin<self.policy.margin else
                                   'RETRIEVAL_CANDIDATE')})
            memory_log('RETRIEVAL',rank=len(result),sku=candidate['product_code'],
                product_id=candidate['product_id'],nearest=candidate['nearest_similarity'],
                mean=candidate['similarity'],margin=margin,samples=candidate.get('sample_count'),
                support=candidate.get('support_count'),eligible=eligible,
                reason=result[-1]['decision_reason'])
        return result

    @locked
    def match_regions(self, rgb, products, regions, timings=None):
        """Rank a bounded list of PIL RGB crops without reading the cycle JPEG."""
        try:
            started = time.perf_counter()
            if not self.online_index:
                self.refresh()
            if timings is not None:
                timings["memory_refresh_ms"] = (time.perf_counter() - started) * 1000
        except Exception as exc:
            logging.warning("Product Memory refresh skipped: %s", exc)
            return {"status": "none", "candidates": [], "regions": []}
        if not self.samples:
            return {"status": "none", "candidates": [], "regions": []}
        matches = []
        started = time.perf_counter()
        for bbox in regions[:3]:
            try:
                query = normalize_embedding(self.extractor.extract_rgb(rgb.crop(bbox)))
                result = self._rank(query, products)
                if result["status"] != "none":
                    matches.append({**result, "bbox": list(bbox)})
            except Exception as exc:
                logging.warning("Product Memory region skipped: %s", exc)
        if timings is not None:
            timings["memory_regions_ms"] = (time.perf_counter() - started) * 1000
            timings["memory_region_count"] = len(regions[:3])
        if not matches:
            return {"status": "none", "candidates": [], "regions": []}
        matches.sort(key=lambda result: result["candidate"]["similarity"], reverse=True)
        return {**matches[0], "regions": matches}

    @locked
    def match_scene(self, image_path, rgb, products, detections, timings=None):
        result = self.match(image_path, products, timings)
        geometry=detection_geometry(detections)
        boxes=[g['bbox'] for g in geometry['groups']]
        objects = []
        if len(boxes)>1:
            for index, box in enumerate(boxes[:3]):
                try:
                    query=normalize_embedding(self.extractor.extract_rgb(rgb.crop(box)))
                    ranked = self._rank(query,products)
                    objects.append({**ranked,"bbox":box})
                    for rank, candidate in enumerate(ranked.get('candidates', [])[:2], 1):
                        memory_log('OBJECT_TOP', image=str(image_path), region=index, rank=rank,
                            bbox=str(box), sku=candidate['product_code'],
                            similarity=candidate['similarity'], nearest=candidate['nearest_similarity'],
                            margin=ranked.get('margin'), support=candidate['support_count'],
                            samples=candidate['sample_count'], status=ranked['status'])
                except Exception:
                    objects.append({"status":"none","bbox":box})
        return {**result,"scene_checked":True,"objects":objects,"object_count":geometry['eligible_count'],
                "object_groups":len(boxes)}
