"""Single-use isolated parser. Only stdin and stdout carry application data."""

import json
import sys
from dataclasses import asdict
from pathlib import Path


def main() -> None:
    # Text formats run with -S and only load the local stdlib parser. PDF/DOCX
    # need the optional policy-group parsers and run without -S.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from workmate.documents import MAX_BYTES, DocumentError, parse_document

    name = sys.stdin.buffer.readline(257).removesuffix(b"\n").decode()
    try:
        doc = parse_document(name, sys.stdin.buffer.read(MAX_BYTES + 1))
        result = {"rule": doc.rule, "chunks": [asdict(c) for c in doc.chunks]}
        if doc.blocks:
            result["text"] = doc.source.text
            result["blocks"] = [asdict(block) for block in doc.blocks]
    except DocumentError as exc:
        result = {"error": str(exc)}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode())


if __name__ == "__main__":
    main()
