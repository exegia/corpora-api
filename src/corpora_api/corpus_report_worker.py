"""Launch the isolated report worker executable with resource ceilings on POSIX hosts."""

import os
import resource
import sys


def main() -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (55, 60))
    resource.setrlimit(resource.RLIMIT_FSIZE, (16_000_000, 16_000_000))
    if sys.platform.startswith("linux"):
        resource.setrlimit(resource.RLIMIT_AS, (1_500_000_000, 1_500_000_000))
    args = sys.argv[1:]
    model = os.environ.pop("CORPUS_REPORT_REQUEST_MODEL", None)
    if model:
        provider = os.environ.pop("CORPUS_REPORT_REQUEST_PROVIDER")
        args.extend([f"--model={model}", f"--provider={provider}"])
    os.execv(args[0], args)


if __name__ == "__main__":
    main()
