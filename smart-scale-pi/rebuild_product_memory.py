"""Rebuild Product Memory caches from confirmed images."""

import argparse

from embedding_service import create_extractor
from product_memory import ProductMemory


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples-dir", help="Confirmed-sample directory (default: production)")
    args = parser.parse_args(argv)
    extractor = create_extractor()
    memory = (ProductMemory(extractor, samples_dir=args.samples_dir)
              if args.samples_dir else ProductMemory(extractor))
    memory.refresh(rebuild=True)
    print(f"Extractor: {extractor.model_id}")
    print(f"Products: {len(memory.samples)}")
    print(f"Samples: {sum(map(len, memory.samples.values()))}")
    print(f"Errors: {memory.errors}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
