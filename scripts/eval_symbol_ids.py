#!/usr/bin/env python3
"""Does a local model name symbols correctly from the grouped listing? Needs a running Ollama.

    python scripts/eval_symbol_ids.py --repo . --model <your model> --n 40
"""
import argparse
import random
import tempfile
from pathlib import Path

from nsoh.core.symbolbook import SymbolBook
from nsoh.index.store import Index
from nsoh.llm.client import OllamaLLM


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=".")
    ap.add_argument("--model", required=True)
    ap.add_argument("--n", type=int, default=40)
    ap.add_argument("--num-ctx", type=int, default=32768)
    a = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        index = Index(Path(a.repo).resolve(), Path(tmp) / "index.db")
        index.update()
        book = SymbolBook(index)
        block = book.context_block()
        llm = OllamaLLM(a.model, num_ctx=a.num_ctx)
        schema = {"type": "object", "required": ["symbol"], "properties": {"symbol": {"type": "string"}}}
        pool = [i for i in book.ids if not index.symbols[i].is_test]
        sample = random.Random(0).sample(pool, min(a.n, len(pool)))
        score = {"right": 0, "ambiguous": 0, "wrong": 0}
        for sid in sample:
            file, qual = sid.split("::")
            ask = f"Give the symbol argument for `{qual.split('.')[-1]}` defined in {file}" + (
                f", inside {qual.rsplit('.', 1)[0]}." if "." in qual else ".")
            res = llm.chat([{"role": "system", "content": block}, {"role": "user", "content": ask}], schema=schema, temperature=0.0)
            if not res.ok:
                raise SystemExit(f"model call failed: {res.error}")
            got = book.resolve(res.data["symbol"], allow_fuzzy=False)
            key = ("ambiguous" if got.how == "ambiguous" else
                   "right" if got.ok and got.symbol is not None and got.symbol.id == sid else "wrong")
            score[key] += 1
            if key != "right":
                print(f"{key}: wanted {sid}  model wrote {res.data['symbol']!r}")
        print(score, f"of {len(sample)}")
        index.close()


if __name__ == "__main__":
    main()
