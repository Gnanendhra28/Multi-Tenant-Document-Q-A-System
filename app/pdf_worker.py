"""Isolated PDF extraction entry point. Input and output are bounded by the parent."""
import json
import sys
from dataclasses import asdict

from app.extraction import PdfText, PipelineError


def main():
    if sys.platform.startswith("linux"):
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (512 << 20, 512 << 20))
    try:
        source = PdfText(int(sys.argv[1])).extract(sys.stdin.buffer.read())
    except PipelineError as exc:
        return 2 if exc.status == 413 else 1
    json.dump(asdict(source), sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
